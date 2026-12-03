"""Build the run workbook: Answers, Issues, Summary, Links (write-only, values only, no fills)."""

from __future__ import annotations

import datetime as dt
import io
import re
from typing import Any

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Font

LANGUAGE_NAMES = {
    "hu": "Hungarian", "en": "English", "de": "German", "fr": "French", "es": "Spanish",
    "it": "Italian", "pl": "Polish", "cs": "Czech", "sk": "Slovak", "ro": "Romanian",
    "uk": "Ukrainian", "ru": "Russian", "nl": "Dutch", "pt": "Portuguese",
}
_WRAP = Alignment(wrap_text=True, vertical="top")
_TOP = Alignment(vertical="top")
_BOLD = Font(bold=True)
_LINK = Font(color="0563C1", underline="single")
_ISSUE_STATUSES = ("error", "not_found")


def language_name(code: str | None) -> str:
    code = (code or "").strip().lower()
    return LANGUAGE_NAMES.get(code, code.upper())


def export_filename(run: Any, exported_at: dt.datetime, partial: bool) -> str:
    slug = "-".join(re.findall(r"[a-z0-9]+", (run.name or "").lower()))[:40].strip("-")
    parts = [slug, str(run.id), exported_at.strftime("%Y%m%d-%H%M")]
    return "-".join(p for p in parts if p) + ("-partial" if partial else "") + ".xlsx"


def safe_link(url: Any) -> bool:
    """Only absolute http(s) URLs become clickable; anything else (javascript:, file:, data:,
    relative paths) stays plain text."""
    if not isinstance(url, str) or not url.strip():
        return False
    from urllib.parse import urlsplit
    parts = urlsplit(url.strip())
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)


_FORMULA_LEADERS = ("=", "+", "-", "@", "\t", "\r")


def _cell(ws, value: Any, *, wrap: bool = False, bold: bool = False) -> WriteOnlyCell:
    cell = WriteOnlyCell(ws, value=value)
    if isinstance(value, str):
        # Questionnaire text and model output are untrusted: never let a cell become a
        # live formula (openpyxl types a leading "=" as a formula).
        cell.data_type = "s"
        if value.startswith(_FORMULA_LEADERS):
            cell.value = "'" + value
    cell.alignment = _WRAP if wrap else _TOP
    if bold:
        cell.font = _BOLD
    return cell


def _sheet(wb: Workbook, title: str, headers: list[str], widths: list[int], *, wrap: set[int] = frozenset()):
    ws = wb.create_sheet(title)
    ws.freeze_panes = "A2"
    for i, width in enumerate(widths):
        ws.column_dimensions[chr(ord("A") + i)].width = width
    ws.append([_cell(ws, h, bold=True) for h in headers])
    return ws


def _append(ws, values: list[Any], wrap: set[int]) -> None:
    ws.append([_cell(ws, v, wrap=i in wrap) for i, v in enumerate(values)])


def _number(question: Any) -> Any:
    return question.client_number or question.ordinal


def section_label(ref: dict[str, Any]) -> str:
    """``"4.2 Access review"``, ``"4.2"`` or ``"Access review"``; empty when the reference has no section."""
    return " ".join(str(part).strip() for part in (ref.get("section_number"), ref.get("section_title"))
                    if part not in (None, "") and str(part).strip())


def _reference_line(ref: dict[str, Any]) -> str:
    line = str(ref.get("name") or "")
    if ref.get("page_number") not in (None, ""):
        line += f" · p. {ref['page_number']}"
    if section := section_label(ref):
        line += f" · {section}"
    return line


def _status(question: Any, answer: Any) -> str:
    if question.excluded_by_user or (answer is not None and answer.status == "excluded"):
        return "excluded"
    return answer.status if answer is not None else "pending"


