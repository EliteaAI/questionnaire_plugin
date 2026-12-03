"""The Sources page offers the three source types and keeps edits behind the editor check.

The UI has no JavaScript test runner, so this reads the source of the components."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from plugins.questionnaire_plugin.core.sources import service
from plugins.questionnaire_plugin.tests.unit import test_ui_review

SRC = Path(__file__).resolve().parents[2] / "static" / "ui" / "template" / "src"


def ui_source(relative):
    path = SRC / relative
    if not path.exists():
        pytest.skip("UI source is not part of this deployment")
    return path.read_text(encoding="utf-8")


def test_add_card_offers_every_source_type_and_sends_its_settings():
    source = ui_source("components/AddSourceCard.jsx")
    for value in ("uploaded_files", "sharepoint", "other_toolkit"):
        assert f"value: '{value}'" in source
    assert "'/sources/credentials'" in source and "<ToolkitIndexFields" in source
    assert "'/sources/toolkits'" in ui_source("components/ToolkitIndexFields.jsx")
    assert re.search(r"apiPost\('/sources', \{[^}]*settings: settings\(\)", source)


def test_edit_form_has_the_enabled_switch_and_the_toolkit_pickers():
    source = ui_source("components/SourceDetail.jsx")
    assert re.search(r"<Switch checked=\{enabled\}", source)
    assert "const body = { name: name.trim(), role, enabled }" in source
    assert re.search(r"otherToolkit && <ToolkitIndexFields", source)
    assert "body.settings = { toolkit_id: Number(toolkit.toolkitId), index_name: toolkit.indexName }" in source


def test_credential_field_holds_a_title_and_never_a_secret_input():
    for relative in ("components/AddSourceCard.jsx", "components/SourceDetail.jsx"):
        source = ui_source(relative)
        assert "type=\"password\"" not in source and "type='password'" not in source
        assert "elitea_title" in source


def test_settings_form_and_patch_are_for_editors_only():
    source = ui_source("components/SourceDetail.jsx")
    block = re.search(r"\{canEdit && \(\s*<>\s*<Typography[^>]*>Settings</Typography>(.*?)</>", source, re.DOTALL)
    assert block and "<SourceSettings" in block.group(1)
    assert "apiPatch(`/sources/${source.id}`" in source
    assert "export const apiPatch" in ui_source("lib/api.js")


def test_catalog_search_serves_files_and_sharepoint_and_toolkit_sources_get_a_note():
    source = ui_source("components/SourceDetail.jsx")
    assert re.search(r"source\.type === 'other_toolkit' \? \(.*has no item list.*\) : <CatalogSearch source=\{source\} />", source, re.DOTALL)
    assert "source.type === 'sharepoint' && <CatalogSearch" not in source


def test_catalog_search_filters_only_when_categories_exist():
    source = ui_source("components/SourceDetail.jsx")
    assert re.search(r"result\.categories\.length > 0 && \(\s*<TextField[^>]*label=\"Category\"", source)


def test_catalog_search_clears_a_chosen_category_the_source_no_longer_has():
    source = ui_source("components/SourceDetail.jsx")
    assert re.search(r"setResult\(data\);.*if \(category && !\(data\.categories \|\| \[\]\)\.includes\(category\)\) "
                     r"\{ setCategory\(''\); setPage\(0\) \}", source, re.DOTALL)


def test_detail_notes_a_partly_indexed_source_beside_its_ok_status():
    source = ui_source("components/SourceDetail.jsx")
    assert "const PARTIAL_LINE = 'Partly indexed.'" in source
    assert re.search(r"indexing \? SYNCING_LINE : source\.status === 'partial' \? PARTIAL_LINE : STATUS_LINES", source)
    body = service.source_to_dict(service.Source(id=1, type="sharepoint", name="n", role="primary", enabled=True,
                                                 status="partial", error=service.CAPPED_MESSAGE))
    assert (body["status"], body["status_line"], body["error"]) == ("partial", "ok", service.CAPPED_MESSAGE)


def test_running_sync_is_read_from_the_syncing_flag_so_a_dead_sync_unlocks_the_page():
    for relative in ("pages/SourcesPage.jsx", "components/SourceDetail.jsx"):
        source = ui_source(relative)
        assert "sync_state === 'indexing'" not in source
        assert "status_line === 'syncing'" not in source
        assert "source.syncing === true" in source


def test_sources_table_chip_shows_the_status_line_and_the_running_flag():
    page = ui_source("pages/SourcesPage.jsx")
    for line, label, tone in (("ok", "OK", "green"), ("needs_sync", "Needs sync", "orange"), ("error", "Error", "red")):
        assert f"{line}: {{ label: '{label}', tone: '{tone}' }}" in page
    assert '(requesting || isSyncing(source)) && <ToneChip label="Sync running"' in page
    assert "<SourceStatus source={source} requesting={posting.has(source.id)} />" in page and "chipStatus" not in page
    assert "isSyncStillRunning(error)" in page
    assert "export function ToneChip" in ui_source("components/StatusChip.jsx")
    detail = ui_source("components/SourceDetail.jsx")
    assert "syncing: 'Syncing now.'" not in detail and "indexing ? SYNCING_LINE" in detail


def test_add_and_edit_forms_have_a_labelled_category_column_field():
    add = ui_source("components/AddSourceCard.jsx")
    edit = ui_source("components/SourceDetail.jsx")
    assert re.search(r'<Field id="s-category" label="Category column \(optional\)">\s*<TextField id="s-category"', add)
    assert re.search(r'<Field id="d-category" label="Category column \(optional\)">\s*<TextField id="d-category"', edit)
    assert "for example _Category" in add and "for example _Category" in edit
    assert "category_field: sp.category_field.trim()" in add and "category_field: (settings.category_field || '').trim()" in edit


def test_add_form_offers_file_types_with_pdf_and_word_checked():
    add = ui_source("components/AddSourceCard.jsx")
    types = ui_source("lib/sourceFileTypes.js")
    field = ui_source("components/FileTypesField.jsx")
    assert "DEFAULT_FILE_TYPES = ['.pdf', '.docx']" in types and "useState(DEFAULT_FILE_TYPES)" in add
    assert 'label="File types"' in field and 'label="More file types"' in field
    assert "return fileTypes.length > 0 ? { ...next, file_types: fileTypes } : next" in add
    assert "<FileTypesField idPrefix=\"s\"" in add
    assert "All file types" in field


def test_edit_form_with_no_stored_file_types_checks_no_box_and_sends_none_untouched():
    edit = ui_source("components/SourceDetail.jsx")
    assert "const storedTypes = source.settings?.file_types || []" in edit and "useState(storedTypes)" in edit
    assert "if (!sameTypes(fileTypes, storedTypes)) body.settings.file_types = fileTypes" in edit
    assert "const body = { name: name.trim(), role, enabled }" in edit


def test_ui_file_type_lists_match_the_backend_lists():
    types = ui_source("lib/sourceFileTypes.js")

    def listed(name):
        block = re.search(rf"export const {name} = \[(.*?)\]", types, re.DOTALL)
        return tuple(re.findall(r"'(\.[a-z]+)'", block.group(1)))

    assert listed("DOCUMENT_TYPES") == service.SHAREPOINT_DOCUMENT_TYPES
    assert listed("MORE_TYPES") == service.SHAREPOINT_MORE_TYPES


def test_add_form_shows_the_visibility_warning():
    add = ui_source("components/AddSourceCard.jsx")
    assert re.search(r'<Alert severity="info"[^>]*>Content you index will be visible to all project members\.</Alert>', add)
    assert add.index("will be visible to all project members") < add.index('<Field id="s-name"')


def test_detail_shows_the_toolkit_index_time():
    detail = ui_source("components/SourceDetail.jsx")
    assert re.search(r"source\.type === 'other_toolkit' && \(\s*<Typography[^>]*>\s*Last index of the toolkit:", detail)
    assert "source.toolkit_indexed_at ? formatDate(source.toolkit_indexed_at) : 'unknown'" in detail


def test_api_delete_keeps_the_main_format():
    assert "export const apiDelete = (path, options) => request(path, { ...options, method: 'DELETE' })" in ui_source("lib/api.js")


# The Sources and Contexts pages rendered in node with the stand-ins of test_ui_review. Two sources: Docs is idle and
# Wiki syncs. A DELETE is answered by ``world.answer``; a scenario queues the answers it needs.
PAGES_ENTRIES = [["SourcesPage", "pages/SourcesPage"], ["ContextsPage", "pages/ContextsPage"]]
PAGES_WORLD = """
import * as ui from './bundle.mjs'
const { SourcesPage, ContextsPage, mount, settle, all, textOf, calls, serve } = ui
globalThis.setInterval = () => 0
globalThis.clearInterval = () => {}
const SOURCES = [
  { id: 1, name: 'Docs', type: 'uploaded_files', role: 'primary', status_line: 'ok', syncing: false, item_count: 3 },
  { id: 2, name: 'Wiki', type: 'confluence', role: 'additional', status_line: 'ok', syncing: true, item_count: 0 },
]
const CONTEXTS = [{ id: 5, name: 'Bank rules', tags: [], owner_user_id: 1, version: 1, updated_at: null }]
const BANK = { config_id: 7, name: 'Bank' }
const RETAIL = { config_id: 12, name: 'Retail' }
const LATE = { config_id: 20, name: 'Late' }
const refuse = configs => ({ refused: 409, body: { ok: false, error: 'a config uses this; confirm to delete it', configs } })
const queue = []
serve((method, path) => {
  const route = path.split('?')[0]
  if (method === 'DELETE') return queue.shift() ?? { ok: true, configs: [] }
  if (route === '/sources') return { items: SOURCES }
  if (route === '/contexts') return { items: CONTEXTS }
  return {}
})
const admin = { can_edit: true, is_admin: true }
const editor = { can_edit: true, is_admin: false }
const viewer = { can_edit: false, is_admin: false }
const deletes = () => calls.filter(c => c.method === 'DELETE').map(c => c.path)
const nameOf = node => textOf(node.children)
const buttons = name => all('Button').filter(b => nameOf(b) === name)
const dialog = () => {
  if (!all('Dialog').length) return null
  return { title: nameOf(all('DialogTitle')[0]), text: nameOf(all('DialogContentText')[0]),
    focused: all('Button').filter(b => b.props.autoFocus).map(nameOf) }
}
const alerts = () => all('Alert').map(nameOf)
const contains = (node, target) => node === target || (typeof node === 'object' && node.children.some(child => contains(child, target)))
// A click on a row button reaches the row unless the handler stops it, as the browser does.
async function press(button) {
  let stopped = false
  button.props.onClick({ stopPropagation: () => { stopped = true } })
  if (!stopped) all('TableRow').find(row => contains(row, button)).props.onClick()
  await settle()
  return stopped
}
const out = value => console.log(JSON.stringify(value))
"""


@pytest.fixture(scope="module")
def pages(tmp_path_factory):
    return test_ui_review.build_bundle(tmp_path_factory, PAGES_ENTRIES, PAGES_WORLD)


def test_sources_delete_button_is_for_admins_and_stops_the_row_toggle(pages):
    seen = pages("""
