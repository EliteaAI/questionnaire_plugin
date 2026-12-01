"""The review of the extracted questions, run in node: the pages are bundled and rendered, then clicked.

The UI has no JavaScript test runner, so a small stand-in replaces React (state and effects), the MUI components
(plain elements) and the API client (records the calls and answers from a scripted server). The tests need node
and the UI dependencies (``npm ci`` in static/ui/template) and skip without them."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

TEMPLATE = Path(__file__).resolve().parents[2] / "static" / "ui" / "template"
MUI = (
    "Alert", "AlertTitle", "Box", "Button", "Checkbox", "Chip", "CircularProgress", "Dialog", "DialogActions",
    "DialogContent", "DialogContentText", "DialogTitle", "FormControl", "FormControlLabel", "FormGroup", "FormLabel",
    "IconButton", "InputAdornment", "LinearProgress", "Link", "MenuItem", "Paper", "Radio", "RadioGroup", "Select",
    "Switch", "Table", "TableBody", "TableCell", "TableContainer", "TableHead", "TableRow", "TextField", "Typography",
)

REACT = r"""
let current, dirty, root, tree
const instances = new Map()
const effects = []
const slot = () => [current, current.cursor++]
const changed = (a, b) => !a || a.length !== b.length || a.some((v, i) => !Object.is(v, b[i]))
export function useState(initial) {
  const [it, i] = slot()
  if (!(i in it.hooks)) it.hooks[i] = typeof initial === 'function' ? initial() : initial
  return [it.hooks[i], next => {
    const value = typeof next === 'function' ? next(it.hooks[i]) : next
    if (!Object.is(value, it.hooks[i])) { it.hooks[i] = value; dirty = true }
  }]
}
export const useRef = initial => useState(() => ({ current: initial }))[0]
export function useMemo(make, deps) {
  const [it, i] = slot()
  if (!it.hooks[i] || changed(it.hooks[i].deps, deps)) it.hooks[i] = { deps, value: make() }
  return it.hooks[i].value
}
export const useCallback = (fn, deps) => useMemo(() => fn, deps)
export function useEffect(fn, deps) {
  const [it, i] = slot()
  const old = it.hooks[i]
  if (old && !changed(old.deps, deps)) return
  const next = it.hooks[i] = { effect: true, deps }
  effects.push(() => { old?.stop?.(); next.stop = fn() })
}
export const Fragment = 'fragment'
export const jsx = (type, props, key) => ({ type, props, key })
export const jsxs = jsx

function render(node, path, seen) {
  if (node == null || typeof node === 'boolean') return []
  if (Array.isArray(node)) return node.flatMap((child, i) => render(child, `${path}.${child?.key ?? i}`, seen))
  if (typeof node !== 'object') return [String(node)]
  const { type, props } = node
  if (typeof type === 'function') {
    const id = `${path}/${type.name}:${node.key ?? ''}`
    if (!instances.has(id)) instances.set(id, { hooks: [] })
    seen.add(id)
    current = instances.get(id)
    current.cursor = 0
    return render(type(props), id, seen)
  }
  const inner = [props.control, props.label, props.children, props.action, props.helperText]
  return [{ type, props, children: inner.flatMap((child, i) => render(child, `${path}/${type}${i}`, seen)) }]
}
function flush() {
  do {
    dirty = false
    const seen = new Set()
    tree = render(root, 'root', seen)
    for (const [id, it] of instances) {
      if (seen.has(id)) continue
      instances.delete(id)
      it.hooks.forEach(hook => hook?.effect && hook.stop?.())
    }
    effects.splice(0).forEach(run => run())
  } while (dirty)
}
export async function settle() {
  for (let i = 0; i < 30; i++) {
    await new Promise(resolve => setImmediate(resolve))
    if (dirty) flush()
  }
}
export async function mount(type, props) { root = jsx(type, props); flush(); await settle() }
export async function unmount() { root = null; flush(); await settle() }
const walk = (nodes, found = []) => {
  for (const node of nodes) if (typeof node === 'object') { found.push(node); walk(node.children, found) }
  return found
}
export const textOf = (nodes = tree) => nodes.map(n => (typeof n === 'string' ? n : textOf(n.children))).join('')
export const all = type => walk(tree).filter(n => n.type === type)
const nameOf = node => node.props['aria-label'] || textOf(node.children)
export const button = name => all('Button').find(n => nameOf(n) === name)
export const field = id => all('TextField').find(n => n.props.id === id)
export const checkbox = name => all('FormControlLabel').find(n => n.props.label === name)?.children[0]
  || all('Checkbox').find(n => n.props.inputProps?.['aria-label'] === name)
export async function click(name) {
  const node = button(name)
  if (!node || node.props.disabled) throw new Error(`no enabled button ${name}`)
  node.props.onClick()
  await settle()
}
export async function change(node, value) { node.props.onChange({ target: { value, checked: value } }); await settle() }
"""

API = """
export const calls = []
let handler
export const serve = next => { handler = next }
export const ACCESS_DENIED_MESSAGE = 'no access'
const send = method => async (path, body, options) => {
  calls.push({ method, path, body, options })
  const answer = await handler(method, path)
  if (!answer?.refused) return answer
  throw Object.assign(new Error(answer.body.error), { status: answer.refused, body: answer.body })
}
export const apiGet = (path, options) => send('GET')(path, undefined, options)
export const apiPost = send('POST')
export const apiPut = send('PUT')
export const apiPatch = send('PATCH')
export const apiDelete = send('DELETE')
export const apiDownloadUrl = path => path
export const uploadToPlatform = async () => {}
"""

BUILD = """
const [esbuild, src, mui] = process.argv.slice(2)
const { default: bundler } = await import(esbuild)
const { readFileSync } = await import('node:fs')
const shims = {
  react: readFileSync('react.shim', 'utf8'), api: readFileSync('api.shim', 'utf8'), icon: "export default 'Icon'",
  drop: "export default 'DropZone'",
  mui: mui.split(' ').map(name => `export const ${name} = '${name}'`).join('\\n'),
}
const names = { react: 'react', 'react/jsx-runtime': 'react', '@mui/material': 'mui' }
const entry = [['RunPage', 'pages/RunPage'], ['NewRunPage', 'pages/NewRunPage'], ['StatusChip', 'components/StatusChip'],
  ['RunsPage', 'pages/RunsPage']]
  .map(([name, file]) => `export { default as ${name} } from '${src}/${file}.jsx'`)
  .concat("export * from 'react'", `export { calls, serve } from '${src}/lib/api.js'`).join('\\n')
await bundler.build({
  stdin: { contents: entry, resolveDir: src }, bundle: true, format: 'esm', jsx: 'automatic', outfile: 'bundle.mjs',
  plugins: [{ name: 'shims', setup(build) {
    build.onResolve({ filter: /^react(\\/jsx-runtime)?$|^@mui\\/|(lib\\/api\\.js|DropZone\\.jsx)$/ }, ({ path }) => ({
      path: names[path] || (path.startsWith('@mui/icons') ? 'icon' : path.endsWith('api.js') ? 'api' : 'drop'), namespace: 'shim',
    }))
    build.onLoad({ filter: /.*/, namespace: 'shim' }, ({ path }) => ({ contents: shims[path], loader: 'js' }))
  } }],
})
"""

# One run in review with a scripted server; a scenario changes `world` and reads the calls and the rendered page.
WORLD = """
import * as ui from './bundle.mjs'
const { RunPage, NewRunPage, StatusChip, mount, unmount, settle, all, button, field, checkbox, click, change, textOf, calls, serve } = ui
const timers = new Map()
let timerId = 0
globalThis.setInterval = (fn, ms) => { timers.set(++timerId, { fn, ms }); return timerId }
globalThis.clearInterval = id => timers.delete(id)
const listeners = {}
globalThis.window = { location: { hash: '' }, addEventListener: (n, f) => { listeners[n] = f }, removeEventListener: n => delete listeners[n] }
// The channel between the tabs of one browser: a message reaches every other open channel of the same name, later.
// The one of node would keep the process alive while a page stays open.
const channels = []
globalThis.BroadcastChannel = class {
  constructor(name) { this.name = name; this.closed = false; channels.push(this) }
  postMessage(data) {
    if (this.closed) throw new Error('the channel is closed')
    for (const other of channels) {
      if (other !== this && other.name === this.name) setImmediate(() => !other.closed && other.onmessage?.({ data }))
    }
  }
  close() { this.closed = true }
}
const tick = async () => { for (const timer of [...timers.values()]) timer.fn(); await settle() }
const row = (id, extra) => ({
  id, ordinal: id, client_number: `N${id}`, number_generated: false, text_original: `Question ${id}`, text_english: null,
  group: 'Security', file_context: null, location: { file: 'a.xlsx', sheet: 'S1', row: id }, excluded_by_user: false,
  duplicate_of_id: null, context_version_ids: [], context_ids: [], note: null, ...extra,
})
const mine = { editor_id: 1, editor_name: 'Me', until: 'later', mine: true }
const held = { refused: 409, body: { error: 'another editor is reviewing the questions', editor: { id: 2, name: 'Ann' } } }
const world = {
  status: 'review_pending', rows: [row(1), row(2)], total: 2, lock: mine, view: { editor_id: null, mine: false },
  groups: ['Security', 'constructor'], versionIds: { Security: [105, 106] }, contextIds: { Security: [31, 32] },
  refuse: {}, contexts: { items: [{ id: 31, name: 'Bank' }, { id: 32, name: 'Cloud' }], total: 2 },
}
const scripted = (method, path) => {
  const route = path.split('?')[0]
  if (world.refuse[`${method} ${route}`]) return world.refuse[`${method} ${route}`]
  if (route === '/runs/7') return { id: 7, name: 'Run', status: world.status, language: 'hu', progress: { total: 2 }, exports: [] }
  if (route === '/runs/7/review') return {
    summary: { questions: 1200, groups: 1, files: 2, language: 'hu' }, groups: world.groups, files: ['a.xlsx'],
    group_contexts: world.versionIds, group_context_ids: world.contextIds, lock: world.view,
  }
  if (route === '/runs/7/review/questions' && method === 'GET') return { items: world.rows, total: world.total }
  if (route === '/runs/7/review/lock') return world.lock
  if (route === '/runs/7/start') return { status: world.status }
  if (route === '/sources') return { items: [{ id: 3, name: 'Docs', status: 'ok' }] }
  if (route === '/runs') return { id: 7, upload: { path: '/upload', prefix: '' } }
  if (route === '/contexts') return world.contexts
  return {}
}
serve(scripted)
const editor = { can_edit: true }
const open = (me = editor) => mount(RunPage, { id: '7', me })
const sent = method => calls.filter(c => c.method === method && !/\\/(un)?lock$/.test(c.path)).map(c => [c.path, c.body])
const posts = name => calls.filter(c => c.path === `/runs/7/review/${name}`)
const lists = () => calls.filter(c => c.path.startsWith('/runs/7/review/questions?')).map(c => c.path.split('?')[1])
const out = value => console.log(JSON.stringify(value))
"""


@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    node = shutil.which("node")
    esbuild = TEMPLATE / "node_modules" / "esbuild" / "lib" / "main.js"
    if not node or not esbuild.exists():
        pytest.skip("node or the UI dependencies are not installed")
    work = tmp_path_factory.mktemp("review_ui")
    for name, text in (("react.shim", REACT), ("api.shim", API), ("build.mjs", BUILD)):
        (work / name).write_text(text, encoding="utf-8")
    done = subprocess.run([node, "build.mjs", esbuild.as_uri(), str(TEMPLATE / "src"), " ".join(MUI)],
                          cwd=work, capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr

    def scenario(script):
        (work / "scenario.mjs").write_text(WORLD + script, encoding="utf-8")
        result = subprocess.run([node, "scenario.mjs"], cwd=work, capture_output=True, text=True, timeout=60,
                                check=False)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout.splitlines()[-1])

    return scenario


def test_editor_claims_the_lock_on_open_renews_it_and_releases_it_on_close(bundle):
    seen = bundle("""
