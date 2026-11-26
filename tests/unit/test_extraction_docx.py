"""The Word loader: list labels, typed numbers, headings, tables and document order, with no model."""

import io
import time
import zipfile

import pytest
from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn

from plugins.questionnaire_plugin.core.extraction.docx import is_number_label, load_document_blocks, split_typed_number
from plugins.questionnaire_plugin.core.extraction.xlsx import load_sheet_blocks
from plugins.questionnaire_plugin.core.files import UnsafeWorkbook
from plugins.questionnaire_plugin.tests.fakes import (
    SAMPLE_DOCUMENT_QUESTIONS, add_numbering, number_paragraph, sample_questionnaire_document, sample_questionnaire_workbook,
    set_vertical_merge,
)


def _bytes(doc) -> bytes:
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _part(parts, name):
    return next(p for p in parts if p.sheet == name)


def _cells(part):
    return [(b.row, b.cells) for b in part.blocks]


def test_automatic_list_labels_follow_what_word_shows():
    doc = Document()
    add_numbering(doc, 90, (("decimal", "%1."), ("decimal", "%1.%2.")))
    for text, ilvl in (("first", 0), ("second", 0), ("nested", 1), ("third", 0)):
        number_paragraph(doc.add_paragraph(text), 90, ilvl)
    text = _part(load_document_blocks(_bytes(doc)), "Text")
    assert _cells(text) == [
        (1, {"A": "1.", "B": "first"}), (2, {"A": "2.", "B": "second"}),
        (3, {"A": "2.1.", "B": "nested"}), (4, {"A": "3.", "B": "third"}),
    ]


@pytest.mark.parametrize("fmt, template, expected", [
    ("lowerLetter", "%1)", ["a)", "b)"]),
    ("upperRoman", "%1.", ["I.", "II."]),
    ("decimalZero", "%1", ["01", "02"]),
])
def test_list_label_formats(fmt, template, expected):
    doc = Document()
    add_numbering(doc, 90, ((fmt, template),))
    for text in ("one", "two"):
        number_paragraph(doc.add_paragraph(text), 90)
    text = _part(load_document_blocks(_bytes(doc)), "Text")
    assert [b.cells["A"] for b in text.blocks] == expected


def test_second_list_id_restarts_the_count():
    doc = Document()
    add_numbering(doc, 90, (("decimal", "%1."),))
    add_numbering(doc, 92, (("decimal", "%1."),))
    for text, num_id in (("a", 90), ("b", 90), ("c", 92)):
        number_paragraph(doc.add_paragraph(text), num_id)
    text = _part(load_document_blocks(_bytes(doc)), "Text")
    assert [b.cells["A"] for b in text.blocks] == ["1.", "2.", "1."]


@pytest.mark.parametrize("typed, number, rest", [
    ("1.2 Is the policy reviewed?", "1.2", "Is the policy reviewed?"),
    ("A-04 Is the policy reviewed?", "A-04", "Is the policy reviewed?"),
    ("Q12) Is the policy reviewed?", "Q12)", "Is the policy reviewed?"),
    ("3. Is the policy reviewed?", "3.", "Is the policy reviewed?"),
    ("2024 was a good year", None, "2024 was a good year"),
    ("ISO27001 applies here", None, "ISO27001 applies here"),
])
def test_typed_number_is_split_into_column_a(typed, number, rest):
    assert split_typed_number(typed) == (number, rest)
    doc = Document()
    doc.add_paragraph(typed)
    block = _part(load_document_blocks(_bytes(doc)), "Text").blocks[0]
    assert block.cells == ({"A": number, "B": rest} if number else {"B": rest})


def test_list_label_wins_over_a_typed_number():
    doc = Document()
    add_numbering(doc, 90, (("decimal", "%1."),))
    number_paragraph(doc.add_paragraph("1.2 Is the policy reviewed?"), 90)
    block = _part(load_document_blocks(_bytes(doc)), "Text").blocks[0]
    assert block.cells == {"A": "1.", "B": "1.2 Is the policy reviewed?"}


