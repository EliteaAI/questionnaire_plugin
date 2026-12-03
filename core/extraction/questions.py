"""Window extraction with the model, merge and dedupe (PLAN.md §5.2).

The model reads a rendered window of row blocks and returns strict JSON: one record per
row it considers a question. Locations are rebuilt in code from the echoed row number
(the model never invents a location), windows are merged by location (first window
wins), missing numbers are generated and flagged, and the language is a model vote over
a sample. Everything here is pure over an ``LlmClient``-like object.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..platform.errors import PlatformError, PlatformTimeout
from ..platform.llm import LlmJsonError, LlmResult
from .docx import TEXT_PART, is_number_label
from .xlsx import RowBlock, SheetBlocks, render_window, skipped_entry, windows

MAX_SKIPPED = 200               # lean: entries kept in run.progress; move to a table when users need the full list
MAX_GROUP_CHARS = 255           # the width of run_question.group_name
DEFAULT_WINDOW_ROWS = 60
DEFAULT_OVERLAP_ROWS = 10
LANGUAGE_SAMPLE = 30
MAX_QUESTION_CHARS = 4000
MAX_EXTRACTION_OUTPUT_TOKENS = 12000
_SCHEMA_RETRIES = 1
WINDOW_RETRIES = 2              # transient model failures (timeout, 5xx, rate limit) per window
MIN_SPLIT_ROWS = 8              # a window that keeps returning broken JSON is split until this size
_RETRY_BACKOFF_SECONDS = 5.0
_sleep = time.sleep


class ExtractedRecord(BaseModel):
    """One record of the model's answer (strict: unknown keys are refused)."""

    model_config = ConfigDict(extra="forbid")

    row: int = Field(ge=1)
    client_number: str | None = None
    text: str = Field(min_length=1)
    group: str | None = None
    file_context: str | None = None
    is_question: bool = True
    confidence: float = Field(ge=0.0, le=1.0, default=1.0)


class ExtractionAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    questions: list[ExtractedRecord]


@dataclass
class ExtractedQuestion:
    client_number: str | None
    number_generated: bool
    text: str
    group: str | None
    file_context: str | None
    location: dict[str, Any]
    confidence: float
    duplicate_of_location: dict[str, Any] | None = None


@dataclass
class ExtractionStats:
    windows: int = 0
    model_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    rows_seen: int = 0
    non_questions: int = 0
    schema_failures: int = 0
    window_retries: int = 0
    window_splits: int = 0
    skipped: list[dict[str, Any]] = field(default_factory=list)      # at most MAX_SKIPPED entries
    skipped_total: int = 0                                           # every skipped row, listed or not
    language: str | None = None
    language_votes: dict[str, int] = field(default_factory=dict)


def location_key(location: dict[str, Any]) -> str:
    return f"{location.get('file')}|{location.get('sheet')}|{location.get('row')}"


def normalise_text(text: str) -> str:
    """The text that decides whether two questions are equal: lower case, runs of non-word characters as one space.
    Extraction and the review both use it, so the two never disagree on what a duplicate is."""
    return re.sub(r"\W+", " ", text.lower()).strip()


def parse_extraction(payload: Any, blocks_by_row: dict[int, RowBlock]) -> list[ExtractedRecord]:
    """Validate the model payload; rows outside the window are dropped (never invented)."""
    if isinstance(payload, list):
        payload = {"questions": payload}
    answer = ExtractionAnswer.model_validate(payload)
    return [r for r in answer.questions if r.row in blocks_by_row]


