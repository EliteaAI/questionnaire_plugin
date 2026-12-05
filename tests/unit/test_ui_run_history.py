"""The run pages that show the history of a run: the filtered list, the files, delete, new run from a config.

Rendered in node with the stand-ins of ``test_ui_review`` (React, MUI and the API client). The tests need node and the UI
dependencies (``npm ci`` in static/ui/template) and skip without them."""

import pytest
from plugins.questionnaire_plugin.tests.unit.test_ui_review import build_bundle

ENTRIES = [["RunPage", "pages/RunPage"], ["NewRunPage", "pages/NewRunPage"], ["RunsPage", "pages/RunsPage"]]

# A scripted server and the helpers of the scenarios. The search pause is a fake timer that a scenario fires by hand.
WORLD = """
import * as ui from './bundle.mjs'
const { RunPage, NewRunPage, RunsPage, mount, unmount, settle, all, button, change, click, textOf, calls, serve } = ui
globalThis.setInterval = () => 1
globalThis.clearInterval = () => {}
const waiting = new Map()
let timerId = 0
globalThis.setTimeout = (fn, ms) => { waiting.set(++timerId, { fn, ms }); return timerId }
globalThis.clearTimeout = id => { waiting.delete(id) }
const pause = async () => {
  for (const [id, timer] of [...waiting]) { waiting.delete(id); timer.fn() }
  await settle()
}
globalThis.window = { location: { hash: '' }, addEventListener: () => {}, removeEventListener: () => {} }
const FILTER_KEYS = ['state', 'config_id', 'started_by', 'from', 'q']
const world = {
  items: [], noMatch: false, refuse: {}, run: {},
  config: { id: 5, name: 'Policy', current_version: 2, latest: { sources: [3] } },
  version: { version: 1, sources: [4] },
}
const scripted = (method, path) => {
  const [route, query] = path.split('?')
  const refused = world.refuse[`${method} ${route}`]
  if (refused) return refused
  if (method === 'GET' && route === '/runs') {
    const params = new URLSearchParams(query)
    return world.noMatch && FILTER_KEYS.some(key => params.has(key)) ? { items: [], total: 0 } : { items: world.items, total: world.items.length }
  }
  if (route === '/runs/starters') return { items: [{ id: 3, name: 'Ann' }, { id: 9, name: 'Bob' }] }
  if (route === '/configs') return { items: [{ id: 5, name: 'Policy' }, { id: 6, name: 'Other' }], total: 2 }
  if (route === '/configs/5') return world.config
  if (route === '/configs/5/versions/1') return world.version
  if (route === '/sources') return { items: [{ id: 3, name: 'Docs', status: 'ok' }, { id: 4, name: 'Wiki', status: 'ok' }] }
  if (method === 'GET' && route === '/runs/7') return world.run
  if (method === 'POST' && route === '/runs') return { id: 7, upload: { path: '/upload', prefix: '' } }
  return {}
}
serve(scripted)
const viewer = { can_edit: false }
const editor = { can_edit: true }
const admin = { can_edit: true, is_admin: true }
const out = value => console.log(JSON.stringify(value))
const listCalls = () => calls.filter(c => c.method === 'GET' && c.path.startsWith('/runs?'))
const lastQuery = () => Object.fromEntries(new URLSearchParams(listCalls().at(-1).path.split('?')[1]))
const select = id => all('Select').find(n => n.props.id === id)
const finished = extra => ({ id: 7, name: 'Run', status: 'finished', language: 'en', progress: { total: 2, answered: 2 }, exports: [], files: [], ...extra })
const links = () => all('Link').filter(n => String(n.props.href).includes('/download')).map(n => [n.props.href, textOf(n.children)])
const deletes = () => calls.filter(c => c.method === 'DELETE').map(c => c.path)
const versionSwitch = () => all('FormControlLabel').find(n => String(n.props.label).startsWith('Use version'))?.children[0]
const fillNewRun = async () => {
  await change(all('TextField').find(n => n.props.id === 'run-name'), 'Audit')
  all('DropZone')[0].props.onFiles([{ name: 'q.xlsx', size: 3 }], [])
  await settle()
}
const createBody = () => calls.find(c => c.method === 'POST' && c.path === '/runs').body
"""


@pytest.fixture(scope="module")
def pages(tmp_path_factory):
    return build_bundle(tmp_path_factory, ENTRIES, WORLD)


