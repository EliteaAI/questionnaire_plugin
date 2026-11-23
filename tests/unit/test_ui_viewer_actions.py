"""The run pages keep their create and build actions behind the editor check.

The UI has no JavaScript test runner, so this reads the source of the pages."""

import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "static" / "ui" / "template" / "src"


def ui_source(relative):
    path = SRC / relative
    if not path.exists():
        pytest.skip("UI source is not part of this deployment")
    return path.read_text(encoding="utf-8")


def empty_state_source():
    source = ui_source("pages/RunsPage.jsx")
    start = source.index("function EmptyState(")
    return source[start:source.index("\nexport default function RunsPage", start)]


def test_viewer_sees_a_note_instead_of_the_excel_build_button():
    source = ui_source("pages/RunPage.jsx")
    assert "No Excel export yet. An editor can build it." in source
    branch = re.search(r"else if \(me\.can_edit\) \{(.*?)\n  \}", source, re.DOTALL)
    assert branch, "the build button is not behind can_edit"
    assert "onClick={exportExcel}" in branch.group(1)
    assert source.count("onClick={exportExcel}") == 1


def test_viewer_downloads_the_newest_export_of_any_run_state():
    source = ui_source("pages/RunPage.jsx")
    assert "run.status === 'finished' || !me.can_edit ? latestExport(run.exports) : null" in source


def test_partial_excel_button_is_for_editors_only():
    source = ui_source("components/ProgressCard.jsx")
    assert re.search(r"\{canEdit && total > 0 && \(\s*<Button.*?onClick=\{onExport\}", source, re.DOTALL)


@pytest.mark.parametrize("action", ["<NewRunButton />", "Add a source"])
def test_empty_runs_page_shows_create_actions_to_editors_only(action):
    body = empty_state_source()
    guarded = re.search(r"\{canEdit && \(.*?\n\s*\)\}", body, re.DOTALL)
    assert guarded, "the create actions are not behind canEdit"
    assert action in guarded.group(0)
    assert action not in body.replace(guarded.group(0), "")
