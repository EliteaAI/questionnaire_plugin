"""pypdf loader: a PDF becomes one part per page (sheet ``Page N``, kind ``page``) and a screenshot becomes
one page. The text lines of a page become row blocks (``page_blocks``), the same shape as a Word part.

A page whose text layer is empty or short may be a scan: it is marked ``needs_vision`` and carries its
JPEG images (up to ``MAX_PAGE_IMAGES``), and the stage sends them to the vision model. A page with no text and
no JPEG image cannot be read, so it comes back with the skipped reason ``page_image_not_supported``.
Pure; no model calls.

lean: only a JPEG (DCTDecode) image is taken from a page, without an imaging library. A scan stored as
CCITT, JBIG2 or JPEG 2000 gives ``page_image_not_supported``; add a page renderer when a real file needs it.
"""

from __future__ import annotations

import io
import logging
import re
from collections import Counter
from dataclasses import dataclass, field, replace

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from ..files import UnsafeWorkbook, check_image_signature, check_pdf_header
from .docx import split_typed_number
from .xlsx import MAX_ROWS_PER_SHEET, RowBlock, SheetBlocks, clean_text, skipped_entry

log = logging.getLogger(__name__)

MAX_PDF_PAGES = 500
MAX_PAGE_IMAGES = 4
VISION_BELOW_CHARS = 20            # a text layer this short is no text layer
VISION_WITH_IMAGE_BELOW_CHARS = 200  # lean: a scan with a printed footer has ~40; raise it when a longer footer misses questions
PAGE_IMAGE_NOT_SUPPORTED = "page_image_not_supported"
KIND_PAGE = "page"
MAX_HEADING_WORDS = 8
MAX_HEADING_CHARS = 80
EDGE_LINES = 2                     # the first and the last lines of a page: where a page mark, header or footer sits
REPEATED_LINE_PAGES = 3            # an unnumbered edge line on this many pages is a running header or footer
SHORT_LINE_CHARS = 40              # a line this short is a cut-off start, so the next line is its rest even in upper case
HEADING_END = (".", ":", ";", "?", "!", ",")
_JPEG_SIGNATURE = b"\xff\xd8\xff"
_NON_SPACE = re.compile(r"\S")
_PDF_READ_ERRORS = (PyPdfError, ValueError, KeyError, TypeError, AttributeError, IndexError, RecursionError, OSError)


@dataclass
class PageBlocks(SheetBlocks):
    """One page of a PDF or a screenshot. ``lines`` are the text lines of its text layer. The stage turns them
    (or the lines the vision model returns for a page with ``needs_vision``) into row blocks with
    ``page_blocks``, because the heading in force has to carry on from the page before."""

    page: int = 0
    needs_vision: bool = False
    images: list[tuple[bytes, str]] = field(default_factory=list)      # (bytes, media type)
    lines: list[str] = field(default_factory=list)


def _is_heading(text: str) -> bool:
    """A short line with no number and no sentence ending: a PDF has no styles, so this is the heading test.
    lean: an unnumbered short line that is really a question comes out as a heading (the report lists it as
    skipped); a section title that ends in a colon or a full stop is read as text."""
    words = text.split()
    return (0 < len(words) <= MAX_HEADING_WORDS and len(text) <= MAX_HEADING_CHARS and any(ch.isalpha() for ch in text)
            and not text.endswith(HEADING_END))


def page_blocks(page: PageBlocks, lines: list[str], heading: str = "") -> tuple[PageBlocks, str]:
    """The page with row blocks of its text lines, and the heading in force after its last line.

    The number a line starts with goes to column A, the text to B (a year or a quantity at the start of a line is no
    number, see ``split_typed_number``). A heading line is kept out of the blocks as a skipped ``heading`` row and
    goes on to the lines below it, also on the next page (pass the returned heading to the next call). A line
    keeps its own number in ``row``, so a skipped line and a block never share one."""
    blocks: list[RowBlock] = []
    skipped = list(page.skipped)
    for row, line in enumerate(lines[:MAX_ROWS_PER_SHEET], 1):
        number, body = split_typed_number(line)
        if not number and _is_heading(body):
            heading = body
            skipped.append(skipped_entry(row, body, "heading"))
            continue
        blocks.append(RowBlock(sheet=page.sheet, row=row, cells={"A": number, "B": body} if number else {"B": body},
                               headings=(heading,) if heading else ()))
    return replace(page, blocks=blocks, skipped=skipped, lines=[], needs_vision=False, images=[]), heading


