"""The column mapping of the gold loader: any workbook layout loads when its columns are named."""

import io

import openpyxl
import pytest
from plugins.questionnaire_plugin.core.db.models import GoldQuestion
from plugins.questionnaire_plugin.core.evaluation import gold as gold_module
from plugins.questionnaire_plugin.core.evaluation.gold import (
    DEFAULT_MAPPING,
    GoldError,
    load_gold_set,
    parse_gold_workbook,
    parse_references,
    preview_workbook,
    validate_mapping,
)

P1 = 1


def workbook_bytes(build) -> bytes:
    wb = openpyxl.Workbook()
    build(wb)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def layout_header_row_three(wb):
    """One sheet, two title rows, columns A to F; F names the group."""
    sheet = wb.active
    sheet.title = "Answers"
    sheet.append(["Reviewed answers"])
    sheet.append([])
    sheet.append(["No", "Question", "Answer", "Files", "Where", "Area"])
    sheet.append(["Q-1", "Is the handbook reviewed?", "Yes, every year.", "Doc_A.pdf ;; Doc_B.pdf",
                  "page 3-5 ;; Section 4.5.2", "Security"])
    sheet.append(["Q-2", "Wird täglich gesichert? 日本語", "Ja.", "Backup.pdf", "p. 7", "Operations"])
    sheet.append(["Q-3", "Is there a weekend helpdesk?", "N/A", None, None, "Operations"])
    sheet.append(["Q-4", "Is the area covered?", "Not found", None, None, None])
    sheet.append(["Q-5", "Is it signed?", None, None, None, "Operations"])


HEADER_ROW_THREE = {
    "sheets": "all", "header_row": 3, "number": "A", "question": "B", "answer": "C", "documents": "D",
    "locations": "E", "group": "F", "not_found_values": ["not found"], "gap_values": ["n/a"],
}


def layout_pipes_all_sheets(wb):
    """Every sheet is a group, no locations column, references separated by a pipe."""
    first = wb.active
    first.title = "Office"
    first.append(["id", "text", "reply", "evidence"])
    first.append(["1", "Question one?", "Answer one", "A.pdf|B.pdf"])
    second = wb.create_sheet("Site")
    second.append(["id", "text", "reply", "evidence"])
    second.append(["1", "Question two?", "Answer two", "C.pdf"])
    second.append(["2", "Question three?", "-", None])


PIPES = {"number": "A", "question": "B", "answer": "C", "documents": "D", "separator": "|",
         "not_found_values": [], "gap_values": ["-"]}


def test_a_workbook_with_a_header_row_three_and_a_group_column_loads_with_its_mapping():
    rows = parse_gold_workbook(workbook_bytes(layout_header_row_three), HEADER_ROW_THREE)
    assert [(r.group, r.client_number, r.text) for r in rows] == [
        ("Security", "Q-1", "Is the handbook reviewed?"), ("Operations", "Q-2", "Wird täglich gesichert? 日本語"),
        ("Operations", "Q-3", "Is there a weekend helpdesk?"), ("Answers", "Q-4", "Is the area covered?"),
        ("Operations", "Q-5", "Is it signed?")]
    first, second, gap_text, intended, empty = rows
    assert first.acceptable_references == [
        {"name": "Doc_A.pdf", "pages": [3, 4, 5], "sections": []},
        {"name": "Doc_B.pdf", "pages": [], "sections": ["4.5.2"]}]
    assert second.approved_answer == "Ja." and second.acceptable_references[0]["pages"] == [7]
    # a gap text and an empty cell both store no answer; an intended "not found" stores the marker
    assert gap_text.approved_answer is None and empty.approved_answer is None
    assert intended.approved_answer == "no_info_found" and intended.is_no_info


def test_a_layout_with_every_sheet_a_pipe_separator_and_no_locations_column_loads():
    rows = parse_gold_workbook(workbook_bytes(layout_pipes_all_sheets), PIPES)
    assert [(r.group, r.client_number) for r in rows] == [("Office", "1"), ("Site", "1"), ("Site", "2")]
    assert [ref["name"] for ref in rows[0].acceptable_references] == ["A.pdf", "B.pdf"]
    assert rows[0].acceptable_references[0] == {"name": "A.pdf", "pages": [], "sections": []}
    assert rows[2].approved_answer is None and rows[2].acceptable_references == []