def test_table_is_a_part_with_the_header_row_as_a_block():
    doc = Document()
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text, table.rows[0].cells[1].text = "No.", "Question"
    cells = table.add_row().cells
    cells[0].text, cells[1].text = "T-1", "Is data encrypted?"
    table.add_row()                                               # an empty row has no block
    cells = table.add_row().cells
    cells[0].text, cells[1].text = "T-2", "Is data backed up?"
    parts = load_document_blocks(_bytes(doc))
    part = _part(parts, "Table 1")
    assert part.kind == "document"
    assert part.header == {"A": "No.", "B": "Question"}
    assert _cells(part) == [
        (1, {"A": "No.", "B": "Question"}), (2, {"A": "T-1", "B": "Is data encrypted?"}),
        (4, {"A": "T-2", "B": "Is data backed up?"}),
    ]
    assert [p.sheet for p in parts] == ["Table 1"]


def test_merged_table_cell_is_kept_once_per_row():
    doc = Document()
    table = doc.add_table(rows=2, cols=3)
    merged = table.cell(1, 0).merge(table.cell(1, 1))
    merged.text = "Merged question"
    table.cell(1, 2).text = "Yes"
    part = _part(load_document_blocks(_bytes(doc)), "Table 1")
    assert _cells(part) == [(2, {"A": "Merged question", "C": "Yes"})]


def test_title_and_headings_are_headings_in_force_and_skipped_not_blocks():
    doc = Document()
    add_numbering(doc, 90, (("decimal", "%1."),))
    doc.add_paragraph("Questionnaire", style="Title")
    doc.add_paragraph("Governance", style="Heading 1")
    doc.add_paragraph("Is there a policy?")
    doc.add_paragraph("Reviews", style="Heading 2")
    doc.add_paragraph("Is it reviewed?")
    number_paragraph(doc.add_paragraph("Numbered heading question?", style="Heading 2"), 90)
    doc.add_paragraph("Risk", style="Heading 1")
    doc.add_paragraph("Is risk assessed?")
    text = _part(load_document_blocks(_bytes(doc)), "Text")
    assert [(e["row"], e["text"], e["reason"]) for e in text.skipped] == [
        (1, "Questionnaire", "heading"), (2, "Governance", "heading"), (4, "Reviews", "heading"), (7, "Risk", "heading"),
    ]
    assert len(text.skipped) == 4
    assert [(b.row, b.heading) for b in text.blocks] == [
        (3, "Questionnaire > Governance"), (5, "Questionnaire > Governance > Reviews"),
        (6, "Questionnaire > Governance > Reviews"), (8, "Questionnaire > Risk"),
    ]
    assert text.blocks[2].cells == {"A": "1.", "B": "Numbered heading question?"}


def test_bullets_get_no_number_and_empty_paragraphs_make_no_block():
    doc = Document()
    add_numbering(doc, 91, (("bullet", "-"),))
    number_paragraph(doc.add_paragraph("Keep the evidence"), 91)
    doc.add_paragraph("")
    doc.add_paragraph("   ")
    doc.add_paragraph("Last line")
    text = _part(load_document_blocks(_bytes(doc)), "Text")
    assert _cells(text) == [(1, {"B": "Keep the evidence"}), (2, {"B": "Last line"})]


def test_paragraphs_and_tables_keep_document_order():
    doc = Document()
    doc.add_paragraph("Governance", style="Heading 1")
    doc.add_paragraph("Before the table")
    table = doc.add_table(rows=2, cols=2)
    table.cell(1, 0).text, table.cell(1, 1).text = "T-1", "In the table"
    doc.add_paragraph("Risk", style="Heading 1")
    doc.add_paragraph("After the table")
    parts = load_document_blocks(_bytes(doc))
    assert [p.sheet for p in parts] == ["Text", "Table 1"]
    text, table_part = parts
    assert [(b.row, b.cells["B"]) for b in text.blocks] == [(2, "Before the table"), (4, "After the table")]
    assert [(b.row, b.heading) for b in text.blocks] == [(2, "Governance"), (4, "Risk")]
    assert [b.heading for b in table_part.blocks] == ["Governance"]       # the heading in force at the table