const counts = {}
for (const [name, me] of [['editor', editor], ['viewer', viewer]]) {
  await mount(SourcesPage, { me })
  counts[name] = buttons('Delete').length
}
await mount(SourcesPage, { me: admin })
const found = buttons('Delete')
const [idle, syncing] = found
const stopped = await press(idle)
out({ counts, admin: found.length, disabled: [idle.props.disabled, syncing.props.disabled], stopped,
  expanded: all('Link').map(link => link.props['aria-expanded']), deletes: deletes() })
""")
    assert seen["counts"] == {"editor": 0, "viewer": 0} and seen["admin"] == 2
    assert seen["disabled"] == [False, True]
    assert seen["stopped"] is True and seen["expanded"] == [False, False]
    assert seen["deletes"] == ["/sources/1"]


def test_sources_delete_opens_the_warning_on_a_refusal_with_configs_and_confirms_the_shown_list(pages):
    seen = pages("""
queue.push(refuse([BANK, RETAIL]), refuse([BANK, LATE]))
await mount(SourcesPage, { me: admin })
await press(buttons('Delete')[0])
const first = dialog()
await buttons('Delete anyway')[0].props.onClick()
await settle()
const second = dialog()
await buttons('Delete anyway')[0].props.onClick()
await settle()
out({ first, second, done: dialog(), alerts: alerts(), deletes: deletes() })
""")
    assert seen["first"]["title"] == "Delete source?" and seen["first"]["focused"] == ["Keep"]
    assert seen["first"]["text"].startswith("Docs is used by the current version of Bank, Retail.")
    assert seen["second"]["text"].startswith("Docs is used by the current version of Bank, Late.")
    assert seen["done"] is None and seen["alerts"] == []
    assert seen["deletes"] == ["/sources/1", "/sources/1?confirm=true&configs=7,12",
                               "/sources/1?confirm=true&configs=7,20"]


def test_keep_closes_the_delete_warning_and_sends_nothing(pages):
    seen = pages("""