await open()
const first = posts('lock').length
const periods = [...timers.values()].map(t => t.ms)
await tick()
const renewed = posts('lock').length
listeners.pagehide()
const hidden = posts('unlock').length
await unmount()
out({ first, periods, renewed, hidden, unlocks: posts('unlock').map(c => c.options), timers: timers.size, listeners: Object.keys(listeners) })
""")
    assert (seen["first"], seen["periods"], seen["renewed"], seen["hidden"]) == (1, [45000], 2, 1)
    assert seen["unlocks"] == [{"keepalive": True}, {"keepalive": True}]
    assert seen["timers"] == 0 and seen["listeners"] == []


def test_viewer_reads_the_list_and_the_holder_without_lock_calls_or_write_controls(bundle):
    seen = bundle("""
world.view = { editor_id: 2, editor_name: 'Ann', mine: false }
await open({ can_edit: false })
await unmount()
await open({ can_edit: false })
out({ locks: calls.filter(c => c.method === 'POST').length, text: textOf(), boxes: all('Checkbox').filter(c => c.props.inputProps).length,
  controls: ['Confirm and start answering', 'Edit question N1', 'Delete', 'Group contexts'].filter(button) })
""")
    assert seen["locks"] == 0 and seen["boxes"] == 0 and seen["controls"] == []
    assert "Ann is editing the questions. You can only read them." in seen["text"]
    assert "1,200 questions in 1 group, from 2 files. Language: Hungarian." in seen["text"]
    assert "Question 1" in seen["text"] and "Question 2" in seen["text"]


def test_a_viewer_reads_the_holder_the_rows_and_the_run_again_while_the_page_is_open(bundle):
    seen = bundle("""
await open({ can_edit: false })
const periods = [...timers.values()].map(t => t.ms)
const before = textOf()
world.view = { editor_id: 2, editor_name: 'Ann', mine: false }
world.rows = [row(1, { text_original: 'Changed by Ann' })]
await tick()
const during = textOf()
world.refuse['GET /runs/7'] = { refused: 500, body: { error: 'boom' } }
world.status = 'checking_config'
await tick()
const failed = textOf()
delete world.refuse['GET /runs/7']
await tick()
out({ periods, before, during, failed, after: textOf(), left: [...timers.values()].map(t => t.ms),
  posts: calls.filter(c => c.method === 'POST').length })
""")
    assert seen["periods"] == [45000] and "is editing" not in seen["before"]
    assert "Ann is editing the questions" in seen["during"] and "Changed by Ann" in seen["during"]
    assert "Changed by Ann" in seen["failed"]
    assert "Changed by Ann" not in seen["after"] and "Ann is editing" not in seen["after"]
    assert seen["left"] == [3000] and seen["posts"] == 0


def test_a_viewer_who_leaves_the_review_stops_reading_it(bundle):
    seen = bundle("""
await open({ can_edit: false })
const running = timers.size
await unmount()
out({ running, left: timers.size })
""")
    assert seen == {"running": 1, "left": 0}


def test_an_editor_without_the_lock_sees_the_changes_of_the_holder(bundle):
    seen = bundle("""
world.lock = held
await open()
world.rows = [row(1, { text_original: 'Changed by Ann' })]
await tick()
out(textOf())
""")
    assert "Changed by Ann" in seen and "Ann is editing the questions" in seen


def test_another_editors_lock_makes_the_page_read_only_until_a_renewal_gets_it(bundle):
    seen = bundle("""
world.lock = held
await open()
const before = { text: textOf(), edit: Boolean(button('Edit question N1')), confirm: button('Confirm and start answering').props.disabled }
const read = lists().length
world.lock = mine
await tick()
out({ before, after: textOf(), edit: Boolean(button('Edit question N1')), confirm: button('Confirm and start answering').props.disabled,
  reread: lists().length - read })
""")
    assert "Ann is editing the questions" in seen["before"]["text"]
    assert seen["before"]["edit"] is False and seen["before"]["confirm"] is True
    assert "is editing" not in seen["after"] and seen["edit"] is True and seen["confirm"] is False
    assert seen["reread"] == 1


def test_a_failed_claim_keeps_the_page_read_only_and_says_so(bundle):
    seen = bundle("""
world.lock = { refused: 500, body: { error: 'boom' } }
await open()
out({ text: textOf(), edit: Boolean(button('Edit question N1')) })
""")
    assert "Could not take the edit lock" in seen["text"] and seen["edit"] is False


def test_confirm_starts_answering_and_the_review_closes(bundle):
    seen = bundle("""
await open()
world.status = 'checking_config'
await click('Confirm and start answering')
out({ starts: calls.filter(c => c.path === '/runs/7/start').length, text: textOf(), unlocks: posts('unlock').length,
  locks: posts('lock').length })
""")
    assert seen["starts"] == 1 and seen["unlocks"] == 1 and seen["locks"] == 1
    assert "Confirm and start answering" not in seen["text"] and "Question 1" not in seen["text"]


def test_questions_confirmed_by_someone_else_reload_the_run(bundle):
    seen = bundle("""
await open()
world.status = 'checking_config'
world.lock = { refused: 409, body: { error: 'the questions are confirmed' } }
await tick()
out({ text: textOf(), unlocks: posts('unlock').length, timers: [...timers.values()].map(t => t.ms) })
""")
    assert "Confirm and start answering" not in seen["text"]
    assert seen["unlocks"] == 1 and seen["timers"] == [3000]


def test_a_refused_confirm_shows_the_reason_and_the_new_holder(bundle):
    seen = bundle("""
await open()
world.refuse['POST /runs/7/start'] = held
world.lock = held
await click('Confirm and start answering')
out(textOf())
""")
    assert "another editor is reviewing the questions" in seen and "Ann is editing the questions" in seen


@pytest.mark.parametrize("answer", ["{}", "{ refused: 500, body: { error: 'boom' } }"], ids=["saved", "failed"])
def test_confirm_waits_until_a_table_write_ends(bundle, answer):
    seen = bundle(f"const answer = {answer}\n" + """
let end
world.refuse['POST /runs/7/review/exclude'] = new Promise(resolve => { end = resolve })
await open()
const confirm = () => button('Confirm and start answering').props.disabled
const idle = confirm()
await change(checkbox('Select question N1'), true)
await click('Exclude')
const waiting = confirm()
end(answer)
await settle()
out({ idle, waiting, ended: confirm() })
""")
    assert seen == {"idle": False, "waiting": True, "ended": False}


def test_a_row_shows_its_number_place_context_note_and_marks(bundle):
    seen = bundle("""