def test_runs_page_sends_the_filters_and_shows_names_and_estimates(pages):
    seen = pages("""
world.items = [
  { id: 1, name: 'Run 1', status: 'finished', started_by: 3, started_by_name: 'Ann',
    cost: { amount: 0.5, currency: 'USD', tokens_in: 1000, tokens_out: 500 } },
  { id: 2, name: 'Run 2', status: 'finished', started_by: 9 },
  { id: 3, name: 'Run 3', status: 'finished' },
]
await mount(RunsPage, { me: editor })
const rows = all('TableRow').slice(1).map(r => [textOf(r.children[6].children), textOf(r.children[9].children)])
world.noMatch = true
await change(select('f-status'), 'finished')
await change(select('f-config'), '5')
await change(select('f-by'), '3')
await change(select('f-date'), 'last7')
const before = listCalls().length
await change(all('TextField').find(n => n.props.id === 'f-search'), 'bank')
const typed = { calls: listCalls().length - before, waiting: waiting.size }
await pause()
const query = lastQuery()
const date = query.from
delete query.from
const text = textOf()
const filtersStay = select('f-status') !== undefined
await click('Clear filters')
out({ rows, typed, query, date, text, filtersStay, cleared: lastQuery(), values: ['f-status', 'f-config', 'f-by', 'f-date'].map(id => select(id).props.value),
  search: all('TextField').find(n => n.props.id === 'f-search').props.value, after: all('TableRow').length })
""")
    assert seen["rows"] == [["Ann", "$0.50 (estimate) · 1,500 tokens"], ["User 9", "–"], ["–", "–"]]
    # The search text waits for the pause: typing sends nothing, the pause sends it once.
    assert seen["typed"] == {"calls": 0, "waiting": 1}
    assert seen["query"] == {"limit": "50", "offset": "0", "state": "finished", "config_id": "5", "started_by": "3", "q": "bank"}
    assert len(seen["date"]) == 10
    assert "No runs match these filters." in seen["text"] and seen["filtersStay"] is True
    assert seen["cleared"] == {"limit": "50", "offset": "0"}
    assert seen["values"] == ["all", "all", "all", "any"] and seen["search"] == "" and seen["after"] == 4


def test_runs_page_with_no_run_at_all_shows_the_first_run_text_and_no_filters(pages):
    seen = pages("""
await mount(RunsPage, { me: editor })
out({ text: textOf(), filters: all('Select').length, query: lastQuery() })
""")
    assert "No runs yet" in seen["text"] and "No runs match" not in seen["text"]
    assert seen["filters"] == 0 and seen["query"] == {"limit": "50", "offset": "0"}


def test_runs_page_search_longer_than_the_cap_is_cut_and_a_blank_search_sends_nothing(pages):
    seen = pages("""
world.items = [{ id: 1, name: 'Run 1', status: 'finished' }]
await mount(RunsPage, { me: editor })
const box = all('TextField').find(n => n.props.id === 'f-search')
await change(box, '   ')
await pause()
const blank = lastQuery()
await change(all('TextField').find(n => n.props.id === 'f-search'), 'é'.repeat(250))
await pause()
out({ blank, longest: lastQuery().q.length, cap: all('TextField').find(n => n.props.id === 'f-search').props.inputProps.maxLength })
""")
    assert seen == {"blank": {"limit": "50", "offset": "0"}, "longest": 200, "cap": 200}


def test_run_page_lists_input_and_excel_files_with_downloads_for_a_viewer(pages):
    seen = pages("""
const files = [{ name: 'q.xlsx', size: 2048 }, { name: 'q.xlsx', size: 10 }, { name: 'a b/c.pdf' }]
const exports = [{ id: 9, kind: 'answers', created_at: '2026-11-05T21:40:00Z', row_count: 12, filename: 'out.xlsx' }]
const shown = {}
for (const status of ['finished', 'failed', 'cancelled', 'draft']) {
  world.run = finished({ status, files, exports })
  await mount(RunPage, { id: '7', me: viewer })
  shown[status] = { links: links(), heading: all('Typography').some(n => n.props.id === 'run-files-h') }
  await unmount()
}
world.run = finished({ files: [], exports: [] })
await mount(RunPage, { id: '7', me: viewer })
const empty = textOf()
await unmount()
world.run = finished({ files: undefined, exports: undefined })
await mount(RunPage, { id: '7', me: viewer })
out({ shown, empty, missing: textOf() })
""")
    expected = [
        ["/runs/7/files/0/download", "q.xlsx"], ["/runs/7/files/1/download", "q.xlsx"], ["/runs/7/files/2/download", "a b/c.pdf"],
        ["/runs/7/exports/9/download", "out.xlsx"],
    ]
    for status in ("finished", "failed", "cancelled"):
        assert seen["shown"][status] == {"links": expected, "heading": True}
    assert seen["shown"]["draft"] == {"links": [], "heading": False}
    assert "No input files." in seen["empty"] and "No Excel file has been built yet." in seen["empty"]
    assert "No input files." in seen["missing"] and "12 rows" not in seen["missing"]


