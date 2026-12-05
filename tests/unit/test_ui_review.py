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
// A button of an open dialog wins over a page button of the same name, like a click in a modal does.
export const button = name => {
  const inDialog = all('Dialog').filter(d => d.props.open !== false).flatMap(d => walk(d.children).filter(n => n.type === 'Button'))
  return inDialog.find(n => nameOf(n) === name) ?? all('Button').find(n => nameOf(n) === name)
}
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
const [esbuild, src, mui, entries] = process.argv.slice(2)
const { default: bundler } = await import(esbuild)
const { readFileSync } = await import('node:fs')
const shims = {
  react: readFileSync('react.shim', 'utf8'), api: readFileSync('api.shim', 'utf8'), icon: "export default 'Icon'",
  drop: "export default 'DropZone'",
  mui: mui.split(' ').map(name => `export const ${name} = '${name}'`).join('\\n'),
}
const names = { react: 'react', 'react/jsx-runtime': 'react', '@mui/material': 'mui' }
const entry = JSON.parse(entries)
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
  duplicate_of_id: null, context_version_ids: [], context_ids: [], note: null, ...extra,
})
const mine = { editor_id: 1, editor_name: 'Me', until: 'later', mine: true }
const held = { refused: 409, body: { error: 'another editor is reviewing the questions', editor: { id: 2, name: 'Ann' } } }
const world = {
  status: 'review_pending', rows: [row(1), row(2)], total: 2, lock: mine, view: { editor_id: null, mine: false },
  groups: ['Security', 'constructor'], versionIds: { Security: [105, 106] }, contextIds: { Security: [31, 32] },
  refuse: {}, contexts: { items: [{ id: 31, name: 'Bank' }, { id: 32, name: 'Cloud' }], total: 2 }, revision: 4,
  config: { id: 5, current_version: 1, exclusion_check: { open: 0, lines: [] } },
}
const scripted = (method, path) => {
  const route = path.split('?')[0]
  if (world.refuse[`${method} ${route}`]) return world.refuse[`${method} ${route}`]
  if (route === '/runs/7') return {
    id: 7, name: 'Run', status: world.status, language: 'hu', review_language: world.reviewLanguage ?? null,
    progress: { total: 2, sheet_check: world.sheetCheck }, exports: [], files_count: world.filesCount ?? 0, config_id: 5,
  }
  // The config of a run that waits for clarification: its check says which lines are open.
  if (route === '/configs/5' && method === 'GET') return world.config
  if (route === '/configs/5/exclusions/answers') {
    if (!world.refuse['POST /configs/5/exclusions/answers']) world.config = world.answered
    return world.answered
  }
  if (route === '/runs/7/continue') return { id: 7, status: 'checking_config' }
  // The route of the review language stores the label only and answers with the run it changed.
  if (route === '/runs/7/language') {
    world.reviewLanguage = calls.at(-1).body.language
    return { id: 7, status: world.status, language: 'hu', review_language: world.reviewLanguage }
  }
  if (route === '/runs/7/review') return {
    summary: { questions: 1200, groups: 1, files: 2, language: world.reviewLanguage || 'hu' }, groups: world.groups, files: ['a.xlsx'],
    group_contexts: world.versionIds, group_context_ids: world.contextIds, lock: world.view, revision: world.revision,
  }
  if (route === '/runs/7/review/questions' && method === 'GET') return { items: world.rows, total: world.total, revision: world.revision }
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
const writeCalls = method => calls.filter(c => c.method === method && !/\\/(un)?lock$/.test(c.path.split('?')[0]))
const sent = method => writeCalls(method).map(c => [c.path.split('?')[0], c.body])
// The query of each write, as the server reads the revision from it.
const revisions = method => writeCalls(method).map(c => c.path.split('?')[1] ?? null)
const posts = name => calls.filter(c => c.path.split('?')[0] === `/runs/7/review/${name}`)
const starts = () => calls.filter(c => c.path.split('?')[0] === '/runs/7/start')
const lists = () => calls.filter(c => c.path.startsWith('/runs/7/review/questions?')).map(c => c.path.split('?')[1])
const out = value => console.log(JSON.stringify(value))
"""


# The modules the bundle exports, as [export name, file under src without .jsx].
ENTRIES = [["RunPage", "pages/RunPage"], ["NewRunPage", "pages/NewRunPage"], ["StatusChip", "components/StatusChip"],
           ["RunsPage", "pages/RunsPage"], ["ExclusionCheck", "components/ExclusionCheck"]]


def build_bundle(tmp_path_factory, entries=ENTRIES, world=WORLD):
    """Bundle ``entries`` with the stand-ins and return ``scenario(script)``, which runs ``world + script`` in node.

    Another page test passes its own entries and its own world (the scripted server and the page helpers)."""
    node = shutil.which("node")
    esbuild = TEMPLATE / "node_modules" / "esbuild" / "lib" / "main.js"
    if not node or not esbuild.exists():
        pytest.skip("node or the UI dependencies are not installed")
    work = tmp_path_factory.mktemp("review_ui")
    for name, text in (("react.shim", REACT), ("api.shim", API), ("build.mjs", BUILD)):
        (work / name).write_text(text, encoding="utf-8")
    done = subprocess.run([node, "build.mjs", esbuild.as_uri(), str(TEMPLATE / "src"), " ".join(MUI), json.dumps(entries)],
                          cwd=work, capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr

    def scenario(script):
        (work / "scenario.mjs").write_text(world + script, encoding="utf-8")
        result = subprocess.run([node, "scenario.mjs"], cwd=work, capture_output=True, text=True, timeout=60,
                                check=False)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout.splitlines()[-1])

    return scenario


@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    return build_bundle(tmp_path_factory)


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
out({ starts: starts().length, text: textOf(), unlocks: posts('unlock').length,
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
await change(field('review-search'), '  zár & % ')
await new Promise(resolve => setTimeout(resolve, 600))
await settle()
out({ first: lists()[0], second, last: lists().at(-1), max: field('review-search').props.inputProps.maxLength,
  excludedFilter: checkbox('Excluded only') === undefined })
""")
    assert seen["first"] == "limit=50&offset=0" and seen["second"] == "limit=50&offset=50"
    assert seen["last"] == "limit=50&offset=0&group=Security&file=a.xlsx&duplicates=1&q=z%C3%A1r+%26+%25"
    assert seen["max"] == 200
    assert seen["excludedFilter"] is True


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