world.rows = [row(1, {
  number_generated: true, duplicate_of_id: 2, excluded_by_user: true, note: 'Merged numbers: N9', file_context: 'Access control',
  text_original: 'Kérdés 🔒', text_english: 'Question about locks', context_version_ids: [4],
}), row(2, { client_number: null, group: null, location: {} })]
await open()
out({ rows: all('TableRow').slice(1).map(r => textOf(r.children)), chips: all('Chip').map(c => c.props.label) })
""")
    first = seen["rows"][0]
    for part in ("N1", "Generated", "Kérdés 🔒", "Question about locks", "Merged numbers: N9", "Access control", "Security",
                 "a.xlsx, S1, row 1", "1 context", "Possible duplicate", "Excluded by user"):
        assert part in first
    assert "Possible duplicate" not in seen["rows"][1] and "Generated" not in seen["rows"][1]
    assert seen["rows"][1].startswith("2")


def test_filters_search_and_paging_ask_the_server_for_one_page(bundle):
    seen = bundle("""
world.total = 120
await open()
await click('Next')
const second = lists().at(-1)
await change(field('review-group'), 'Security')
await change(field('review-file'), 'a.xlsx')
await change(checkbox('Possible duplicates'), true)
await change(checkbox('Excluded only'), true)
await change(field('review-search'), '  zár & % ')
await new Promise(resolve => setTimeout(resolve, 600))
await settle()
out({ first: lists()[0], second, last: lists().at(-1), max: field('review-search').props.inputProps.maxLength })
""")
    assert seen["first"] == "limit=50&offset=0" and seen["second"] == "limit=50&offset=50"
    assert seen["last"] == "limit=50&offset=0&group=Security&file=a.xlsx&duplicates=1&excluded=1&q=z%C3%A1r+%26+%25"
    assert seen["max"] == 200


@pytest.mark.parametrize("total, offset", [(50, 0), (0, 0), (51, 50)])
def test_a_page_past_the_end_goes_back_to_the_last_page(bundle, total, offset):
    seen = bundle(f"const left = {total}\n" + """
world.total = 101
await open()
await click('Next')
await click('Next')
world.total = left
await change(checkbox('Select question N1'), true)
await click('Delete')
await click('Confirm delete')
out({ last: lists().at(-1), count: lists().length })
""")
    assert seen["last"] == f"limit=50&offset={offset}" and seen["count"] < 8


def test_bulk_actions_send_the_selected_rows(bundle):
    seen = bundle("""
await open()
const idle = button('Delete').props.disabled
for (const name of ['Delete', 'Exclude', 'Include', 'Merge']) {
  await change(checkbox('Select all questions on this page'), true)
  await click(name)
  if (name === 'Delete') await click('Confirm delete')
  if (name === 'Merge') await click('Confirm merge')
}
await change(checkbox('Select question N2'), true)
const single = button('Merge').props.disabled
await change(checkbox('Select question N2'), false)
out({ idle, single, cleared: button('Delete').props.disabled, sent: sent('POST') })
""")
    assert seen["idle"] is True and seen["single"] is True and seen["cleared"] is True
    ids = {"ids": [1, 2]}
    assert seen["sent"] == [[f"/runs/7/review/{name}", ids] for name in ("delete", "exclude", "include", "merge")]


@pytest.mark.parametrize("picked, said", [("N2", "1 question will be deleted."), ("all", "2 questions will be deleted.")],
                         ids=["one", "many"])
def test_delete_says_how_many_questions_go_and_cancel_changes_nothing(bundle, picked, said):
    seen = bundle(f"const picked = '{picked}'\n" + """
await open()
await change(checkbox(picked === 'all' ? 'Select all questions on this page' : `Select question ${picked}`), true)
const read = lists().length
await click('Delete')
const asked = { text: textOf(), dialogs: all('Dialog').length, sent: sent('POST') }
await click('Cancel')
out({ asked, dialogs: all('Dialog').length, sent: sent('POST'), text: textOf(), reread: lists().length - read })
""")
    assert said in seen["asked"]["text"] and seen["asked"]["dialogs"] == 1 and seen["asked"]["sent"] == []
    assert seen["dialogs"] == 0 and seen["sent"] == [] and seen["reread"] == 0
    assert said.split()[0] + " selected" in seen["text"]


def test_a_refused_delete_stays_in_the_dialog_and_cannot_be_sent_again(bundle):
    seen = bundle("""
await open()
await change(checkbox('Select all questions on this page'), true)
await click('Delete')
world.refuse['POST /runs/7/review/delete'] = held
world.lock = held
await click('Confirm delete')
out({ text: textOf(), dialogs: all('Dialog').length, confirm: button('Confirm delete').props.disabled })
""")
    assert "another editor is reviewing the questions" in seen["text"]
    assert seen["dialogs"] == 1 and seen["confirm"] is True


@pytest.mark.parametrize("count", [2, 3])
def test_merge_says_how_many_rows_it_joins_and_cancel_sends_nothing(bundle, count):
    seen = bundle(f"const count = {count}\n" + """
world.rows = Array.from({ length: count }, (_, i) => row(i + 1))
await open()
await change(checkbox('Select all questions on this page'), true)
const read = lists().length
await click('Merge')
const asked = { text: textOf(), dialogs: all('Dialog').length, sent: sent('POST') }
await click('Cancel')
out({ asked, dialogs: all('Dialog').length, sent: sent('POST'), text: textOf(), reread: lists().length - read })
""")
    said = f"{count} rows will be merged into one question."
    assert said in seen["asked"]["text"] and seen["asked"]["dialogs"] == 1 and seen["asked"]["sent"] == []
    assert seen["dialogs"] == 0 and seen["sent"] == [] and seen["reread"] == 0
    assert f"{count} selected" in seen["text"]


def test_a_refused_merge_stays_in_the_dialog_until_it_is_closed(bundle):
    seen = bundle("""
await open()
await change(checkbox('Select all questions on this page'), true)
await click('Merge')
world.refuse['POST /runs/7/review/merge'] = { refused: 400, body: { error: 'include or exclude the rows first' } }
await click('Confirm merge')
const refused = { text: textOf(), dialogs: all('Dialog').length }
await click('Cancel')
out({ refused, dialogs: all('Dialog').length, sent: sent('POST') })
""")
    assert "include or exclude the rows first" in seen["refused"]["text"] and seen["refused"]["dialogs"] == 1
    assert seen["dialogs"] == 0 and seen["sent"] == [["/runs/7/review/merge", {"ids": [1, 2]}]]


def test_rows_of_different_sheets_cannot_be_merged(bundle):
    seen = bundle("""
world.rows = [row(1), row(2, { location: { file: 'a.xlsx', sheet: 'S2', row: 2 } })]
await open()
await change(checkbox('Select all questions on this page'), true)
out({ merge: button('Merge').props.disabled, text: textOf() })
""")
    assert seen["merge"] is True and "Merge needs rows of one file and sheet" in seen["text"]


def test_edit_sends_only_the_changed_fields_and_clears_a_group_with_null(bundle):
    seen = bundle("""
await open()
await click('Edit question N1')
const untouched = button('Save').props.disabled
await change(field('review-number'), ' ')
const unnumbered = button('Save').props.disabled
await change(field('review-number'), 'N1')
await change(field('review-question-group'), '  ')
await click('Save')
await click('Edit question N2')
await change(field('review-text'), '   ')
const blank = button('Save').props.disabled
await change(field('review-text'), ' New text ')
await change(field('review-number'), '7.1')
const limits = ['review-text', 'review-number', 'review-question-group'].map(id => field(id).props.inputProps.maxLength)
await click('Save')
out({ untouched, unnumbered, blank, limits, sent: sent('PATCH'), dialogs: all('Dialog').length })
""")
    assert seen["untouched"] is True and seen["unnumbered"] is True and seen["blank"] is True
    assert seen["limits"] == [4000, 64, 255] and seen["dialogs"] == 0
    assert seen["sent"] == [["/runs/7/review/questions/1", {"group": None}],
                            ["/runs/7/review/questions/2", {"text": "New text", "number": "7.1"}]]


def test_add_and_split_send_the_row_they_start_from(bundle):
    seen = bundle("""
await open()
await click('Add a question after N1')
const empty = button('Save').props.disabled
await change(field('review-text'), 'Added')
await click('Save')
await click('Split question N2')
const half = button('Save').props.disabled
await change(field('review-first'), 'Part one')
await change(field('review-second'), 'Part two')
await click('Save')
out({ empty, half, sent: sent('POST') })
""")
    assert seen["empty"] is True and seen["half"] is True
    assert seen["sent"] == [
        ["/runs/7/review/questions", {"after_id": 1, "text": "Added", "group": "Security"}],
        ["/runs/7/review/split", {"id": 2, "texts": ["Part one", "Part two"]}]]


def test_row_and_group_contexts_are_sent_and_an_empty_group_choice_clears_it(bundle):
    seen = bundle("""
await open()
await click('Contexts of question N1')
const fresh = [checkbox('Bank').props.checked, checkbox('Cloud').props.checked]
const none = button('Save').props.disabled
await change(checkbox('Cloud'), true)
await change(checkbox('Cloud'), false)
const undone = button('Save').props.disabled
await change(checkbox('Cloud'), true)
await click('Save')
await click('Group contexts')
const count = textOf()
await change(checkbox('Bank'), false)
await change(checkbox('Cloud'), false)
await click('Save')
await click('Group contexts')
await change(checkbox('Cloud'), false)
await click('Save')
out({ fresh, none, undone, count, put: sent('PUT'), sent: sent('POST') })
""")
    assert seen["fresh"] == [False, False] and seen["none"] is True and seen["undone"] is True
    assert "This group has 2 contexts. Saving replaces them." in seen["count"]
    assert "deleted" not in seen["count"]
    assert seen["put"] == [["/runs/7/questions/1/contexts", {"context_ids": [32]}]]
    assert seen["sent"] == [
        ["/runs/7/review/group-contexts", {"group": "Security", "context_ids": []}],
        ["/runs/7/review/group-contexts", {"group": "Security", "context_ids": [31]}]]


def test_the_contexts_of_one_question_are_ticked_and_unticking_removes_them(bundle):
    seen = bundle("""
