"""Extraction stage (PLAN.md §5.2: Excel and Word). Per file: download from the run bucket,
load row blocks, extract questions window by window, insert ``run_question`` rows in one
transaction and record the file as done, so a resumed run never extracts a file twice."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePath

from ..db.models import Run, RunQuestion
from ..db.scoped import new_scoped, scoped_query
from ..extraction.docx import load_document_blocks
from ..extraction.questions import (
    MAX_SKIPPED, ExtractionStats, add_skipped, assign_numbers, detect_language, extract_sheet, harmonise_number_column,
    mark_exact_duplicates,
)
from ..extraction.xlsx import load_sheet_blocks
from ..files import UnsafeWorkbook
from ..runs import lifecycle
from ..runs.leasing import fenced_update
from .runtime import runs_bucket
from .stages import RunContext

LOADERS = {".xlsx": load_sheet_blocks, ".docx": load_document_blocks}
SUPPORTED_EXTENSIONS = tuple(LOADERS)


class ExtractionFailed(RuntimeError):
    pass


@dataclass
class ExtractStage:
    name: str = "extracting"
    status: str = lifecycle.EXTRACTING

    def execute(self, ctx: RunContext) -> None:
        with ctx.session_factory() as session:
            run = session.get(Run, ctx.run_id)
            files = list(run.files or [])
            progress = dict(run.progress or {})
            settings = ctx.services.settings(session, ctx.project_id)
        if not files:
            raise ExtractionFailed("the run has no files")
        state = dict(progress.get("extraction") or {})
        done = list(state.get("files_done") or [])
        clients = ctx.services.clients(run)
        try:
            prompt = settings["prompt.extraction"]
            model = settings.get("model.extraction") or None
            if not model:
                model = clients.platform.default_llm_model(ctx.project_id)
            clients.llm.default_model = clients.llm.default_model or model
            bucket = runs_bucket(ctx.project_id)
            for file in files:
                name = file["name"]
                if name in done:
                    continue
                ctx.check()
                if not name.lower().endswith(SUPPORTED_EXTENSIONS):
                    raise ExtractionFailed(f"{name}: only Excel (.xlsx) and Word (.docx) files are supported")
                data = clients.platform.download_artifact(ctx.project_id, bucket, file.get("key") or f"runs/{ctx.run_id}/input/{name}")
                stats = ExtractionStats()
                questions = []
                harmonised = 0
                for sheet in LOADERS[PurePath(name.lower()).suffix](data):
                    if not sheet.blocks:
                        add_skipped(stats, name, sheet, sheet.skipped)       # a part of headings only still reports them
                        continue
                    sheet_questions = extract_sheet(
                        clients.llm, prompt, name, sheet, model=model,
                        window_rows=int(settings.get("extraction.window_rows", 60)),
                        overlap_rows=int(settings.get("extraction.overlap_rows", 10)),
                        stats=stats, check=ctx.check,
                        parallel=max(1, min(int(settings.get("run.parallel_calls", 4)), 16)),
                    )
                    harmonised += harmonise_number_column(sheet_questions, sheet)
                    questions.extend(sheet_questions)
                    ctx.event(f"{name} · sheet {sheet.sheet}: {len(questions)} questions so far",
                              rows=len(sheet.blocks), windows=stats.windows)
                assign_numbers(questions)
                duplicates = mark_exact_duplicates(questions)
                self._persist(ctx, name, questions, stats, duplicates, state, done)
                ctx.event(f"{name}: {len(questions)} questions extracted ({stats.skipped_total} rows skipped as headings "
                          f"or non-questions, {duplicates} exact duplicates, {harmonised} numbers taken from the sheet's id column)",
                          model_calls=stats.model_calls,
                          tokens_in=stats.tokens_in, tokens_out=stats.tokens_out)
            self._finish(ctx, clients, model, state)
        finally:
            clients.close()

    def _persist(self, ctx, name, questions, stats, duplicates, state, done) -> None:
        with ctx.session_factory() as session:
            start = scoped_query(session, RunQuestion, ctx.project_id, RunQuestion.run_id == ctx.run_id).count()
            by_location: dict[str, RunQuestion] = {}
            for offset, q in enumerate(questions):
                row = new_scoped(RunQuestion, ctx.project_id, run_id=ctx.run_id, ordinal=start + offset + 1,
                                 client_number=q.client_number, number_generated=q.number_generated,
                                 text_original=q.text, group=q.group, file_context=q.file_context,
                                 location=q.location, review_state="extracted")
                session.add(row)
                by_location[f"{q.location['sheet']}|{q.location['row']}"] = row
            session.flush()
            for q in questions:
                if q.duplicate_of_location:
                    row = by_location[f"{q.location['sheet']}|{q.location['row']}"]
                    first = by_location.get(f"{q.duplicate_of_location['sheet']}|{q.duplicate_of_location['row']}")
                    if first is not None:
                        row.duplicate_of_id = first.id
            done.append(name)
            state["files_done"] = done
            state["skipped"] = [*(state.get("skipped") or []), *stats.skipped][:MAX_SKIPPED]
            state["skipped_total"] = int(state.get("skipped_total", 0)) + stats.skipped_total
            state["questions"] = start + len(questions)
            state["windows"] = int(state.get("windows", 0)) + stats.windows
            state["model_calls"] = int(state.get("model_calls", 0)) + stats.model_calls
            state["tokens_in"] = int(state.get("tokens_in", 0)) + stats.tokens_in
            state["tokens_out"] = int(state.get("tokens_out", 0)) + stats.tokens_out
            state["duplicates"] = int(state.get("duplicates", 0)) + duplicates
            state["window_retries"] = int(state.get("window_retries", 0)) + stats.window_retries
            state["window_splits"] = int(state.get("window_splits", 0)) + stats.window_splits
            run = session.get(Run, ctx.run_id)
            progress = {**(run.progress or {}), "extraction": state, "total": state["questions"]}
            fenced_update(session, ctx.run_id, ctx.lease.worker_id, progress=progress)
            session.commit()

    def _finish(self, ctx, clients, model, state) -> None:
        with ctx.session_factory() as session:
            run = session.get(Run, ctx.run_id)
            questions = scoped_query(session, RunQuestion, ctx.project_id, RunQuestion.run_id == ctx.run_id
                                     ).order_by(RunQuestion.ordinal).all()
            total = len(questions)
            if total == 0:
                raise ExtractionFailed("no questions were found in the uploaded files")
            language = run.language
            if not language:
                sample = [q.text_original for q in questions[::max(1, total // 30)][:30]]
                stats = ExtractionStats()
                language = detect_language(clients.llm, sample, model=model, stats=stats)
                state["language_votes"] = stats.language_votes
            progress = {**(run.progress or {}), "extraction": state, "total": total}
            fenced_update(session, ctx.run_id, ctx.lease.worker_id, progress=progress, language=language)
            session.commit()
        ctx.event(f"{total} questions ready; language {language or 'unknown'}")
