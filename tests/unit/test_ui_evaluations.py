"""The decisions of the Evaluation page, run in node: the gold file mapping form, the score tables, the compare
rows and the wait for an evaluation that outlived the gateway. The UI has no JavaScript test runner, so each
decision lives in the pure module lib/evaluations.js and a driver prints the answers."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from plugins.questionnaire_plugin.core.evaluation.gold import DEFAULT_MAPPING

DRIVER = Path(__file__).with_name("ui_logic_driver.mjs")
HELPERS = Path(__file__).resolve().parents[2] / "static" / "ui" / "template" / "src" / "lib" / "evaluations.js"
RANGE = "The header row is a whole number from 1 to 50."


@pytest.fixture(scope="module")
def answers():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not part of this deployment")
    assert HELPERS.exists(), "the evaluation helpers are missing"
    done = subprocess.run([node, str(DRIVER)], capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.fixture(scope="module")
def evaluations(answers):
    return answers["evaluations"]


def test_hash_routes_open_an_evaluation_or_the_compare_view_and_fall_back_to_the_list(answers):
    routes = answers["configs"]["routes"][19:]
    assert routes[0] == {"name": "evaluations"}
    assert routes[1] == {"name": "evaluations", "view": "evaluation", "id": "5"}
    assert routes[4] == {"name": "evaluations", "view": "compare", "a": "3", "b": "4"}
    # a bad id, a missing id or no query goes to the list
    assert routes[2] == routes[3] == routes[5] == routes[6] == routes[7] == routes[8] == {"name": "evaluations"}


def test_the_mapping_carries_upper_case_letters_and_trimmed_unique_cell_texts(evaluations):
    assert evaluations["mapping"] == {
        "sheets": "all", "header_row": 1, "separator": ";;", "not_found_values": ["Not Found", "not found"], "gap_values": ["n/a"],
        "number": "D", "question": "E", "answer": "G", "documents": "H", "locations": "I",
    }


def test_the_empty_form_maps_like_the_server_default_mapping(evaluations):
    assert evaluations["mappingDefault"] == DEFAULT_MAPPING


def test_a_picked_sheet_list_and_a_blank_optional_column_reach_the_mapping(evaluations):
    picked = evaluations["mappingPicked"]
    assert picked["sheets"] == ["Legal", "Tech"] and picked["header_row"] == 3 and picked["group"] == "B"
    assert "documents" not in picked
    assert evaluations["mappingNoText"]["not_found_values"] == evaluations["mappingNoText"]["gap_values"] == []


def test_a_clean_form_has_no_problem_and_an_empty_form_names_each_missing_part(evaluations):
    problems = evaluations["problems"]
    assert problems["clean"] == []
    assert problems["empty"] == ["Give the gold set a name.", "Pick the column of question number.",
                                 "Pick the column of question.", "Pick the column of approved answer."]
    assert problems["noName"] == ["Give the gold set a name."]
    assert problems["longName"][0] == [] and problems["longName"][1] == ["The name is at most 255 characters."]


def test_the_header_row_is_a_whole_number_from_1_to_50(evaluations):
    # 0, 1, 50, 51, blank, a fraction, text, negative
    assert [bool(found) for found in evaluations["problems"]["headerRows"]] == [True, False, False, True, True, True, True, True]
    assert evaluations["problems"]["headerRows"][0] == [RANGE]


def test_a_column_is_one_to_three_ascii_letters_up_to_xfd(evaluations):
    # A, XFD and a padded lower case letter pass; XFE, AB1, 1 and a letter with an accent do not
    assert [bool(found) for found in evaluations["problems"]["columns"]] == [False, False, True, True, True, True, False]
    assert evaluations["columnLetters"] == [True, True, True, False, False, False, False, False, False]


def test_two_items_cannot_share_a_column_even_when_the_case_differs(evaluations):
    assert evaluations["problems"]["duplicateColumn"] == ["Each item needs its own column."]
    assert evaluations["problems"]["sameLettersOtherCase"] == ["Each item needs its own column."]


def test_the_sheet_separator_and_cell_text_limits_match_the_server(evaluations):
    problems = evaluations["problems"]
    assert problems["pickNothing"] == ["Pick at least one sheet."]
    assert [bool(found) for found in problems["separators"]] == [True, False, False, True]
    assert problems["bothLists"] == ['A text cannot be both "not found" and a gap.']
    # 20 lines and 100 characters pass, one more does not
    assert [bool(found) for found in problems["manyValues"]] == [False, True]
    assert [bool(found) for found in problems["longValue"]] == [False, True]


def test_the_preview_lists_column_letters_in_sheet_order(evaluations):
    assert evaluations["preview"] == ["A", "B", "AA"]
    assert evaluations["previewNone"] == [[], []]


def test_a_missing_metric_reads_n_a_and_a_zero_stays_a_zero(evaluations):
    assert evaluations["metrics"] == ["50.0%", "0.0%", "3", "n/a", "n/a", "n/a"]
    assert evaluations["changes"] == ["+5.0 points", "-1.2 points", "+0.0 points", "+2", "-3", "n/a"]


def test_the_grades_are_correct_partly_correct_and_wrong_or_absent_without_a_judge(evaluations):
    judged, bare, none_judged, nothing = evaluations["grades"]
    assert [row["grade"] for row in judged] == ["Correct", "Partly correct", "Wrong"]
    assert [row["count"] for row in judged] == [5, 2, 1] and judged[0]["rate"] == "62.5%"
    assert bare[0]["rate"] == "n/a" and bare[0]["count"] == 0
    assert none_judged is None and nothing is None


def test_gaps_and_intended_not_found_are_two_separate_counts(evaluations):
    assert evaluations["gapCounts"] == [
        {"gaps": 3, "gapsAnswered": 1, "intendedNotFound": 2},
        {"gaps": 0, "gapsAnswered": 0, "intendedNotFound": 0},
        {"gaps": 0, "gapsAnswered": 0, "intendedNotFound": 4},
    ]
    rows = evaluations["scoreRows"]
    assert [row["label"] for row in rows][:3] == ["Coverage", "Reference accuracy", "Flag rate"]
    assert {row["label"]: row["value"] for row in rows}["Not-found agreement"] == "n/a"
    assert evaluations["scoreRowsNone"] == [[], []]


def test_only_two_different_evaluations_of_one_gold_set_can_be_compared(evaluations):
    ok, other_set, same, none_a, none_b = evaluations["compareProblems"]
    assert ok is None and other_set.startswith("Pick two evaluations of the same gold set")
    assert same == "Pick two different evaluations." and none_a == none_b == "Pick two evaluations."


def test_compare_rows_show_each_change_and_its_direction(evaluations):
    rows = {row["key"]: row for row in evaluations["compareRows"]}
    assert rows["coverage"]["change"] == "+25.0 points" and rows["coverage"]["direction"] == "up"
    assert rows["flag_rate"]["direction"] == "down"
    assert rows["gold_gaps"]["change"] == "+0" and rows["gold_gaps"]["direction"] == "same"
    # a metric one side lacks is not a change
    assert rows["error_rate"]["a"] == "n/a" and rows["error_rate"]["change"] == "n/a" and rows["error_rate"]["direction"] == "same"
    assert evaluations["compareRowsNone"] == [[], []]


def test_changed_questions_show_the_outcome_and_the_grade_when_there_is_one(evaluations):
    questions = evaluations["questions"]
    assert [row["id"] for row in questions["rows"]] == ["Legal/1.1", "/2", "X/3", "Y/4"]
    assert (questions["rows"][0]["a"], questions["rows"][0]["b"]) == ("Wrong (Wrong)", "Fine (Correct)")
    assert (questions["rows"][1]["a"], questions["rows"][1]["b"]) == ("Fine", "Not found, gold has an answer")
    # the same grade on both sides still reads as two different outcomes
    assert (questions["rows"][3]["a"], questions["rows"][3]["b"]) == ("Fine (Correct)", "Reference missed (Correct)")
    # an outcome the page does not know shows as it came, and a missing one as n/a
    assert (questions["rows"][2]["a"], questions["rows"][2]["b"]) == ("strange", "n/a")
    assert questions["summary"] == "Better 2, worse 1, same 5; only in the first 0, only in the second 3"
    assert evaluations["questionsNone"][0] == evaluations["questionsNone"][1] == {"rows": [], "summary": "Better 0, worse 0, same 0"}


def test_worst_questions_show_the_outcome_label_and_the_grade_or_n_a(evaluations):
    rows, empty, old_version, none, wrong_type = evaluations["worst"]
    assert [(row["id"], row["outcome"], row["grade"]) for row in rows] == [
        ("Legal/1.1", "Wrong", "Wrong"), ("/2", "Reference missed", "n/a"), ("X/3", "strange", "n/a")]
    # a list that is empty, missing (version 1 scores), null or not a list shows no row
    assert empty == old_version == none == wrong_type == []


def test_unscored_groups_show_each_name_with_its_question_count(evaluations):
    rows, empty, old_version, none = evaluations["unscored"]
    assert rows == [{"group": "Site", "questions": 3}, {"group": "(no group)", "questions": 1}, {"group": "Z", "questions": 0}]
    assert empty == old_version == none == []


def test_the_wait_ends_on_a_new_id_of_the_same_gold_set_and_run_or_after_ten_minutes(evaluations):
    wait = evaluations["wait"]
    assert wait["newest"] == [7, 0, 0]
    # a higher id appears; the same id, another gold set or another run does not count; an empty list before Start is id 0
    assert wait["appeared"] == [True, False, False, False, True]
    # keep waiting until the limit is reached (the start, one millisecond before the limit, at the limit)
    assert wait["keepWaiting"] == [True, True, False]
    assert wait["limits"] == [5000, 600000]


def test_the_review_sample_size_is_a_whole_number_from_0_to_200(evaluations):
    problems = evaluations["sampleSize"]
    assert problems[:4] == [None] * 4
    assert all(problems[4:]) and len(problems) == 10