world.rows = [row(1, { context_ids: [31] }), row(2, { context_ids: [32] })]
await open()
await click('Contexts of question N1')
const state = () => [checkbox('Bank').props.checked, checkbox('Cloud').props.checked, button('Save').props.disabled]
const opened = state()
const text = textOf()
const selects = all('TextField').filter(f => f.props.id === 'review-context-group').length
await change(checkbox('Bank'), false)
const unticked = state()
await change(checkbox('Bank'), true)
const undone = state()
await change(checkbox('Bank'), false)
await click('Save')
out({ opened, text, selects, unticked, undone, put: sent('PUT'), posts: sent('POST'), dialogs: all('Dialog').length })
""")
    assert seen["opened"] == [True, False, True] and seen["undone"] == [True, False, True]
    assert seen["unticked"] == [False, False, False]
    assert "This question has 1 context. Saving replaces them." in seen["text"] and "Question contexts" in seen["text"]
    assert seen["selects"] == 0
    assert seen["put"] == [["/runs/7/questions/1/contexts", {"context_ids": []}]]
    assert seen["posts"] == [] and seen["dialogs"] == 0


@pytest.mark.parametrize("ids", [[1, 2], [1]], ids=["several", "one-ticked"])
def test_adding_contexts_to_ticked_questions_ticks_nothing_and_only_adds(bundle, ids):
    seen = bundle(f"const ids = {ids}\n" + """
world.rows = [row(1, { context_ids: [31] }), row(2, { context_ids: [31] })]
await open()
for (const id of ids) await change(checkbox(`Select question N${id}`), true)
await click('Add contexts')
const opened = { ticks: [checkbox('Bank').props.checked, checkbox('Cloud').props.checked], save: button('Save').props.disabled,
  text: textOf() }
await change(checkbox('Cloud'), true)
await click('Save')
out({ opened, put: sent('PUT'), posts: sent('POST') })
""")
    assert seen["opened"]["ticks"] == [False, False] and seen["opened"]["save"] is True
    assert "Saving replaces them" not in seen["opened"]["text"]
    assert seen["put"] == []
    assert seen["posts"] == [["/runs/7/review/contexts", {"ids": ids, "context_ids": [32]}]]


def test_a_deleted_context_of_a_question_is_named_and_a_save_drops_it(bundle):
    seen = bundle("""
world.rows = [row(1, { context_ids: [31, 99] })]
await open()
await click('Contexts of question N1')
const opened = { text: textOf(), bank: checkbox('Bank').props.checked, save: button('Save').props.disabled }
await click('Save')
out({ opened, put: sent('PUT') })
""")
    assert "1 context of this question was deleted. Saving drops it." in seen["opened"]["text"]
    assert seen["opened"]["bank"] is True and seen["opened"]["save"] is False
    assert seen["put"] == [["/runs/7/questions/1/contexts", {"context_ids": [31]}]]


def test_a_question_context_outside_a_cut_list_is_kept_and_a_deleted_one_is_not(bundle):
    seen = bundle("""
world.contexts = { ...world.contexts, total: 250 }
world.rows = [row(1, { context_ids: [31, 70, 99] })]
let answer
world.refuse['GET /contexts/70'] = new Promise(resolve => { answer = resolve })
world.refuse['GET /contexts/99'] = { refused: 404, body: { error: 'not found' } }
await open()
await click('Contexts of question N1')
await change(checkbox('Cloud'), true)
const waiting = button('Save').props.disabled
answer({ id: 70, name: 'Old' })
await settle()
await click('Save')
out({ waiting, put: sent('PUT') })
""")
    assert seen["waiting"] is True
    assert seen["put"] == [["/runs/7/questions/1/contexts", {"context_ids": [31, 70, 32]}]]


@pytest.mark.parametrize("path", ["/contexts", "/contexts/70"], ids=["list", "one-of-a-cut-list"])
def test_contexts_of_a_question_that_cannot_be_read_block_the_save(bundle, path):
    seen = bundle(f"const path = '{path}'\n" + """
world.contexts = { ...world.contexts, total: 250 }
world.rows = [row(1, { context_ids: [70] })]
world.refuse[`GET ${path}`] = { refused: 500, body: { error: 'boom' } }
await open()
await click('Contexts of question N1')
if (checkbox('Cloud')) await change(checkbox('Cloud'), true)
out({ text: textOf(), save: button('Save').props.disabled, put: sent('PUT') })
""")
    assert "Could not load the contexts" in seen["text"] and "was deleted" not in seen["text"]
    assert seen["save"] is True and seen["put"] == []


def test_the_group_dialog_ticks_the_contexts_of_the_group_and_saves_only_a_change(bundle):
    seen = bundle("""
world.groups = ['Security', 'Privacy', 'constructor']
world.contextIds = { Security: [31], Privacy: [32] }
await open()
await click('Group contexts')
const state = () => [checkbox('Bank').props.checked, checkbox('Cloud').props.checked, button('Save').props.disabled]
const opened = state()
await change(checkbox('Cloud'), true)
const ticked = state()
await change(checkbox('Cloud'), false)
const undone = state()
await change(checkbox('Cloud'), true)
await change(field('review-context-group'), 'Privacy')
const other = state()
await change(field('review-context-group'), 'constructor')
const empty = state()
await change(field('review-context-group'), 'Security')
const back = state()
await change(checkbox('Cloud'), true)
await click('Save')
out({ opened, ticked, undone, other, empty, back, sent: sent('POST') })
""")
    assert seen["opened"] == [True, False, True] and seen["ticked"] == [True, True, False]
    assert seen["undone"] == [True, False, True]
    assert seen["other"] == [False, True, True] and seen["empty"] == [False, False, True]
    assert seen["back"] == [True, False, True]
    assert seen["sent"] == [["/runs/7/review/group-contexts", {"group": "Security", "context_ids": [31, 32]}]]


@pytest.mark.parametrize("held, said", [
    ([31, 99], "1 context of this group was deleted. Saving drops it."),
    ([97, 31, 99], "2 contexts of this group were deleted. Saving drops them."),
], ids=["one", "many"])
def test_a_deleted_context_of_a_group_is_named_and_never_sent(bundle, held, said):
    seen = bundle(f"const ids = {held}\n" + """
world.contextIds = { Security: ids }
await open()
await click('Group contexts')
const opened = { text: textOf(), bank: checkbox('Bank').props.checked, save: button('Save').props.disabled }
await change(checkbox('Cloud'), true)
await click('Save')
out({ opened, sent: sent('POST'), asked: calls.filter(c => c.path.startsWith('/contexts/')).length })
""")
    assert said in seen["opened"]["text"]
    assert seen["opened"]["bank"] is True and seen["opened"]["save"] is False
    assert seen["sent"] == [["/runs/7/review/group-contexts", {"group": "Security", "context_ids": [31, 32]}]]
    assert seen["asked"] == 0      # a whole list already shows which contexts are gone


def test_a_group_with_only_a_deleted_context_can_be_saved_empty(bundle):
    seen = bundle("""
world.contexts = { items: [], total: 0 }
world.contextIds = { Security: [99] }
await open()
await click('Group contexts')
const opened = { text: textOf(), save: button('Save').props.disabled }
await click('Save')
out({ opened, sent: sent('POST') })
""")
    assert "1 context of this group was deleted. Saving drops it." in seen["opened"]["text"]
    assert seen["opened"]["save"] is False
    assert seen["sent"] == [["/runs/7/review/group-contexts", {"group": "Security", "context_ids": []}]]


def test_a_context_outside_a_cut_list_is_kept_and_a_deleted_one_is_not(bundle):
    seen = bundle("""
world.contexts = { ...world.contexts, total: 250 }
world.contextIds = { Security: [31, 70, 99] }
let answer
world.refuse['GET /contexts/70'] = new Promise(resolve => { answer = resolve })
world.refuse['GET /contexts/99'] = { refused: 404, body: { error: 'not found' } }
await open()
await click('Group contexts')
await change(checkbox('Cloud'), true)
const waiting = { text: textOf(), save: button('Save').props.disabled }
answer({ id: 70, name: 'Old' })
await settle()
const known = { text: textOf(), save: button('Save').props.disabled }
await click('Save')
out({ waiting, known, sent: sent('POST'), asked: calls.filter(c => c.path.startsWith('/contexts/')).map(c => c.path) })
""")
    assert "Loading contexts" in seen["waiting"]["text"] and seen["waiting"]["save"] is True
    assert "Loading contexts" not in seen["known"]["text"] and seen["known"]["save"] is False
    assert "1 context of this group was deleted. Saving drops it." in seen["known"]["text"]
    assert seen["sent"] == [["/runs/7/review/group-contexts", {"group": "Security", "context_ids": [31, 70, 32]}]]
    assert seen["asked"] == ["/contexts/70", "/contexts/99"]


def test_a_group_context_that_cannot_be_checked_blocks_the_save(bundle):
    seen = bundle("""
