"""The run pages keep their create and build actions behind the editor check.

The UI has no JavaScript test runner, so most checks here read the source of the pages. The status lists are
imported and checked in node."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from plugins.questionnaire_plugin.tests.unit.test_ui_review import build_bundle
from plugins.questionnaire_plugin.tests.unit.test_ui_sources_page import (
    PAGES_ENTRIES,
    PAGES_WORLD,
)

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


def test_excel_build_button_is_for_editors_only():
    source = ui_source("pages/RunPage.jsx")
    branch = re.search(r"\} else if \(me\.can_edit\) \{(.*?)\n  \} else", source, re.DOTALL)
    assert branch, "the build button is not behind can_edit"
    assert "onClick={exportExcel}" in branch.group(1)
    assert source.count("onClick={exportExcel}") == 1


def test_viewer_downloads_a_stored_export_or_the_workbook_built_on_the_fly():
    source = ui_source("pages/RunPage.jsx")
    assert "const viewerHref = storedHref || (hasQuestions ? apiDownloadUrl(`/runs/${id}/workbook`) : null)" in source
    viewer = re.search(r"else if \(viewerHref\) \{(.*?)\n  \} else", source, re.DOTALL)
    assert viewer and "href={viewerHref}" in viewer.group(1) and "onClick" not in viewer.group(1)
    assert "partialHref={viewerHref}" in source


def test_partial_excel_is_a_button_for_editors_and_a_link_for_viewers():
    source = ui_source("components/ProgressCard.jsx")
    assert re.search(r"\{canEdit && total > 0 && \(\s*<Button.*?onClick=\{onExport\}", source, re.DOTALL)
    assert re.search(r"\{!canEdit && partialHref && \(\s*<Button[^>]*href=\{partialHref\}", source, re.DOTALL)


@pytest.mark.parametrize("status", ["review_pending", "waiting_user"])
def test_a_run_that_waits_for_the_user_is_settled_and_not_live(status):
    node = shutil.which("node")
    if not node or not (SRC / "lib").is_dir():
        pytest.skip("node or the UI source is missing")
    script = (f"import {{ LIVE_STATUSES, SETTLED_STATUSES }} from '{(SRC / 'lib' / 'runs.js').as_uri()}';"
              f"console.log(SETTLED_STATUSES.includes('{status}'), LIVE_STATUSES.includes('{status}'))")
    done = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60,
                          check=False)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["true", "false"]


def test_clone_button_is_for_editors_on_settled_runs_and_shows_the_source_run():
    source = ui_source("pages/RunPage.jsx")
    runs = ui_source("lib/runs.js")
    assert "export const CLONABLE_STATUSES = ['finished', 'failed', 'cancelled', 'review_pending']" in runs
    button = re.search(r"\{me\.can_edit && CLONABLE_STATUSES\.includes\(run\.status\) && \((.*?)\n        \)\}", source, re.DOTALL)
    assert button, "the clone button is not behind can_edit and the settled statuses"
    assert "onClick={() => cloneRun(false)}" in button.group(1) and ">Clone run<" in button.group(1)
    assert source.count(">Clone run<") == 1
    assert "apiPost(`/runs/${id}/clone`, review ? { review_questions: true } : undefined)" in source
    assert "window.location.hash = `runs/${copy.id}`" in source
    link = re.search(r"\{run\.relation === 'clone' && run\.parent_run_id && \((.*?)\)\}", source, re.DOTALL)
    assert link and "href={`#runs/${run.parent_run_id}`}" in link.group(1) and "Cloned from #{run.parent_run_id}" in link.group(1)


def test_clone_and_review_button_posts_the_review_flag_for_editors_on_settled_runs():
    source = ui_source("pages/RunPage.jsx")
    button = re.search(r"\{me\.can_edit && CLONABLE_STATUSES\.includes\(run\.status\) && \((.*?)\n        \)\}", source, re.DOTALL)
    assert button, "the clone buttons are not behind can_edit and the settled statuses"
    review = re.search(r"<Button [^\n]*onClick=\{\(\) => cloneRun\(true\)\}>Clone and review questions</Button>", button.group(1))
    assert review and "disabled={busy}" in review.group(0)
    assert source.count("Clone and review questions") == 1 and "async function cloneRun(review)" in source


def test_a_draft_with_files_has_a_start_run_button_for_editors_only():
    source = ui_source("pages/RunPage.jsx")
    draft = re.search(r"\{run\.status === 'draft' && \((.*?)\n        \)\}", source, re.DOTALL)
    assert draft, "no notice for a draft run"
    assert re.search(r"action=\{me\.can_edit \? \(.*?\{run\.files_count > 0 && <Button[^>]*onClick=\{\(\) => act\('start'\)\}>"
                     r"Start run</Button>\}.*?\) : null\}", draft.group(1), re.DOTALL)
    assert "Files are still being added." in draft.group(1) and source.count("Start run") == 1


def test_runs_list_shows_the_queue_position():
    assert "run.queue_position" in ui_source("pages/RunsPage.jsx")


def test_placeholder_page_has_a_fallback_for_an_unknown_page():
    source = ui_source("pages/PlaceholderPage.jsx")
    assert "PAGES[page] ??" in source and "RESTRICTED[page] ??" in source
    assert "RESTRICTED[page]." not in source and "PAGES[page];" not in source


def test_contexts_page_write_buttons_are_for_editors_only():
    source = ui_source("pages/ContextsPage.jsx")
    assert "action={me.can_edit && !editing ?" in source
    actions = re.search(r"\{me\.can_edit \? \(\s*<>(.*?)</>\s*\) : \(", source, re.DOTALL)
    assert actions, "the row actions are not behind can_edit"
    for button in ("edit(context.id)", "copy(context.id)"):
        assert button in actions.group(1)
    assert "{me.is_admin && <Button" in actions.group(1) and "remove(context, false)" in actions.group(1)
    assert source.count("apiPut(") == 1 and source.count("apiDelete(") == 1


def test_contexts_page_viewer_reads_the_text_in_a_form_without_save():
    source = ui_source("pages/ContextsPage.jsx")
    assert "readOnly={!me.can_edit}" in source
    assert re.search(r"\) : \(\s*<Button[^>]*onClick=\{\(\) => edit\(context\.id\)\}>View</Button>", source)
    assert "{!readOnly && <Button type=\"submit\"" in source
    assert "'Owner'" in source and "context.owner_user_id" in source


@pytest.fixture(scope="module")
def pages(tmp_path_factory):
    return build_bundle(tmp_path_factory, PAGES_ENTRIES, PAGES_WORLD)


def test_delete_warning_is_one_shared_dialog_with_focus_on_keep(pages):
    seen = pages("""
