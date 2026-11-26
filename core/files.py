"""Guards for untrusted uploaded files, shared by every loader (PLAN.md §8 "untrusted input is bounded").

An .xlsx or .docx is a zip archive: its compressed size says little about what parsing it costs.
``check_xlsx_archive`` reads only the central directory (no decompression) and refuses
archives whose declared uncompressed size or entry count exceeds the limits, before
openpyxl or python-docx touches the data.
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
    """The upload is not a readable .xlsx or .docx, or is too large when unpacked."""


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
