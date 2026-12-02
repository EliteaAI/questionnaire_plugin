"""Extraction stage (PLAN.md §5.2: Excel, Word, PDF and screenshots). Per file: download from the run
bucket, load row blocks, extract questions window by window, insert ``run_question`` rows in one transaction
and record the file as done, so a resumed run never extracts a file twice.

A PDF or a screenshot is read page by page, and its pages are saved in groups of ``PAGE_GROUP``: a long scan
costs one vision call a page, so a pause or a crash keeps the groups already saved and a resume starts at the
first page that is not saved. A page that has to go to the vision model is counted before any file is read,
and the run fails at once when the count is over ``extraction.max_vision_pages`` or no ``model.vision`` is set."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import PurePath

from ..db.models import Run, RunQuestion
from ..db.scoped import new_scoped, scoped_query
from ..extraction.docx import load_document_blocks
from ..extraction.pdf import PageBlocks, load_image, load_pdf_pages, page_blocks
from ..extraction.questions import (
    MAX_SKIPPED, ExtractionStats, add_skipped, assign_numbers, detect_language, duplicate_key, extract_sheet,
    harmonise_number_column, mark_exact_duplicates,
)
from ..extraction.vision import IMAGE_TOO_LARGE, transcribe_page
from ..extraction.xlsx import load_sheet_blocks, skipped_entry
from ..files import UnsafeWorkbook
from ..runs import lifecycle
from ..runs.leasing import fenced_update
from .answering import BACKOFF_SECONDS
from .runtime import runs_bucket
from .stages import RunContext

LOADERS = {".xlsx": load_sheet_blocks, ".docx": load_document_blocks, ".pdf": load_pdf_pages,
           ".png": load_image, ".jpg": load_image, ".jpeg": load_image}
PAGED_EXTENSIONS = (".pdf", ".png", ".jpg", ".jpeg")
SUPPORTED_EXTENSIONS = tuple(LOADERS)
PAGE_GROUP = 10                     # pages saved together; a pause loses at most this many vision calls
DEFAULT_VISION_PAGES = 50
MAX_VISION_PAGES = 500
NO_TEXT_ON_PAGE = "not_a_question"


class ExtractionFailed(RuntimeError):
    pass


def vision_page_limit(value) -> int:
    """``extraction.max_vision_pages`` from the settings, held between 1 and ``MAX_VISION_PAGES``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_VISION_PAGES
    return max(1, min(int(value), MAX_VISION_PAGES))