def clean_line(text: str) -> str:
    """One text line cleaned for storage; the vision path uses it too, so both paths store the same text."""
    # a NUL byte cannot be stored in PostgreSQL text, and a lone surrogate cannot be encoded as UTF-8
    return clean_text(text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8"))


def _text_lines(page) -> list[str]:
    try:
        raw = page.extract_text() or ""
    except _PDF_READ_ERRORS:
        log.warning("a PDF page text layer could not be read", exc_info=True)
        return []
    return [line for line in (clean_line(part) for part in raw.splitlines()) if line]


def _jpeg_images(page) -> list[tuple[bytes, str]]:
    """The JPEG images a page draws (the image XObjects its content stream paints with ``Do``, whose only filter is
    DCTDecode, in the order it draws them, each once), at most ``MAX_PAGE_IMAGES``. The scan of the drawing
    operators checks each distinct name once, JPEG or not, and stops after ``MAX_PAGE_IMAGES`` found JPEG images, so
    Form objects or Flate logos drawn before a scan do not use up the cap. A set keeps the repeat test linear for a
    page with thousands of ``Do`` operators. An object pypdf cannot read is skipped and counted, and one warning names
    the count, so one broken object does not empty the page. Pages often share one resources
    dictionary that lists the images of every page, so the resources alone say nothing about what a page shows. An
    image drawn inside a Form XObject is not followed. A stream with another filter before DCTDecode (Flate then DCT)
    is skipped: ``get_data`` would inflate it, and a small file can hold a stream that inflates to the 75 MB cap of
    pypdf."""
    try:
        resources = page.get("/Resources")
        xobjects = resources.get_object().get("/XObject") if resources is not None else None
        table = xobjects.get_object() if xobjects is not None else {}
        contents = page.get_contents()
        found: list[tuple[bytes, str]] = []
        seen: set[str] = set()
        unreadable = 0
        for operands, operator in (contents.operations if contents is not None else []):
            if operator != b"Do" or not operands or operands[0] not in table or operands[0] in seen:
                continue
            seen.add(operands[0])
            try:
                obj = table[operands[0]].get_object()
                if obj.get("/Subtype") != "/Image":
                    continue
                filters = obj.get("/Filter")
                names = [f.get_object() if hasattr(f, "get_object") else f for f in
                         (filters if isinstance(filters, list) else [filters])]
                if names != ["/DCTDecode"]:
                    continue
                data = obj.get_data()
            except _PDF_READ_ERRORS:
                unreadable += 1
                continue
            if data.startswith(_JPEG_SIGNATURE):
                found.append((bytes(data), "image/jpeg"))
                if len(found) >= MAX_PAGE_IMAGES:
                    break
        if unreadable:
            log.warning("%d image objects of a PDF page could not be read and were skipped", unreadable)
        return found
    except _PDF_READ_ERRORS:
        log.warning("the images of a PDF page could not be read", exc_info=True)
        return []


def _page(number: int, pdf_page) -> PageBlocks:
    """A page with a JPEG image and a short text layer goes to vision together with that text (a scan with a
    printed footer has a text layer, and its questions are in the image). A short text layer and no JPEG
    image leaves nothing to read.

    The text path drops the page-number marks ("7", "Page 3 of 12", a footer that holds one) on the first and last
    ``EDGE_LINES`` lines of the page; ``load_pdf_pages`` then drops the repeated lines and joins a question that wraps
    over several physical lines into one line. A vision page keeps its raw lines as context, and the character count
    above reads the raw lines."""
    sheet = f"Page {number}"
    lines = _text_lines(pdf_page)
    chars = len(_NON_SPACE.findall("".join(lines)))
    images = _jpeg_images(pdf_page) if chars < VISION_WITH_IMAGE_BELOW_CHARS else []
    if images:
        return PageBlocks(sheet=sheet, kind=KIND_PAGE, page=number, needs_vision=True, images=images, lines=lines)
    if chars < VISION_BELOW_CHARS:
        return PageBlocks(sheet=sheet, kind=KIND_PAGE, page=number,
                          skipped=[skipped_entry(1, " ".join(lines) or sheet, PAGE_IMAGE_NOT_SUPPORTED)])
    # The join of wrapped lines runs in load_pdf_pages, after the repeated header and footer lines of all pages are
    # dropped, so a footer never glues onto a last question that has no sentence end. A mark sits at the top or the
    # bottom of a page: a table value of digits, or a question that mentions a page, in the middle is content.
    whole_mark = re.compile(r"^(page\s+)?\d+(\s*(of|/)\s*\d+)?$", re.IGNORECASE)
    inner_mark = re.compile(r"\bpage\s+\d+\s*(of|/)\s*\d+\b", re.IGNORECASE)
    total = len(lines)
    kept = [line for index, line in enumerate(lines)
            if not ((index < EDGE_LINES or index >= total - EDGE_LINES)
                    and (whole_mark.search(line) or (inner_mark.search(line) and not split_typed_number(line)[0])))]
    return PageBlocks(sheet=sheet, kind=KIND_PAGE, page=number, lines=kept)


def load_pdf_pages(data: bytes) -> list[PageBlocks]:
    """Read a PDF into one ``PageBlocks`` per page.

    An unnumbered line among the first or last ``EDGE_LINES`` lines of a text page, not starting in lower case, whose
    text (trimmed, lower-cased, ``page N`` read as one token) is such a line on ``REPEATED_LINE_PAGES`` or more pages is
    a running header or footer. It is dropped before the lines of a wrapped question are joined, and its text shows
    once in the skipped report (``not_a_question``, row 0) on the first page it was dropped from.

    Raises ``UnsafeWorkbook`` for a file that is not a PDF, an encrypted or unreadable PDF, and a PDF with more than
    ``MAX_PDF_PAGES`` pages (a page cut off silently would lose questions)."""
    check_pdf_header(data)
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise UnsafeWorkbook("PDF is encrypted")
        pages = list(reader.pages)
    except UnsafeWorkbook:
        raise
    except _PDF_READ_ERRORS as exc:
        raise UnsafeWorkbook("not a readable PDF document") from exc
    if len(pages) > MAX_PDF_PAGES:
        raise UnsafeWorkbook(f"PDF has more than {MAX_PDF_PAGES} pages")
    parts = [_page(number, pdf_page) for number, pdf_page in enumerate(pages, 1)]
    # A running header or footer repeats on many pages; as a heading it would replace the section of the questions
    # below it. Only the edge lines of a text page count (a vision page keeps its raw lines), so a short line in the
    # middle of a page is never dropped. Numbered lines never count, so a question that repeats in each section
    # stays, and neither does a line that starts in lower case, which is the rest of a wrapped line. The key reads
    # "page 3" and "page 4 of 9" as one token, so "Acme - Page 3" and "Acme - Page 4" are one footer.
    candidates: list[dict[int, str]] = []
    for part in parts:
        total = len(part.lines)
        candidates.append({} if part.needs_vision else {
            index: re.sub(r"\bpage\s+\d+(\s*(of|/)\s*\d+)?", "page #", line.strip().lower())
            for index, line in enumerate(part.lines)
            if (index < EDGE_LINES or index >= total - EDGE_LINES)
            and not split_typed_number(line)[0] and not line[0].islower()})
    pages_with = Counter(key for found in candidates for key in set(found.values()))
    # The repeated lines go before the join: a footer without a sentence end would glue onto the last question of
    # its page. Each dropped text shows once in the skipped report, so the drop is never silent. A line joins the one before it when it has no number, the one before did not end a sentence and is
    # no heading (a heading is an unnumbered short line), and the one before is numbered, or short, or the line
    # starts in lower case (a numbered line with no sentence end is wrapped whatever the next line starts with, as in
    # "AES-256"; two long unnumbered questions with no final dot stay two). lean: a wrapped line that is itself short
    # and unnumbered, after a numbered line with no sentence end, is a continuation, not a heading; a question that
    # wraps over two pages is not joined; a wrapped line that starts in upper case after a long unnumbered line is
    # a new line.
    result: list[PageBlocks] = []
    reported: set[str] = set()
    for part, found in zip(parts, candidates):
        if part.needs_vision:
            result.append(part)
            continue
        joined: list[str] = []
        skipped = list(part.skipped)
        for index, line in enumerate(part.lines):
            key = found.get(index)
            if key is not None and pages_with[key] >= REPEATED_LINE_PAGES:
                if key not in reported:
                    reported.add(key)
                    skipped.append(skipped_entry(0, line, "not_a_question"))
                continue
            before_number, before = split_typed_number(joined[-1]) if joined else ("", "")
            if (joined and not split_typed_number(line)[0] and not joined[-1].endswith((".", "?", ":", ";", "!"))
                    and (before_number or not _is_heading(before))
                    and (before_number or len(joined[-1]) < SHORT_LINE_CHARS or line[0].islower())):
                joined[-1] = f"{joined[-1]} {line}"
            else:
                joined.append(line)
        result.append(replace(part, lines=joined, skipped=skipped))
    return result


def load_image(data: bytes) -> list[PageBlocks]:
    """A PNG or JPEG screenshot is one page, ``Page 1``, that needs vision. Raises ``UnsafeWorkbook`` for other bytes."""
    mime = check_image_signature(data)
    return [PageBlocks(sheet="Page 1", kind=KIND_PAGE, page=1, needs_vision=True, images=[(bytes(data), mime)])]