def test_run_page_shows_size_date_and_row_count_beside_each_file(pages):
    seen = pages("""
world.run = finished({ files: [{ name: 'q.xlsx', size: 2048 }], exports: [{ id: 9, created_at: '2026-11-05T21:40:00Z', row_count: 12, filename: 'out.xlsx' }] })
await mount(RunPage, { id: '7', me: viewer })
out(textOf())
""")
    assert "q.xlsx (2 KB)" in seen and "out.xlsx · 5 Nov 2026" in seen and "· 12 rows" in seen


def test_delete_run_is_for_admins_and_asks_to_confirm(pages):
    seen = pages("""
world.run = finished()
await mount(RunPage, { id: '7', me: editor })
const asEditor = button('Delete run') !== undefined
await unmount()
await mount(RunPage, { id: '7', me: viewer })
const asViewer = button('Delete run') !== undefined
await unmount()
await mount(RunPage, { id: '7', me: admin })
await click('Delete run')
const asked = textOf()
await click('Keep')
const kept = { deletes: deletes(), hash: window.location.hash, dialog: all('Dialog').length }
await click('Delete run')
await click('Delete anyway')
out({ asEditor, asViewer, asked, kept, deletes: deletes(), hash: window.location.hash })
""")
    assert seen["asEditor"] is False and seen["asViewer"] is False
    assert "Delete run #7? Runs cloned from it keep working." in seen["asked"]
    assert seen["kept"] == {"deletes": [], "hash": "", "dialog": 0}
    assert seen["deletes"] == ["/runs/7"] and seen["hash"] == "#runs"


@pytest.mark.parametrize("refusal", [
    "{ refused: 409, body: { error: 'The run is in progress.' } }",
    "{ refused: 404, body: { error: 'This run does not exist.' } }",
], ids=["in-progress", "gone"])
def test_a_refused_delete_shows_the_text_stays_on_the_run_and_can_be_tried_again(pages, refusal):
    seen = pages("""
world.run = finished()
world.refuse['DELETE /runs/7'] = REFUSAL
await mount(RunPage, { id: '7', me: admin })
await click('Delete run')
await click('Delete anyway')
const text = textOf()
const hash = window.location.hash
const again = button('Delete run').props.disabled === true
delete world.refuse['DELETE /runs/7']
await click('Delete run')
await click('Delete anyway')
out({ text, hash, again, deletes: deletes(), after: window.location.hash })
""".replace("REFUSAL", refusal))
    assert seen["hash"] == "" and seen["again"] is False
    assert "The run is in progress." in seen["text"] or "This run does not exist." in seen["text"]
    assert seen["deletes"] == ["/runs/7", "/runs/7"] and seen["after"] == "#runs"


@pytest.mark.parametrize("version, href", [(1, "#runs/new?config=5&version=1"), (None, "#runs/new?config=5")],
                         ids=["with-version", "no-version"])
def test_new_run_from_this_config_links_with_the_version_for_an_editor_only(pages, version, href):
    seen = pages("""
world.run = finished({ config_id: 5, config_name: 'Policy', config_version: VERSION })
await mount(RunPage, { id: '7', me: editor })
const link = button('New run from this config')?.props.href
await unmount()
await mount(RunPage, { id: '7', me: viewer })
const asViewer = button('New run from this config') !== undefined
await unmount()
world.run = finished({ config_id: null })
await mount(RunPage, { id: '7', me: editor })
out({ link, asViewer, noConfig: button('New run from this config') !== undefined })
""".replace("VERSION", "null" if version is None else str(version)))
    assert seen == {"link": href, "asViewer": False, "noConfig": False}