def load_parts(name: str, data: bytes) -> list:
    """The parts of one file. A PDF or screenshot the loader refuses fails the run with the file name."""
    suffix = PurePath(name.lower()).suffix
    if suffix not in PAGED_EXTENSIONS:
        return LOADERS[suffix](data)
    try:
        return LOADERS[suffix](data)
    except UnsafeWorkbook as exc:
        raise ExtractionFailed(f"{name}: {exc}") from exc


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
            vision_model = settings.get("model.vision") or None
            if "vision_pages" not in state:
                self._count_vision_pages(ctx, clients, bucket, files, done, settings, vision_model, state)
            for file in files:
                name = file["name"]
                if name in done:
                    continue
                ctx.check()
                if not name.lower().endswith(SUPPORTED_EXTENSIONS):
                    raise ExtractionFailed(f"{name}: only Excel (.xlsx), Word (.docx), PDF (.pdf) and screenshot "
                                           f"(.png, .jpg, .jpeg) files are supported")
                parts = load_parts(name, self._download(ctx, clients, bucket, file))
                if name.lower().endswith(PAGED_EXTENSIONS):
                    self._extract_pages(ctx, clients, settings, prompt, model, vision_model, name, parts, state, done)
                else:
                    self._extract_sheets(ctx, clients, settings, prompt, model, name, parts, state, done)
            self._finish(ctx, clients, model, state)
        finally:
            clients.close()

    @staticmethod
    def _download(ctx, clients, bucket, file) -> bytes:
        return clients.platform.download_artifact(ctx.project_id, bucket,
                                                  file.get("key") or f"runs/{ctx.run_id}/input/{file['name']}")

    def _count_vision_pages(self, ctx, clients, bucket, files, done, settings, vision_model, state) -> None:
        """Count the pages that need the vision model in the files not yet extracted, once per run, and refuse
        the run before any model call when there are too many or no vision model is set."""
        pending = [f for f in files if f["name"] not in done and f["name"].lower().endswith(PAGED_EXTENSIONS)]
        if not pending:
            return
        count = 0
        for file in pending:
            ctx.check()
            count += sum(1 for part in load_parts(file["name"], self._download(ctx, clients, bucket, file))
                         if getattr(part, "needs_vision", False))
        limit = vision_page_limit(settings.get("extraction.max_vision_pages", DEFAULT_VISION_PAGES))
        if count > limit:
            message = (f"{count} pages need the vision model and the limit is {limit} "
                       f"(extraction.max_vision_pages): the run is not started")
            ctx.event(message, level="error", count=count, limit=limit)
            raise ExtractionFailed(message)
        if count and not vision_model:
            message = f"{count} pages need the vision model and no model is set for vision (model.vision)"
            ctx.event(message, level="error", count=count, limit=limit)
            raise ExtractionFailed(message)
        state["vision_pages"] = count
        self._save_progress(ctx, state)

    def _extract_sheets(self, ctx, clients, settings, prompt, model, name, sheets, state, done) -> None:
        stats = ExtractionStats()
        questions = []
        harmonised = 0
        for sheet in sheets:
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
        duplicates = self._persist(ctx, name, questions, stats, state, done)
        ctx.event(f"{name}: {len(questions)} questions extracted ({stats.skipped_total} rows skipped as headings "
                  f"or non-questions, {duplicates} exact duplicates, {harmonised} numbers taken from the sheet's id column)",
                  model_calls=stats.model_calls, tokens_in=stats.tokens_in, tokens_out=stats.tokens_out)

    def _extract_pages(self, ctx, clients, settings, prompt, model, vision_model, name, pages, state, done) -> None:
        saved_pages = int((state.get("pages_done") or {}).get(name, 0))
        todo = pages[saved_pages:]
        groups = [todo[i:i + PAGE_GROUP] for i in range(0, len(todo), PAGE_GROUP)] or [[]]     # an empty PDF is still done
        retries = max(0, int(settings.get("run.retries", 3)))
        heading = (state.get("headings") or {}).get(name, "")      # the section in force where the saved pages end
        for group in groups:
            stats = ExtractionStats()
            questions = []
            for page in group:
                page, heading = self._read_page(ctx, clients, vision_model, retries, name, page, heading, stats)
                if not page.blocks:
                    add_skipped(stats, name, page, page.skipped)
                    continue
                questions.extend(extract_sheet(
                    clients.llm, prompt, name, page, model=model,
                    window_rows=int(settings.get("extraction.window_rows", 60)),
                    overlap_rows=int(settings.get("extraction.overlap_rows", 10)),
                    stats=stats, check=ctx.check,
                    parallel=max(1, min(int(settings.get("run.parallel_calls", 4)), 16)),
                ))
            saved_pages += len(group)
            last = saved_pages >= len(pages)
            duplicates = self._persist(ctx, name, questions, stats, state, done, pages_saved=saved_pages, last=last,
                                       heading=heading)
            ctx.event(f"{name}: pages up to {saved_pages} of {len(pages)} done, {len(questions)} questions in this group "
                      f"({stats.skipped_total} lines skipped, {duplicates} exact duplicates)",
                      model_calls=stats.model_calls, tokens_in=stats.tokens_in, tokens_out=stats.tokens_out)

    def _read_page(self, ctx, clients, vision_model, retries, name, page: PageBlocks, heading: str,
                   stats) -> tuple[PageBlocks, str]:
        """The page with its row blocks and the heading in force after it. A page that needs vision is transcribed
        first, and its images are dropped. A page the model could not read comes back with one skipped entry and
        no blocks, so the file goes on, and the heading carries over it."""
        if not page.needs_vision:
            return page_blocks(page, page.lines, heading) if page.lines else (page, heading)
        if not vision_model:
            raise ExtractionFailed(f"{name}: {page.sheet} needs the vision model and no model is set for vision (model.vision)")
        transcript = transcribe_page(clients.llm, vision_model, page.images, text="\n".join(page.lines), stats=stats,
                                     retries=retries, backoff=BACKOFF_SECONDS, check=ctx.check)
        if transcript.reason:
            if transcript.reason == IMAGE_TOO_LARGE:
                ctx.event(f"{name} · {page.sheet}: {transcript.detail}", level="warning")
            return (replace(page, needs_vision=False, images=[], lines=[],
                            skipped=[skipped_entry(1, page.sheet, transcript.reason)]), heading)
        read, heading = page_blocks(page, transcript.lines, heading)
        if not read.blocks and not read.skipped:
            read.skipped.append(skipped_entry(1, page.sheet, NO_TEXT_ON_PAGE))
        return read, heading

    def _persist(self, ctx, name, questions, stats, state, done, *, pages_saved: int | None = None, last: bool = True,
                 heading: str = "") -> int:
        """Save the questions of a file (or of one page group of it) and its progress in one transaction.

        Numbers and duplicates are settled here, against the rows of the same file already saved, so a later page
        group goes on with ``gen-N`` and links a repeat to the first question of an earlier group. Returns the
        number of exact duplicates."""
        with ctx.session_factory() as session:
            rows = scoped_query(session, RunQuestion, ctx.project_id, RunQuestion.run_id == ctx.run_id)
            if pages_saved is None:
                start, prior = rows.count(), []
            else:
                saved = rows.order_by(RunQuestion.ordinal).all()
                start, prior = len(saved), [r for r in saved if (r.location or {}).get("file") == name]
            assign_numbers(questions, sum(1 for r in prior if r.number_generated))
            seen: dict[str, dict] = {}
            for r in prior:
                seen.setdefault(duplicate_key(r.text_original), r.location)
            duplicates = mark_exact_duplicates(questions, seen)
            by_location: dict[str, RunQuestion] = {f"{r.location['sheet']}|{r.location['row']}": r for r in prior}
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
            if pages_saved is not None:
                state["pages_done"] = {**(state.get("pages_done") or {}), name: pages_saved}
                state["headings"] = {**(state.get("headings") or {}), name: heading}
            if last:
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
        return duplicates

    @staticmethod
    def _save_progress(ctx, state) -> None:
        with ctx.session_factory() as session:
            run = session.get(Run, ctx.run_id)
            fenced_update(session, ctx.run_id, ctx.lease.worker_id, progress={**(run.progress or {}), "extraction": state})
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