def extraction_messages(prompt: str, rendered: str, file_name: str, sheet: str,
                        kind: str = "sheet") -> list[dict[str, str]]:
    if kind == "document":
        system = (
            prompt.strip() + "\n\n"
            "Input format: each line is one paragraph or one table row of a Word document as "
            "`[Part!line] col=value | col=value`, preceded by the heading in force for that line. Column A holds "
            "the number Word shows for the line, when there is one; column B holds the text. Output format: a JSON "
            "object {\"questions\": [...]} where every item has exactly these keys: row (the integer line number), "
            "client_number (column A unchanged when the line has one, else null), text (the question or requirement "
            "text, verbatim), group (the heading in force, or the part name), file_context (the heading or "
            "requirement paragraph that frames the question, shortened to at most 300 characters, or null), "
            "is_question (false for headings, instructions, table headers or filler), confidence (0 to 1). Return "
            "lines that are not questions only if you are unsure; leave out obvious headers."
        )
        user = f"File: {file_name}\nPart: {sheet}\n\n{rendered}"
        return [{"role": "system", "content": system}, {"role": "user", "content": user}]
    if kind == "page":
        system = (
            prompt.strip() + "\n\n"
            "Input format: each line is one line of text of a PDF page or a screenshot as `[Page N!line] col=value | "
            "col=value`. Column A holds the number the line starts with, when there is one; column B holds the text. "
            "Output format: a JSON object {\"questions\": [...]} where every item has exactly these keys: row (the "
            "integer line number), client_number (column A unchanged when the line has one, else null), text (the "
            "question or requirement text, verbatim), "
            "group (the section heading above it, or the page name), file_context (the heading or requirement "
            "paragraph that frames the question, shortened to at most 300 characters, or null), is_question (false "
            "for headings, instructions, page headers and footers or filler), confidence (0 to 1). Return lines that "
            "are not questions only if you are unsure; leave out obvious headers."
        )
        user = f"File: {file_name}\nPage: {sheet}\n\n{rendered}"
        return [{"role": "system", "content": system}, {"role": "user", "content": user}]
    system = (
        prompt.strip() + "\n\n"
        "Input format: each line is one spreadsheet row as `[Sheet!row] col=value | col=value`, preceded by the "
        "heading in force for that row. Output format: a JSON object {\"questions\": [...]} where every item has "
        "exactly these keys: row (the integer row number from the line), client_number (the questionnaire's own "
        "identifier for the question if one is present in the row, else null), text (the question or requirement "
        "text, verbatim), group (the sheet name), file_context (the heading or requirement paragraph that frames "
        "the question, shortened to at most 300 characters, or null), is_question (false for headers, "
        "instructions or empty filler rows), confidence (0 to 1). Return rows that are not questions only if you "
        "are unsure; leave out obvious headers."
    )
    user = f"File: {file_name}\nSheet: {sheet}\n\n{rendered}"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def extract_sheet(
    llm, prompt: str, file_name: str, sheet: SheetBlocks, *, model: str | None = None,
    window_rows: int = DEFAULT_WINDOW_ROWS, overlap_rows: int = DEFAULT_OVERLAP_ROWS,
    stats: ExtractionStats | None = None, check: Callable[[], None] | None = None, parallel: int = 1,
) -> list[ExtractedQuestion]:
    """Run the window prompt over one sheet (``parallel`` windows at a time) and merge the
    windows by location; the earlier window wins for a row seen twice in the overlap."""
    from concurrent.futures import ThreadPoolExecutor
    stats = stats if stats is not None else ExtractionStats()
    merged: dict[int, ExtractedRecord] = {}
    stats.rows_seen += len(sheet.blocks)
    all_windows = list(windows(sheet.blocks, window_rows, overlap_rows))
    stats.windows += len(all_windows)

    def one(window: list[RowBlock]) -> list[ExtractedRecord]:
        if check:
            check()
        return _extract_window(llm, prompt, file_name, sheet, window, {b.row: b for b in window}, model, stats)

    if max(1, int(parallel)) == 1:
        results = [one(w) for w in all_windows]
    else:
        with ThreadPoolExecutor(max_workers=max(1, int(parallel))) as pool:
            results = list(pool.map(one, all_windows))      # keeps window order
    for records in results:
        for record in records:
            if record.row in merged:
                continue          # first window wins (dedupe by location)
            merged[record.row] = record
    out: list[ExtractedQuestion] = []
    blocks_by_row = {b.row: b for b in sheet.blocks}
    document = sheet.kind == "document"
    page = getattr(sheet, "page", 0) if sheet.kind == "page" else 0
    for row in sorted(merged):
        record = merged[row]
        if not record.is_question or not record.text.strip():
            stats.non_questions += 1
            continue
        block = blocks_by_row.get(row)
        group = (record.group or sheet.sheet).strip() or sheet.sheet
        number = (record.client_number or "").strip()[:64] or None
        if (document or page) and block is not None:
            # a page group is the section heading carried over from the pages before, never the page itself
            group = (block.heading or (file_name if page else sheet.sheet))[:MAX_GROUP_CHARS]
            number = _word_number(block, sheet) or number
        location = {"file": file_name, "sheet": sheet.sheet, "row": row}
        if page:
            location["page"] = page
        out.append(ExtractedQuestion(
            client_number=number,
            number_generated=False,
            text=record.text.strip()[:MAX_QUESTION_CHARS],
            group=group,
            file_context=(record.file_context or (block.heading if block else "") or "").strip()[:1000] or None,
            location=location,
            confidence=float(record.confidence),
        ))
    asked = {q.location["row"] for q in out}
    left_out = [skipped_entry(b.row, " | ".join(b.cells.values()), "not_a_question")
                for b in sheet.blocks if b.row not in asked]
    add_skipped(stats, file_name, sheet, sorted([*sheet.skipped, *left_out], key=lambda e: e["row"]))
    return out


