"""Gold sets from the reviewed-answers workbook layout (treated as untrusted data; nothing is executed).

First sheet is the instructions page and is skipped; every other sheet is a group. Per
question row: D client number, E question, G approved answer, H evidence files and I
locations (both ``;;`` separated and aligned).
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from typing import Any

from openpyxl import load_workbook
from sqlalchemy.orm import Session

from ..db.models import GoldQuestion, GoldSet
from ..db.scoped import new_scoped
from ..extraction.xlsx import clean_text
from ..files import MAX_XLSX_UNCOMPRESSED_BYTES, UnsafeWorkbook, check_xlsx_archive

NO_INFO = "no_info_found"
MAX_ROWS = 20000
MAX_UNCOMPRESSED_BYTES = MAX_XLSX_UNCOMPRESSED_BYTES
MAX_PAGE_RANGE = 500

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


def parse_references(files_cell: Any, locations_cell: Any) -> list[dict[str, Any]]:
    names = [n.strip() for n in str(files_cell or "").split(";;")]
    locations = [loc.strip() for loc in str(locations_cell or "").split(";;")]
    refs = []
    for index, name in enumerate(names):
        if not name:
            continue
        pages, sections = parse_locations(locations[index]) if index < len(locations) else ([], [])
        refs.append({"name": name, "pages": pages, "sections": sections})
    return refs


def _cell(row: tuple, index: int) -> Any:
    return row[index] if index < len(row) else None


def parse_gold_workbook(data: bytes) -> list[GoldRow]:
    try:
        check_xlsx_archive(data, max_uncompressed=MAX_UNCOMPRESSED_BYTES)
    except UnsafeWorkbook as exc:
        raise GoldError(str(exc)) from exc
    try:
        workbook = load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    except GoldError:
        raise
    except Exception as exc:  # corrupt zip, not an xlsx, ...
        raise GoldError("not a readable .xlsx workbook") from exc
    rows: list[GoldRow] = []
    try:
        for sheet in workbook.worksheets[1:]:
            for values in sheet.iter_rows(min_row=2, values_only=True):
                text = clean_text(_cell(values, 4))
                if not text:
                    continue
                if len(rows) >= MAX_ROWS:
                    raise GoldError(f"more than {MAX_ROWS} questions")
                number = clean_text(_cell(values, 3)) or None
                answer = clean_text(_cell(values, 6)) or None
                if is_no_info(answer):
                    answer = NO_INFO
                rows.append(GoldRow(number, sheet.title, text, answer,
                                    parse_references(_cell(values, 7), _cell(values, 8))))
    finally:
        workbook.close()
    return rows


def load_gold_set(session: Session, project_id: int, name: str, data: bytes,
                  description: str | None = None) -> GoldSet:
    """Create the GoldSet and its questions; the caller commits."""
    rows = parse_gold_workbook(data)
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