def test_numbering_from_the_paragraph_style_gets_its_label():
    doc = Document()
    add_numbering(doc, 91, (("decimal", "%1."),), style_id="QuestionList")
    style = doc.styles.add_style("QuestionList", WD_STYLE_TYPE.PARAGRAPH)
    style.element.get_or_add_pPr().get_or_add_numPr().get_or_add_numId().val = 91
    child = doc.styles.add_style("QuestionSub", WD_STYLE_TYPE.PARAGRAPH)
    child.base_style = style                                      # numbering is inherited from the base style
    for text, name in (("one", "QuestionList"), ("two", "QuestionList"), ("three", "QuestionSub")):
        doc.add_paragraph(text, style=name)
    text = _part(load_document_blocks(_bytes(doc)), "Text")
    assert [b.cells["A"] for b in text.blocks] == ["1.", "2.", "3."]


def test_document_without_text_gives_no_parts():
    assert load_document_blocks(_bytes(Document())) == []


def test_sample_document_holds_the_approved_questions():
    parts = load_document_blocks(sample_questionnaire_document())
    questions = [(b.cells["A"], b.cells["B"]) for p in parts for b in p.blocks
                 if "A" in b.cells and not (p.sheet.startswith("Table") and b.row == 1)]
    assert questions == SAMPLE_DOCUMENT_QUESTIONS
    text = _part(parts, "Text")
    assert [e["text"] for e in text.skipped] == [
        "Supplier security questionnaire", "Instructions", "Governance", "Access control"]
    assert {"B": "Answer every question and name the evidence you used."} in [b.cells for b in text.blocks]
    assert {"B": "Keep the evidence in one folder."} in [b.cells for b in text.blocks]


def test_not_a_word_file_is_refused_before_parsing():
    with pytest.raises(UnsafeWorkbook, match="Word document"):
        load_document_blocks(b"plain text")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("notes.txt", "hello")
    with pytest.raises(UnsafeWorkbook, match="Word document"):
        load_document_blocks(buf.getvalue())


def test_workbook_loader_lists_heading_rows_as_skipped():
    sheet = load_sheet_blocks(sample_questionnaire_workbook(rows_per_sheet=2, sheets=("Vendor",)))[0]
    assert sheet.kind == "sheet"
    assert [(e["row"], e["reason"]) for e in sheet.skipped] == [(2, "heading"), (3, "heading")]
    assert sheet.skipped[0]["text"] == "1. Vendor section"
    assert len(sheet.skipped) == 2


def test_numbered_heading_is_a_block_and_not_the_heading_for_the_lines_below():
    doc = Document()
    add_numbering(doc, 90, (("decimal", "%1."),))
    doc.add_paragraph("Governance", style="Heading 1")
    doc.add_paragraph("3. Is data encrypted?", style="Heading 2")
    doc.add_paragraph("Is data backed up?")
    number_paragraph(doc.add_paragraph("Is data tested?", style="Heading 1"), 90)
    doc.add_paragraph("Is data deleted?")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "T-1", "Is it tested?"
    parts = load_document_blocks(_bytes(doc))
    text = _part(parts, "Text")
    assert [(b.row, b.cells, b.heading) for b in text.blocks] == [
        (2, {"A": "3.", "B": "Is data encrypted?"}, "Governance"), (3, {"B": "Is data backed up?"}, "Governance"),
        (4, {"A": "1.", "B": "Is data tested?"}, "Governance"), (5, {"B": "Is data deleted?"}, "Governance"),
    ]
    assert [e["text"] for e in text.skipped] == ["Governance"]
    assert _part(parts, "Table 1").blocks[0].heading == "Governance"


@pytest.mark.parametrize("typed", [
    "2024. Was the audit done?", "1.5 million users are covered", "2.5 hours of downtime are allowed",
    "99.9% availability is required", "1234) Is the policy reviewed?",
])
def test_typed_quantities_and_years_are_no_number(typed):
    assert split_typed_number(typed) == (None, typed)


@pytest.mark.parametrize("typed, number", [
    ("1.5 Is the policy reviewed?", "1.5"), ("12.3.4. Is the policy reviewed?", "12.3.4."),
    ("1.2. Hours of operation?", "1.2."), ("10) Is the policy reviewed?", "10)"),
])
def test_typed_number_of_a_list_item_is_kept(typed, number):
    assert split_typed_number(typed)[0] == number


