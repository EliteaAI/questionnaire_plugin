"""The pure helpers of the UI, run in node: token expiry, page clamp and the gateway-timeout rule of the Sources page,
and the summary line, merge rule and edit lock of the question review.

The UI has no JavaScript test runner, so a small driver runs the helper modules and prints their answers."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

DRIVER = Path(__file__).with_name("ui_logic_driver.mjs")
HELPERS = Path(__file__).resolve().parents[2] / "static" / "ui" / "template" / "src" / "lib" / "syncState.js"


@pytest.fixture(scope="module")
def answers():
    node = shutil.which("node")
    if node is None or not HELPERS.exists():
        pytest.skip("node or the UI source is not part of this deployment")
    done = subprocess.run([node, str(DRIVER)], capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_expired_microsoft_tokens_are_not_sent(answers):
    # fresh, no expiry and a text expiry stay; a past expiry and an empty token go; another credential is left alone
    assert answers["tokens"] == ["u1:auth", "u1:none", "u1:text"]
    assert answers["noCredential"] == {}


def test_a_token_is_still_sent_at_the_exact_expiry_time(answers):
    assert answers["atExpiry"] == ["u1:a"]


def test_page_moves_to_the_last_page_when_a_resync_shrinks_the_catalog(answers):
    # 120 rows is 3 pages (last index 2); 101 rows is 3 pages; no rows is page 0; 50 rows is one page; 51 rows is two
    assert answers["clamp"] == [2, 2, 0, 0, 1]


def test_only_a_gateway_timeout_counts_as_a_sync_still_running(answers):
    assert answers["stillRunning"] == [True, True, False, False, False, False]
    assert answers["stillRunningNone"] == [False, False, False]


def test_the_items_note_names_the_range_an_empty_source_and_a_missing_list(answers):
    assert answers["itemsNote"] == [
        "Items 51-100 of 120",
        "Items 1-3 of 3",
        "The source had no items.",
        "No items on this page, 5 in all.",
        "No item list was kept for this sync.",
        "No item list was kept for this sync.",
    ]


def test_continue_is_offered_only_when_a_source_has_an_index_to_answer_from(answers):
    # a failed source with a usable index, and a healthy one; a failed source with no usable index alone; one failed
    # source and one healthy; a failed source with no name or error text; no sources; no run; two failed sources
    # with the same name
    kept, only_stale, mixed, unnamed, empty, no_run, same_name = answers["failedSources"]
    assert kept == {"items": [{"id": "1", "name": "A", "error": "e1", "keepsIndex": True}], "canContinue": True}
    assert only_stale == {"items": [{"id": "1", "name": "A", "error": "e1", "keepsIndex": False}], "canContinue": False}
    assert mixed["items"] == [{"id": "1", "name": "A", "error": "The sync failed.", "keepsIndex": False}]
    assert mixed["canContinue"] is True
    assert unnamed["items"] == [{"id": "1", "name": "Source", "error": "The sync failed.", "keepsIndex": True}]
    assert unnamed["canContinue"] is False       # a reusable source with no index name has nothing to answer from
    assert empty == no_run == {"items": [], "canContinue": False}
    assert [(item["id"], item["name"]) for item in same_name["items"]] == [("4", "Same"), ("7", "Same")]
    assert same_name["canContinue"] is True


def test_config_exclusion_text_round_trips_through_the_editor(answers):
    # lines are trimmed, blank lines and CRLF are dropped, non-ASCII text is kept
    texts = [item["text"] for item in answers["configs"]["exclusions"]["split"]]
    assert texts == ["a", "b", "Ünï — 日本語"]
    assert answers["configs"]["fromConfig"]["exclusionsText"] == "no prices\nno dates"
    assert [item["text"] for item in answers["configs"]["roundTrip"]["exclusions"]] == ["no prices", "no dates"]


def test_config_compare_marks_a_reorder_without_added_or_removed_items(answers):
    reorder = answers["configs"]["compare"][6]
    assert (reorder["added"], reorder["removed"], reorder["reordered"]) == ([], [], True)


def test_a_gateway_error_with_a_json_body_is_a_real_failure(answers):
    # 502 with a body is false; 502 and 504 without a body are true; 504 with a body is false
    assert answers["stillRunningBody"] == [False, True, True, False]


@pytest.mark.parametrize(("case", "line"), [
    ("many", "312 questions in 3 groups, from 2 files. Language: Hungarian."),
    ("one", "1 question in 1 group, from 1 file. Language: English."),
    ("none", "0 questions in 0 groups, from 0 files. Language: –."),
    ("large", "3,400 questions in 12 groups, from 1 file. Language: German."),
])
def test_the_review_summary_counts_questions_groups_and_files(answers, case, line):
    assert answers["summaries"][case] == line


def test_the_review_summary_is_empty_until_it_is_loaded(answers):
    assert answers["summaries"]["notLoaded"] == ["", ""]


@pytest.mark.parametrize(("case", "allowed"), [
    ("excelAcrossGroups", True),
    ("excelAcrossSheets", False),
    ("wordAcrossParts", True),
    ("wordAcrossGroups", False),
    ("wordWithoutGroup", True),
    ("wordOneWithoutGroup", False),
    ("twoExcelFiles", False),
    ("twoWordFiles", False),
    ("lastRowDiffers", False),
    ("upperCaseExcel", True),
    ("upperCaseWord", True),
    ("nonAscii", True),
    ("lastSuffixDecides", True),
    ("otherType", False),
    ("noLocation", False),
    ("laterRowWithoutLocation", False),
])
def test_excel_rows_merge_within_a_sheet_and_word_rows_within_a_group(answers, case, allowed):
    assert answers["merge"][case] is allowed


def test_a_merge_takes_from_two_to_two_hundred_rows(answers):
    merge = answers["merge"]
    assert merge["noRows"] == [False, False, False]
    assert [merge["oneRow"], merge["twoRows"], merge["atCap"], merge["overCap"]] == [False, True, True, False]


@pytest.mark.parametrize(("case", "text"), [
    ("free", ""),
    ("mine", ""),
    ("other", "Zsófia Őri is editing the questions. You can only read them."),
    ("noName", "User 7 is editing the questions. You can only read them."),
    ("emptyName", "User 0 is editing the questions. You can only read them."),
])
def test_the_lock_text_names_only_another_editor(answers, case, text):
    assert answers["lockTexts"][case] == text


def test_there_is_no_lock_text_until_the_lock_is_loaded(answers):
    assert answers["lockTexts"]["notLoaded"] == ["", ""]


@pytest.mark.parametrize(("case", "read_only"), [
    ("holder", False),
    ("otherHolds", True),
    ("notClaimed", True),
    ("lockNotLoaded", True),
    ("viewer", True),
    ("viewerMarkedMine", True),
    ("userNotLoaded", True),
])
def test_only_an_editor_who_holds_the_lock_can_change_the_questions(answers, case, read_only):
    assert answers["readOnly"][case] is read_only
