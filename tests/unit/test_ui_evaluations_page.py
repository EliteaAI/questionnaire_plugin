"""The Evaluation page and its Rail entry, run in node: the page is bundled with a stand-in for React and MUI (the
one of test_ui_review.py), rendered and clicked against a scripted server. The tests need node and the UI
dependencies (``npm ci`` in static/ui/template) and skip without them."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from plugins.questionnaire_plugin.core.evaluation.gold import DEFAULT_MAPPING
from plugins.questionnaire_plugin.tests.unit.test_ui_review import MUI, REACT

TEMPLATE = Path(__file__).resolve().parents[2] / "static" / "ui" / "template"

# The API client records each call and each platform upload, and answers from the scripted server. A `refused`
# answer with no body stands for a gateway cut.
API = """
export const calls = []
export const uploads = []
let handler
export const serve = next => { handler = next }
export const ACCESS_DENIED_MESSAGE = 'no access'
const send = method => async (path, body, options) => {
  calls.push({ method, path, body, options })
  const answer = await handler(method, path)
  if (!answer?.refused) return answer
  throw Object.assign(new Error(answer.body?.error ?? 'gateway'), { status: answer.refused, body: answer.body })
}
export const apiGet = (path, options) => send('GET')(path, undefined, options)
export const apiPost = send('POST')
export const apiPut = send('PUT')
export const apiPatch = send('PATCH')
export const apiDelete = send('DELETE')
export const apiDownloadUrl = path => path
export const uploadToPlatform = async (path, file, name) => { uploads.push({ path, file: file.name, name }) }
"""

BUILD = """
const [esbuild, src, mui] = process.argv.slice(2)
const { default: bundler } = await import(esbuild)
const { readFileSync } = await import('node:fs')
const shims = {
  react: readFileSync('react.shim', 'utf8'), api: readFileSync('api.shim', 'utf8'), icon: "export default 'Icon'",
  mui: mui.split(' ').map(name => `export const ${name} = '${name}'`).join('\\n'),
}
const names = { react: 'react', 'react/jsx-runtime': 'react', '@mui/material': 'mui' }
const entry = [['EvaluationsPage', 'pages/EvaluationsPage'], ['Rail', 'components/Rail']]
  .map(([name, file]) => `export { default as ${name} } from '${src}/${file}.jsx'`)
  .concat("export * from 'react'", `export { calls, uploads, serve } from '${src}/lib/api.js'`).join('\\n')
await bundler.build({
  stdin: { contents: entry, resolveDir: src }, bundle: true, format: 'esm', jsx: 'automatic', outfile: 'bundle.mjs',
  plugins: [{ name: 'shims', setup(build) {
    build.onResolve({ filter: /^react(\\/jsx-runtime)?$|^@mui\\/|lib\\/api\\.js$/ }, ({ path }) => ({
      path: names[path] || (path.startsWith('@mui/icons') ? 'icon' : 'api'), namespace: 'shim',
    }))
    build.onLoad({ filter: /.*/, namespace: 'shim' }, ({ path }) => ({ contents: shims[path], loader: 'js' }))
  } }],
})
"""

# One gold set, one run and one evaluation on a scripted server; a scenario changes `world` and reads the calls and the page.
WORLD = """
import * as ui from './bundle.mjs'
const { EvaluationsPage, Rail, mount, settle, all, click, change, textOf, calls, uploads, serve } = ui
const timers = new Map()
let timerId = 0
globalThis.setTimeout = (fn, ms) => { timers.set(++timerId, { fn, ms }); return timerId }
globalThis.clearTimeout = id => timers.delete(id)
globalThis.window = { location: { hash: '' } }
const tick = async () => {
  for (const [id, timer] of [...timers]) { timers.delete(id); timer.fn() }
  await settle()
}
const world = {
  cut: false, scores: { version: 2, coverage: 0.5 },
  evals: [{ id: 11, gold_set_id: 5, run_id: 9, scores: { coverage: 0.5 }, created_at: null }],
}
serve((method, path) => {
  const route = path.split('?')[0]
  if (method === 'GET' && route === '/gold-sets') return { items: [{ id: 5, name: 'Brind', question_count: 2 }] }
  if (method === 'GET' && route === '/runs') return { items: [{ id: 9, name: 'Run nine', status: 'done' }] }
  if (method === 'GET' && route === '/evaluations') return { items: world.evals }
  if (method === 'POST' && route === '/gold-sets/uploads') return { bucket: 'b', path: '/artifacts/b', prefix: 'gold/3/', field: 'file' }
  if (method === 'POST' && route === '/gold-sets') return { id: 6, name: 'Brind' }
  if (method === 'POST' && route === '/evaluations') return world.cut ? { refused: 504, body: null } : { id: 12 }
  const one = route.match(/^\\/evaluations\\/(\\d+)$/)
  if (one) return { id: Number(one[1]), gold_set_id: 5, run_id: 9, scores: world.scores, created_at: null, compared_to_evaluation_id: null }
  return {}
})
const admin = { is_admin: true }
const field = label => all('TextField').find(node => node.props.label === label)
const posts = () => calls.filter(c => c.method === 'POST').map(c => c.path)
const lists = () => calls.filter(c => c.method === 'GET' && c.path.startsWith('/evaluations?')).length
const out = value => console.log(JSON.stringify(value))
"""


@pytest.fixture(scope="module")
def bundle(tmp_path_factory):
    node = shutil.which("node")
    esbuild = TEMPLATE / "node_modules" / "esbuild" / "lib" / "main.js"
    if not node or not esbuild.exists():
        pytest.skip("node or the UI dependencies are not installed")
    work = tmp_path_factory.mktemp("evaluations_ui")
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


def test_the_rail_shows_the_evaluation_entry_to_an_admin_and_not_to_anyone_else(bundle):
    seen = bundle("""