@pytest.mark.parametrize("value, expected", [
    ("4", True), ("2024", True), ("4.1", True), ("1.", True), ("T-2", True), ("Q12)", True), ("(a)", True), ("a)", True), ("[12]", True),
    ("Security", False), ("Yes", False), ("No", False), ("N/A", False), ("Do you have a policy?", False), ("", False),
])
def test_is_number_label_accepts_numbers_and_labels_only(value, expected):
    assert is_number_label(value) is expected


def test_vertically_merged_numbered_cell_does_not_advance_the_list_counter():
    doc = Document()
    add_numbering(doc, 90, (("decimal", "%1."),))
    table = doc.add_table(rows=3, cols=2)
    merged = table.cell(0, 0).merge(table.cell(2, 0))
    merged.text = "Policy"
    number_paragraph(merged.paragraphs[0], 90)
    for row, text in enumerate(("one", "two", "three")):
        table.cell(row, 1).text = text
    number_paragraph(doc.add_paragraph("After the table"), 90)
    parts = load_document_blocks(_bytes(doc))
    assert _cells(_part(parts, "Table 1")) == [
        (1, {"A": "1. Policy", "B": "one"}), (2, {"A": "1. Policy", "B": "two"}), (3, {"A": "1. Policy", "B": "three"}),
    ]
    assert _part(parts, "Text").blocks[0].cells == {"A": "2.", "B": "After the table"}


def test_two_num_ids_on_one_abstract_list_continue_the_count():
    doc = Document()
    add_numbering(doc, 90, (("decimal", "%1."),))
    add_numbering(doc, 92, (("decimal", "%1."),), abstract_id=90)
    for text, num_id in (("a", 90), ("b", 90), ("c", 92), ("d", 90)):
        number_paragraph(doc.add_paragraph(text), num_id)
    text = _part(load_document_blocks(_bytes(doc)), "Text")
    assert [b.cells["A"] for b in text.blocks] == ["1.", "2.", "3.", "4."]


def test_start_override_on_a_second_num_id_restarts_the_count():
    doc = Document()
    add_numbering(doc, 90, (("decimal", "%1."), ("decimal", "%1.%2.")))
    add_numbering(doc, 92, (("decimal", "%1."), ("decimal", "%1.%2.")), abstract_id=90, start_overrides={0: 1})
    for text, num_id, ilvl in (("a", 90, 0), ("b", 90, 0), ("b1", 90, 1), ("c", 92, 0), ("c1", 92, 1), ("d", 90, 0)):
        number_paragraph(doc.add_paragraph(text), num_id, ilvl)
    text = _part(load_document_blocks(_bytes(doc)), "Text")
    assert [b.cells["A"] for b in text.blocks] == ["1.", "2.", "2.1.", "1.", "1.1.", "2."]


@pytest.mark.parametrize("rows", [300, 2000])
def test_long_vertical_merge_repeats_the_top_cell_in_bounded_time(rows):
    doc = Document()
    table = doc.add_table(rows=rows, cols=1)
    table.cell(0, 0).text = "Policy"
    set_vertical_merge(table, 0, 0, rows - 1)
    data = _bytes(doc)
    started = time.perf_counter()
    part = _part(load_document_blocks(data), "Table 1")
    assert time.perf_counter() - started < 5
    assert len(part.blocks) == rows
    assert all(block.cells == {"A": "Policy"} for block in part.blocks)
    assert [block.row for block in part.blocks] == list(range(1, rows + 1))


def test_vertical_merge_keeps_each_column_apart():
    doc = Document()
    table = doc.add_table(rows=4, cols=3)
    for row in range(4):
        table.cell(row, 1).text = f"middle {row}"
    table.cell(0, 0).text = "left"
    table.cell(0, 2).text = "right"
    table.cell(1, 2).text = "right below"
    set_vertical_merge(table, 0, 0, 3)
    set_vertical_merge(table, 2, 1, 3)
    part = _part(load_document_blocks(_bytes(doc)), "Table 1")
    assert _cells(part) == [
        (1, {"A": "left", "B": "middle 0", "C": "right"}),
        (2, {"A": "left", "B": "middle 1", "C": "right below"}),
        (3, {"A": "left", "B": "middle 2", "C": "right below"}),
        (4, {"A": "left", "B": "middle 3", "C": "right below"}),
    ]


