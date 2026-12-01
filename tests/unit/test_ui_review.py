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
const tick = async () => { for (const timer of [...timers.values()]) timer.fn(); await settle() }
const row = (id, extra) => ({
  id, ordinal: id, client_number: `N${id}`, number_generated: false, text_original: `Question ${id}`, text_english: null,
  group: 'Security', file_context: null, location: { file: 'a.xlsx', sheet: 'S1', row: id }, excluded_by_user: false,
  duplicate_of_id: null, context_version_ids: [], note: null, ...extra,
})
const mine = { editor_id: 1, editor_name: 'Me', until: 'later', mine: true }
const held = { refused: 409, body: { error: 'another editor is reviewing the questions', editor: { id: 2, name: 'Ann' } } }
const world = {
  status: 'review_pending', rows: [row(1), row(2)], total: 2, lock: mine, view: { editor_id: null, mine: false },
  groups: ['Security', 'constructor'], groupContexts: { Security: [5, 6] }, refuse: {},
  contexts: { items: [{ id: 31, name: 'Bank' }, { id: 32, name: 'Cloud' }], total: 2 },
}
serve((method, path) => {
  const route = path.split('?')[0]
  if (world.refuse[`${method} ${route}`]) return world.refuse[`${method} ${route}`]
  if (route === '/runs/7') return { id: 7, name: 'Run', status: world.status, language: 'hu', progress: { total: 2 }, exports: [] }
  if (route === '/runs/7/review') return {
    summary: { questions: 1200, groups: 1, files: 2, language: 'hu' }, groups: world.groups, files: ['a.xlsx'],
    group_contexts: world.groupContexts, lock: world.view,
  }
  if (route === '/runs/7/review/questions' && method === 'GET') return { items: world.rows, total: world.total }
  if (route === '/runs/7/review/lock') return world.lock
  if (route === '/runs/7/start') return { status: world.status }
  if (route === '/sources') return { items: [{ id: 3, name: 'Docs', status: 'ok' }] }
  if (route === '/runs') return { id: 7, upload: { path: '/upload', prefix: '' } }
  if (route === '/contexts') return world.contexts
  return {}
})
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
const none = button('Save').props.disabled
await change(checkbox('Cloud'), true)
await click('Save')
await click('Group contexts')
const count = textOf()
await change(field('review-context-group'), 'constructor')
const nothing = button('Save').props.disabled
await change(field('review-context-group'), 'Security')
await click('Save')
await click('Group contexts')
await change(checkbox('Bank'), true)
await click('Save')
out({ none, nothing, count, sent: sent('POST') })
""")
    assert seen["none"] is True and seen["nothing"] is True
    assert "This group has 2 contexts. Saving replaces them." in seen["count"]
    assert seen["sent"] == [
        ["/runs/7/review/contexts", {"ids": [1], "context_ids": [32]}],
        ["/runs/7/review/group-contexts", {"group": "Security", "context_ids": []}],
        ["/runs/7/review/group-contexts", {"group": "Security", "context_ids": [31]}]]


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
await open()
await click('Contexts of question N1')
for (let i = 1; i <= 20; i++) await change(checkbox(`C${i}`), true)
const over = checkbox('C21').props.disabled
const chosen = checkbox('C20').props.disabled
await change(checkbox('C20'), false)
out({ over, chosen, freed: checkbox('C21').props.disabled, text: textOf(), path: calls.find(c => c.path.startsWith('/contexts')).path })
""")
    assert (seen["over"], seen["chosen"], seen["freed"]) == (True, False, False)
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
