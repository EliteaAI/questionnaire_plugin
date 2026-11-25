"""The Word loader: list labels, typed numbers, headings, tables and document order, with no model."""

import io
import zipfile

import pytest
from docx import Document
from docx.enum.style import WD_STYLE_TYPE

from plugins.questionnaire_plugin.core.extraction.docx import load_document_blocks, split_typed_number
from plugins.questionnaire_plugin.core.extraction.xlsx import load_sheet_blocks
from plugins.questionnaire_plugin.core.files import UnsafeWorkbook
from plugins.questionnaire_plugin.tests.fakes import (
    SAMPLE_DOCUMENT_QUESTIONS, add_numbering, number_paragraph, sample_questionnaire_document, sample_questionnaire_workbook,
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
    assert text.skipped_rows == 4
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
    assert sheet.skipped_rows == len(sheet.skipped)