def test_vertical_merge_of_spanned_cells_repeats_the_top_cell():
    doc = Document()
    table = doc.add_table(rows=3, cols=3)
    for tr in table._tbl.tr_lst:
        tr.remove(tr.tc_lst[1])                                          # the first cell now spans two grid columns
        tr.tc_lst[0].get_or_add_tcPr().get_or_add_gridSpan().val = 2
    table.rows[0].cells[0].text = "wide"
    table.rows[0].cells[2].text = "r1"
    table.rows[1].cells[2].text = "r2"
    table.rows[2].cells[2].text = "r3"
    set_vertical_merge(table, 0, 0, 2)
    part = _part(load_document_blocks(_bytes(doc)), "Table 1")
    assert _cells(part) == [
        (1, {"A": "wide", "C": "r1"}), (2, {"A": "wide", "C": "r2"}), (3, {"A": "wide", "C": "r3"}),
    ]


def test_continuation_cell_in_the_first_row_is_an_empty_cell():
    doc = Document()
    table = doc.add_table(rows=3, cols=2)
    for row in range(3):
        table.cell(row, 1).text = f"answer {row}"
    set_vertical_merge(table, 0, 0, 2)
    table._tbl.tr_lst[0].tc_lst[0].get_or_add_tcPr().vMerge_val = "continue"      # no top cell above it
    part = _part(load_document_blocks(_bytes(doc)), "Table 1")
    assert _cells(part)[0] == (1, {"B": "answer 0"})
    assert [block.row for block in part.blocks] == [1, 2, 3]


def test_continuation_cell_after_a_plain_cell_is_an_empty_cell():
    doc = Document()
    table = doc.add_table(rows=3, cols=2)
    table.cell(0, 0).text = "Policy"
    table.cell(1, 0).text = "plain"
    for row in range(3):
        table.cell(row, 1).text = f"answer {row}"
    table._tbl.tr_lst[0].tc_lst[0].get_or_add_tcPr().vMerge_val = "restart"
    table._tbl.tr_lst[2].tc_lst[0].get_or_add_tcPr().vMerge_val = "continue"      # the plain cell of row 2 closed the merge
    part = _part(load_document_blocks(_bytes(doc)), "Table 1")
    assert _cells(part) == [
        (1, {"A": "Policy", "B": "answer 0"}), (2, {"A": "plain", "B": "answer 1"}), (3, {"B": "answer 2"}),
    ]


def test_unreadable_table_markup_is_refused_with_the_zip_guard_error():
    doc = Document()
    table = doc.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "x"
    tc_pr = table._tbl.tr_lst[0].tc_lst[0].get_or_add_tcPr()
    tc_pr.append(parse_xml(f'<w:gridSpan {nsdecls("w")} w:val="many"/>'))
    with pytest.raises(UnsafeWorkbook, match="Word document has a table that cannot be read"):
        load_document_blocks(_bytes(doc))


def test_wide_row_with_merged_cells_keeps_each_cell_once():
    doc = Document()
    table = doc.add_table(rows=1, cols=40)
    for index in range(0, 40, 2):
        table.cell(0, index).merge(table.cell(0, index + 1)).text = f"cell {index}"
    part = _part(load_document_blocks(_bytes(doc)), "Table 1")
    assert len(part.blocks[0].cells) == 20 and part.blocks[0].cells["A"] == "cell 0"


def _set_level_value(doc, tag: str, value: int) -> None:
    """Set the value of every ``w:start`` (or ``w:lvlText``) element of the numbering part."""
    for element in doc.part.numbering_part.element.iter(qn(tag)):
        element.set(qn("w:val"), str(value))


@pytest.mark.parametrize("start", [5_000_000, 999_999_999_999_999], ids=["large", "extreme"])
@pytest.mark.parametrize("fmt", ["lowerRoman", "upperRoman", "lowerLetter", "upperLetter"])
def test_huge_list_start_gives_a_bounded_label(fmt, start):
    doc = Document()
    add_numbering(doc, 90, ((fmt, "%1."),))
    _set_level_value(doc, "w:start", start)
    for text in ("one", "two"):
        number_paragraph(doc.add_paragraph(text), 90)
    labels = [b.cells["A"] for b in _part(load_document_blocks(_bytes(doc)), "Text").blocks]
    assert len(labels) == 2 and all(0 < len(label) <= 64 for label in labels)


