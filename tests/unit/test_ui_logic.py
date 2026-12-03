"""The pure helpers of the Sources page, run in node: token expiry, page clamp and the gateway-timeout rule.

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
