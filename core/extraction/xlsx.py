"""openpyxl loader: a workbook becomes location-addressed row blocks (PLAN.md §5.2).

One block per non-empty row: sheet, row number, the non-empty cells as ``col=value``
pairs, and the headings in force for that row. Headings are the merged cells (and plain
cells) of the first text column that spans or precedes the row: section titles and
"Requirement text" paragraphs in a typical layout, but the loader knows nothing about
any particular layout, only about merged ranges and left-most text cells.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator

from openpyxl import load_workbook

from ..files import check_xlsx_archive
from openpyxl.utils import get_column_letter

MAX_CELL_CHARS = 2000
MAX_ROWS_PER_SHEET = 20000
MAX_SHEETS = 50
SKIPPED_TEXT_CHARS = 200
_X000D = re.compile(r"_x000D_")
_WS = re.compile(r"[ \t\r\f\v]+")


@dataclass(frozen=True)
class RowBlock:
    sheet: str
    row: int
    cells: dict[str, str]                    # column letter -> text
    headings: tuple[str, ...] = ()            # outer to inner headings in force
    heading_rows: tuple[int, ...] = ()        # the rows those headings came from

    @property
    def heading(self) -> str:
        return " > ".join(self.headings)

    def render(self) -> str:
        cells = " | ".join(f"{col}={text}" for col, text in self.cells.items())
        return f"[{self.sheet}!{self.row}] {cells}"


@dataclass
class SheetBlocks:
    sheet: str
    blocks: list[RowBlock] = field(default_factory=list)
    header: dict[str, str] = field(default_factory=dict)   # row 1 texts by column letter
    skipped_rows: int = 0
    kind: str = "sheet"                      # "document" for a Word part: the window prompt and the number rule differ
    # rows the loader keeps out of the blocks: {"row", "text", "reason": "heading"}; the stage adds file and sheet
    skipped: list[dict[str, Any]] = field(default_factory=list)


def skipped_entry(row: int, text: str, reason: str) -> dict[str, Any]:
    return {"row": row, "text": text[:SKIPPED_TEXT_CHARS], "reason": reason}


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    text = _X000D.sub("\n", text)
    text = "\n".join(_WS.sub(" ", line).strip() for line in text.splitlines())
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > MAX_CELL_CHARS:
        text = text[:MAX_CELL_CHARS] + "…"
    return text


def _heading_level(text: str) -> int:
    """Depth of a leading section number (``1.`` → 1, ``1.1.`` → 2); 0 when none."""
    match = re.match(r"^\s*(\d+(?:\.\d+)*)\.?\s", text)
    if not match:
        return 0
    return match.group(1).count(".") + 1


def load_sheet_blocks(data: bytes, *, heading_column: int = 1) -> list[SheetBlocks]:
    """Read every sheet of an .xlsx into row blocks. Pure; no model calls.

    Raises ``UnsafeWorkbook`` before parsing when the archive is unreadable or too large
    unpacked (``core/files.py``)."""
    check_xlsx_archive(bytes(data))
    workbook = load_workbook(io.BytesIO(data), data_only=True, read_only=False)
    sheets: list[SheetBlocks] = []
    for worksheet in workbook.worksheets[:MAX_SHEETS]:
        sheets.append(_load_one(worksheet, heading_column))
    workbook.close()
    return sheets


def _load_one(worksheet, heading_column: int) -> SheetBlocks:
    out = SheetBlocks(sheet=worksheet.title)
    # merged ranges starting in the heading column: their text covers every row of the range
    merged: dict[int, tuple[int, int, str]] = {}   # start_row -> (end_row, start_row, text)
    for rng in worksheet.merged_cells.ranges:
        if rng.min_col == heading_column:
            text = clean_text(worksheet.cell(rng.min_row, rng.min_col).value)
            if text:
                merged[rng.min_row] = (rng.max_row, rng.min_row, text)
    active: list[tuple[int, int, str, int | None]] = []   # (level, row, text, end_row or None)
    max_row = min(worksheet.max_row or 0, MAX_ROWS_PER_SHEET)
    for row_cells in worksheet.iter_rows(min_row=1, max_row=max_row):
        row = row_cells[0].row
        cells: dict[str, str] = {}
        for cell in row_cells:
            text = clean_text(cell.value)
            if text:
                cells[get_column_letter(cell.column)] = text
        if row == 1:
            out.header = dict(cells)
        head_letter = get_column_letter(heading_column)
        heading_text = cells.get(head_letter)
        if heading_text:
            end_row = merged[row][0] if row in merged else None
            level = _heading_level(heading_text)
            # drop headings that ended or that this one replaces (same or deeper level; level 0 = paragraph)
            active = [h for h in active if (h[3] is None or h[3] >= row) and (level == 0 or h[0] < level)]
            if level == 0:
                active = [h for h in active if h[0] != 0]
            active.append((level, row, heading_text, end_row))
        else:
            active = [h for h in active if h[3] is None or h[3] >= row]
        body = {k: v for k, v in cells.items() if k != head_letter}
        if not body:
            if cells:
                out.skipped_rows += 1
                out.skipped.append(skipped_entry(row, cells[head_letter], "heading"))
            continue
        out.blocks.append(RowBlock(
            sheet=worksheet.title, row=row, cells=body,
            headings=tuple(h[2] for h in active), heading_rows=tuple(h[1] for h in active),
        ))
    return out


def windows(blocks: list[RowBlock], size: int = 60, overlap: int = 10) -> Iterator[list[RowBlock]]:
    """Sliding windows of ``size`` blocks with ``overlap`` blocks repeated from the previous one."""
    if size <= 0 or overlap < 0 or overlap >= size:
        raise ValueError("size must be positive and overlap smaller than size")
    start = 0
    while start < len(blocks):
        yield blocks[start:start + size]
        if start + size >= len(blocks):
            break
        start += size - overlap


def render_window(blocks: Iterable[RowBlock], header: dict[str, str]) -> str:
    lines = []
    if header:
        lines.append("Column headers: " + " | ".join(f"{k}={v}" for k, v in header.items()))
    last_heading = None
    for block in blocks:
        if block.heading != last_heading:
            lines.append(f"## Heading: {block.heading or '(none)'}")
            last_heading = block.heading
        lines.append(block.render())
    return "\n".join(lines)