@pytest.mark.parametrize("fmt", ["lowerRoman", "lowerLetter"])
def test_huge_start_override_gives_a_bounded_label(fmt):
    doc = Document()
    add_numbering(doc, 90, ((fmt, "%1."),))
    add_numbering(doc, 92, ((fmt, "%1."),), abstract_id=90, start_overrides={0: 5_000_000})
    number_paragraph(doc.add_paragraph("one"), 92)
    label = _part(load_document_blocks(_bytes(doc)), "Text").blocks[0].cells["A"]
    assert 0 < len(label) <= 64


def test_negative_list_start_is_clamped_to_zero():
    doc = Document()
    add_numbering(doc, 90, (("decimal", "%1."),))
    _set_level_value(doc, "w:start", -7)
    number_paragraph(doc.add_paragraph("one"), 90)
    assert _part(load_document_blocks(_bytes(doc)), "Text").blocks[0].cells["A"] == "0."


@pytest.mark.parametrize("template", ["x" * 500 + "%1", "%1" * 500], ids=["long-text", "repeated-placeholder"])
def test_long_level_text_is_cut(template):
    doc = Document()
    add_numbering(doc, 90, (("lowerLetter", "%1."),))
    _set_level_value(doc, "w:start", 5_000)
    for lvl_text in doc.part.numbering_part.element.iter(qn("w:lvlText")):
        lvl_text.set(qn("w:val"), template)
    number_paragraph(doc.add_paragraph("one"), 90)
    label = _part(load_document_blocks(_bytes(doc)), "Text").blocks[0].cells["A"]
    assert 0 < len(label) <= 64


def _table_doc_with_span(span: int):
    doc = Document()
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "T-1", "Is data encrypted?"
    table.cell(0, 0)._tc.get_or_add_tcPr().get_or_add_gridSpan().val = span      # set last: reading cells would expand it
    return doc


@pytest.mark.parametrize("span", [65, 2_000_000_000], ids=["above-limit", "extreme"])
def test_wide_grid_span_is_refused_with_the_zip_guard_error(span):
    with pytest.raises(UnsafeWorkbook, match="Word document has a table cell that spans too many columns"):
        load_document_blocks(_bytes(_table_doc_with_span(span)))


@pytest.mark.parametrize("span", [2, 3, 64])
def test_normal_grid_span_still_loads(span):
    part = _part(load_document_blocks(_bytes(_table_doc_with_span(span))), "Table 1")
    assert part.blocks[0].cells["A"] == "T-1"


def test_table_cell_joins_several_numbered_paragraphs_with_a_new_line():
    doc = Document()
    add_numbering(doc, 90, (("decimal", "%1."),))
    table = doc.add_table(rows=1, cols=2)
    first = table.cell(0, 0)
    first.paragraphs[0].text = "a"
    first.add_paragraph("b")
    for paragraph in first.paragraphs:
        number_paragraph(paragraph, 90)
    table.cell(0, 1).text = "Is data encrypted?"
    part = _part(load_document_blocks(_bytes(doc)), "Table 1")
    assert part.blocks[0].cells == {"A": "1. a\n2. b", "B": "Is data encrypted?"}


def test_sheet_and_row_limits_cut_the_document(monkeypatch):
    monkeypatch.setattr("plugins.questionnaire_plugin.core.extraction.docx.MAX_SHEETS", 2)
    monkeypatch.setattr("plugins.questionnaire_plugin.core.extraction.docx.MAX_ROWS_PER_SHEET", 3)
    doc = Document()
    for index in range(5):
        doc.add_paragraph(f"line {index}")
    for _ in range(3):
        table = doc.add_table(rows=5, cols=1)
        for row in table.rows:
            row.cells[0].text = "cell"
    parts = load_document_blocks(_bytes(doc))
    assert [p.sheet for p in parts] == ["Text", "Table 1", "Table 2"]
    assert [b.row for b in _part(parts, "Text").blocks] == [1, 2, 3]
    assert [b.row for b in _part(parts, "Table 1").blocks] == [1, 2, 3]