def test_the_default_mapping_reads_the_original_layout_and_a_missing_mapping_means_the_default():
    def build(wb):
        wb.active.title = "Instructions"
        sheet = wb.create_sheet("Vendor")
        sheet.append([None] * 9)
        sheet.append(["r", "b", "1", "K1", "Q1?", "x", "no_info_found", None, None])
        sheet.append(["r", "b", "2", "K2", "Q2?", "x", "Not Found ", None, None])
        sheet.append(["r", "b", "3", "K3", "Q3?", "x", "Real answer", "D.pdf", "page 2"])
    data = workbook_bytes(build)
    assert parse_gold_workbook(data) == parse_gold_workbook(data, DEFAULT_MAPPING)
    gap, intended, answered = parse_gold_workbook(data)
    assert gap.approved_answer is None and not gap.is_no_info
    assert intended.approved_answer == "no_info_found" and intended.is_no_info
    assert answered.approved_answer == "Real answer"


def test_a_sheet_list_reads_only_the_named_sheets():
    mapping = {**PIPES, "sheets": ["Site"]}
    rows = parse_gold_workbook(workbook_bytes(layout_pipes_all_sheets), mapping)
    assert [r.group for r in rows] == ["Site", "Site"]
    assert parse_gold_workbook(workbook_bytes(layout_pipes_all_sheets), {**PIPES, "sheets": ["Nope"]}) == []


def test_the_default_mapping_is_not_changed_by_a_load():
    before = {key: (list(value) if isinstance(value, list) else value) for key, value in DEFAULT_MAPPING.items()}
    validated = validate_mapping(None)
    validated["gap_values"].append("changed")
    assert DEFAULT_MAPPING == before


@pytest.mark.parametrize("mapping, message", [
    ({**PIPES, "extra": "A"}, "unknown key"),
    (["A"], "JSON object"),
    ({**PIPES, "question": "1"}, "a column is a letter"),
    ({**PIPES, "question": ["B"]}, "a column is a letter"),
    ({**PIPES, "question": "ABCD"}, "a column is a letter"),
    ({**PIPES, "question": "XFE"}, "a column is a letter"),
    ({**PIPES, "question": "A"}, "its own column"),
    ({k: v for k, v in PIPES.items() if k != "answer"}, "needs the number, question and answer"),
    ({**PIPES, "not_found_values": ["Same"], "gap_values": [" same "]}, "both not found and a gap"),
    ({**PIPES, "gap_values": [f"v{i}" for i in range(21)]}, "at most 20 texts"),
    ({**PIPES, "gap_values": ["x" * 101]}, "at most 20 texts"),
    ({**PIPES, "gap_values": [""]}, "at most 20 texts"),
    ({**PIPES, "gap_values": "n/a"}, "at most 20 texts"),
    ({**PIPES, "header_row": 0}, "header_row is a whole number"),
    ({**PIPES, "header_row": 51}, "header_row is a whole number"),
    ({**PIPES, "header_row": True}, "header_row is a whole number"),
    ({**PIPES, "header_row": "3"}, "header_row is a whole number"),
    ({**PIPES, "sheets": "some"}, "sheets is all"),
    ({**PIPES, "sheets": [str(i) for i in range(51)]}, "sheets is all"),
    ({**PIPES, "sheets": [3]}, "sheets is all"),
    ({**PIPES, "separator": ""}, "separator is 1 to 5"),
    ({**PIPES, "separator": "123456"}, "separator is 1 to 5"),
])
def test_the_validator_refuses_a_bad_mapping_with_a_fixed_text(mapping, message):
    with pytest.raises(GoldError, match=message):
        validate_mapping(mapping)


def test_the_validator_accepts_the_limits_and_keeps_letters_in_upper_case():
    mapping = {**PIPES, "question": "b", "header_row": 50, "sheets": [f"s{i}" for i in range(50)], "separator": "12345",
               "gap_values": [f"v{i}" for i in range(20)], "not_found_values": ["x" * 100]}
    checked = validate_mapping(mapping)
    assert checked["question"] == "B" and checked["header_row"] == 50 and len(checked["sheets"]) == 50
    assert validate_mapping({**PIPES, "question": "xfd", "answer": "AA"})["question"] == "XFD"