def test_edit_sends_only_the_changed_fields_and_has_no_group_field(bundle):
    seen = bundle("""
await open()
await click('Edit question N1')
const untouched = button('Save').props.disabled
await change(field('review-number'), ' ')
const unnumbered = button('Save').props.disabled
await change(field('review-number'), 'N1.1')
const groupField = field('review-question-group')
await click('Save')
await click('Edit question N2')
await change(field('review-text'), '   ')
const blank = button('Save').props.disabled
await change(field('review-text'), ' New text ')
await change(field('review-number'), '7.1')
const limits = ['review-text', 'review-number'].map(id => field(id).props.inputProps.maxLength)
await click('Save')
out({ untouched, unnumbered, blank, limits, groupField: groupField === undefined, sent: sent('PATCH'), dialogs: all('Dialog').length })
""")
    assert seen["untouched"] is True and seen["unnumbered"] is True and seen["blank"] is True
    assert seen["limits"] == [4000, 64] and seen["dialogs"] == 0 and seen["groupField"] is True
    assert seen["sent"] == [["/runs/7/review/questions/1", {"number": "N1.1"}],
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
        ["/runs/7/review/questions", {"after_id": 1, "text": "Added"}],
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
await change(checkbox('Possible duplicates'), true)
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


STALE = {"refused": 409, "body": {"error": "the list changed", "revision": 9}}


def test_every_write_sends_the_revision_of_the_read_it_came_from(bundle):
    seen = bundle("""
await open()
await click('Edit question N1')
await change(field('review-text'), 'Changed')
world.revision = 5
await click('Save')
await change(checkbox('Select question N2'), true)
await click('Exclude')
await click('Add a question after N1')
await change(field('review-text'), 'Added')
await click('Save')
out({ patch: revisions('PATCH'), post: revisions('POST') })
""")
    assert seen["patch"] == ["revision=4"]
    assert seen["post"] == ["revision=5", "revision=5"]


def test_a_dialog_keeps_the_revision_it_was_opened_on_while_the_rows_are_read_again(bundle):
    seen = bundle("""
await open()
await click('Edit question N1')
await change(field('review-text'), 'Changed')
world.revision = 8
await change(checkbox('Possible duplicates'), true)
await new Promise(resolve => setTimeout(resolve, 600))
await settle()
await click('Save')
await click('Edit question N2')
await change(field('review-text'), 'Other')
await click('Save')
out({ patch: revisions('PATCH') })
""")
    assert seen["patch"] == ["revision=4", "revision=8"]


def test_a_dialog_refused_for_a_changed_list_is_outdated_and_the_rows_are_read_again(bundle):
    seen = bundle("""
await open()
await click('Edit question N1')
await change(field('review-text'), 'My wording')
world.refuse['PATCH /runs/7/review/questions/1'] = """ + json.dumps(STALE) + """
world.rows = [row(1, { text_original: 'Changed by Ann' }), row(2)]
world.revision = 9
const read = lists().length
await click('Save')
const outdated = { text: textOf(), save: button('Save').props.disabled, typed: field('review-text').props.value }
delete world.refuse['PATCH /runs/7/review/questions/1']
await click('Cancel')
await click('Edit question N1')
const reopened = field('review-text').props.value
await change(field('review-text'), 'On the new text')
await click('Save')
out({ outdated, reread: lists().length > read, reopened, patch: sent('PATCH'), revisions: revisions('PATCH') })
""")
    assert "The list changed since you opened this. Close it and open it again." in seen["outdated"]["text"]
    assert seen["outdated"]["save"] is True and seen["outdated"]["typed"] == "My wording"
    assert seen["reread"] is True and seen["reopened"] == "Changed by Ann"
    assert [path for path, _ in seen["patch"]] == ["/runs/7/review/questions/1"] * 2
    assert seen["revisions"] == ["revision=4", "revision=9"]


def test_a_bulk_action_refused_for_a_changed_list_says_nothing_was_changed(bundle):
    seen = bundle("""
await open()
await change(checkbox('Select question N1'), true)
world.refuse['POST /runs/7/review/exclude'] = """ + json.dumps(STALE) + """
world.revision = 9
await click('Exclude')
out({ text: textOf(), revisions: revisions('POST') })
""")
    assert "The list changed, so nothing was changed. Check the list and try again." in seen["text"]
    assert seen["revisions"] == ["revision=4"]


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
const ticks = () => all('FormControlLabel').slice(1).map(n => [n.props.label, n.children[0].props.checked])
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


def test_a_renewal_long_after_a_refused_one_keeps_naming_the_holder_while_it_waits(bundle):
    seen = bundle(SLEEP + """
await open()
world.lock = held
await tick()
const waiting = await renewAfter(3600000)
out({ waiting, after: textOf() })
""")
    assert "Ann" in seen["waiting"] and "Ann" in seen["after"]


CONFIRM = "Confirm and start answering"


def test_confirm_sends_the_revision_of_the_summary_read(bundle):
    seen = bundle(f"""
await open()
await click('{CONFIRM}')
out({{ starts: starts().map(c => c.path) }})
""")
    assert seen["starts"] == ["/runs/7/start?revision=4"]


def test_a_confirm_refused_for_a_changed_list_reads_the_review_again_and_confirms_the_new_revision(bundle):
    seen = bundle(f"""
await open()
world.refuse['POST /runs/7/start'] = {json.dumps(STALE)}
world.revision = 9
const reads = calls.filter(c => c.path === '/runs/7/review').length
await click('{CONFIRM}')
const refused = textOf()
delete world.refuse['POST /runs/7/start']
const reread = calls.filter(c => c.path === '/runs/7/review').length - reads
await click('{CONFIRM}')
out({{ refused, reread, starts: starts().map(c => c.path) }})
""")
    assert "the list changed" in seen["refused"] and seen["reread"] == 1
    assert seen["starts"] == ["/runs/7/start?revision=4", "/runs/7/start?revision=9"]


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
    "await change(checkbox('Possible duplicates'), true)",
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
out({{ again, fixed, starts: starts().length }})
""")
    assert seen == {"again": True, "fixed": False, "starts": 1}


# The release that a review sends when it is left waits for the claim and the writes in flight, but never longer than
# the limit. The timer of the limit is held back here so that a test does not wait ten seconds.
LIMIT = """
const limits = []
const realSetTimeout = globalThis.setTimeout
const realClearTimeout = globalThis.clearTimeout
globalThis.setTimeout = (fn, ms, ...rest) => {
  if (ms !== 10000) return realSetTimeout(fn, ms, ...rest)
  limits.push({ fn, cleared: false })
  return limits.at(-1)
}
globalThis.clearTimeout = id => { if (id?.fn) id.cleared = true; else realClearTimeout(id) }
const exclude = async () => { await change(checkbox('Select question N1'), true); await click('Exclude') }
"""


def test_a_renewal_that_fails_keeps_the_claim_so_a_save_is_still_sent(bundle):
    seen = bundle("""
await open()
world.lock = { refused: 500, body: { error: 'boom' } }
await tick()
const failed = { text: textOf(), edit: Boolean(button('Edit question N1')), confirm: button('Confirm and start answering').props.disabled }
await change(checkbox('Select question N1'), true)
await click('Exclude')
const sentWhileFailing = sent('POST')
world.lock = mine
await tick()
out({ failed, sentWhileFailing, revisions: revisions('POST'), healed: textOf() })
""")
    assert "Could not take the edit lock" in seen["failed"]["text"]
    assert seen["failed"]["edit"] is True and seen["failed"]["confirm"] is False
    assert [path for path, _ in seen["sentWhileFailing"]] == ["/runs/7/review/exclude"]
    assert seen["revisions"] == ["revision=4"]
    assert "Could not take the edit lock" not in seen["healed"]


def test_a_leaving_review_releases_after_the_write_in_flight_ends_and_stops_its_timer(bundle):
    seen = bundle(LIMIT + """
let end
world.refuse['POST /runs/7/review/exclude'] = new Promise(resolve => { end = resolve })
await open()
await exclude()
await unmount()
const early = { unlocks: posts('unlock').length, timers: limits.length }
end({})
await settle()
const order = calls.filter(c => c.method === 'POST').map(c => c.path.split('?')[0].split('/').at(-1))
out({ early, unlocks: posts('unlock').length, cleared: limits[0].cleared, order })
""")
    assert seen["early"] == {"unlocks": 0, "timers": 1}
    assert seen["unlocks"] == 1 and seen["cleared"] is True
    assert seen["order"] == ["lock", "exclude", "unlock"]


# The language picker and the table write on their own, so both can have a write in flight and either can end first.
TWO_WRITES = """
let endLanguage, endTable
const startBoth = async () => {
  world.refuse['POST /runs/7/language'] = new Promise(resolve => { endLanguage = () => resolve({}) })
  await change(field('run-language'), 'fr')
  world.refuse['POST /runs/7/review/exclude'] = new Promise(resolve => { endTable = () => resolve({}) })
  await exclude()
}
"""
END_ORDERS = pytest.mark.parametrize("order", ["[endTable, endLanguage]", "[endLanguage, endTable]"],
                                     ids=["table-ends-first", "picker-ends-first"])


@END_ORDERS
def test_confirm_waits_until_every_write_in_flight_ends(bundle, order):
    seen = bundle(LIMIT + TWO_WRITES + f"""
await open()
const confirm = () => button('{CONFIRM}').props.disabled
await startBoth()
const [first, second] = {order}
first()
await settle()
const oneLeft = confirm()
second()
await settle()
out({{ oneLeft, noneLeft: confirm() }})
""")
    assert seen == {"oneLeft": True, "noneLeft": False}


@END_ORDERS
def test_a_leaving_review_releases_only_after_every_write_in_flight_ends(bundle, order):
    seen = bundle(LIMIT + TWO_WRITES + f"""
await open()
await exclude()
await startBoth()
const [first, second] = {order}
first()
await settle()
await unmount()
const early = posts('unlock').length
second()
await settle()
const order = calls.filter(c => c.method === 'POST').map(c => c.path.split('?')[0].split('/').at(-1))
out({{ early, unlocks: posts('unlock').length, cleared: limits[0].cleared, order }})
""")
    assert (seen["early"], seen["unlocks"], seen["cleared"]) == (0, 1, True)
    assert seen["order"] == ["lock", "exclude", "language", "exclude", "unlock"]


def test_a_write_that_never_answers_delays_the_release_only_until_the_limit(bundle):
    seen = bundle(LIMIT + """
world.refuse['POST /runs/7/review/exclude'] = new Promise(() => {})
await open()
await exclude()
await unmount()
await open()
const waiting = { locks: posts('lock').length, unlocks: posts('unlock').length, edit: Boolean(button('Edit question N1')) }
limits[0].fn()
await settle()
out({ waiting, locks: posts('lock').length, unlocks: posts('unlock').length, edit: Boolean(button('Edit question N1')) })
""")
    assert seen["waiting"] == {"locks": 1, "unlocks": 0, "edit": False}
    assert (seen["locks"], seen["unlocks"], seen["edit"]) == (2, 1, True)


def test_a_leaving_review_releases_at_once_when_nothing_is_in_flight(bundle):
    seen = bundle(LIMIT + """
await open()
await unmount()
out({ unlocks: posts('unlock').length, cleared: limits[0].cleared })
""")
    assert seen == {"unlocks": 1, "cleared": True}


@pytest.mark.parametrize("persisted", [True, False], ids=["from-the-cache", "a-new-load"])
def test_a_page_shown_again_from_the_cache_claims_the_lock_and_reads_the_list_again(bundle, persisted):
    seen = bundle(f"const persisted = {json.dumps(persisted)}\n" + """
await open()
listeners.pagehide({ persisted })
await settle()
world.rows = [row(1, { text_original: 'Changed by Ann' }), row(2)]
const before = { locks: posts('lock').length, summaries: calls.filter(c => c.path === '/runs/7/review').length, lists: lists().length }
listeners.pageshow({ persisted })
await settle()
const order = calls.filter(c => c.method === 'POST').map(c => c.path.split('/').at(-1))
out({ order, locks: posts('lock').length - before.locks, lists: lists().length - before.lists,
  summaries: calls.filter(c => c.path === '/runs/7/review').length - before.summaries,
  shown: textOf().includes('Changed by Ann'), edit: Boolean(button('Edit question N1')) })
""")
    if persisted:
        assert seen["order"] == ["lock", "unlock", "lock"]
        assert (seen["locks"], seen["lists"], seen["summaries"], seen["shown"]) == (1, 1, 1, True)
    else:
        assert seen["order"] == ["lock", "unlock"]
        assert (seen["locks"], seen["lists"], seen["summaries"], seen["shown"]) == (0, 0, 0, False)
    assert seen["edit"] is True


def test_a_viewer_page_shown_again_from_the_cache_takes_no_lock(bundle):
    seen = bundle("""
await open({ can_edit: false })
listeners.pageshow?.({ persisted: true })
await settle()
out({ locks: posts('lock').length, listeners: Object.keys(listeners) })
""")
    assert seen == {"locks": 0, "listeners": []}


LANGUAGE_POSTS = "calls.filter(c => c.path.split('?')[0] === '/runs/7/language')"


def test_the_language_chosen_in_review_changes_the_label_of_the_page_and_the_summary(bundle):
    seen = bundle(f"""
await open()
const before = {{ picker: field('run-language').props.value, text: textOf() }}
await change(field('run-language'), 'fr')
out({{ before, posted: {LANGUAGE_POSTS}.map(c => [c.path, c.body]),
  picker: field('run-language').props.value, text: textOf() }})
""")
    assert seen["before"]["picker"] == "hu"
    assert "Language Hungarian" in seen["before"]["text"] and "Language: Hungarian." in seen["before"]["text"]
    assert seen["posted"] == [["/runs/7/language?revision=4", {"language": "fr"}]] and seen["picker"] == "fr"
    assert "Language French" in seen["text"] and "Language: French." in seen["text"]
    assert "Language Hungarian" not in seen["text"] and "Language: Hungarian." not in seen["text"]


def test_the_language_in_review_is_one_picker_that_reads_the_summary_and_the_rows_again_after_the_write(bundle):
    seen = bundle("""
await open()
const pickers = () => all('TextField').filter(n => n.props.id === 'run-language').length
const summaries = () => calls.filter(c => c.path === '/runs/7/review').length
const rowReads = () => lists().length
const before = { pickers: pickers(), summaries: summaries(), rowReads: rowReads() }
world.revision = 5
await change(field('run-language'), 'fr')
out({ before, pickers: pickers(), summaries: summaries(), rowReads: rowReads() })
""")
    assert seen["before"]["pickers"] == 1 and seen["pickers"] == 1
    assert seen["summaries"] == seen["before"]["summaries"] + 1 and seen["rowReads"] == seen["before"]["rowReads"] + 1


def test_the_next_language_write_sends_the_revision_of_the_read_that_followed_the_last_one(bundle):
    seen = bundle(f"""
await open()
world.revision = 5
await change(field('run-language'), 'fr')
world.revision = 6
await change(field('run-language'), 'de')
out({{ paths: {LANGUAGE_POSTS}.map(c => c.path) }})
""")
    assert seen["paths"] == ["/runs/7/language?revision=4", "/runs/7/language?revision=5"]


def test_a_language_refused_for_a_changed_list_reads_the_review_again_says_so_and_writes_with_the_new_revision(bundle):
    seen = bundle(f"""
await open()
world.refuse['POST /runs/7/language'] = {json.dumps(STALE)}
world.revision = 9
const reads = calls.filter(c => c.path === '/runs/7/review').length
await change(field('run-language'), 'fr')
const refused = {{ text: textOf(), picker: field('run-language').props.value,
  reread: calls.filter(c => c.path === '/runs/7/review').length - reads }}
delete world.refuse['POST /runs/7/language']
await change(field('run-language'), 'fr')
out({{ refused, paths: {LANGUAGE_POSTS}.map(c => c.path), picker: field('run-language').props.value }})
""")
    assert "the list changed" in seen["refused"]["text"] and seen["refused"]["picker"] == "hu"
    assert seen["refused"]["reread"] == 1
    assert seen["paths"] == ["/runs/7/language?revision=4", "/runs/7/language?revision=9"] and seen["picker"] == "fr"


def test_a_language_refused_for_another_editors_lock_names_the_holder_and_keeps_the_label(bundle):
    seen = bundle("""
await open()
world.refuse['POST /runs/7/language'] = held
await change(field('run-language'), 'fr')
out({ text: textOf(), picker: field('run-language').props.value })
""")
    assert "another editor is reviewing the questions" in seen["text"] and seen["picker"] == "hu"


def test_the_language_picker_is_held_while_another_editor_holds_the_lock_and_comes_back_with_the_lock(bundle):
    seen = bundle("""
await open()
const free = field('run-language').props.disabled
world.lock = held
await tick()
const held_ = field('run-language').props.disabled
world.lock = mine
await tick()
out({ free, held: held_, back: field('run-language').props.disabled })
""")
    assert seen == {"free": False, "held": True, "back": False}


@pytest.mark.parametrize("read", ["new Promise(() => {})", "{ refused: 500, body: { error: 'boom' } }"],
                         ids=["pending", "failed"])
def test_the_language_picker_waits_until_the_summary_is_read(bundle, read):
    seen = bundle(f"""
await open()
const before = field('run-language').props.disabled
world.refuse['GET /runs/7/review'] = {read}
await change(checkbox('Select question N1'), true)
await click('Exclude')
out({{ before, after: field('run-language').props.disabled }})
""")
    assert seen == {"before": False, "after": True}


def test_the_language_picker_is_held_while_a_write_of_the_picker_is_in_flight(bundle):
    seen = bundle("""
await open()
let answer
world.refuse['POST /runs/7/language'] = new Promise(resolve => { answer = resolve })
const pending = change(field('run-language'), 'fr')
await settle()
const during = { picker: field('run-language').props.disabled, confirm: button('Confirm and start answering').props.disabled }
answer({ refused: 500, body: { error: 'boom' } })
await pending
await settle()
out({ during, after: field('run-language').props.disabled })
""")
    assert seen["during"] == {"picker": True, "confirm": True} and seen["after"] is False


def test_a_viewer_gets_no_language_picker_in_review(bundle):
    seen = bundle("""
await open({ can_edit: false })
out({ picker: field('run-language') === undefined, posts: calls.filter(c => c.method === 'POST').length })
""")
    assert seen == {"picker": True, "posts": 0}


def test_the_language_after_review_is_one_picker_and_is_sent_without_a_revision(bundle):
    seen = bundle(f"""
world.status = 'checking_config'
await open()
const pickers = all('TextField').filter(n => n.props.id === 'run-language').length
await change(field('run-language'), 'fr')
out({{ pickers, paths: {LANGUAGE_POSTS}.map(c => c.path), review: calls.filter(c => c.path === '/runs/7/review').length }})
""")
    assert seen == {"pickers": 1, "paths": ["/runs/7/language"], "review": 0}


def test_the_language_picker_is_only_for_runs_with_questions(bundle):
    seen = bundle("""
world.status = 'extracting'
await open()
out({ picker: field('run-language') === undefined })
""")
    assert seen == {"picker": True}


def test_cancel_in_review_posts_the_cancel_without_a_lock_or_a_revision_and_works_under_another_editors_lock(bundle):
    seen = bundle("""
await open()
world.lock = held
await tick()
const cancel = button('Cancel')
const disabled = cancel.props.disabled
await click('Cancel')
out({ disabled, posts: calls.filter(c => c.path.startsWith('/runs/7/cancel')).map(c => c.path),
  confirm: button('Confirm and start answering')?.props.disabled })
""")
    assert seen["disabled"] is False and seen["posts"] == ["/runs/7/cancel"]


def test_cancel_in_review_is_one_button_for_editors_and_none_for_a_viewer(bundle):
    seen = bundle("""
await open()
const cancels = () => all('Button').filter(n => textOf(n.children) === 'Cancel').length
const asEditor = cancels()
await unmount()
await open({ can_edit: false })
out({ asEditor, asViewer: cancels() })
""")
    assert seen == {"asEditor": 1, "asViewer": 0}


def test_a_draft_run_with_files_offers_start_run_and_cancel_to_an_editor_and_each_posts_its_route(bundle):
    seen = bundle("""
world.status = 'draft'
world.filesCount = 2
await open()
const names = all('Button').map(n => textOf(n.children)).filter(t => t === 'Start run' || t === 'Cancel')
await click('Start run')
await click('Cancel')
out({ names, posts: calls.filter(c => c.method === 'POST').map(c => c.path) })
""")
    assert seen == {"names": ["Start run", "Cancel"], "posts": ["/runs/7/start", "/runs/7/cancel"]}


def test_a_draft_run_without_files_offers_cancel_but_no_start_run(bundle):
    seen = bundle("""
world.status = 'draft'
await open()
out({ start: button('Start run') === undefined, cancel: button('Cancel') !== undefined })
""")
    assert seen == {"start": True, "cancel": True}


def test_a_run_waiting_for_the_user_offers_one_cancel_to_an_editor_that_posts_it(bundle):
    seen = bundle("""
world.status = 'waiting_user'
await open()
const cancels = all('Button').filter(n => textOf(n.children) === 'Cancel').length
await click('Cancel')
out({ cancels, posts: calls.filter(c => c.method === 'POST').map(c => c.path) })
""")
    assert seen == {"cancels": 1, "posts": ["/runs/7/cancel"]}


# Scripts for the run that waits for clarification: the config of the run with two open lines, and the config after
# the answers (one line left clear).
CLARIFICATION_WORLD = """
const doc = (key, name) => ({ kind: 'document', source_id: 3, key, name, score: 0.9 })
const openLines = [
  { position: 0, text: 'Statement of Applicability', outcome: 'clear', options: [doc('soa', 'SoA 2024')] },
  { position: 1, text: 'policy', outcome: 'choose', options: [doc('p1', 'Policy A'), doc('p2', 'Policy B')] },
  { position: 2, text: 'xyz', outcome: 'none', options: [] },
]
world.status = 'waiting_clarification'
world.config = { id: 5, current_version: 2, exclusion_check: { open: 2, lines: openLines } }
world.answered = { id: 5, current_version: 3, exclusion_check: { open: 0, lines: [
  { position: 0, text: 'Statement of Applicability', outcome: 'clear', options: [doc('soa', 'SoA 2024')] },
] } }
const names = () => all('Button').map(n => textOf(n.children))
const enabled = name => { const node = button(name); return Boolean(node) && !node.props.disabled }
"""


def test_a_waiting_run_shows_its_clear_line_with_the_match_and_asks_about_the_other_lines(bundle):
    seen = bundle(CLARIFICATION_WORLD + """
await open()
out({ text: textOf(), cancels: names().filter(t => t === 'Cancel').length, continues: names().filter(t => t === 'Continue').length })
""")
    assert "Waiting for clarification" in seen["text"]
    assert "Statement of Applicability → SoA 2024" in seen["text"]
    assert "Which documents does this line mean?" in seen["text"]
    assert "Policy A" in seen["text"] and "Policy B" in seen["text"]
    assert "No document matches this line." in seen["text"]
    assert (seen["cancels"], seen["continues"]) == (1, 1)


def test_continue_stays_off_while_a_line_is_open_and_posts_after_the_answers_are_saved(bundle):
    seen = bundle(CLARIFICATION_WORLD + """
await open()
const before = enabled('Continue')
const picks = all('Checkbox').filter(n => n.props.size === 'small')
await change(picks[0], true)
const remove = all('FormControlLabel').filter(n => n.props.label === 'Remove the line')[1].children[0]
await change(remove, true)
await click('Save answers')
const answer = calls.find(c => c.path === '/configs/5/exclusions/answers')
const after = enabled('Continue')
await click('Continue')
out({ before, after, body: answer.body, posts: calls.filter(c => c.method === 'POST').map(c => c.path) })
""")
    assert seen["before"] is False and seen["after"] is True
    assert seen["body"] == {"base_version": 2, "answers": [
        {"position": 1, "text": "policy", "pick": [{"kind": "document", "source_id": 3, "key": "p1"}]},
        {"position": 2, "text": "xyz", "remove": True},
    ]}
    assert seen["posts"] == ["/configs/5/exclusions/answers", "/runs/7/continue"]


def test_a_line_without_a_match_can_be_written_again(bundle):
    seen = bundle(CLARIFICATION_WORLD + """
await open()
await change(field('check-rephrase-2'), '  Information Security Policy ')
await click('Save answers')
out(calls.find(c => c.path === '/configs/5/exclusions/answers').body)
""")
    assert seen["answers"] == [{"position": 2, "text": "xyz", "rephrase": "Information Security Policy"}]


def test_save_answers_stays_off_with_no_choice_and_a_changed_catalog_shows_the_conflict_with_reload(bundle):
    seen = bundle(CLARIFICATION_WORLD + """
await open()
const idle = enabled('Save answers')
await change(field('check-rephrase-2'), 'new text')
world.refuse['POST /configs/5/exclusions/answers'] = { refused: 409, body: { error: 'the exclusions or the catalog changed, reload' } }
await click('Save answers')
out({ idle, text: textOf(), reload: enabled('Reload'), continues: enabled('Continue') })
""")
    assert seen["idle"] is False
    assert "The exclusions or the catalog changed." in seen["text"]
    assert seen["reload"] is True and seen["continues"] is False


# A conflict between the guidance and an exclusion, and a sheet limit that names no sheet of the run.
CONFLICT_WORLD = CLARIFICATION_WORLD + """
const conflict = { guidance_line: 1, guidance_text: 'Use the SoA.', position: 0, exclusion: 'SoA', name: 'SoA 2024.pdf', sheet: null, lifts: true }
const checked = (version, open, conflicts) => ({ id: 5, current_version: version, exclusion_check: { open, lines: [], conflicts, limits: [] } })
const sheets = ['Access Control', 'Page 1']
const offered = id => field(id).children.filter(n => n.type === 'MenuItem').map(n => n.props.value)
const answer = () => calls.find(c => c.path === '/configs/5/exclusions/answers')
const props = canEdit => ({ configId: 5, baseVersion: 2, canEdit, check: checked(2, 1, [conflict]).exclusion_check })
const controls = () => ['RadioGroup', 'Radio', 'TextField', 'Checkbox', 'Button'].reduce((n, type) => n + all(type).length, 0)
"""
LIMIT_WORLD = CONFLICT_WORLD + """
world.sheetCheck = { version: 2, sheets, limits: [{ target: 'exclusion', position: 0, sheet: 'Legacy' }] }
world.config = checked(2, 0, [])
world.answered = checked(3, 0, [])
"""


def test_a_conflict_offers_four_choices_and_a_limit_choice_needs_a_sheet_before_save(bundle):
    seen = bundle(CONFLICT_WORLD + """
await mount(ui.ExclusionCheck, props(true))
const values = all('FormControlLabel').map(n => n.props.value).filter(Boolean)
const idle = enabled('Save answers')
const fieldsBefore = all('TextField').length
await change(all('RadioGroup')[0], 'limit_exclusion')
const noSheet = enabled('Save answers')
const selects = all('TextField').filter(n => n.props.select).length
await change(field('check-conflict-1-0-name'), 'Legacy')
const withSheet = enabled('Save answers')
await click('Save answers')
out({ values, idle, fieldsBefore, noSheet, selects, withSheet, body: answer().body })
""")
    assert seen["values"] == ["exclusion", "guidance", "limit_exclusion", "limit_guidance"]
    assert (seen["idle"], seen["fieldsBefore"], seen["noSheet"], seen["withSheet"]) == (False, 0, False, True)
    assert seen["selects"] == 0
    assert seen["body"] == {"base_version": 2, "answers": [], "conflicts": [
        {"guidance_line": 1, "position": 0, "text": "Use the SoA.", "keep": "limit_exclusion", "sheet": "Legacy"}]}


def test_a_conflict_whose_guidance_line_would_lift_nothing_offers_three_choices(bundle):
    seen = bundle(CONFLICT_WORLD + """
await mount(ui.ExclusionCheck, { ...props(true), check: checked(2, 1, [{ ...conflict, lifts: false }]).exclusion_check })
out(all('FormControlLabel').map(n => n.props.value).filter(Boolean))
""")
    assert seen == ["exclusion", "guidance", "limit_exclusion"]


def test_a_viewer_reads_a_conflict_and_a_sheet_limit_with_no_control(bundle):
    seen = bundle(CONFLICT_WORLD + """
await mount(ui.ExclusionCheck, { ...props(false), sheetCheck: { version: 2, sheets, limits: [{ target: 'guidance', guidance_line: 0, sheet: 'Legacy' }] } })
out({ text: textOf(), controls: controls() })
""")
    assert 'names SoA 2024.pdf, which the exclusion "SoA" leaves out.' in seen["text"]
    assert 'No sheet of this questionnaire is named "Legacy".' in seen["text"]
    assert seen["controls"] == 0


def test_a_check_with_conflicts_and_no_text_line_is_shown(bundle):
    seen = bundle(CONFLICT_WORLD + """
await mount(ui.ExclusionCheck, props(true))
out(textOf())
""")
    assert "Check of the exclusions" in seen
    assert "1 conflict needs a choice." in seen
    assert 'Guidance: "Use the SoA."' in seen


def test_a_run_waiting_on_a_sheet_limit_offers_its_sheets_and_a_typed_name_and_continues_after_the_save(bundle):
    seen = bundle(LIMIT_WORLD + """
await open()
const before = enabled('Continue')
const text = textOf()
const listed = offered('check-limit-exclusion-0-pick')
const removable = Boolean(checkbox('Remove the limit'))
await change(field('check-limit-exclusion-0-name'), ' Page 250 ')
const unsaved = enabled('Continue')
await click('Save answers')
out({ before, text, listed, removable, unsaved, body: answer().body, after: enabled('Continue') })
""")
    assert 'No sheet of this questionnaire is named "Legacy".' in seen["text"]
    assert "1 sheet limit names no sheet." in seen["text"]
    assert seen["listed"] == ["Access Control", "Page 1"] and seen["removable"] is True
    assert (seen["before"], seen["unsaved"], seen["after"]) == (False, False, True)
    assert seen["body"] == {"base_version": 2, "answers": [], "limits": [
        {"target": "exclusion", "position": 0, "sheet": "Legacy", "to": "Page 250"}]}


@pytest.mark.parametrize("act, to", [
    ("await change(field('check-limit-exclusion-0-pick'), 'Page 1')", "Page 1"),
    ("await change(checkbox('Remove the limit'), true)", None),
], ids=["sheet from the list", "limit removed"])
def test_a_run_waiting_on_a_sheet_limit_saves_the_chosen_answer(bundle, act, to):
    seen = bundle(LIMIT_WORLD + f"""
await open()
{act}
await click('Save answers')
out(answer().body.limits)
""")
    assert seen == [{"target": "exclusion", "position": 0, "sheet": "Legacy", "to": to}]


def test_a_run_waiting_on_a_conflict_shows_it_keeps_continue_off_and_offers_the_sheets_of_the_run(bundle):
    seen = bundle(CONFLICT_WORLD + """
world.sheetCheck = { version: 2, sheets, limits: [] }
world.config = checked(2, 1, [conflict])
await open()
const text = textOf()
const before = enabled('Continue')
await change(all('RadioGroup')[0], 'limit_guidance')
out({ text, before, listed: offered('check-conflict-1-0-pick') })
""")
    assert 'Guidance: "Use the SoA." names SoA 2024.pdf' in seen["text"]
    assert seen["before"] is False
    assert seen["listed"] == ["Access Control", "Page 1"]


def test_a_reload_after_a_saved_limit_answer_shows_no_limit_row_and_lets_the_run_continue(bundle):
    seen = bundle(LIMIT_WORLD + """
await open()
const asked = textOf().includes('No sheet of this questionnaire')
await change(field('check-limit-exclusion-0-name'), 'Page 9')
await click('Save answers')
await unmount()
await open()
out({ asked, text: textOf(), continues: enabled('Continue') })
""")
    assert seen["asked"] is True
    assert "No sheet of this questionnaire" not in seen["text"]
    assert seen["continues"] is True


def test_a_waiting_run_whose_config_was_deleted_says_so_and_offers_cancel_only(bundle):
    seen = bundle(CLARIFICATION_WORLD + """
world.refuse['GET /configs/5'] = { refused: 404, body: { error: 'config not found' } }
await open()
out({ text: textOf(), names: names().filter(t => t === 'Cancel' || t === 'Continue') })
""")
    assert "The config of this run was deleted." in seen["text"]
    assert seen["names"] == ["Cancel"]


def test_a_viewer_sees_the_questions_of_a_waiting_run_without_any_control(bundle):
    seen = bundle(CLARIFICATION_WORLD + """
await open({ can_edit: false })
out({ text: textOf(), names: names().filter(t => ['Cancel', 'Continue', 'Save answers'].includes(t)),
  boxes: all('Checkbox').filter(n => !n.props.disabled).length, posts: calls.filter(c => c.method === 'POST').length })
""")
    assert "Which documents does this line mean?" in seen["text"]
    assert (seen["names"], seen["boxes"], seen["posts"]) == ([], 0, 0)


def test_a_waiting_run_is_not_polled(bundle):
    seen = bundle(CLARIFICATION_WORLD + """
await open()
out({ timers: timers.size })
""")
    assert seen == {"timers": 0}


@pytest.mark.parametrize("status", ["paused", "failed"])
def test_the_notice_of_a_paused_or_failed_run_cancels_it_for_an_editor(bundle, status):
    seen = bundle(f"""
world.status = '{status}'
await open()
const cancels = all('Button').filter(n => textOf(n.children) === 'Cancel').length
await click('Cancel')
out({{ cancels, posts: calls.filter(c => c.method === 'POST').map(c => c.path) }})
""")
    assert seen == {"cancels": 1, "posts": ["/runs/7/cancel"]}


@pytest.mark.parametrize("status", ["draft", "waiting_user", "waiting_clarification", "paused", "failed"])
def test_a_viewer_gets_no_start_run_or_cancel_button_on_a_run_that_waits_or_stopped(bundle, status):
    seen = bundle(f"""
world.status = '{status}'
world.filesCount = 2
await open({{ can_edit: false }})
const names = all('Button').map(n => textOf(n.children)).filter(t => t === 'Start run' || t.startsWith('Cancel'))
out({{ names, posts: calls.filter(c => c.method === 'POST').length }})
""")
    assert seen == {"names": [], "posts": 0}


def test_a_viewer_gets_no_language_picker_after_review(bundle):
    seen = bundle("""
world.status = 'checking_config'
await open({ can_edit: false })
out({ picker: field('run-language') === undefined, posts: calls.filter(c => c.method === 'POST').length })
""")
    assert seen == {"picker": True, "posts": 0}


def test_a_viewer_sees_the_language_chosen_in_review(bundle):
    seen = bundle("""
world.reviewLanguage = 'fr'
await open({ can_edit: false })
out(textOf())
""")
    assert "Language French" in seen and "Language: French." in seen


def test_after_confirm_the_page_names_the_language_that_the_answers_use(bundle):
    seen = bundle("""
world.reviewLanguage = 'fr'
await open()
const inReview = textOf()
world.status = 'checking_config'
await click('Confirm and start answering')
out({ inReview, after: textOf() })
""")
    assert "Language French" in seen["inReview"]
    assert "Language Hungarian" in seen["after"] and "Language French" not in seen["after"]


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