queue.push(refuse([BANK, RETAIL]))
await mount(ContextsPage, { me: admin })
await buttons('Delete')[0].props.onClick()
await settle()
const contexts = dialog()
await buttons('Delete anyway')[0].props.onClick()
await settle()
const closed = dialog()
queue.push(refuse([BANK]))
await buttons('Delete')[0].props.onClick()
await settle()
await buttons('Keep')[0].props.onClick()
await settle()
const kept = dialog()
queue.push(refuse([BANK]))
await mount(SourcesPage, { me: admin })
await buttons('Delete')[0].props.onClick({ stopPropagation: () => {} })
await settle()
out({ contexts, closed, kept, sources: dialog(), deletes: deletes() })
""")
    assert seen["contexts"] == {
        "title": "Delete context?",
        "text": ("Bank rules is used by Bank, Retail. Those configs keep the name of the deleted context, and a run "
                 "that starts with it is refused until the config is fixed."),
        "focused": ["Keep"],
    }
    assert seen["closed"] is None and seen["kept"] is None
    assert seen["sources"]["title"] == "Delete source?" and seen["sources"]["focused"] == ["Keep"]
    assert seen["deletes"][:2] == ["/contexts/5", "/contexts/5?confirm=true"]


@pytest.mark.parametrize("action", ["<NewRunButton />", "Add a source"])
def test_empty_runs_page_shows_create_actions_to_editors_only(action):
    body = empty_state_source()
    guarded = re.search(r"\{canEdit && \(.*?\n\s*\)\}", body, re.DOTALL)
    assert guarded, "the create actions are not behind canEdit"
    assert action in guarded.group(0)
    assert action not in body.replace(guarded.group(0), "")