world.contexts = { ...world.contexts, total: 250 }
world.contextIds = { Security: [70] }
world.refuse['GET /contexts/70'] = { refused: 500, body: { error: 'boom' } }
await open()
await click('Group contexts')
await change(checkbox('Cloud'), true)
out({ text: textOf(), save: button('Save').props.disabled })
""")
    assert "Could not load the contexts" in seen["text"] and "was deleted" not in seen["text"]
    assert seen["save"] is True


def test_the_lock_is_released_only_after_a_claim_in_flight_answers(bundle):
    seen = bundle("""
let answer
world.lock = new Promise(resolve => { answer = resolve })
await open()
await unmount()
const early = posts('unlock').length
answer(mine)
await settle()
out({ early, late: posts('unlock').length })
""")
    assert seen == {"early": 0, "late": 1}


@pytest.mark.parametrize("answer", ["{}", "{ refused: 500, body: { error: 'boom' } }"], ids=["released", "failed"])
def test_a_quick_return_takes_the_lock_only_after_the_release_answers(bundle, answer):
    seen = bundle(f"const answer = {answer}\n" + """
let free
world.refuse['POST /runs/7/review/unlock'] = new Promise(resolve => { free = resolve })
await open()
await unmount()
await open()
await unmount()
await open()
const order = () => calls.filter(c => /\\/(un)?lock$/.test(c.path)).map(c => c.path.split('/').at(-1))
const waiting = order()
delete world.refuse['POST /runs/7/review/unlock']
free(answer)
await settle()
out({ waiting, order: order(), edit: Boolean(button('Edit question N1')) })
""")
    assert seen["waiting"] == ["lock", "unlock"]
    assert seen["order"] == ["lock", "unlock", "lock", "unlock", "lock"]
    assert seen["edit"] is True


def test_an_empty_list_says_whether_a_filter_hides_the_rows(bundle):
    seen = bundle("""
world.rows = []
world.total = 0
world.groups = []
await open()
const empty = { text: textOf(), tables: all('Table').length, remove: button('Delete').props.disabled,
  groups: button('Group contexts').props.disabled }
await change(checkbox('Possible duplicates'), true)
out({ empty, filtered: textOf() })
""")
    assert "No questions in this run." in seen["empty"]["text"] and seen["empty"]["tables"] == 0
    assert seen["empty"]["remove"] is True and seen["empty"]["groups"] is True
    assert "No questions match these filters." in seen["filtered"]


def test_failed_reads_say_what_could_not_be_loaded(bundle):
    seen = bundle("""
world.refuse['GET /runs/7/review'] = { refused: 500, body: { error: 'boom' } }
world.refuse['GET /runs/7/review/questions'] = { refused: 500, body: { error: 'boom' } }
world.refuse['GET /contexts'] = { refused: 500, body: { error: 'boom' } }
world.rows = [row(1)]
await open()
const page = textOf()
delete world.refuse['GET /runs/7/review/questions']
await change(checkbox('Excluded only'), true)
await click('Contexts of question N1')
out({ page, dialog: textOf(), save: button('Save').props.disabled })
""")
    assert "Could not load the review summary" in seen["page"] and "Could not load the questions" in seen["page"]
    assert "Could not load the contexts" in seen["dialog"] and seen["save"] is True
    assert "Could not load the questions" not in seen["dialog"]


def test_no_more_than_twenty_contexts_can_be_chosen_and_a_cut_list_is_named(bundle):
    seen = bundle("""
world.contexts = { items: Array.from({ length: 22 }, (_, i) => ({ id: i + 1, name: `C${i + 1}` })), total: 250 }
world.contextIds = { Security: Array.from({ length: 20 }, (_, i) => i + 1) }
await open()
await click('Contexts of question N1')
for (let i = 1; i <= 20; i++) await change(checkbox(`C${i}`), true)
const over = checkbox('C21').props.disabled
const chosen = checkbox('C20').props.disabled
await change(checkbox('C20'), false)
const freed = checkbox('C21').props.disabled
const text = textOf()
await click('Cancel')
await click('Group contexts')
const full = [checkbox('C20').props.checked, checkbox('C20').props.disabled, checkbox('C21').props.disabled]
out({ over, chosen, freed, full, text, path: calls.find(c => c.path.startsWith('/contexts')).path })
""")
    assert (seen["over"], seen["chosen"], seen["freed"]) == (True, False, False)
    assert seen["full"] == [True, False, True]
    assert "Showing the 22 last updated of 250 contexts." in seen["text"] and seen["path"] == "/contexts?limit=200"


def test_a_refused_write_keeps_the_dialog_and_shows_the_holder(bundle):
    seen = bundle("""
await open()
await click('Edit question N1')
await change(field('review-text'), 'Changed')
world.refuse['PATCH /runs/7/review/questions/1'] = held
world.lock = held
const read = lists().length
await click('Save')
out({ text: textOf(), typed: field('review-text').props.value, save: button('Save').props.disabled, reread: lists().length > read })
""")
    assert "another editor is reviewing the questions" in seen["text"] and "Ann is editing" in seen["text"]
    assert seen["typed"] == "Changed" and seen["save"] is True and seen["reread"] is True


def test_a_new_search_drops_the_ticks_of_the_rows(bundle):
    seen = bundle("""
const typed = async value => {
  await change(field('review-search'), value)
  await new Promise(resolve => setTimeout(resolve, 600))
  await settle()
}
const count = () => textOf().match(/(\\d+) selected/)[1]
await open()
await change(checkbox('Select question N1'), true)
await typed('   ')
const same = count()
world.rows = [row(2)]
await typed('2')
const during = count()
world.rows = [row(1), row(2)]
await typed('')
out({ same, during, after: count(), ticked: checkbox('Select question N1').props.checked })
""")
    assert seen == {"same": "1", "during": "0", "after": "0", "ticked": False}


# The lock goes to another editor, who changes the first row and leaves, so the page gets the lock back.
TAKEOVER = """
const mineAgain = async () => {
  world.rows = [row(1, { text_original: 'Changed by Ann' }), row(2)]
  world.lock = mine
  await tick()
}
"""


@pytest.mark.parametrize("opener, key, save, method", [
    ("Edit question N1", "review-text", "Save", "PATCH"),
    ("Split question N1", "review-second", "Save", "POST"),
], ids=["edit", "split"])
@pytest.mark.parametrize("lost", ["held", "{ refused: 500, body: { error: 'boom' } }"], ids=["taken", "renewal-failed"])
def test_a_dialog_open_while_the_lock_was_lost_saves_only_after_it_is_opened_again(bundle, opener, key, save, method,
                                                                                  lost):
    seen = bundle(f"const [opener, key, save, method] = ['{opener}', '{key}', '{save}', '{method}']\n" + TAKEOVER + """
await open()
await click(opener)
await change(field(key), 'My wording')
world.lock = """ + lost + """
await tick()
const during = { save: button(save).props.disabled, text: textOf() }
await mineAgain()
const back = { save: button(save).props.disabled, text: textOf(), typed: field(key).props.value }
await click('Cancel')
await click(opener)
const reopened = field(key === 'review-text' ? key : 'review-first').props.value
await change(field(key), 'On the new text')
await click(save)
out({ during, back, reopened, sent: sent(method) })
""")
    said = "The edit lock was lost while this dialog was open. Close it and open it again to save."
    assert seen["during"]["save"] is True and said in seen["during"]["text"]
    assert seen["back"]["save"] is True and said in seen["back"]["text"] and seen["back"]["typed"] == "My wording"
    assert seen["reopened"] == "Changed by Ann"
    assert len(seen["sent"]) == 1 and "On the new text" in str(seen["sent"]) and "My wording" not in str(seen["sent"])


@pytest.mark.parametrize("opener, save", [
    ("Delete", "Confirm delete"), ("Merge", "Confirm merge"), ("Group contexts", "Save"),
    ("Contexts of question N1", "Save"),
], ids=["delete", "merge", "group-contexts", "question-contexts"])
def test_every_dialog_stays_unsendable_after_the_lock_was_lost(bundle, opener, save):
    seen = bundle(f"const [opener, save] = ['{opener}', '{save}']\n" + TAKEOVER + """
await open()
await change(checkbox('Select all questions on this page'), true)
await click(opener)
if (save === 'Save') await change(checkbox('Cloud'), !checkbox('Cloud').props.checked)
const before = button(save).props.disabled
world.lock = held
await tick()
await mineAgain()
out({ before, after: button(save).props.disabled })
""")
    assert seen == {"before": False, "after": True}


# A tab that sleeps runs no timer, so only the clock shows how old the last renewal is. The renewal waits until the
# page has rendered, like a request does.
SLEEP = """
let now = 1000
Date.now = () => now
const renewAfter = async ms => {
  now += ms
  let answer
  const next = world.lock
  world.lock = new Promise(resolve => { answer = resolve })
  await tick()
  const waiting = textOf()
  world.lock = next
  answer(next)
  await settle()
  return waiting
}
"""


@pytest.mark.parametrize("slept, outdated", [(45000, False), (120000, False), (120001, True), (3600000, True)],
                         ids=["one-period", "the-lifetime", "one-past", "an-hour"])
def test_a_dialog_left_open_past_the_lock_lifetime_saves_only_after_it_is_opened_again(bundle, slept, outdated):
    seen = bundle(f"const slept = {slept}\n" + SLEEP + """