def add_skipped(stats: ExtractionStats, file_name: str, sheet: SheetBlocks, entries: list[dict[str, Any]]) -> None:
    """Count the rows a sheet or Word part did not turn into questions and keep the first
    ``MAX_SKIPPED`` of them (the loader's heading rows are ``sheet.skipped``, the rest come from the model)."""
    stats.skipped_total += len(entries)
    room = max(0, MAX_SKIPPED - len(stats.skipped))
    stats.skipped.extend(
        {"location": {"file": file_name, "sheet": sheet.sheet, "row": e["row"]}, "text": e["text"], "reason": e["reason"]}
        for e in entries[:room])


def _word_number(block: RowBlock, sheet: SheetBlocks) -> str | None:
    """The number the loader put in column A of a Word line, which wins over the model's value.
    A table cell is a number only when it looks like one (``4.1``, ``T-2``, ``(a)``); any other text there is left
    to the model and ``harmonise_number_column``. In the part ``Text`` column A is always a number."""
    value = block.cells.get("A", "")
    if not value or (sheet.sheet != TEXT_PART and not is_number_label(value)):
        return None
    return value[:64]


def _extract_window(llm, prompt, file_name, sheet, window, by_row, model, stats) -> list[ExtractedRecord]:
    """One window, bounded: a transient model failure is retried ``WINDOW_RETRIES`` times;
    an answer that stays broken JSON (usually cut off at the output cap on a dense window)
    is retried as two half windows, down to ``MIN_SPLIT_ROWS`` rows. Anything else raises."""
    failures = 0
    while True:
        try:
            return _extract_window_once(llm, prompt, file_name, sheet, window, by_row, model, stats)
        except LlmJsonError:
            if len(window) >= 2 * MIN_SPLIT_ROWS:
                half = len(window) // 2
                with STATS_LOCK:
                    stats.window_splits += 1
                return [*_extract_window(llm, prompt, file_name, sheet, window[:half],
                                         {b.row: b for b in window[:half]}, model, stats),
                        *_extract_window(llm, prompt, file_name, sheet, window[half:],
                                         {b.row: b for b in window[half:]}, model, stats)]
            raise
        except PlatformError as exc:
            if not (exc.retryable or isinstance(exc, PlatformTimeout)) or failures >= WINDOW_RETRIES:
                raise
            failures += 1
            with STATS_LOCK:
                stats.window_retries += 1
            _sleep(_RETRY_BACKOFF_SECONDS * failures)


def _extract_window_once(llm, prompt, file_name, sheet, window, by_row, model, stats) -> list[ExtractedRecord]:
    messages = extraction_messages(prompt, render_window(window, sheet.header), file_name, sheet.sheet, sheet.kind)
    attempt = 0
    while True:
        payload, result = llm.complete_json(messages, model=model, max_tokens=MAX_EXTRACTION_OUTPUT_TOKENS)
        count_result(stats, result)
        try:
            return parse_extraction(payload, by_row)
        except ValidationError as exc:
            with STATS_LOCK:
                stats.schema_failures += 1
            if attempt >= _SCHEMA_RETRIES:
                raise LlmJsonError(f"extraction answer failed validation: {str(exc)[:300]}") from exc
            attempt += 1
            messages = [*messages, {"role": "assistant", "content": result.text},
                        {"role": "user", "content": "The JSON did not match the schema: " + str(exc)[:500]
                         + "\nReturn the corrected JSON object only."}]


STATS_LOCK = threading.Lock()


def count_result(stats: ExtractionStats, result: LlmResult) -> None:
    """Add one model call to the counters; windows run in threads, so the lock is shared with the vision calls."""
    with STATS_LOCK:
        stats.model_calls += 1
        stats.tokens_in += result.tokens_in
        stats.tokens_out += result.tokens_out


NUMBER_COLUMN_MAJORITY = 0.8
NUMBER_COLUMN_UNIQUE = 0.95   # share of distinct values a row identifier column must reach


