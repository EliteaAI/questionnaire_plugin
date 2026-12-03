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


def test_a_new_name_or_description_alone_is_a_rename_that_says_no_version_was_made(configs):
    requests = configs["saveRequests"]
    notice = "Name and description saved. No new version was made."
    assert requests["text"] == notice
    # only the changed field is sent, so the other one keeps what another user saved meanwhile
    assert requests["renameName"] == {"renameOnly": True, "body": {"name": "Bänk 日本"}, "notice": notice}
    assert requests["renameDescription"]["body"] == {"description": "New text"}
    # a blank description clears it
    assert requests["clearDescription"]["body"] == {"description": None}
    # the message never names a version, and the body has no version field and no base_version
    for key, fields in (("renameName", {"name"}), ("renameDescription", {"description"}), ("clearDescription", {"description"})):
        assert requests[key]["renameOnly"] is True and requests[key]["notice"] == notice
        assert set(requests[key]["body"]) == fields
        assert "version" not in requests[key]["notice"].replace("No new version", "")


def test_a_rename_of_a_config_with_no_version_does_not_start_version_one(configs):
    requests = configs["saveRequests"]
    assert requests["renameNoVersion"] == {
        "renameOnly": True, "body": {"name": "Still empty"}, "notice": requests["text"]}
    # a save with no change at all is still a new version, with the base version the form was loaded from
    assert requests["noChangeNoVersion"]["renameOnly"] is False
    assert requests["noChangeNoVersion"]["body"]["base_version"] == 0 and "name" not in requests["noChangeNoVersion"]["body"]


def test_any_other_change_makes_a_version_and_a_new_name_rides_along(configs):
    requests = configs["saveRequests"]
    for key in ("renameAndGuidance", "renameAndNote", "renameAndReferences", "deletedContext"):
        request = requests[key]
        assert request["renameOnly"] is False and request["notice"] is None, key
        # the new name rides along; the description was not changed, so it is not sent
        assert request["body"]["base_version"] == 2 and request["body"]["name"] == "Other" and "description" not in request["body"], key
    assert requests["renameAndGuidance"]["body"]["guidance"] == "Be short"
    assert requests["renameAndNote"]["body"]["change_note"] == "why"
    assert requests["renameAndReferences"]["body"]["answer_settings"]["max_references"] == 5
    # no name or description change: the body is the plain version body, as before
    for key in ("guidanceOnly", "noChange", "spacesOnly"):
        assert requests[key]["renameOnly"] is False and requests[key]["notice"] is None, key
        assert "name" not in requests[key]["body"] and "description" not in requests[key]["body"], key
        assert requests[key]["body"]["base_version"] == 2
    assert requests["guidanceOnly"]["body"]["guidance"] == "Be short"


def test_no_request_gives_no_notice(configs):
    assert configs["saveRequests"]["noNotice"] == [None, None]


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
    # a rename must keep a name too: a blank or spaces-only name is refused on a save as on a create
    assert problems["noNameOnSave"] == problems["spacesName"] == ["Give the config a name."]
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


def test_a_group_with_contexts_and_no_name_is_refused_with_its_position_and_an_empty_one_is_not(configs):
    problems = configs["problems"]
    assert problems["unnamedGroupWithContexts"] == ["Group 2 has contexts but no name. Give the group a name or remove its contexts."]
    assert problems["unnamedEmptyGroup"] == []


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


def test_compare_rows_show_a_context_saved_at_another_version_as_updated(configs):
    row = configs["compare"][7]
    assert row["updated"] == ["Law"] and row["added"] == row["removed"] == []
    assert row["reordered"] is False
    assert configs["compare"][6]["updated"] == []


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


def test_a_refused_create_reloads_the_config_only_when_the_config_fixes_the_sources(configs):
    refused, no_config, server_error, no_text, no_error = configs["createFailure"]
    hint = "The config may have changed since you opened this page. Check its sources and press Create again."
    assert refused == {"reload": True, "message": f"unknown sources: [7] {hint}"}
    # a 400 with no config that fixes the sources, and a 500, keep the server text and do not reload
    assert no_config == {"reload": False, "message": "unknown sources: [7]"}
    assert server_error == {"reload": False, "message": "Server error"}
    # a 400 with no text still gives the hint; a missing error gives no reload
    assert no_text == {"reload": True, "message": hint}
    assert no_error == {"reload": False, "message": ""}


def test_a_run_from_a_config_sends_the_config_sources_and_drops_picker_leftovers(configs):
    with_config, without, empty_config = configs["runBody"]
    # the picked source 1 and the blank extra text do not reach the server; the config sources do
    assert with_config == {"name": "Q1", "source_ids": [7], "config_id": 4}
    assert without == {"name": "Q2", "source_ids": [1, 2], "extra_context": "bank"}
    assert empty_config == {"name": "Q3", "source_ids": [2], "config_id": 5}