await open()
await click('Edit question N1')
await change(field('review-text'), 'My wording')
world.rows = [row(1, { text_original: 'Changed by Ann' }), row(2)]
await renewAfter(slept)
const after = { save: button('Save').props.disabled, text: textOf(), typed: field('review-text').props.value }
await click('Cancel')
await click('Edit question N1')
const reopened = field('review-text').props.value
await change(field('review-text'), 'On the new text')
await renewAfter(45000)
const later = button('Save').props.disabled
await click('Save')
out({ after, reopened, later, sent: sent('PATCH') })
""")
    said = "The edit lock was lost while this dialog was open. Close it and open it again to save."
    assert seen["after"]["save"] is outdated and (said in seen["after"]["text"]) is outdated
    assert seen["after"]["typed"] == "My wording"
    assert seen["reopened"] == ("Changed by Ann" if outdated else "Question 1")
    assert seen["later"] is False and len(seen["sent"]) == 1 and "On the new text" in str(seen["sent"])


def test_a_renewal_that_slept_before_its_answer_leaves_the_dialog_outdated_at_the_next_one(bundle):
    seen = bundle(SLEEP + """
await open()
await click('Edit question N1')
await change(field('review-text'), 'My wording')
let answer
world.lock = new Promise(resolve => { answer = resolve })
await tick()
now += 3600000
answer(mine)
await settle()
const answered = button('Save').props.disabled
world.lock = mine
await renewAfter(45000)
out({ answered, next: button('Save').props.disabled })
""")
    assert seen == {"answered": False, "next": True}


# Each save goes right after a wake, so no timer has run since the last renewal.
@pytest.mark.parametrize("opener, save", [
    ("Edit question N1", "Save"), ("Split question N1", "Save"), ("Add a question after N1", "Save"),
    ("Delete", "Confirm delete"), ("Merge", "Confirm merge"), ("Add contexts", "Save"), ("Group contexts", "Save"),
    ("Contexts of question N1", "Save"),
], ids=["edit", "split", "add", "delete", "merge", "add-contexts", "group-contexts", "question-contexts"])
def test_no_dialog_sends_after_a_wake_until_the_lock_is_renewed_and_it_is_opened_again(bundle, opener, save):
    seen = bundle(f"const [opener, save] = ['{opener}', '{save}']\n" + SLEEP + """
const writes = () => calls.filter(c => c.method !== 'GET' && !/\\/(un)?lock$/.test(c.path)).length
const attempt = async () => {
  await click(opener)
  if (field('review-text')) await change(field('review-text'), 'My wording')
  else if (field('review-second')) await change(field('review-second'), 'My wording')
  else if (checkbox('Cloud')) await change(checkbox('Cloud'), !checkbox('Cloud').props.checked)
  await click(save)
  return { writes: writes(), save: button(save)?.props.disabled ?? 'closed', text: textOf() }
}
await open()
await change(checkbox('Select all questions on this page'), true)
now += 3600000
const locks = posts('lock').length
const woken = await attempt()
const asked = posts('lock').length - locks
await click('Cancel')
const again = await attempt()
out({ woken, asked, again })
""")
    said = "The edit lock was lost while this dialog was open. Close it and open it again to save."
    woken = seen["woken"]
    assert (woken["writes"], woken["save"]) == (0, True) and said in woken["text"]
    assert seen["asked"] == 1
    assert (seen["again"]["writes"], seen["again"]["save"]) == (1, "closed")


@pytest.mark.parametrize("slept, writes", [(0, 1), (120000, 1), (120001, 0)],
                         ids=["at-once", "the-lifetime", "one-past"])
def test_a_save_is_sent_only_while_the_last_renewal_is_within_the_lock_lifetime(bundle, slept, writes):
    seen = bundle(f"const slept = {slept}\n" + SLEEP + """
await open()
await click('Edit question N1')
await change(field('review-text'), 'My wording')
now += slept
const reads = lists().length
const locks = posts('lock').length
// The renewal answers after the page has rendered, like a request does.
let answer
world.lock = new Promise(resolve => { answer = resolve })
await click('Save')
answer(mine)
await settle()
out({ writes: sent('PATCH').length, typed: field('review-text')?.props.value ?? null, reread: lists().length > reads,
  asked: posts('lock').length - locks })
""")
    assert seen == {"writes": writes, "typed": None if writes else "My wording", "reread": True, "asked": 1 - writes}


def test_a_refused_save_after_a_wake_names_the_editor_who_took_the_lock(bundle):
    seen = bundle(SLEEP + """
await open()
await click('Edit question N1')
await change(field('review-text'), 'My wording')
now += 3600000
world.lock = held
const locks = posts('lock').length
await click('Save')
out({ asked: posts('lock').length - locks, text: textOf(), sent: sent('PATCH'), edit: Boolean(button('Edit question N1')) })
""")
    assert seen["asked"] == 1 and "Ann is editing" in seen["text"]
    assert seen["sent"] == [] and seen["edit"] is False


OPENERS = ["Edit question N1", "Split question N1", "Add a question after N1", "Contexts of question N1", "Delete",
           "Merge", "Add contexts", "Group contexts"]


# The rows are read again after a write, and after the lock comes back from another editor.
@pytest.mark.parametrize("cause", [
    "await click('Exclude')",
    "world.lock = held; await tick(); world.lock = mine; await tick()",
], ids=["after-a-write", "after-a-claim"])
@pytest.mark.parametrize("read", ["new Promise(() => {})", "{ refused: 500, body: { error: 'boom' } }"],
                         ids=["pending", "failed"])
def test_no_dialog_opens_until_the_rows_are_read_again(bundle, cause, read):
    seen = bundle(f"const openers = {OPENERS}\n" + """
await open()
const all_rows = () => change(checkbox('Select all questions on this page'), true)
await all_rows()
const before = openers.map(name => button(name).props.disabled)
world.refuse['GET /runs/7/review/questions'] = """ + read + "\n" + cause + """
await all_rows()
out({ before, after: openers.map(name => button(name).props.disabled),
  direct: ['Exclude', 'Include'].map(name => button(name).props.disabled) })
""")
    assert seen["before"] == [False] * len(OPENERS)
    assert seen["after"] == [True] * len(OPENERS)
    assert seen["direct"] == [True, True]


def test_a_failed_read_of_the_rows_offers_a_retry_that_lets_the_dialogs_open_on_fresh_rows(bundle):
    seen = bundle("""
await open()
await click('Edit question N1')
await change(field('review-text'), 'First change')
world.refuse['GET /runs/7/review/questions'] = { refused: 500, body: { error: 'boom' } }
await click('Save')
const failed = textOf()
let answer
world.refuse['GET /runs/7/review/questions'] = new Promise(resolve => { answer = resolve })
const reads = lists().length
await click('Retry')
const waiting = { reads: lists().length - reads, retry: button('Retry').props.disabled,
  edit: button('Edit question N1').props.disabled }
answer({ items: [row(1, { text_original: 'First change' }), row(2)], total: 2 })
await settle()
const after = textOf()
await click('Edit question N1')
out({ failed, waiting, after, shown: field('review-text').props.value })
""")
    assert "Could not load the questions" in seen["failed"] and "Retry" in seen["failed"]
    assert seen["waiting"] == {"reads": 1, "retry": True, "edit": True}
    assert "Could not load the questions" not in seen["after"] and seen["shown"] == "First change"


@pytest.mark.parametrize("cause", [
    "await click('Exclude')",
    "world.lock = held; await tick(); world.lock = mine; await tick()",
], ids=["after-a-write", "after-a-claim"])
@pytest.mark.parametrize("read", ["new Promise(() => {})", "{ refused: 500, body: { error: 'boom' } }"],
                         ids=["pending", "failed"])
def test_group_contexts_do_not_open_until_the_summary_is_read_again(bundle, cause, read):
    seen = bundle("""
await open()
const all_rows = () => change(checkbox('Select all questions on this page'), true)
await all_rows()
const before = button('Group contexts').props.disabled
world.refuse['GET /runs/7/review'] = """ + read + "\n" + cause + """
await all_rows()
out({ before, after: button('Group contexts').props.disabled, rows: button('Add contexts').props.disabled })
""")
    assert seen == {"before": False, "after": True, "rows": False}


def test_group_contexts_wait_for_a_late_summary_and_tick_what_it_holds(bundle):
    seen = bundle("""
await open()
await change(checkbox('Select all questions on this page'), true)
let answer
world.refuse['GET /runs/7/review'] = new Promise(resolve => { answer = resolve })
await click('Exclude')
const waiting = button('Group contexts').props.disabled
answer({ summary: { questions: 2, groups: 1, files: 1, language: 'hu' }, groups: ['Security'], files: ['a.xlsx'],
  group_context_ids: { Security: [32] }, lock: world.view })
await settle()
await click('Group contexts')
out({ waiting, ticks: [checkbox('Bank').props.checked, checkbox('Cloud').props.checked] })
""")
    assert seen == {"waiting": True, "ticks": [False, True]}


def test_a_failed_read_of_the_summary_offers_a_retry_that_lets_the_group_contexts_open_on_fresh_ticks(bundle):
    seen = bundle("""