def harmonise_number_column(questions: list[ExtractedQuestion], sheet: SheetBlocks) -> int:
    """Make the questionnaire number come from one column per sheet.

    Questionnaires often carry several id-like columns (a section number and a requirement
    id); the model picks one per row and is not always consistent. When at least 80% of
    the extracted numbers equal the text of one column, every row that has a value in that
    column takes it. When the most chosen column repeats values (a section number shared by
    several rows), a column of short identifiers that are unique per row, and that the model
    used at least once, is used instead, whatever the majority. Returns the number of rows
    changed.
    """
    blocks = {b.row: b for b in sheet.blocks}
    votes: dict[str, int] = {}
    numbered = 0
    for q in questions:
        block = blocks.get(q.location.get("row"))
        if not q.client_number or block is None:
            continue
        numbered += 1
        for column, text in block.cells.items():
            if text.strip() == q.client_number:
                votes[column] = votes.get(column, 0) + 1
    if not votes or numbered == 0:
        return 0
    column, count = max(votes.items(), key=lambda kv: kv[1])
    rows = [blocks[q.location.get("row")] for q in questions if q.location.get("row") in blocks]
    unique = _unique_id_column(rows, candidates=set(votes)) if _distinct_ratio(rows, column) < NUMBER_COLUMN_UNIQUE else None
    if unique:
        column = unique
    elif count / numbered < NUMBER_COLUMN_MAJORITY:
        return 0
    changed = 0
    for q in questions:
        block = blocks.get(q.location.get("row"))
        value = (block.cells.get(column) or "").strip()[:64] if block is not None else ""
        if value and value != q.client_number:
            q.client_number = value
            changed += 1
    return changed


def _column_values(rows, column: str) -> list[str]:
    return [v for v in ((b.cells.get(column) or "").strip() for b in rows) if v]


def _distinct_ratio(rows, column: str) -> float:
    values = _column_values(rows, column)
    return len(set(values)) / len(values) if values else 0.0


def _unique_id_column(rows, candidates: set[str]) -> str | None:
    """A column of short, space-free values that are unique per row and present on most
    question rows, among the columns the model used for at least one number: the row's own
    identifier. A number shared by several rows (a section number) cannot tell items apart,
    so this column wins over it, even when the model chose the shared one more often."""
    best, best_cover = None, 0.0
    for column in sorted(candidates):
        values = _column_values(rows, column)
        cover = len(values) / len(rows) if rows else 0.0
        if cover < NUMBER_COLUMN_MAJORITY or any(len(v) > 64 or any(ch.isspace() for ch in v) for v in values):
            continue
        if len(set(values)) / len(values) >= NUMBER_COLUMN_UNIQUE and cover > best_cover:
            best, best_cover = column, cover
    return best


def assign_numbers(questions: list[ExtractedQuestion], start: int = 0) -> None:
    """Generate ``gen-N`` numbers where the file has none and flag them (PLAN.md §5.2).

    ``start`` is how many generated numbers the file already has saved: a PDF is saved in page groups, and the
    numbers of the next group go on from there instead of repeating ``gen-1``."""
    counter = start
    for question in questions:
        if not question.client_number:
            counter += 1
            question.client_number = f"gen-{counter}"
            question.number_generated = True


def duplicate_key(text: str) -> str:
    """The key two questions share when their text is the same after case and punctuation are ignored."""
    return hashlib.sha256(normalise_text(text).encode("utf-8")).hexdigest()


def mark_exact_duplicates(questions: list[ExtractedQuestion], seen: dict[str, dict[str, Any]] | None = None) -> int:
    """Exact duplicates by normalised text (the embedding pass is M3). Returns the count.

    ``seen`` maps ``duplicate_key`` to the location of the first question with that text among questions already
    saved (an earlier page group of the same file); a question of ``questions`` that matches it points there."""
    first_seen: dict[str, dict[str, Any]] = dict(seen or {})
    count = 0
    for question in questions:
        key = duplicate_key(question.text)
        first = first_seen.get(key)
        if first is None:
            first_seen[key] = question.location
        else:
            question.duplicate_of_location = first
            count += 1
    return count


LANG_CODE_RE = re.compile(r"^[a-z]{2,3}$")


def detect_language(llm, texts: Iterable[str], *, model: str | None = None,
                    sample: int = LANGUAGE_SAMPLE, stats: ExtractionStats | None = None) -> str | None:
    """One model call over a sample of question texts; returns an ISO 639-1 code or None."""
    texts = [t for t in texts][:sample]
    if not texts:
        return None
    messages = [
        {"role": "system", "content": "You identify the language of questionnaire text. Answer with a JSON object "
                                      "{\"language\": \"<ISO 639-1 code>\", \"votes\": {\"<code>\": <count>}} where votes counts "
                                      "the sampled items per language."},
        {"role": "user", "content": "\n".join(f"- {t[:200]}" for t in texts)},
    ]
    payload, result = llm.complete_json(messages, model=model, max_tokens=200)
    if stats is not None:
        count_result(stats, result)
    code = str((payload or {}).get("language", "")).lower().strip() if isinstance(payload, dict) else ""
    votes = (payload or {}).get("votes") if isinstance(payload, dict) else None
    if stats is not None and isinstance(votes, dict):
        stats.language_votes = {str(k): int(v) for k, v in votes.items() if isinstance(v, (int, float))}
    if not LANG_CODE_RE.match(code):
        return None
    if stats is not None:
        stats.language = code
    return code