queue.push(refuse([BANK]))
await mount(SourcesPage, { me: admin })
await press(buttons('Delete')[0])
const before = deletes().length
await buttons('Keep')[0].props.onClick()
await settle()
out({ dialog: dialog(), requests: deletes().length - before })
""")
    assert seen == {"dialog": None, "requests": 0}


def test_sources_warning_says_current_version_and_new_version(pages):
    seen = pages("""
queue.push(refuse([BANK, RETAIL]))
await mount(SourcesPage, { me: admin })
await press(buttons('Delete')[0])
out(dialog())
""")
    assert seen["text"] == (
        "Docs is used by the current version of Bank, Retail. Deleting it removes the source from those configs: "
        "each one gets a new version. Earlier versions and finished runs keep it. The files and the index stay in "
        "the project.")


def test_a_refusal_without_configs_shows_the_page_alert_and_no_dialog(pages):
    seen = pages("""
queue.push({ refused: 409, body: { ok: false, error: 'a sync is running' } })
await mount(SourcesPage, { me: admin })
await press(buttons('Delete')[0])
out({ dialog: dialog(), alerts: alerts() })
""")
    assert seen == {"dialog": None, "alerts": ["a sync is running"]}


def run_delete_helpers(expression):
    """Evaluate ``expression`` with the helpers of ``lib/sourceDelete.js`` in node and return its JSON."""
    node = shutil.which("node")
    if not node or not (SRC / "lib" / "sourceDelete.js").is_file():
        pytest.skip("node or the UI source is missing")
    script = (f"import {{ deleteSourcePath, deleteWarningText }} from '{(SRC / 'lib' / 'sourceDelete.js').as_uri()}';"
              f"console.log(JSON.stringify({expression}))")
    done = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60,
                          check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


CONFIGS = "[{config_id: 7, name: 'Bank'}, {config_id: 12, name: 'Retail'}]"


@pytest.mark.parametrize("arguments, expected", [
    ("5, null", "/sources/5"),
    ("5, []", "/sources/5"),
    (f"5, {CONFIGS}", "/sources/5?confirm=true&configs=7,12"),
    ("5, [{config_id: 9, name: 'One'}]", "/sources/5?confirm=true&configs=9"),
], ids=["first_call", "empty_list", "confirm_with_the_shown_list", "one_config"])
def test_delete_path_sends_the_confirm_only_with_the_list_the_warning_showed(arguments, expected):
    assert run_delete_helpers(f"deleteSourcePath({arguments})") == expected


def test_delete_warning_names_every_config_and_says_the_current_version_and_the_new_version():
    text = run_delete_helpers(f"deleteWarningText({{name: 'Policies', configs: {CONFIGS}}})")
    assert text.startswith("Policies is used by the current version of Bank, Retail.")
    assert "each one gets a new version" in text and "Earlier versions and finished runs keep it" in text
    assert "which source" not in text and "first source" not in text


def test_delete_warning_keeps_markup_in_a_name_as_plain_text():
    text = run_delete_helpers("deleteWarningText({name: '<b>S</b>', configs: [{config_id: 1, name: '<i>C</i>'}]})")
    assert text.startswith("<b>S</b> is used by the current version of <i>C</i>.")


def test_file_upload_is_only_for_uploaded_files_sources():
    source = ui_source("components/SourceDetail.jsx")
    assert "const uploadsFiles = source.type === 'uploaded_files'" in source
    assert "{uploadsFiles && canEdit && (" in source
    page = ui_source("pages/SourcesPage.jsx")
    assert "source.type === 'uploaded_files' && (" in page
    assert "sharepoint: 'SharePoint'" in page and "other_toolkit: 'Existing toolkit'" in page


def test_sync_sends_the_signed_in_users_tokens_of_the_source_credential():
    page = ui_source("pages/SourcesPage.jsx")
    tokens = ui_source("lib/oauthTokens.js")
    assert "await syncPayload(state.items.find(source => source.id === id))" in page
    assert "apiPost(`/sources/${id}/sync`, {})" not in page
    assert "'elitea_mcp_tokens_v1'" in tokens
    assert "key.startsWith(prefix)" in tokens and "`${configurationUuid}:`" in tokens
    assert "source?.type === 'sharepoint'" in tokens and "configuration_uuid" in tokens
    assert "localStorage" not in tokens
