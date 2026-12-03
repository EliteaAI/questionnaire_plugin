"""Guards for untrusted uploaded files, shared by every loader (PLAN.md §8 "untrusted input is bounded").

An .xlsx or .docx is a zip archive: its compressed size says little about what parsing it costs.
``check_xlsx_archive`` reads only the central directory (no decompression) and refuses
archives whose declared uncompressed size or entry count exceeds the limits, before
openpyxl or python-docx touches the data. A PDF and a screenshot are checked by their first bytes
(``check_pdf_header``, ``check_image_signature``) before pypdf or the vision model reads them.
"""

from __future__ import annotations

import io
import zipfile

MAX_XLSX_UNCOMPRESSED_BYTES = 200 * 1024 * 1024
MAX_XLSX_ENTRIES = 10_000

# kind -> (name in the "not readable" message, short name in the other messages)
_ARCHIVE_NAMES = {
    "xlsx": (".xlsx workbook", "workbook"),
    "docx": (".docx Word document", "Word document"),
}


class UnsafeWorkbook(ValueError):
    """The upload is not a readable .xlsx, .docx, PDF or image, or is too large when unpacked."""


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8\xff"
_PDF_HEADER = b"%PDF-"
_PDF_HEADER_WINDOW = 1024          # readers accept the header anywhere in the first kilobyte


def check_image_signature(data: bytes) -> str:
    """The media type of a screenshot (``image/png`` or ``image/jpeg``), read from its first bytes.

    The name of an upload says little, so a file whose bytes are neither raises ``UnsafeWorkbook``."""
    head = bytes(data[:len(_PNG_SIGNATURE)])
    if head.startswith(_PNG_SIGNATURE):
        return "image/png"
    if head.startswith(_JPEG_SIGNATURE):
        return "image/jpeg"
    raise UnsafeWorkbook("not a readable PNG or JPEG image")


def check_pdf_header(data: bytes) -> None:
    """Refuse a file that does not start like a PDF, before pypdf reads it."""
    if _PDF_HEADER not in bytes(data[:_PDF_HEADER_WINDOW]):
        raise UnsafeWorkbook("not a readable PDF document")


def check_xlsx_archive(data: bytes, *, max_uncompressed: int = MAX_XLSX_UNCOMPRESSED_BYTES,
                       max_entries: int = MAX_XLSX_ENTRIES, kind: str = "xlsx") -> None:
    full_name, short_name = _ARCHIVE_NAMES[kind]
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
    except (zipfile.BadZipFile, ValueError, OSError) as exc:
        raise UnsafeWorkbook(f"not a readable {full_name}") from exc
    if len(entries) > max_entries:
        raise UnsafeWorkbook(f"{short_name} has too many parts")
    if sum(info.file_size for info in entries) > max_uncompressed:
        raise UnsafeWorkbook(f"{short_name} is larger than {max_uncompressed // (1024 * 1024)} MB when unpacked")
