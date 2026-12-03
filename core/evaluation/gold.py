"""Gold sets from a reviewed-answers workbook (treated as untrusted data; nothing is executed).

A mapping says where the items are: the sheets to read, the header row, one column letter per
item (number, question, approved answer, evidence files, locations, group), the separator of the
evidence cells and the cell texts that mean "not found" or "gap". No mapping means the layout of
the first reviewed file: the first sheet is the instructions page and is skipped, every other
sheet is a group, columns D, E, G, H and I.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from typing import Any

from openpyxl import load_workbook
from openpyxl.utils.cell import column_index_from_string, get_column_letter
from sqlalchemy.orm import Session

from ..db.models import GoldQuestion, GoldSet
from ..db.scoped import new_scoped
from ..extraction.xlsx import clean_text
from ..files import MAX_XLSX_UNCOMPRESSED_BYTES, UnsafeWorkbook, check_xlsx_archive
from ..runs.review import MAX_NUMBER_CHARS

NO_INFO = "no_info_found"
MAX_ROWS = 20000
MAX_UNCOMPRESSED_BYTES = MAX_XLSX_UNCOMPRESSED_BYTES
MAX_PAGE_RANGE = 500
MAX_SHEETS = 50
MAX_HEADER_ROW = 50
MAX_LIST_VALUES = 20
MAX_VALUE_CHARS = 100
MAX_SEPARATOR_CHARS = 5
PREVIEW_ROWS = 10
PREVIEW_CELL_CHARS = 200
MAX_COLUMN = 16384  # XFD, the last column of a workbook

REQUIRED_COLUMNS = ("number", "question", "answer")
OPTIONAL_COLUMNS = ("documents", "locations", "group")
DEFAULT_MAPPING: dict[str, Any] = {
    "sheets": "all_but_first", "header_row": 1, "number": "D", "question": "E", "answer": "G", "documents": "H",
    "locations": "I", "separator": ";;", "not_found_values": ["not found"], "gap_values": [NO_INFO],
}
_MAPPING_KEYS = {*REQUIRED_COLUMNS, *OPTIONAL_COLUMNS, "sheets", "header_row", "separator", "not_found_values",
                 "gap_values"}

_PAGE = re.compile(r"^(?:pages?|pp?\.?)\s*(\d+)(?:\s*-\s*(\d+))?$", re.I)
_BARE_PAGE = re.compile(r"^(\d+)(?:\s*-\s*(\d+))?$")
_SECTION = re.compile(r"^sections?\s+(.+)$", re.I)


class GoldError(ValueError):
    """The workbook cannot be used as a gold set."""


@dataclass
class GoldRow:
    client_number: str | None
    group: str
    text: str
    approved_answer: str | None
    acceptable_references: list[dict[str, Any]] = field(default_factory=list)

    @property
    def is_no_info(self) -> bool:
        return is_no_info(self.approved_answer)


def is_no_info(answer: str | None) -> bool:
    return answer is not None and answer.strip().lower() == NO_INFO


def _pages(first: str, last: str | None) -> list[int]:
    a = int(first)
    b = int(last) if last else a
    if b < a or b - a > MAX_PAGE_RANGE:
        return [a]
    return list(range(a, b + 1))


def parse_locations(text: str) -> tuple[list[int], list[str]]:
    """``page 3-5, 23-24`` -> pages; ``Section 4.5.2`` / ``Appendix D.2`` -> sections.

    A bare number follows the kind of the token before it (``Sections 4, 5``), pages by default.
    """
    pages: list[int] = []
    sections: list[str] = []
    kind = "page"
    for token in re.split(r"[,;]", text):
        token = token.strip()
        if not token:
            continue
        page = _PAGE.match(token)
        bare = _BARE_PAGE.match(token)
        if page or (bare and kind == "page"):
            pages.extend(_pages(*(page or bare).groups()))
            kind = "page"
        elif bare:
            sections.append(token)
        else:
            sec = _SECTION.match(token)
            sections.append(sec.group(1).strip() if sec else token)
            kind = "section"
    return sorted(set(pages)), list(dict.fromkeys(sections))


def parse_references(files_cell: Any, locations_cell: Any, separator: str = ";;") -> list[dict[str, Any]]:
    names = [n.strip() for n in str(files_cell or "").split(separator)]
    locations = [loc.strip() for loc in str(locations_cell or "").split(separator)]
    refs = []
    for index, name in enumerate(names):
        if not name:
            continue
        pages, sections = parse_locations(locations[index]) if index < len(locations) else ([], [])
        refs.append({"name": name, "pages": pages, "sections": sections})
    return refs


def _cell(row: tuple, index: int) -> Any:
    return row[index] if index < len(row) else None


def _column(value: Any) -> str:
    """One column letter (``A`` to ``XFD``) in upper case; anything else is refused."""
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z]{1,3}", value.strip()):
        letters = value.strip().upper()
        if column_index_from_string(letters) <= MAX_COLUMN:
            return letters
    raise GoldError("a column is a letter from A to XFD")


def _value_list(value: Any) -> list[str]:
    """Cell texts compared without case and edge spaces: at most 20, each 1 to 100 characters."""
    if (not isinstance(value, list) or len(value) > MAX_LIST_VALUES
            or any(not isinstance(v, str) or not 1 <= len(v.strip()) <= MAX_VALUE_CHARS for v in value)):
        raise GoldError(f"not_found_values and gap_values hold at most {MAX_LIST_VALUES} texts "
                        f"of 1 to {MAX_VALUE_CHARS} characters")
    return list(dict.fromkeys(v.strip().lower() for v in value))


def _sheets(value: Any) -> str | list[str]:
    if value in ("all", "all_but_first"):
        return value
    if (not isinstance(value, list) or len(value) > MAX_SHEETS
            or any(not isinstance(v, str) or not v.strip() for v in value)):
        raise GoldError(f"sheets is all, all_but_first or a list of at most {MAX_SHEETS} sheet names")
    return list(value)


def validate_mapping(raw: Any) -> dict[str, Any]:
    """A checked copy of a mapping. ``None`` is the layout of the first reviewed file. A mapping
    that leaves a key out reads every sheet, header row 1, the separator ``;;`` and no special texts.
    Every refusal is a fixed text: the client never sees its own input back."""
    if raw is None:
        raw = DEFAULT_MAPPING
    if not isinstance(raw, dict):
        raise GoldError("the mapping is a JSON object")
    if not set(raw) <= _MAPPING_KEYS:
        raise GoldError("unknown key in the mapping")
    if any(raw.get(key) is None for key in REQUIRED_COLUMNS):
        raise GoldError("the mapping needs the number, question and answer columns")
    header_row = raw.get("header_row", 1)
    if isinstance(header_row, bool) or not isinstance(header_row, int) or not 1 <= header_row <= MAX_HEADER_ROW:
        raise GoldError(f"header_row is a whole number from 1 to {MAX_HEADER_ROW}")
    separator = raw.get("separator", ";;")
    if not isinstance(separator, str) or not 1 <= len(separator) <= MAX_SEPARATOR_CHARS:
        raise GoldError(f"separator is 1 to {MAX_SEPARATOR_CHARS} characters")
    checked: dict[str, Any] = {"sheets": _sheets(raw.get("sheets", "all")), "header_row": header_row,
                               "separator": separator}
    for key in (*REQUIRED_COLUMNS, *OPTIONAL_COLUMNS):
        checked[key] = None if raw.get(key) is None else _column(raw[key])
    letters = [letter for key in (*REQUIRED_COLUMNS, *OPTIONAL_COLUMNS) if (letter := checked[key])]
    if len(set(letters)) != len(letters):
        raise GoldError("each item needs its own column")
    checked["not_found_values"] = _value_list(raw.get("not_found_values", []))
    checked["gap_values"] = _value_list(raw.get("gap_values", []))
    if set(checked["not_found_values"]) & set(checked["gap_values"]):
        raise GoldError("a text cannot be both not found and a gap")
    return checked


def _open_workbook(data: bytes):
    try:
        check_xlsx_archive(data, max_uncompressed=MAX_UNCOMPRESSED_BYTES)
    except UnsafeWorkbook as exc:
        raise GoldError(str(exc)) from exc
    try:
        return load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    except Exception as exc:  # corrupt zip, not an xlsx, ...
        raise GoldError("not a readable .xlsx workbook") from exc


def _chosen_sheets(workbook, sheets: str | list[str]) -> list:
    if sheets == "all":
        return list(workbook.worksheets)
    if sheets == "all_but_first":
        return list(workbook.worksheets[1:])
    return [sheet for sheet in workbook.worksheets if sheet.title in sheets]


def _has_number_shape(text: str) -> bool:
    """The rule of a unique-id column of the question extraction: short and free of spaces. A
    free-text cell in the number column is not a question number."""
    return len(text) <= MAX_NUMBER_CHARS and not any(ch.isspace() for ch in text)


def _answer_of(cell: Any, mapping: dict[str, Any]) -> str | None:
    """The stored answer: ``None`` for a gap, the marker for an intended "not found", else the text."""
    text = clean_text(cell)
    kind = text.lower()
    if not text or kind in mapping["gap_values"]:
        return None
    if kind in mapping["not_found_values"] or is_no_info(text):
        return NO_INFO
    return text


def parse_gold_workbook(data: bytes, mapping: dict[str, Any] | None = None) -> list[GoldRow]:
    checked = validate_mapping(mapping)
    index = {key: column_index_from_string(checked[key]) - 1 for key in (*REQUIRED_COLUMNS, *OPTIONAL_COLUMNS)
             if checked[key]}
    workbook = _open_workbook(data)
    rows: list[GoldRow] = []
    try:
        for sheet in _chosen_sheets(workbook, checked["sheets"]):
            for values in sheet.iter_rows(min_row=checked["header_row"] + 1, values_only=True):
                text = clean_text(_cell(values, index["question"]))
                if not text:
                    continue
                if len(rows) >= MAX_ROWS:
                    raise GoldError(f"more than {MAX_ROWS} questions")
                number = clean_text(_cell(values, index["number"]))
                group = clean_text(_cell(values, index["group"])) if "group" in index else ""
                rows.append(GoldRow(
                    number if number and _has_number_shape(number) else None, group or sheet.title, text,
                    _answer_of(_cell(values, index["answer"]), checked),
                    parse_references(_cell(values, index["documents"]) if "documents" in index else None,
                                     _cell(values, index["locations"]) if "locations" in index else None,
                                     checked["separator"])))
    finally:
        workbook.close()
    if sum(1 for row in rows if row.client_number) * 2 < len(rows):
        raise GoldError("the number column does not hold question numbers")
    return rows


def preview_workbook(data: bytes, sheets: list[str] | None = None) -> dict[str, Any]:
    """The first rows of each sheet by column letter, for the form that names the columns."""
    workbook = _open_workbook(data)
    result: list[dict[str, Any]] = []
    try:
        for sheet in workbook.worksheets:
            if sheets is not None and sheet.title not in sheets:
                continue
            if len(result) >= MAX_SHEETS:
                break
            rows = []
            for number, values in enumerate(sheet.iter_rows(max_row=PREVIEW_ROWS, values_only=True), start=1):
                cells = {get_column_letter(col): text[:PREVIEW_CELL_CHARS] for col, value in enumerate(values, start=1)
                         if (text := clean_text(value))}
                if cells:
                    rows.append({"row": number, "cells": cells})
            result.append({"name": sheet.title, "rows": rows})
    finally:
        workbook.close()
    return {"sheets": result}


def load_gold_set(session: Session, project_id: int, name: str, data: bytes,
                  description: str | None = None, mapping: dict[str, Any] | None = None) -> GoldSet:
    """Create the GoldSet and its questions; the caller commits."""
    rows = parse_gold_workbook(data, mapping)
    if not rows:
        raise GoldError("no question rows found")
    gold = new_scoped(GoldSet, project_id, name=name, description=description)
    session.add(gold)
    session.flush()
    for row in rows:
        refs = [{**ref, "group": row.group} for ref in row.acceptable_references]
        if not refs:  # keep the group even when the row has no evidence
            refs = [{"name": None, "pages": [], "sections": [], "group": row.group}]
        session.add(new_scoped(GoldQuestion, project_id, gold_set_id=gold.id, client_number=row.client_number,
                               text=row.text, approved_answer=row.approved_answer, acceptable_references=refs))
    session.flush()
    return gold


def _norm(text: str | None) -> str:
    return " ".join((text or "").lower().split())


def _ref_key(rows: list[GoldRow]) -> set:
    return {(r["name"].lower(), tuple(r["pages"]), tuple(r["sections"])) for row in rows for r in row.acceptable_references}


def compare_gold_files(a_rows: list[GoldRow], b_rows: list[GoldRow]) -> dict[str, Any]:
    """Cross-check two gold files. Rows pair on (group, client number): two sheets may
    reuse the same client numbers, so the number alone is not unique. Rows without a client
    number are not comparable and are counted as ``unnumbered``."""

    def index(rows: list[GoldRow]):
        grouped: dict[tuple[str, str], list[GoldRow]] = {}
        for row in rows:
            if row.client_number:
                grouped.setdefault((row.group, row.client_number), []).append(row)
        return grouped

    a, b = index(a_rows), index(b_rows)
    common = a.keys() & b.keys()
    result = {
        "a_rows": len(a_rows), "b_rows": len(b_rows),
        "unnumbered_a": sum(1 for r in a_rows if not r.client_number),
        "unnumbered_b": sum(1 for r in b_rows if not r.client_number),
        "duplicate_keys_a": sum(1 for v in a.values() if len(v) > 1),
        "duplicate_keys_b": sum(1 for v in b.values() if len(v) > 1),
        "common": len(common), "only_in_a": len(a.keys() - b.keys()), "only_in_b": len(b.keys() - a.keys()),
        "answers_differ": 0, "references_differ": 0, "no_info_in_a_only": 0, "no_info_in_b_only": 0,
    }
    for key in common:
        ra, rb = a[key], b[key]
        if {_norm(r.approved_answer) for r in ra} != {_norm(r.approved_answer) for r in rb}:
            result["answers_differ"] += 1
        if _ref_key(ra) != _ref_key(rb):
            result["references_differ"] += 1
        na, nb = any(r.is_no_info for r in ra), any(r.is_no_info for r in rb)
        result["no_info_in_a_only"] += na and not nb
        result["no_info_in_b_only"] += nb and not na
    return result