def test_a_number_column_that_holds_sentences_refuses_the_load():
    def build(wb):
        sheet = wb.active
        sheet.append(["n", "q", "a"])
        for index in range(4):
            sheet.append([f"This cell is a long sentence {index}", f"Question {index}?", "Answer"])
        sheet.append(["Q-9", "Question nine?", "Answer"])
    with pytest.raises(GoldError, match="the number column does not hold question numbers"):
        parse_gold_workbook(workbook_bytes(build), {"number": "A", "question": "B", "answer": "C", "sheets": "all"})


def test_a_number_of_eighty_characters_leaves_its_row_unnumbered_and_sixty_four_stays():
    def build(wb):
        sheet = wb.active
        sheet.append(["n", "q", "a"])
        sheet.append(["Q-1", "One?", "A"])
        sheet.append(["N" * 80, "Two?", "A"])
        sheet.append(["N" * 64, "Three?", "A"])
    rows = parse_gold_workbook(workbook_bytes(build), {"number": "A", "question": "B", "answer": "C", "sheets": "all"})
    assert [r.client_number for r in rows] == ["Q-1", None, "N" * 64]


def test_a_row_cap_one_over_refuses_the_load(monkeypatch):
    def build(wb):
        sheet = wb.active
        sheet.append(["n", "q", "a"])
        for index in range(3):
            sheet.append([f"Q-{index}", "Question?", "A"])
    mapping = {"number": "A", "question": "B", "answer": "C", "sheets": "all"}
    monkeypatch.setattr(gold_module, "MAX_ROWS", 3)
    assert len(parse_gold_workbook(workbook_bytes(build), mapping)) == 3
    monkeypatch.setattr(gold_module, "MAX_ROWS", 2)
    with pytest.raises(GoldError, match="more than 2 questions"):
        parse_gold_workbook(workbook_bytes(build), mapping)


def test_references_split_on_the_separator_of_the_mapping_and_skip_empty_names():
    refs = parse_references("A.pdf | | B.pdf", "page 2 | | 4", separator="|")
    assert refs == [{"name": "A.pdf", "pages": [2], "sections": []}, {"name": "B.pdf", "pages": [4], "sections": []}]
    assert parse_references(None, None) == []


def test_the_preview_shows_ten_rows_by_letter_cut_to_two_hundred_characters():
    def build(wb):
        sheet = wb.active
        sheet.title = "Wide"
        for index in range(12):
            sheet.append([f"row {index + 1}", None, "y" * 300 if index == 0 else "ok"])
        wb.create_sheet("Empty")
    preview = preview_workbook(workbook_bytes(build))
    wide, empty = preview["sheets"]
    assert wide["name"] == "Wide" and len(wide["rows"]) == 10 and empty == {"name": "Empty", "rows": []}
    assert wide["rows"][0] == {"row": 1, "cells": {"A": "row 1", "C": "y" * 200}}
    assert wide["rows"][9]["row"] == 10
    assert [s["name"] for s in preview_workbook(workbook_bytes(build), ["Empty"])["sheets"]] == ["Empty"]


def test_the_preview_stops_at_fifty_sheets():
    def build(wb):
        wb.active.title = "s0"
        for index in range(1, 55):
            wb.create_sheet(f"s{index}")
    assert len(preview_workbook(workbook_bytes(build))["sheets"]) == 50


def test_the_preview_refuses_an_unreadable_file():
    with pytest.raises(GoldError):
        preview_workbook(b"not a workbook")


def test_a_gold_set_with_a_group_column_stores_the_group_per_reference_and_keeps_gap_rows_empty(session_factory):
    with session_factory() as s:
        gold = load_gold_set(s, P1, "Layout", workbook_bytes(layout_header_row_three), mapping=HEADER_ROW_THREE)
        s.commit()
        questions = s.query(GoldQuestion).filter_by(gold_set_id=gold.id).order_by(GoldQuestion.id).all()
        assert [q.client_number for q in questions] == ["Q-1", "Q-2", "Q-3", "Q-4", "Q-5"]
        assert questions[0].acceptable_references[0]["group"] == "Security"
        assert questions[2].acceptable_references == [{"name": None, "pages": [], "sections": [], "group": "Operations"}]
        assert [q.approved_answer for q in questions] == ["Yes, every year.", "Ja.", None, "no_info_found", None]


def test_a_workbook_with_no_question_rows_is_refused_by_the_loader(session_factory):
    with session_factory() as s, pytest.raises(GoldError, match="no question rows found"):
        load_gold_set(s, P1, "Empty", workbook_bytes(layout_pipes_all_sheets), mapping={**PIPES, "sheets": ["Nope"]})
