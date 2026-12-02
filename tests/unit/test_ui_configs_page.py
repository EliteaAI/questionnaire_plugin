"""The decisions of the Configs pages, the version page and the run screens, run in node.

The UI has no JavaScript test runner and no installed components, so each decision lives in the pure
helper module lib/configs.js. A small driver calls it and prints the answers."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

DRIVER = Path(__file__).with_name("ui_logic_driver.mjs")
HELPERS = Path(__file__).resolve().parents[2] / "static" / "ui" / "template" / "src" / "lib" / "configs.js"
TECHNICAL_KEYS = {"model", "prompt", "temperature", "owner_user_id", "id", "project_id"}


@pytest.fixture(scope="module")
def configs():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not part of this deployment")
    assert HELPERS.exists(), "the config helpers are missing"
    done = subprocess.run([node, str(DRIVER)], capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["configs"]


def test_hash_routes_reach_the_config_pages_and_fall_back_to_the_list(configs):
    routes = configs["routes"]
    assert routes[7] == {"name": "configs"}
    assert routes[8] == {"name": "configs", "view": "new"}
    assert routes[9] == {"name": "configs", "view": "config", "id": "7"}
    assert routes[11] == {"name": "configs", "view": "version", "id": "3", "version": "2"}
    # a bad id goes to the list; a version below 1 or not a number, or an unknown tail, opens the config itself
    assert routes[10] == {"name": "configs"}
    assert routes[12] == routes[13] == routes[14] == {"name": "configs", "view": "config", "id": "3"}


def test_hash_routes_keep_the_run_pages_and_the_config_choice(configs):
    routes = configs["routes"]
    assert routes[0] == {"name": "runs"}
    assert routes[1] == {"name": "runs", "view": "new", "configId": None}
    assert routes[2] == {"name": "runs", "view": "new", "configId": "5"}
    # a config id that is not a positive number is dropped, the new-run page still opens
    assert routes[3] == routes[4] == {"name": "runs", "view": "new", "configId": None}
    assert routes[5] == {"name": "runs", "view": "run", "id": "12"}
    assert routes[6] == {"name": "runs"}


def test_unknown_empty_and_missing_hashes_open_the_runs_list(configs):
    routes = configs["routes"]
    assert routes[15] == {"name": "sources"}
    assert routes[16] == routes[17] == routes[18] == {"name": "runs"}


def test_only_editors_get_save_copy_and_start_run(configs):
    # one editor, one viewer, then an empty answer, null and undefined: nothing is allowed without can_edit
    assert configs["actions"][0] == {"save": True, "copy": True, "startRun": True}
    assert configs["actions"][1:] == [{"save": False, "copy": False, "startRun": False}] * 4


def test_exclusions_become_one_text_entry_per_line_and_back(configs):
    exclusions = configs["exclusions"]
    assert exclusions["split"] == [{"kind": "text", "text": text} for text in ("a", "b", "Ünï — 日本語")]
    assert exclusions["empty"] == [[], [], []]
    # an entry without text is dropped from the editor text
    assert exclusions["back"] == "a\nb"
    assert exclusions["none"] == ["", ""]


def test_a_new_config_sends_the_user_fields_and_no_technical_field(configs):
    create = configs["create"]
    assert create == {
        "name": "Bank", "description": None, "sources": [4, 2], "exclusions": [{"kind": "text", "text": "no prices"}],
        "guidance": "Be formal", "overall_context_ids": [7], "group_contexts": [{"group": "Legal", "context_ids": [8, 9]}],
        "answer_settings": {"max_references": 5, "show_suggestions": False},
    }
    assert not TECHNICAL_KEYS & set(create)


def test_a_save_sends_the_version_fields_and_the_base_version_only(configs):
    assert configs["saveKeys"] == [
        "answer_settings", "base_version", "exclusions", "group_contexts", "guidance", "overall_context_ids", "sources",
    ]
    assert configs["save"]["base_version"] == 2
    assert "name" not in configs["save"]
    assert configs["noteKept"] == "typo fix"
    assert "change_note" not in configs["save"]


def test_max_references_is_a_number_from_one_to_ten(configs):
    # '5', 99, 0, -3, 'x', null, 7.4
    assert configs["references"] == [5, 10, 1, 1, 3, 3, 7]
    # no default, empty defaults, a default above the cap, zero, text, a fraction
    assert configs["emptyForm"] == [[3, True], [3, True], [10, False], [1, True], [3, True], [5, True]]


def test_a_saved_config_opens_in_the_editor_and_saves_back_unchanged(configs):
    form = configs["fromConfig"]
    assert form["sources"] == [5, 6]
    assert form["exclusionsText"] == "no prices\nno dates"
    assert form["overallIds"] == [1]
    assert form["groups"] == [{"uid": 0, "group": "Legal", "contextIds": [3]}]
    # a deleted context cannot be sent back: it is dropped from the form and named to the user
    assert form["skippedContexts"] == ["Gone", "a deleted context"]
    assert configs["roundTrip"] == {
        "sources": [5, 6], "exclusions": [{"kind": "text", "text": "no prices"}, {"kind": "text", "text": "no dates"}],
        "guidance": "Be formal", "overall_context_ids": [1], "group_contexts": [{"group": "Legal", "context_ids": [3]}],
        "answer_settings": {"max_references": 4, "show_suggestions": False}, "base_version": 2,
    }


def test_a_config_with_no_version_opens_with_the_defaults(configs):
    form = configs["fromNothing"]
    assert form["maxReferences"] == 5
    assert form["showSuggestions"] is False
    assert form["sources"] == form["overallIds"] == form["groups"] == []
    assert form["exclusionsText"] == form["guidance"] == ""


def test_the_form_names_each_broken_limit_and_accepts_the_limit_itself(configs):
    problems = configs["problems"]
    assert problems["clean"] == []
    assert problems["noName"] == ["Give the config a name."]
    # the name is only needed to create; a save does not send it
    assert problems["noNameOnSave"] == []
    assert problems["elevenSources"] == ["Pick at most 10 sources."]
    assert problems["tenSources"] == []
    assert problems["manyExclusions"] == ["Use at most 200 exclusions, one per line."]
    assert problems["exactExclusions"] == []
    assert problems["longLine"] == ["Each exclusion is at most 2000 characters."]
    assert problems["okLine"] == []
    assert problems["guidance"] == ["Guidance is at most 20000 characters."]
    assert problems["note"] == ["The note is at most 500 characters."]
    assert problems["duplicateGroup"] == ["Each group name appears once."]
    assert problems["tooManyContexts"] == ["Pick at most 20 overall contexts."]


def test_a_max_references_value_that_is_not_a_whole_number_in_range_is_refused_not_changed(configs):
    problems = configs["problems"]
    message = ["Most references is a whole number from 1 to 10."]
    for key in ("blankReferences", "zeroReferences", "elevenReferences", "fractionReferences", "textReferences"):
        assert problems[key] == message
    # the first and the last allowed value
    assert problems["edgeReferences"] == [[], []]


def test_a_new_group_gets_a_key_that_no_other_group_uses(configs):
    first, later = configs["groupAdded"]
    assert first == [{"uid": 0, "group": "", "contextIds": []}]
    assert [group["uid"] for group in later] == [4, 2, 5]


def test_context_names_come_from_every_version_and_survive_missing_data(configs):
    # a missing name reads as a deleted context; an empty entry and null add nothing
    assert configs["contextNames"] == {"11": "Company", "12": "Deleted context", "14": "Law"}


def test_compare_rows_show_names_added_removed_and_a_pure_reorder(configs):
    rows = {row["field"]: row for row in configs["compare"][:6]}
    assert rows["sources"]["added"] == ["Wiki"]
    assert rows["exclusions"]["added"] == ["no prices"]
    assert rows["guidance"]["before"] == "(empty)" and rows["guidance"]["after"] == "Be formal"
    assert rows["overall_context_version_ids"]["added"] == ["Law"]
    assert rows["overall_context_version_ids"]["removed"] == ["Company"]
    # a context version that no loaded version names still shows a readable label
    assert rows["group_contexts"]["added"] == ["Legal: Law, Context #99"]
    assert rows["answer_settings"]["before"] == "Max references default · Show suggestions default"
    assert rows["answer_settings"]["after"] == "Max references 5 · Show suggestions no"
    # the same sources in another order: nothing added or removed, and the row says so
    assert configs["compare"][6]["reordered"] is True
    assert configs["compare"][6]["added"] == configs["compare"][6]["removed"] == []


def test_compare_with_no_changes_or_no_data_gives_no_rows(configs):
    assert configs["compareNone"] == [[], []]


def test_a_run_names_the_config_version_it_used(configs):
    none, finished, draft, no_version, no_name, null_run, empty_run = configs["labels"]
    assert none == {"text": "No config", "href": None}
    assert finished == {"text": "Config: Bank · v3", "href": "#configs/4/versions/3"}
    # a draft can still change: its label says the version is the one at the start
    assert draft == {"text": "Config: Bank · v3 (at start)", "href": "#configs/4/versions/3"}
    # without a version there is no page to link to
    assert no_version == {"text": "Config: Bank", "href": None}
    assert no_name == {"text": "Config: #4 · v2", "href": "#configs/4/versions/2"}
    assert null_run == empty_run == none


def test_a_config_with_sources_fixes_the_run_sources_and_the_picker_is_the_fallback(configs):
    # no config, a config with no version, a config with no sources, a config with sources
    assert configs["runSources"] == [
        {"fromConfig": False, "ids": [1, 2]}, {"fromConfig": False, "ids": [1]},
        {"fromConfig": False, "ids": [3]}, {"fromConfig": True, "ids": [7, 8]},
    ]


def test_a_run_from_a_config_sends_the_config_sources_and_drops_picker_leftovers(configs):
    with_config, without, empty_config = configs["runBody"]
    # the picked source 1 and the blank extra text do not reach the server; the config sources do
    assert with_config == {"name": "Q1", "source_ids": [7], "config_id": 4}
    assert without == {"name": "Q2", "source_ids": [1, 2], "extra_context": "bank"}
    assert empty_config == {"name": "Q3", "source_ids": [2], "config_id": 5}