def test_the_new_run_page_offers_the_earlier_version_with_a_switch_that_starts_off(pages):
    seen = pages("""
await mount(NewRunPage, { me: editor, configId: '5', version: '1' })
const offered = versionSwitch().props
const sourcesOff = textOf()
await fillNewRun()
await click('Start sync and extraction')
const off = createBody()
await unmount()

calls.length = 0
await mount(NewRunPage, { me: editor, configId: '5', version: '1' })
await change(versionSwitch(), true)
const pinned = { read: calls.filter(c => c.path === '/configs/5/versions/1').length, switchOn: versionSwitch().props.checked, text: textOf() }
await fillNewRun()
await click('Start sync and extraction')
const on = createBody()
await unmount()

calls.length = 0
await mount(NewRunPage, { me: editor, configId: '5', version: '1' })
await change(versionSwitch(), true)
await change(versionSwitch(), false)
await fillNewRun()
await click('Start sync and extraction')
out({ offered: { checked: offered.checked }, sourcesOff, off, pinned, on, back: createBody() })
""")
    assert seen["offered"] == {"checked": False}
    assert "Use version 1, as in the earlier run" in seen["sourcesOff"] and "Docs" in seen["sourcesOff"]
    assert seen["off"] == {"name": "Audit", "source_ids": [3], "config_id": 5}
    assert seen["pinned"]["read"] == 1 and seen["pinned"]["switchOn"] is True
    assert "Wiki" in seen["pinned"]["text"] and "Version 1 is used, as in the earlier run." in seen["pinned"]["text"]
    assert seen["on"] == {"name": "Audit", "source_ids": [4], "config_id": 5, "config_version": 1}
    assert seen["back"] == {"name": "Audit", "source_ids": [3], "config_id": 5}


@pytest.mark.parametrize("address, config", [
    ("{ me: editor, configId: '5', version: '2' }", None),
    ("{ me: editor, configId: '5' }", None),
    ("{ me: editor, configId: '6', version: '1' }", "{ id: 6, name: 'Other', current_version: 1, latest: { sources: [3] } }"),
], ids=["same-as-latest", "no-version", "other-config"])
def test_the_switch_is_missing_when_there_is_no_earlier_version_to_use(pages, address, config):
    other = "{ refused: 404, body: { error: 'This config does not exist.' } }" if config is None else config
    seen = pages("""
world.refuse['GET /configs/6'] = OTHER
await mount(NewRunPage, ADDRESS)
out({ offered: versionSwitch() !== undefined, reads: calls.filter(c => c.path.includes('/versions/')).length })
""".replace("OTHER", other).replace("ADDRESS", address))
    assert seen == {"offered": False, "reads": 0}


def test_a_missing_version_says_so_and_blocks_the_create(pages):
    seen = pages("""
world.refuse['GET /configs/5/versions/1'] = { refused: 404, body: { error: 'no version' } }
await mount(NewRunPage, { me: editor, configId: '5', version: '1' })
await change(versionSwitch(), true)
await fillNewRun()
const text = textOf()
const blocked = button('Start sync and extraction').props.disabled === true
await change(versionSwitch(), false)
out({ text, blocked, ready: button('Start sync and extraction').props.disabled === false })
""")
    assert "Version 1 of this config does not exist." in seen["text"]
    assert seen["blocked"] is True and seen["ready"] is True


def test_clone_of_a_deleted_original_shows_deleted_without_a_link(pages):
    seen = pages("""
const shown = async run => {
  world.run = finished(run)
  await mount(RunPage, { id: '7', me: viewer })
  const result = { text: textOf(), parents: all('Link').filter(n => String(n.props.href).startsWith('#runs/')).map(n => n.props.href) }
  await unmount()
  return result
}
out({
  deleted: await shown({ relation: 'clone', parent_run_id: null, cloned_from_id: 4, parent_deleted: true }),
  alive: await shown({ relation: 'clone', parent_run_id: 4, cloned_from_id: 4, parent_deleted: false }),
  noNumber: await shown({ relation: 'clone', parent_run_id: null, cloned_from_id: null, parent_deleted: true }),
  original: await shown({ relation: null, parent_deleted: false }),
})
""")
    assert "Cloned from #4 (deleted)" in seen["deleted"]["text"] and seen["deleted"]["parents"] == []
    assert "Cloned from #4" in seen["alive"]["text"] and "(deleted)" not in seen["alive"]["text"]
    assert seen["alive"]["parents"] == ["#runs/4"]
    assert "Cloned from" not in seen["noNumber"]["text"] and "Cloned from" not in seen["original"]["text"]