await open()
await change(checkbox('Select all questions on this page'), true)
world.refuse['GET /runs/7/review'] = { refused: 500, body: { error: 'boom' } }
await click('Exclude')
const failed = textOf()
const reads = () => calls.filter(c => c.path === '/runs/7/review').length
const before = reads()
await click('Retry')
const again = { reads: reads() - before, text: textOf(), disabled: button('Group contexts').props.disabled }
delete world.refuse['GET /runs/7/review']
world.contextIds = { Security: [32] }
await click('Retry')
const fixed = textOf()
await click('Group contexts')
out({ failed, again, fixed, ticks: [checkbox('Bank').props.checked, checkbox('Cloud').props.checked] })
""")
    said = "Could not load the review summary"
    assert said in seen["failed"] and "Retry" in seen["failed"]
    assert seen["again"]["reads"] == 1 and said in seen["again"]["text"] and seen["again"]["disabled"] is True
    assert said not in seen["fixed"] and "Retry" not in seen["fixed"]
    assert seen["ticks"] == [False, True]


@pytest.mark.parametrize("opener, method", [("Contexts of question N1", "PUT"), ("Group contexts", "POST")],
                         ids=["question", "group"])
def test_every_stored_context_outside_a_cut_list_has_a_tick_and_can_be_removed(bundle, opener, method):
    seen = bundle(f"const [opener, method] = ['{opener}', '{method}']\n" + """
world.contexts = { items: [{ id: 31, name: 'Bank' }], total: 250 }
world.rows = [row(1, { context_ids: [31, 70, 99] })]
world.contextIds = { Security: [31, 70, 99] }
world.refuse['GET /contexts/70'] = { id: 70, name: 'Régi 📎' }
world.refuse['GET /contexts/99'] = { refused: 404, body: { error: 'not found' } }
await open()
await click(opener)
const ticks = () => all('FormControlLabel').slice(2).map(n => [n.props.label, n.children[0].props.checked])
const opened = ticks()
await change(checkbox('Régi 📎'), false)
const unticked = ticks()
await change(checkbox('Régi 📎'), true)
const again = ticks()
await change(checkbox('Régi 📎'), false)
await change(checkbox('Bank'), false)
await click('Save')
out({ opened, unticked, again, sent: sent(method).map(call => call[1].context_ids) })
""")
    both = [["Bank", True], ["Régi 📎", True]]
    assert seen["opened"] == both and seen["again"] == both
    assert seen["unticked"] == [["Bank", True], ["Régi 📎", False]]
    assert seen["sent"] == [[]]


def test_a_save_after_a_renewal_that_slept_before_its_answer_sends_nothing(bundle):
    seen = bundle(SLEEP + """
await open()
await click('Edit question N1')
await change(field('review-text'), 'My wording')
let answer
world.lock = new Promise(resolve => { answer = resolve })
await tick()
now += 3600000
answer(mine)
await settle()
await click('Save')
out({ sent: sent('PATCH'), save: button('Save').props.disabled, typed: field('review-text').props.value, text: textOf() })
""")
    assert seen["sent"] == [] and seen["save"] is True and seen["typed"] == "My wording"
    assert "The edit lock was lost while this dialog was open. Close it and open it again to save." in seen["text"]


def test_a_renewal_long_after_a_refused_one_keeps_naming_the_holder_while_it_waits(bundle):
    seen = bundle(SLEEP + """
await open()
world.lock = held
await tick()
const waiting = await renewAfter(3600000)
out({ waiting, after: textOf() })
""")
    assert "Ann" in seen["waiting"] and "Ann" in seen["after"]


@pytest.mark.parametrize("action", ["Exclude", "Include"])
@pytest.mark.parametrize("picked", ["Select question N1", "Select all questions on this page"], ids=["one", "bulk"])
@pytest.mark.parametrize("slept, writes", [(120000, 1), (120001, 0), (3600000, 0)],
                         ids=["the-lifetime", "one-past", "an-hour"])
def test_a_write_without_a_dialog_is_sent_only_while_the_last_renewal_is_within_the_lock_lifetime(bundle, action,
                                                                                                picked, slept, writes):
    seen = bundle(f"const [action, picked, slept] = ['{action}', '{picked}', {slept}]\n" + SLEEP + """
await open()
await change(checkbox(picked), true)
now += slept
const locks = posts('lock').length
const reads = lists().length
let answer
world.lock = new Promise(resolve => { answer = resolve })
await click(action)
const during = { asked: posts('lock').length - locks, buttons: Boolean(button(action)), text: textOf() }
world.rows = [row(1, { text_original: 'Changed by Ann' }), row(2)]
let read
if (!button(action)) world.refuse['GET /runs/7/review/questions'] = new Promise(resolve => { read = resolve })
answer(mine)
await settle()
const unread = button(action)?.props.disabled
delete world.refuse['GET /runs/7/review/questions']
read?.({ items: world.rows, total: 2 })
await settle()
const fresh = { sent: posts(action.toLowerCase()).length, reread: lists().length > reads, text: textOf() }
if (!fresh.sent) await click(action)
out({ during, unread, fresh, sent: posts(action.toLowerCase()).map(c => c.body.ids), text: textOf() })
""")
    said = "The edit lock was too old, so nothing was changed. Check the list and try again."
    ids = [1] if picked == "Select question N1" else [1, 2]
    assert seen["fresh"]["sent"] == writes and seen["sent"] == [ids]
    assert (said in seen["fresh"]["text"]) is (not writes) and said not in seen["text"]
    if not writes:
        assert seen["during"]["asked"] == 1 and seen["during"]["buttons"] is False and said in seen["during"]["text"]
        assert seen["unread"] is True
        assert seen["fresh"]["reread"] is True and "Changed by Ann" in seen["fresh"]["text"]


def test_a_write_without_a_dialog_after_a_renewal_that_slept_before_its_answer_sends_nothing(bundle):
    seen = bundle(SLEEP + """
await open()
await change(checkbox('Select question N1'), true)
let answer
world.lock = new Promise(resolve => { answer = resolve })
await tick()
now += 3600000
answer(mine)
await settle()
const locks = posts('lock').length
world.lock = held
await click('Exclude')
out({ sent: posts('exclude').length, asked: posts('lock').length - locks, text: textOf() })
""")
    assert seen["sent"] == 0 and seen["asked"] == 1
    assert "Ann is editing" in seen["text"] and "so nothing was changed" in seen["text"]


STALE_CONFIRM = "The edit lock was too old, so the run was not started. Check the list and confirm again."
CONFIRM = "Confirm and start answering"


@pytest.mark.parametrize("slept, starts", [(0, 1), (120000, 1), (120001, 0), (3600000, 0)],
                         ids=["at-once", "the-lifetime", "one-past", "an-hour"])
def test_confirm_is_sent_only_while_the_last_renewal_is_within_the_lock_lifetime(bundle, slept, starts):
    seen = bundle(f"const [slept, confirm] = [{slept}, '{CONFIRM}']\n" + SLEEP + """
await open()
now += slept
const counts = () => [posts('lock').length, lists().length, calls.filter(c => c.path === '/runs/7/review').length]
const before = counts()
const started = () => calls.filter(c => c.path === '/runs/7/start').length
let answer
world.lock = new Promise(resolve => { answer = resolve })
await click(confirm)
const during = { starts: started(), disabled: button(confirm).props.disabled, text: textOf(),
  asked: posts('lock').length - before[0] }
world.rows = [row(1, { text_original: 'Changed by Ann' }), row(2)]
const waiting = counts()
answer(mine)
await settle()
const after = { starts: started(), text: textOf(), disabled: button(confirm).props.disabled,
  reread: counts().slice(1).map((count, i) => count - waiting[i + 1]) }
if (!after.starts) await click(confirm)
out({ during, after, starts: started(), text: textOf() })
""")
    assert seen["during"]["starts"] == starts and seen["starts"] == 1
    assert (STALE_CONFIRM in seen["after"]["text"]) is (not starts) and STALE_CONFIRM not in seen["text"]
    if not starts:
        assert seen["during"]["asked"] == 1 and seen["during"]["disabled"] is True
        assert STALE_CONFIRM in seen["during"]["text"]
        assert seen["after"]["disabled"] is False and seen["after"]["reread"] == [1, 1]
        assert "Changed by Ann" in seen["after"]["text"]


@pytest.mark.parametrize("lock, said", [
    ("held", "Ann is editing"), ("{ refused: 500, body: { error: 'boom' } }", "Could not take the edit lock"),
], ids=["taken", "renewal-failed"])
def test_confirm_after_a_wake_stays_unsent_when_the_lock_does_not_come_back(bundle, lock, said):
    seen = bundle(SLEEP + """
await open()
now += 3600000
world.lock = """ + lock + f"""
await click('{CONFIRM}')
""" + f"""
out({{ starts: calls.filter(c => c.path === '/runs/7/start').length, text: textOf(),
  disabled: button('{CONFIRM}').props.disabled }})
""")
    assert seen["starts"] == 0 and seen["disabled"] is True
    assert said in seen["text"] and STALE_CONFIRM in seen["text"]


def test_confirm_after_a_renewal_that_slept_before_its_answer_sends_nothing(bundle):
    seen = bundle(SLEEP + f"""
await open()
let answer
world.lock = new Promise(resolve => {{ answer = resolve }})
await tick()
now += 3600000
answer(mine)
await settle()
world.lock = mine
await click('{CONFIRM}')
out({{ starts: calls.filter(c => c.path === '/runs/7/start').length, text: textOf() }})
""")
    assert seen["starts"] == 0 and STALE_CONFIRM in seen["text"]


@pytest.mark.parametrize("read", ["new Promise(() => {})", "{ refused: 500, body: { error: 'boom' } }"],
                         ids=["pending", "failed"])
def test_confirm_waits_until_the_summary_is_read_again(bundle, read):
    seen = bundle(f"""