def _nested(data: dict[str, Any] | None, dotted: str) -> Any:
    """Look up ``a.b`` as a flat key first, then as nested dicts."""
    data = data or {}
    if dotted in data:
        return data[dotted]
    node: Any = data
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def build_export(run, questions, answers_by_question_id, *, sources, exported_at, partial: bool) -> bytes:
    wb = Workbook(write_only=True)
    has_local = (run.language or "en").strip().lower() != "en"
    local_header = f"Answer ({language_name(run.language)})" if run.language else "Answer (Local)"
    # A missing key (a run from before the setting existed) shows suggestions.
    hide_suggestions = _nested(run.settings_snapshot, "run.show_suggestions") is False

    answers_ws = _sheet(
        wb, "Answers",
        ["No.", "Group", "Question", "Context from file", "Answer (English)", local_header,
         "References", "Status", "Flags", "Search step", "Location", "Note"],
        [10, 18, 60, 40, 60, 60, 45, 14, 20, 16, 24, 40],
    )
    issues_ws = _sheet(wb, "Issues", ["No.", "Group", "Question", "Status", "Flags", "Reason", "Search step"],
                       [10, 18, 60, 14, 20, 50, 16])
    summary_ws = _sheet(wb, "Summary", ["Item", "Value"], [28, 80])
    links_ws = _sheet(wb, "Links", ["No.", "Reference", "Page", "Section", "Link"], [10, 45, 10, 40, 60])

    counts = {"answered": 0, "suggested": 0, "not_found": 0, "error": 0, "pending": 0, "excluded": 0}
    refs_total = 0
    answers_wrap = {2, 3, 4, 5, 6, 8, 10, 11}
    issues_wrap = {2, 4, 5}
    answer_rows = issue_rows = 0

    for q in questions:
        # A row the user excluded goes into the file without an answer, even when an attempt is stored for it.
        answer = None if q.excluded_by_user else answers_by_question_id.get(q.id)
        status = _status(q, answer)
        counts[status] = counts.get(status, 0) + 1
        refs = list(answer.references or []) if answer is not None else []
        flags = ", ".join(answer.flags or []) if answer is not None else ""
        loc = q.location or {}
        location = " / ".join(str(loc[k]) for k in ("file", "sheet", "row") if loc.get(k) not in (None, ""))
        reason = ""
        if answer is not None:
            reason = answer.error if status == "error" and answer.error else (answer.not_found_reason or "")
        note = "\n".join(part for part in (q.note, reason) if part)
        number = _number(q)
        answer_en = answer.answer_en if answer is not None else None
        answer_local = answer.answer_local if answer is not None and has_local else None
        answers_note = note
        if hide_suggestions and status == "suggested":
            # The text stays in the file, in the Note column, so the reader can still use it; the Issues sheet keeps the plain reason.
            answers_note = "\n".join(part for part in (note, answer_en, answer_local) if part)
            answer_en = answer_local = None
        _append(answers_ws, [
            number, q.group, q.text_original, q.file_context, answer_en, answer_local,
            "\n".join(_reference_line(r) for r in refs) or None,
            "Excluded by user" if q.excluded_by_user else status, flags or None,
            answer.search_step if answer is not None else None,
            location or None, answers_note or None,
        ], answers_wrap)
        answer_rows += 1
        refs_total += len(refs)
        if answer is not None and (status in _ISSUE_STATUSES or answer.flags):
            _append(issues_ws, [number, q.group, q.text_original, status, flags or None, reason or None,
                                answer.search_step], issues_wrap)
            issue_rows += 1
        for r in refs:
            url = r.get("url")
            link = _cell(links_ws, url or None)
            if safe_link(url):
                link.hyperlink = url
                link.font = _LINK
            links_ws.append([_cell(links_ws, number), _cell(links_ws, r.get("name"), wrap=True),
                             _cell(links_ws, r.get("page_number")), _cell(links_ws, section_label(r) or None, wrap=True),
                             link])

    answers_ws.auto_filter.ref = f"A1:L{answer_rows + 1}"
    issues_ws.auto_filter.ref = f"A1:G{issue_rows + 1}"

    snapshot = run.settings_snapshot or {}
    cost = run.cost or {}
    rows: list[tuple[str, Any]] = [
        ("Run name", run.name), ("Run id", run.id),
        ("Status", "finished" if (not partial and run.status == "exporting") else run.status),
        ("Exported at", exported_at.isoformat()), ("Partial", "yes" if partial else "no"),
        ("Language", language_name(run.language) if run.language else None),
        ("Questions total", len(questions)),
        ("Answered", counts["answered"]), ("Suggested", counts["suggested"]),
        ("Not found", counts["not_found"]), ("Errors", counts["error"]),
        ("Pending", counts["pending"]), ("Excluded", counts["excluded"]),
        ("References total", refs_total),
        ("Generated numbers", sum(1 for q in questions if q.number_generated)),
        ("Duplicates", sum(1 for q in questions if q.duplicate_of_id is not None)),
        ("Model", _nested(snapshot, "model.answering")),
        ("Prompt version", _nested(snapshot, "prompt.answering_version")),
        ("Search results per query", _nested(snapshot, "search.results_per_query")),
        ("Search cut-off", _nested(snapshot, "search.cut_off")),
        ("Cost amount", cost.get("amount")), ("Cost currency", cost.get("currency")),
        ("Tokens in", cost.get("tokens_in")), ("Tokens out", cost.get("tokens_out")),
    ]
    for src in (sources or {}).values():
        rows.append((f"Source: {src.get('name')}",
                     f"{src.get('item_count')} items, synced {src.get('synced_at')}, {src.get('decision')}"))
    for key, value in rows:
        if value is not None:
            _append(summary_ws, [key, value], {1})

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