const entries = () => all('Box').filter(node => node.props.href === '#evaluations').map(node => textOf(node.children))
await mount(Rail, { projectLabel: 'P', current: 'runs', isAdmin: true, canEdit: true })
const forAdmin = entries()
await mount(Rail, { projectLabel: 'P', current: 'runs', isAdmin: false, canEdit: true })
out({ admin: forAdmin, other: entries(), text: textOf() })
""")
    assert len(seen["admin"]) == 1 and seen["admin"][0].startswith("Evaluation")
    assert seen["other"] == [] and "Evaluation" not in seen["text"]


def test_a_non_admin_gets_the_restriction_text_and_no_api_call(bundle):
    seen = bundle("""
await mount(EvaluationsPage, { me: { is_admin: false } })
const home = textOf()
await mount(EvaluationsPage, { me: { is_admin: false }, view: 'evaluation', id: '11' })
await mount(EvaluationsPage, { me: null, view: 'compare', a: '1', b: '2' })
out({ home, calls: calls.length })
""")
    assert seen["home"] == "Only project admins can open the evaluations."
    assert seen["calls"] == 0


def test_the_load_card_uploads_to_the_platform_then_creates_the_gold_set_with_a_json_body(bundle):
    seen = bundle("""
await mount(EvaluationsPage, { me: admin })
const file = { name: 'gold.xlsx' }
all('input').find(node => node.props.type === 'file').props.onChange({ target: { files: [file] } })
await settle()
await change(field('Name'), 'Brind')
await click('Load the gold set')
const create = calls.find(c => c.method === 'POST' && c.path === '/gold-sets')
out({ posts: posts(), uploads, body: create.body, text: textOf() })
""")
    assert seen["posts"] == ["/gold-sets/uploads", "/gold-sets"]
    assert seen["uploads"] == [{"path": "/artifacts/b", "file": "gold.xlsx", "name": "gold/3/gold.xlsx"}]
    assert seen["body"] == {"name": "Brind", "file": "gold.xlsx", "mapping": DEFAULT_MAPPING}


def test_start_with_a_gateway_cut_asks_the_list_until_the_new_evaluation_shows_then_opens_it(bundle):
    seen = bundle("""
world.cut = true
await mount(EvaluationsPage, { me: admin })
await change(field('Gold set'), '5')
await change(field('Run'), '9')
await click('Start')
const afterStart = { lists: lists(), waiting: timers.size, hash: window.location.hash, text: textOf() }
await tick()
const stillWaiting = { lists: lists(), waiting: timers.size, hash: window.location.hash }
world.evals = [...world.evals, { id: 12, gold_set_id: 5, run_id: 9, scores: {}, created_at: null }]
await tick()
out({ afterStart, stillWaiting, done: { lists: lists(), waiting: timers.size, hash: window.location.hash } })
""")
    assert seen["afterStart"]["lists"] == 1 and seen["afterStart"]["waiting"] == 1 and seen["afterStart"]["hash"] == ""
    assert "Evaluating." in seen["afterStart"]["text"]
    assert seen["stillWaiting"] == {"lists": 2, "waiting": 1, "hash": ""}
    assert seen["done"] == {"lists": 3, "waiting": 0, "hash": "evaluations/12"}


def test_start_with_an_answer_opens_the_new_evaluation_without_polling(bundle):
    seen = bundle("""
await mount(EvaluationsPage, { me: admin })
await change(field('Gold set'), '5')
await change(field('Run'), '9')
await click('Start')
out({ hash: window.location.hash, waiting: timers.size, posts: posts() })
""")
    assert seen == {"hash": "evaluations/12", "waiting": 0, "posts": ["/evaluations"]}


def test_the_detail_lists_the_worst_questions_and_the_unscored_groups(bundle):
    seen = bundle("""
world.scores = { version: 2, coverage: 0.5,
  worst: [{ group: 'Legal', client_number: '1.1', outcome: 'wrong', grade: 'Wrong' },
    { group: '', client_number: '2', outcome: 'reference_miss', grade: null }],
  unscored_groups: [{ group: 'Site', questions: 3 }] }
await mount(EvaluationsPage, { me: admin, view: 'evaluation', id: '11' })
const tables = Object.fromEntries(all('caption').map(node => [textOf(node.children), true]))
out({ text: textOf(), tables })
""")
    assert "Worst questions" in seen["tables"] and "Unscored groups" in seen["tables"]
    for text in ("Legal/1.1", "Wrong", "/2", "Reference missed", "Site", "3"):
        assert text in seen["text"]


def test_the_detail_of_an_older_evaluation_says_none_for_the_two_lists(bundle):
    seen = bundle("""
world.scores = { version: 1, coverage: 0.5 }
await mount(EvaluationsPage, { me: admin, view: 'evaluation', id: '11' })
out({ text: textOf(), tables: all('caption').map(node => textOf(node.children)) })
""")
    assert seen["text"].count("None.") == 2
    assert "Worst questions" in seen["text"] and "Unscored groups" in seen["text"]
    assert "Worst questions" not in seen["tables"] and "Unscored groups" not in seen["tables"]