await open()
const confirm = () => button('{CONFIRM}').props.disabled
const before = confirm()
world.refuse['GET /runs/7/review'] = {read}
await change(checkbox('Select question N1'), true)
await click('Exclude')
out({{ before, after: confirm() }})
""")
    assert seen == {"before": False, "after": True}


# Only the rows are held back or refused, so the summary is read and cannot be what disables Confirm.
@pytest.mark.parametrize("cause", [
    "await click('Exclude')",
    "world.lock = held; await tick(); world.lock = mine; await tick()",
    "await change(checkbox('Excluded only'), true)",
], ids=["after-a-write", "after-a-claim", "after-a-filter"])
@pytest.mark.parametrize("read", ["new Promise(() => {})", "{ refused: 500, body: { error: 'boom' } }"],
                         ids=["pending", "failed"])
def test_confirm_waits_until_the_rows_are_read_again(bundle, cause, read):
    seen = bundle(f"""
await open()
const confirm = () => button('{CONFIRM}').props.disabled
await change(checkbox('Select question N1'), true)
const before = confirm()
world.refuse['GET /runs/7/review/questions'] = {read}
{cause}
out({{ before, after: confirm() }})
""")
    assert seen == {"before": False, "after": True}


def test_confirm_waits_for_the_first_read_of_the_rows(bundle):
    seen = bundle(f"""
let answer
world.refuse['GET /runs/7/review/questions'] = new Promise(resolve => {{ answer = resolve }})
await open()
const confirm = () => button('{CONFIRM}').props.disabled
const waiting = confirm()
answer({{ items: world.rows, total: 2 }})
await settle()
out({{ waiting, read: confirm() }})
""")
    assert seen == {"waiting": True, "read": False}


def test_a_retry_that_reads_the_rows_lets_confirm_start_answering(bundle):
    seen = bundle(f"""
world.refuse['GET /runs/7/review/questions'] = {{ refused: 500, body: {{ error: 'boom' }} }}
await open()
const confirm = () => button('{CONFIRM}').props.disabled
await click('Retry')
const again = confirm()
delete world.refuse['GET /runs/7/review/questions']
await click('Retry')
const fixed = confirm()
await click('{CONFIRM}')
out({{ again, fixed, starts: calls.filter(c => c.path === '/runs/7/start').length }})
""")
    assert seen == {"again": True, "fixed": False, "starts": 1}


# A second tab of the same browser on the same server.
SECOND = f"""
const second = await import('./bundle.mjs?second')
second.serve(scripted)
const openSecond = (id = '7') => second.mount(second.RunPage, {{ id, me: editor }})
const claims = () => second.calls.filter(c => c.path.endsWith('/review/lock')).length
const reread = () => [second.calls.filter(c => c.path.startsWith('/runs/7/review/questions?')).length,
  second.calls.filter(c => c.path === '/runs/7/review').length]
const confirm = () => second.button('{CONFIRM}').props.disabled
const leave = async () => {{ await unmount(); await second.settle() }}
"""


@pytest.mark.parametrize("answer", ["{}", "{ refused: 500, body: { error: 'boom' } }"], ids=["released", "failed"])
def test_a_tab_takes_the_lock_again_and_reads_the_review_after_another_tab_left(bundle, answer):
    seen = bundle(f"const answer = {answer}\n" + SECOND + """
await open()
await openSecond()
const first = claims()
let free
world.refuse['POST /runs/7/review/unlock'] = new Promise(resolve => { free = resolve })
await leave()
const early = claims() - first
delete world.refuse['POST /runs/7/review/unlock']
let take
world.lock = new Promise(resolve => { take = resolve })
free(answer)
await settle()
await second.settle()
const waiting = { claims: claims() - first, disabled: confirm(), edit: Boolean(second.button('Edit question N1')) }
// Someone changed the list while the lock was free, so only a read after the claim shows it.
world.rows = [row(1, { text_original: 'Changed by Ann' }), row(2)]
const before = reread()
let summary
world.refuse['GET /runs/7/review'] = new Promise(resolve => { summary = resolve })
take(mine)
await second.settle()
const unread = confirm()
summary({ summary: { questions: 2, groups: 1, files: 1, language: 'hu' }, groups: ['Security'], files: ['a.xlsx'] })
await second.settle()
out({ early, waiting, unread, reread: reread().map((count, i) => count - before[i]), disabled: confirm(),
  text: second.textOf(), claims: claims() - first, open: channels.map(c => !c.closed) })
""")
    assert seen["early"] == 0
    assert seen["waiting"] == {"claims": 1, "disabled": True, "edit": False}
    assert seen["unread"] is True and seen["reread"] == [1, 1] and seen["disabled"] is False
    assert "Changed by Ann" in seen["text"] and seen["claims"] == 1
    assert seen["open"] == [False, True]


def test_a_dialog_of_a_tab_is_outdated_after_another_tab_released_the_lock(bundle):
    seen = bundle(SECOND + """
await open()
await openSecond()
await second.click('Edit question N1')
await second.change(second.field('review-text'), 'My wording')
const before = second.button('Save').props.disabled
// The renewal answers after the page has rendered, like a request does.
let take
world.lock = new Promise(resolve => { take = resolve })
await leave()
take(mine)
await second.settle()
out({ before, text: second.textOf(), save: second.button('Save').props.disabled })
""")
    assert seen["before"] is False and seen["save"] is True
    assert "The edit lock was lost while this dialog was open." in seen["text"]


def test_a_tab_names_the_editor_who_took_the_lock_after_another_tab_left(bundle):
    seen = bundle(SECOND + """
await open()
await openSecond()
world.lock = held
await leave()
out({ text: second.textOf(), disabled: confirm(), edit: Boolean(second.button('Edit question N1')) })
""")
    assert "Ann is editing" in seen["text"] and seen["disabled"] is True and seen["edit"] is False


def test_a_closing_page_tells_the_other_tabs_and_not_itself(bundle):
    seen = bundle(SECOND + """
await openSecond()
await open()
const first = [claims(), posts('lock').length]
listeners.pagehide()
await settle()
await second.settle()
out([claims() - first[0], posts('lock').length - first[1]])
""")
    assert seen == [1, 0]


def test_a_tab_that_left_takes_no_lock_when_another_tab_leaves(bundle):
    seen = bundle(SECOND + """
await open()
await openSecond()
const first = posts('lock').length
let free
world.refuse['POST /runs/7/review/unlock'] = new Promise(resolve => { free = resolve })
await unmount()
delete world.refuse['POST /runs/7/review/unlock']
await second.unmount()
await settle()
const left = posts('lock').length - first
free({})
await settle()
await second.settle()
out({ left, after: posts('lock').length - first, open: channels.map(c => !c.closed) })
""")
    assert seen == {"left": 0, "after": 0, "open": [False, False]}


def test_the_tabs_of_another_run_do_not_take_their_lock_again(bundle):
    seen = bundle(SECOND + """
second.serve((method, path) => (path === '/runs/8'
  ? { ...scripted(method, '/runs/7'), id: 8 } : scripted(method, path.replace('/runs/8', '/runs/7'))))
await open()
await openSecond('8')
const first = claims()
await leave()
out({ first, after: claims(), channels: channels.length })
""")
    assert seen == {"first": 1, "after": 1, "channels": 2}


def test_the_review_works_in_a_browser_without_a_channel_between_tabs(bundle):
    seen = bundle("""
delete globalThis.BroadcastChannel
await open()
listeners.pagehide()
await unmount()
await settle()
out({ locks: posts('lock').length, unlocks: posts('unlock').length })
""")
    assert seen == {"locks": 1, "unlocks": 2}


def test_the_new_run_page_has_no_review_option_and_sends_none(bundle):
    seen = bundle("""
await mount(NewRunPage, { me: editor })
await change(field('run-name'), 'Audit')
await change(checkbox('Docs'), true)
const text = textOf()
const boxes = all('Checkbox').length
all('DropZone')[0].props.onFiles([{ name: 'q.xlsx', size: 3 }], [])
await settle()
await click('Start sync and extraction')
out({ text, boxes, created: calls.find(c => c.path === '/runs').body })
""")
    assert "Review questions before answering" not in seen["text"] and seen["boxes"] == 1
    assert seen["created"] == {"name": "Audit", "source_ids": [3]}


def test_the_run_list_shows_the_found_count_of_a_run_in_review(bundle):
    seen = bundle("""
const none = { answered: 0, suggested: 0, not_found: 0, errors: 0 }
const items = [
  { status: 'review_pending', progress: { ...none, total: 1200 } },
  { status: 'review_pending', progress: { ...none, total: 0 } },
  { status: 'review_pending' },
  { status: 'cancelled', progress: { ...none, total: 5 } },
  { status: 'finished', progress: { ...none, total: 5, answered: 3, suggested: 1, not_found: 1 } },
].map((run, i) => ({ id: i + 1, name: `Run ${i + 1}`, ...run }))
serve(() => ({ items, total: items.length }))
await mount(ui.RunsPage, { me: editor })
out(all('TableRow').slice(1).map(r => textOf(r.children[5].children)))
""")
    assert seen == ["1200 found", "–", "–", "–", "3 answered · 1 suggested · 1 not found"]


def test_an_excluded_question_is_labelled_as_excluded_by_the_user(bundle):
    seen = bundle("""
await mount(StatusChip, { status: 'excluded' })
out(all('Chip')[0].props.label)
""")
    assert seen == "Excluded by user"
