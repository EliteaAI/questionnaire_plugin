"""Upload guards (review fix 3): an archive whose declared unpacked size exceeds the limit is refused
before openpyxl parses it, in the questionnaire loader and in the gold-set loader."""

import io
import struct
import zipfile

import pytest

from plugins.questionnaire_plugin.core.evaluation.gold import GoldError, parse_gold_workbook
from plugins.questionnaire_plugin.core.extraction.xlsx import load_sheet_blocks
from plugins.questionnaire_plugin.core.files import UnsafeWorkbook, check_xlsx_archive


def _inflated_archive(declared: int = 0xFFFFFFF0) -> bytes:
    """A tiny zip whose central directory claims a ~4 GB entry (no real bomb is built)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("xl/worksheets/sheet1.xml", "<x/>")
    data = bytearray(buf.getvalue())
    cd = data.rfind(b"PK\x01\x02")
    data[cd + 24:cd + 28] = struct.pack("<I", declared)       # uncompressed size in the central directory
    return bytes(data)


def test_declared_size_over_the_limit_is_refused():
    crafted = _inflated_archive()
    with pytest.raises(UnsafeWorkbook, match="unpacked"):
        check_xlsx_archive(crafted)
    with pytest.raises(UnsafeWorkbook):
        load_sheet_blocks(crafted)
    with pytest.raises(GoldError, match="unpacked"):
        parse_gold_workbook(crafted)


def test_not_a_zip_and_too_many_parts():
    with pytest.raises(UnsafeWorkbook, match="readable"):
        check_xlsx_archive(b"not a workbook")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i in range(5):
            zf.writestr(f"p{i}.xml", "<x/>")
    with pytest.raises(UnsafeWorkbook, match="parts"):
        check_xlsx_archive(buf.getvalue(), max_entries=3)
    check_xlsx_archive(buf.getvalue())                      # within the defaults
