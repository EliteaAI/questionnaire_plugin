"""The Runs page keeps its create actions behind the editor check.

The UI has no JavaScript test runner, so this reads the source of the page."""

import re
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parents[2] / "static" / "ui" / "template" / "src" / "pages" / "RunsPage.jsx"


def empty_state_source():
    if not PAGE.exists():
        pytest.skip("UI source is not part of this deployment")
    source = PAGE.read_text(encoding="utf-8")
    start = source.index("function EmptyState(")
    return source[start:source.index("\nexport default function RunsPage", start)]


@pytest.mark.parametrize("action", ["<NewRunButton />", "Add a source"])
def test_empty_runs_page_shows_create_actions_to_editors_only(action):
    body = empty_state_source()
    guarded = re.search(r"\{canEdit && \(.*?\n\s*\)\}", body, re.DOTALL)
    assert guarded, "the create actions are not behind canEdit"
    assert action in guarded.group(0)
    assert action not in body.replace(guarded.group(0), "")
