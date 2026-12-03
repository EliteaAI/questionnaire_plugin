"""Answering stage (PLAN.md §4 "checkpoint unit = batch", §4.1 ceilings, §5.5).

Questions without a final answer are grouped by ``group`` and cut into batches of
``run.questions_per_call``; up to ``run.parallel_calls`` batches run at once. Each batch
is persisted in one transaction (``run_answer`` rows + ``run.progress``), fenced by the
lease owner, so a killed worker leaves no half-written batch and a resumed run answers
only what is still pending. Transport errors are retried with backoff ``run.retries``
times, then the batch's questions get status ``error`` with the reason. A credential
or budget refusal pauses the run; cancel and pause requests are honoured between
batches.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Any, Iterator

from sqlalchemy import exists, select

from ..answering.engine import QuestionInput, QuestionResult, R0Engine, STATUS_ERROR
from ..contexts.join import build_snapshot, clamp_limit, cut_questions, join_question_context, over_limit_questions
from ..db.base import utcnow
from ..db.models import CatalogItem, Run, RunAnswer, RunQuestion
from ..db.scoped import new_scoped, scoped_query, scoped_select
from ..platform.client import SearchHit
from ..platform.errors import BudgetExceeded, CredentialExpired, GovernanceRefused, PlatformError
from ..platform.llm import LlmJsonError
from ..runs import lifecycle
from ..runs.leasing import LeaseLost, fenced_update
from ..sources.service import ITEM_KINDS, SOURCE_TYPE_JIRA
from .stages import RunCancelled, RunContext, RunPaused

MAX_PARALLEL_CALLS = 16
MAX_QUESTIONS_PER_CALL = 10
BACKOFF_SECONDS = (2.0, 5.0, 15.0, 30.0)
# The two answer settings a config version can hold, as keys of run.settings_snapshot.
CONFIG_SETTING_KEYS = ("run.max_references", "run.show_suggestions")


def config_answer_settings(answer_settings: Any) -> dict[str, Any]:
    """The snapshot keys a config version sets: only a key the version holds with a value of the right type.

    A version made by the context screen holds ``{}``, so a missing key must stay missing (None would break the engine)."""
    if not isinstance(answer_settings, dict):
        return {}
    out: dict[str, Any] = {}
    refs = answer_settings.get("max_references")
    if isinstance(refs, int) and not isinstance(refs, bool):
        out["run.max_references"] = refs
    if isinstance(answer_settings.get("show_suggestions"), bool):
        out["run.show_suggestions"] = answer_settings["show_suggestions"]
    return out


class AnsweringMisconfigured(RuntimeError):
    pass


@dataclass
class AnsweringStage:
    name: str = "answering"
    status: str = lifecycle.ANSWERING
    sleep: Any = time.sleep
    # Progress counters are read-modify-write JSON: one writer at a time inside the lease owner.
    persist_lock: threading.Lock = field(default_factory=threading.Lock)

    def execute(self, ctx: RunContext) -> None:
        with ctx.session_factory() as session:
            run = session.get(Run, ctx.run_id)
            settings = self._settings_of(run, ctx.services.settings(session, ctx.project_id))
            sources = dict(run.sources_snapshot or {})
            # Two Jira sites can use one issue key, so each name stays with the snapshot id of its source.
            issue_names: dict[str, dict[str, str]] = {}
            for item in scoped_query(session, CatalogItem, ctx.project_id,
                                     CatalogItem.source_id.in_([int(source_id) for source_id in sources]),
                                     CatalogItem.kind == ITEM_KINDS[SOURCE_TYPE_JIRA],
                                     CatalogItem.removed_at.is_(None)):
                issue_names.setdefault(str(item.source_id), {})[item.item_key] = item.name
            gone = self._gone_values(session, ctx.project_id, [int(source_id) for source_id in sources])
            language = run.language or "en"
            pending_ids = [row.id for row in self._pending(session, ctx)]
            total = scoped_query(session, RunQuestion, ctx.project_id, RunQuestion.run_id == ctx.run_id,
                                 RunQuestion.excluded_by_user.is_(False)).count()
            # Extraction counted the rows before the review could add, delete or exclude some.
            fenced_update(session, ctx.run_id, ctx.lease.worker_id, progress={**(run.progress or {}), "total": total})
            session.commit()
        if not sources:
            raise AnsweringMisconfigured("the run has no synced sources")
        per_call = max(1, min(int(settings.get("run.questions_per_call", 3)), MAX_QUESTIONS_PER_CALL))
        parallel = max(1, min(int(settings.get("run.parallel_calls", 4)), MAX_PARALLEL_CALLS))
        retries = max(0, int(settings.get("run.retries", 3)))
        context_snapshot = self._context_snapshot(ctx, clamp_limit(settings.get("context.max_chars_per_question")))
        clients = ctx.services.clients(run)
        try:
            model = settings.get("model.answering") or clients.platform.default_llm_model(ctx.project_id)
            if not model:
                raise AnsweringMisconfigured("no answering model is configured and the project has no default model")
            toolkits = self._toolkit_configs(clients.platform, ctx.project_id, sources)
            engine = R0Engine(
                llm=clients.llm, search=self._searcher(clients.platform, ctx.project_id, toolkits, settings, gone, ctx.event),
                prompts={"prompt.understanding": settings["prompt.understanding"], "prompt.answering": settings["prompt.answering"]},
                settings=settings, model=model, source_language=self._source_language(settings, language),
                issue_names=issue_names,
            )
            with ctx.session_factory() as session:
                snapshot = {**(run.settings_snapshot or {}), "model.answering": model,
                            "search.results_per_query": settings.get("search.results_per_query"),
                            "search.cut_off": settings.get("search.cut_off"),
                            "search.rephrase_retries": settings.get("search.rephrase_retries"),
                            "run.questions_per_call": per_call, "run.parallel_calls": parallel,
                            "prompt.answering_version": settings.get("prompt.answering_version", 0),
                            "retrieval": "R0 dense top-k"}
                if run.config_version_id is not None:
                    # Freeze what this run uses, so a later admin change does not move a resumed run.
                    snapshot.update({key: settings.get(key) for key in CONFIG_SETTING_KEYS})
                fenced_update(session, ctx.run_id, ctx.lease.worker_id, settings_snapshot=snapshot)
                session.commit()
            ctx.event(f"answering {len(pending_ids)} of {total} questions with {model}, {per_call} per call, {parallel} in parallel")
            self._run_batches(ctx, engine, pending_ids, per_call, parallel, retries, model, context_snapshot)
        finally:
            clients.close()

    # ------------------------------------------------------------- helpers

    @staticmethod
    def _settings_of(run: Run, live: dict[str, Any]) -> dict[str, Any]:
        """The live settings. A clone lays the model settings of its original over them, and a run with a pinned
        config version lays its two answer settings over them. A key the snapshot does not hold keeps the live value."""
        keys = lifecycle.CLONED_SETTING_KEYS if run.relation == lifecycle.CLONE_RELATION else ()
        if run.config_version_id is not None:
            keys = (*keys, *CONFIG_SETTING_KEYS)
        if not keys:
            return live
        recorded = run.settings_snapshot or {}
        return {**live, **{key: recorded[key] for key in keys if recorded.get(key) is not None}}

    @staticmethod
    def _context_snapshot(ctx: RunContext, limit: int) -> dict[str, Any]:
        """The context texts of the run, frozen at the first entry of the stage.

        A resumed run reads the stored snapshot, so an edit or a delete of a context after the start
        never changes the questions that are still open."""
        with ctx.session_factory() as session:
            run = session.get(Run, ctx.run_id)
            if run.context_snapshot:
                return dict(run.context_snapshot)
            snapshot = build_snapshot(session, run, limit=limit)
            fenced_update(session, ctx.run_id, ctx.lease.worker_id, context_snapshot=snapshot)
            session.commit()
        shortened = len(cut_questions(snapshot))
        if shortened:
            ctx.event(f"the context of {shortened} {'question was' if shortened == 1 else 'questions were'} "
                      f"shortened to the limit of {limit} characters", level="warning")
        over = len(over_limit_questions(snapshot))
        if over:
            ctx.event(f"the question, run and file context of {over} {'question is' if over == 1 else 'questions are'} "
                      f"sent whole although it passes the limit of {limit} characters", level="warning")
        return snapshot

    @staticmethod
    def _pending(session, ctx: RunContext) -> list[RunQuestion]:
        """Questions without a final answer, plus those whose final answer is ``error``: a
        resumed run retries what failed (as a new attempt; the error attempt stays in history)."""
        final = exists().where(RunAnswer.run_question_id == RunQuestion.id, RunAnswer.is_final.is_(True),
                               RunAnswer.status != STATUS_ERROR)
        return session.execute(
            scoped_select(RunQuestion, ctx.project_id, RunQuestion.run_id == ctx.run_id,
                          RunQuestion.excluded_by_user.is_(False), ~final).order_by(RunQuestion.ordinal)
        ).scalars().all()

    @staticmethod
    def _source_language(settings: dict, questionnaire_language: str) -> str:
        return str(settings.get("search.source_language") or "en")

    @staticmethod
    def _toolkit_configs(platform, project_id: int, sources: dict) -> list[tuple[str, dict, str, str]]:
        out = []
        for source_id, entry in sources.items():
            toolkit_id, index = entry.get("toolkit_id"), entry.get("index_name")
            if not toolkit_id or not index:
                continue
            row = platform.get_toolkit(project_id, int(toolkit_id))
            config = {"type": row.get("type", "artifact"), "toolkit_name": row.get("name") or row.get("toolkit_name"),
                      "toolkit_id": int(toolkit_id), "settings": dict(row.get("settings") or {})}
            out.append((entry.get("name") or str(toolkit_id), config, index, source_id))
        if not out:
            raise AnsweringMisconfigured("none of the run's sources has an index")
        return out

    @staticmethod
    def _gone_values(session, project_id: int, source_ids: list[int]) -> dict[str, frozenset[str]]:
        """Per source id: the keys and names of items that left the source and are not listed again under the same
        key or name. The index can still hold their chunks (an add-only sync keeps it), so a hit that names one of
        them is dropped instead of cited.

        lean: reads the key and name columns of the source's whole catalog once per run; filter by the removed
        values in SQL when a catalog passes about 100000 items.
        """
        columns = (CatalogItem.source_id, CatalogItem.item_key, CatalogItem.name)
        removed: dict[str, set[str]] = {}
        for source_id, key, name in scoped_query(session, CatalogItem, project_id, CatalogItem.source_id.in_(source_ids),
                                                 CatalogItem.removed_at.is_not(None)).with_entities(*columns):
            removed.setdefault(str(source_id), set()).update((key, name))
        if not removed:
            return {}
        for source_id, key, name in scoped_query(session, CatalogItem, project_id,
                                                 CatalogItem.source_id.in_([int(s) for s in removed]),
                                                 CatalogItem.removed_at.is_(None)).with_entities(*columns):
            removed[str(source_id)].difference_update((key, name))
        return {source_id: frozenset(values) for source_id, values in removed.items() if values}

    @staticmethod
    def _searcher(platform, project_id: int, toolkits: list[tuple[str, dict, str, str]], settings: dict,
                  gone: dict[str, frozenset[str]] | None = None, event=None):
        top = max(1, int(settings.get("search.results_per_query", 3)))
        cut_off = float(settings.get("search.cut_off", 0.1))
        # A source whose own sign-in ended is left out for the rest of the run, so the other sources still answer.
        # The batches search from several threads, so the set has a lock and each source is reported once.
        left_out: set[str] = set()
        left_out_lock = threading.Lock()

        def leave_out(name: str, source_id: str) -> None:
            with left_out_lock:
                first = source_id not in left_out
                left_out.add(source_id)
            if first and event is not None:
                event(f"{name}: needs a new sign-in, left out of the search", level="warning")

        def names_a_removed_item(hit: SearchHit, source_id: str) -> bool:
            removed = (gone or {}).get(source_id)
            meta = hit.metadata or {}
            return bool(removed) and any(isinstance(meta.get(field), (str, int)) and str(meta[field]) in removed
                                         for field in ("issue_key", "id", "name"))

        def search(query: str) -> list[tuple[SearchHit, str | None, str]]:
            hits: list[tuple[SearchHit, str | None, str]] = []
            searched = 0
            for name, config, index, source_id in toolkits:
                if source_id in left_out:
                    continue
                try:
                    found = platform.search_index(project_id, toolkit_config=config, query=query, index_name=index,
                                                  search_top=top, cut_off=cut_off)
                except PlatformError as exc:
                    # Only a source that asks for its own sign-in is left out. An error of the run user's sign-in
                    # (CredentialExpired) has another kind and still reaches the pause.
                    if exc.kind != "requires_authorization":
                        raise
                    leave_out(name, source_id)
                    continue
                searched += 1
                for hit in found:
                    if not names_a_removed_item(hit, source_id):
                        hits.append((hit, name, source_id))
            if toolkits and not searched:
                # With no source left to search, empty hits would read as "not found" for every question and the run
                # would finish with useless answers. The error gives the batch an error answer that Resume retries.
                raise PlatformError("every source of the run needs a new sign-in", kind="requires_authorization",
                                    retryable=False)
            return hits
        return search

    def _batches(self, session, ctx: RunContext, ids: list[int], per_call: int,
                 context_snapshot: dict[str, Any]) -> Iterator[list[QuestionInput]]:
        rows = {r.id: r for r in session.execute(scoped_select(RunQuestion, ctx.project_id, RunQuestion.id.in_(ids))).scalars()}
        by_group: dict[str, list[QuestionInput]] = {}
        for qid in ids:
            row = rows.get(qid)
            if row is None:
                continue
            by_group.setdefault(row.group or "", []).append(
                QuestionInput(row.id, row.client_number, row.text_original, row.group, row.file_context,
                              join_question_context(context_snapshot, row).text or None))
        for group_questions in by_group.values():
            for i in range(0, len(group_questions), per_call):
                yield group_questions[i:i + per_call]

    def _run_batches(self, ctx, engine, pending_ids, per_call, parallel, retries, model, context_snapshot) -> None:
        with ctx.session_factory() as session:
            batches = list(self._batches(session, ctx, pending_ids, per_call, context_snapshot))
        stop = threading.Event()
        pause: list[RunPaused] = []
        lock = threading.Lock()

        def work(batch: list[QuestionInput]) -> None:
            if stop.is_set():
                return
            try:
                outcome = self._answer_with_retries(engine, batch, retries)
            except RunPaused as paused:
                with lock:
                    pause.append(paused)
                stop.set()
                return
            except (LeaseLost, RunCancelled):
                stop.set()
                return
            self._persist(ctx, batch, outcome, model)

        with ThreadPoolExecutor(max_workers=parallel, thread_name_prefix=f"answer-{ctx.run_id}") as pool:
            futures = set()
            queue = iter(batches)
            for _ in range(parallel):
                nxt = next(queue, None)
                if nxt is not None:
                    futures.add(pool.submit(work, nxt))
            while futures:
                done, futures = wait(futures, return_when=FIRST_COMPLETED)
                for future in done:
                    future.result()           # re-raise unexpected errors
                if stop.is_set():
                    break
                try:
                    ctx.check()
                    self._check_pause(ctx)
                except (RunCancelled, LeaseLost, RunPaused) as exc:
                    stop.set()
                    if isinstance(exc, RunPaused):
                        pause.append(exc)
                    break
                for _ in range(len(done)):
                    nxt = next(queue, None)
                    if nxt is not None:
                        futures.add(pool.submit(work, nxt))
            for future in futures:
                future.result()
        if pause:
            raise pause[0]
        ctx.check()
        self._check_pause(ctx)

    def _check_pause(self, ctx: RunContext) -> None:
        with ctx.session_factory() as session:
            run = session.get(Run, ctx.run_id)
            if run is not None and run.pause_reason == "user" and run.status == lifecycle.ANSWERING:
                raise RunPaused("user", "paused by the user")

    def _answer_with_retries(self, engine: R0Engine, batch: list[QuestionInput], retries: int):
        attempt = 0
        while True:
            try:
                return engine.answer_batch(batch)
            except CredentialExpired as exc:
                raise RunPaused("credential_expired", str(exc)) from exc
            except BudgetExceeded as exc:
                raise RunPaused("cost_limit", str(exc)) from exc
            except GovernanceRefused as exc:
                return _error_outcome(batch, f"refused by the platform: {exc.detail}")
            except (PlatformError, LlmJsonError) as exc:
                retryable = getattr(exc, "retryable", False)
                if not retryable or attempt >= retries:
                    return _error_outcome(batch, f"{exc.kind}: {exc.detail}"[:500])
                self.sleep(BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)])
                attempt += 1

    def _persist(self, ctx: RunContext, batch: list[QuestionInput], outcome, model: str) -> None:
        with self.persist_lock, ctx.session_factory() as session:
            now = utcnow()
            per_question = max(1, len(batch))
            counts = {"answered": 0, "suggested": 0, "not_found": 0, "errors": 0}
            superseded = 0
            # Tokens are counted per model call (one call answers the whole batch); each answer gets an even
            # share rounded down, so per-answer figures understate by < 1 token per answer. The run totals
            # in run.cost are exact.
            for result in outcome.results:
                last = session.execute(
                    select(RunAnswer.attempt).where(RunAnswer.run_question_id == result.question_id)
                    .order_by(RunAnswer.attempt.desc()).limit(1)).scalar_one_or_none() or 0
                previous = session.execute(
                    select(RunAnswer).where(RunAnswer.run_question_id == result.question_id, RunAnswer.is_final.is_(True))
                ).scalars().all()
                for old in previous:            # only error attempts reach here (see _pending)
                    old.is_final = False
                    counts["errors"] -= 1 if old.status == STATUS_ERROR else 0
                    superseded += 1
                session.add(new_scoped(RunAnswer, ctx.project_id, run_id=ctx.run_id, run_question_id=result.question_id,
                                       attempt=last + 1, status=result.status, answer_en=result.answer_en,
                                       not_found_reason=result.not_found_reason, references=result.references,
                                       evidence=result.evidence, search_step=result.search_step, queries=result.queries,
                                       flags=result.flags, model=outcome.model or model,
                                       tokens_in=outcome.tokens_in // per_question, tokens_out=outcome.tokens_out // per_question,
                                       duration_ms=outcome.duration_ms // per_question, error=result.error,
                                       is_final=True, created_at=now))
                key = "errors" if result.status == STATUS_ERROR else result.status
                counts[key] = counts.get(key, 0) + 1
            run = session.get(Run, ctx.run_id)
            progress = dict(run.progress or {})
            for key, value in counts.items():
                progress[key] = int(progress.get(key, 0)) + value
            progress["done"] = int(progress.get("done", 0)) + len(outcome.results) - superseded
            cost = dict(run.cost or {})
            cost["tokens_in"] = int(cost.get("tokens_in", 0)) + outcome.tokens_in
            cost["tokens_out"] = int(cost.get("tokens_out", 0)) + outcome.tokens_out
            cost.setdefault("amount", 0.0)
            cost.setdefault("currency", "USD")
            fenced_update(session, ctx.run_id, ctx.lease.worker_id, progress=progress, cost=cost)
            session.commit()


def _error_outcome(batch, message: str):
    from ..answering.engine import BatchOutcome
    return BatchOutcome(results=[QuestionResult(question_id=q.id, status=STATUS_ERROR, error=message,
                                                not_found_reason=None) for q in batch], model="")
