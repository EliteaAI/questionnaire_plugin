"""python-docx loader: a Word document becomes the same location-addressed row blocks as a workbook.

The body paragraphs are one part named ``Text`` (row = ordinal of the non-empty paragraph) and
every body table is a part named ``Table <n>`` (row = table row). A paragraph is one block with
the number in column A and the text in column B. The number is the label Word shows for an
automatic list (computed from ``numbering.xml``, which python-docx does not expose) or a number
typed at the start of the paragraph. ``Title`` and ``Heading <n>`` paragraphs without a number become
the headings in force for the blocks that follow; a numbered heading is a question, so it is a block
and changes no heading. Pure; no model calls.

lean: body paragraphs and body tables only; headers, footers, text boxes, footnotes, content
controls and tables inside cells are not read; read them when a real questionnaire needs them.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from typing import Any

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.opc.exceptions import PackageNotFoundError
from docx.oxml.ns import qn
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
from lxml import etree
from openpyxl.utils import get_column_letter

from ..files import UnsafeWorkbook, check_xlsx_archive
from .xlsx import MAX_ROWS_PER_SHEET, MAX_SHEETS, RowBlock, SheetBlocks, clean_text, skipped_entry

TEXT_PART = "Text"
MAX_LIST_NUMBER = 100_000
MAX_LABEL_CHARS = 64
# python-docx builds one entry per grid column of a cell: a span from the file must stay small
MAX_GRID_SPAN = 64
_HEADING_STYLE = re.compile(r"^heading\s+(\d+)$", re.I)
_PLACEHOLDER = re.compile(r"%([1-9])")
# a number typed at the start of a paragraph: 1.  1)  1.2  1.2.3.  A-04  Q12)
# A numeric part has at most three digits, so a year ("2024. Was ...") is no number.
_TYPED_NUMBER = re.compile(
    r"^(?P<number>\d{1,3}(?:\.\d{1,3})+\.?|\d{1,3}[.)]|[A-Za-z]{1,3}[-.]\d+(?:\.\d+)*[.)]?|[A-Za-z]{1,3}\d+(?:\.\d+)*[.)])"
    r"\s+(?P<text>\S.*)$",
    re.S,
)
_DECIMAL = re.compile(r"\d+\.\d+")
# "1.5 million users", "2.5 hours": a decimal followed by a unit is a quantity, not a number
_UNIT_WORD = re.compile(
    r"^(?:%|(?:percent|million|billion|trillion|thousand|hours?|days?|weeks?|months?|years?|minutes?|seconds?|[kmgt]b)\b)",
    re.I)
# a table cell that is nothing but a number or label: 4  4.1  A-04  Q12)  (a)  [12]
_CELL_NUMBER = re.compile(
    r"^(?:\d{1,4}(?:\.\d{1,3})*[.)]?|[A-Za-z]{1,3}[-.]?\d{1,4}(?:\.\d{1,3})*[.)]?|\(?[A-Za-z0-9]{1,4}\)|\[[A-Za-z0-9.]{1,6}\])$")
_ROMAN = ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"), (50, "l"), (40, "xl"),
          (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i"))


def _val(element, tag: str, default: str | None = None) -> str | None:
    child = element.find(qn(tag))
    return default if child is None else child.get(qn("w:val"), default)


def _int(value: str | None, default: int) -> int:
    """An integer of the file, kept between 0 and ``MAX_LIST_NUMBER``: a counter that the file sets
    to a huge value would make the roman and letter formats loop for good."""
    try:
        return max(0, min(int(value), MAX_LIST_NUMBER))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class _Level:
    start: int
    fmt: str
    text: str
    style: str | None


def _format_number(value: int, fmt: str) -> str:
    if fmt == "decimalZero":
        return f"{value:02d}"
    if fmt in ("lowerLetter", "upperLetter"):
        letters = chr(97 + (value - 1) % 26) * ((value - 1) // 26 + 1)    # Word repeats the letter: z, aa, bb
        return letters.upper() if fmt == "upperLetter" else letters
    if fmt in ("lowerRoman", "upperRoman"):
        rest, out = value, ""
        for size, symbol in _ROMAN:
            while rest >= size:
                out += symbol
                rest -= size
        return out.upper() if fmt == "upperRoman" else out
    return str(value)      # decimal, and any format the loader does not know


class _Numbering:
    """The list labels of one document, computed in document order with counters per abstract list.

    Word shares one counter between every ``numId`` that points to the same ``abstractNum``. A
    ``startOverride`` on a ``numId`` restarts its level (and clears the deeper levels) at the first
    paragraph that uses that level of that ``numId``."""

    def __init__(self, document) -> None:
        self._abstract: dict[str, dict[int, _Level]] = {}
        self._nums: dict[str, tuple[str, dict[int, int]]] = {}
        self._counters: dict[str, dict[int, int]] = {}      # abstractNumId -> level -> count
        self._used: set[tuple[str, int]] = set()            # (numId, level) that a paragraph used already
        try:
            part = document.part.part_related_by(RT.NUMBERING)
        except KeyError:
            return
        root = part.element
        for abstract in root.findall(qn("w:abstractNum")):
            levels: dict[int, _Level] = {}
            for lvl in abstract.findall(qn("w:lvl")):
                levels[_int(lvl.get(qn("w:ilvl")), 0)] = _Level(
                    start=_int(_val(lvl, "w:start"), 1), fmt=_val(lvl, "w:numFmt", "decimal") or "decimal",
                    text=_val(lvl, "w:lvlText", "") or "", style=_val(lvl, "w:pStyle"))
            self._abstract[abstract.get(qn("w:abstractNumId"), "")] = levels
        for num in root.findall(qn("w:num")):
            overrides = {_int(o.get(qn("w:ilvl")), 0): _int(_val(o, "w:startOverride"), 1)
                         for o in num.findall(qn("w:lvlOverride")) if o.find(qn("w:startOverride")) is not None}
            self._nums[num.get(qn("w:numId"), "")] = (_val(num, "w:abstractNumId", "") or "", overrides)

    def _style_level(self, num_id: str, style_id: str | None) -> int:
        """The list level that an abstract list ties to a paragraph style (0 when none)."""
        levels = self._abstract.get(self._nums.get(num_id, ("", {}))[0], {})
        return next((ilvl for ilvl, level in levels.items() if style_id and level.style == style_id), 0)

    def _paragraph_numbering(self, paragraph: Paragraph) -> tuple[str | None, int]:
        """(numId, level) from the paragraph, else from its style and the styles it is based on."""
        num_id, ilvl = _num_props(paragraph._p.find(qn("w:pPr")))
        style, depth = paragraph.style, 0
        while num_id is None and style is not None and depth < 10:
            num_id, style_ilvl = _num_props(style.element.find(qn("w:pPr")))
            if num_id is not None:
                ilvl = ilvl if ilvl is not None else (
                    style_ilvl if style_ilvl is not None else str(self._style_level(num_id, style.style_id)))
            style, depth = style.base_style, depth + 1
        return num_id, min(8, max(0, _int(ilvl, 0)))

    def label(self, paragraph: Paragraph) -> str:
        """The label Word shows before the paragraph, '' for no list, a bullet or no number."""
        num_id, ilvl = self._paragraph_numbering(paragraph)
        if num_id is None or num_id == "0" or num_id not in self._nums:
            return ""
        abstract_id, overrides = self._nums[num_id]
        levels = self._abstract.get(abstract_id, {})
        level = levels.get(ilvl)
        if level is None:
            return ""
        counters = self._counters.setdefault(abstract_id, {})
        first_use = (num_id, ilvl) not in self._used
        self._used.add((num_id, ilvl))
        if first_use and ilvl in overrides:
            counters[ilvl] = overrides[ilvl]
        elif ilvl in counters:
            counters[ilvl] += 1
        else:
            counters[ilvl] = level.start
        for deeper in [k for k in counters if k > ilvl]:
            del counters[deeper]
        if level.fmt in ("bullet", "none") or not level.text:
            return ""

        def shown(match: re.Match) -> str:
            k = int(match.group(1)) - 1
            upper = levels.get(k)
            if upper is None:
                return ""
            return _format_number(counters.get(k, overrides.get(k, upper.start)), upper.fmt)

        return _PLACEHOLDER.sub(shown, level.text[:MAX_LABEL_CHARS]).strip()[:MAX_LABEL_CHARS]


def _num_props(ppr) -> tuple[str | None, str | None]:
    if ppr is None:
        return None, None
    num_pr = ppr.find(qn("w:numPr"))
    if num_pr is None:
        return None, None
    return _val(num_pr, "w:numId"), _val(num_pr, "w:ilvl")


def _heading_level(paragraph: Paragraph) -> int | None:
    """0 for ``Title``, n for ``Heading n``, None for any other style."""
    name = (paragraph.style.name if paragraph.style is not None else "") or ""
    if name.strip().lower() == "title":
        return 0
    match = _HEADING_STYLE.match(name.strip())
    return int(match.group(1)) if match else None


def split_typed_number(text: str) -> tuple[str | None, str]:
    """(number, rest) for a paragraph that starts with a typed number, else (None, text)."""
    match = _TYPED_NUMBER.match(text)
    if match is None:
        return None, text
    number, rest = match.group("number"), match.group("text").strip()
    if _DECIMAL.fullmatch(number) and _UNIT_WORD.match(rest):
        return None, text
    return number, rest


def is_number_label(value: str) -> bool:
    """True when a table cell holds only a number or a label such as ``4.1``, ``T-2`` or ``(a)``."""
    return bool(_CELL_NUMBER.match(value))


def _cell_text(cell, numbering: _Numbering) -> str:
    lines = []
    for paragraph in cell.paragraphs:
        label = numbering.label(paragraph)          # always asked: an empty numbered paragraph still counts
        text = clean_text(paragraph.text)
        if text:
            lines.append(f"{label} {text}" if label else text)
    return clean_text("\n".join(lines))


def _row_cells(row, open_merges: dict[int, Any]) -> list[tuple[int, _Cell]]:
    """(column index, cell) for each cell element of the row, one pass over the row.

    ``row.cells`` of python-docx finds the top cell of a vertical merge by climbing one row at a time
    (a generator and an XPath call per level), so a long merge costs far more than linear time and ends
    in ``RecursionError``. ``open_merges`` keeps, per grid offset, the cell that started the merge in
    force, so a continuation cell finds its top cell at once. It is shared by the rows of one table. A
    continuation cell with no merge open above it is an empty cell and is left out."""
    cells: list[tuple[int, _Cell]] = []
    index = 0
    for tc in row._tr.tc_lst:
        span = max(1, tc.grid_span)
        merge = tc.vMerge
        if merge == "continue":
            top = open_merges.get(index)
            if top is not None:
                cells.append((index, _Cell(top, row.table)))
        else:
            cells.append((index, _Cell(tc, row.table)))
            for offset in range(index, index + span):
                if merge == "restart":
                    open_merges[offset] = tc
                else:
                    open_merges.pop(offset, None)
        index += span
    return cells


def _table_part(table: Table, number: int, headings: tuple[str, ...], heading_rows: tuple[int, ...],
                numbering: _Numbering) -> SheetBlocks:
    part = SheetBlocks(sheet=f"Table {number}", kind="document")
    texts: dict[Any, str] = {}                      # one text per cell element: building it again would advance the list counters
    open_merges: dict[int, Any] = {}
    for row_no, row in enumerate(table.rows, 1):
        if row_no > MAX_ROWS_PER_SHEET:
            break
        cells: dict[str, str] = {}
        seen: set[Any] = set()
        for index, cell in _row_cells(row, open_merges):
            if cell._tc in seen:                    # python-docx repeats a merged cell for each grid column
                continue
            seen.add(cell._tc)
            if cell._tc not in texts:               # a vertical merge repeats the top cell in each continuation row
                texts[cell._tc] = _cell_text(cell, numbering)
            text = texts[cell._tc]
            if text:
                cells[get_column_letter(index + 1)] = text
        if row_no == 1:
            part.header = dict(cells)
        if cells:
            part.blocks.append(RowBlock(sheet=part.sheet, row=row_no, cells=cells,
                                        headings=headings, heading_rows=heading_rows))
    return part


def load_document_blocks(data: bytes) -> list[SheetBlocks]:
    """Read a .docx into row blocks: the part ``Text`` first, then one part per table.

    Raises ``UnsafeWorkbook`` before parsing when the archive is unreadable or too large unpacked
    (``core/files.py``), when the archive is no Word document and when a table cannot be read."""
    check_xlsx_archive(bytes(data), kind="docx")
    try:
        document = Document(io.BytesIO(data))
    except (PackageNotFoundError, KeyError, ValueError, OSError, etree.XMLSyntaxError) as exc:
        raise UnsafeWorkbook("not a readable .docx Word document") from exc
    if any(_int(span.get(qn("w:val")), 1) > MAX_GRID_SPAN for span in document.element.iter(qn("w:gridSpan"))):
        raise UnsafeWorkbook("Word document has a table cell that spans too many columns")
    numbering = _Numbering(document)
    text_part = SheetBlocks(sheet=TEXT_PART, kind="document")
    tables: list[SheetBlocks] = []
    headings: list[tuple[int, str, int]] = []        # (level, text, row) in force, outer to inner
    ordinal, table_count = 0, 0
    for item in document.iter_inner_content():
        if isinstance(item, Table):
            table_count += 1
            if table_count <= MAX_SHEETS:
                try:
                    part = _table_part(item, table_count, tuple(h[1] for h in headings),
                                       tuple(h[2] for h in headings), numbering)
                except (ValueError, RecursionError) as exc:      # table markup that python-docx cannot resolve
                    raise UnsafeWorkbook("Word document has a table that cannot be read") from exc
                if part.blocks:
                    tables.append(part)
            continue
        label = numbering.label(item)               # always asked: an empty numbered paragraph still counts
        text = clean_text(item.text)
        if not text or ordinal >= MAX_ROWS_PER_SHEET:
            continue
        ordinal += 1
        number, body = (label, text) if label else split_typed_number(text)
        level = _heading_level(item)
        if level is not None and not number:
            headings = [h for h in headings if h[0] < level] + [(level, text, ordinal)]
            text_part.skipped.append(skipped_entry(ordinal, text, "heading"))
            continue
        text_part.blocks.append(RowBlock(
            sheet=TEXT_PART, row=ordinal, cells={"A": number, "B": body} if number else {"B": body},
            headings=tuple(h[1] for h in headings), heading_rows=tuple(h[2] for h in headings)))
    return ([text_part] if text_part.blocks or text_part.skipped else []) + tables
