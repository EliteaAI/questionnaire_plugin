// Pure helpers of the Evaluation page: the gold file mapping form, the score tables and the wait for a new evaluation.
// No React, so node runs this file in the tests. The limits repeat the ones of core/evaluation/gold.py; the server checks them again.
import { MAX_DESCRIPTION_CHARS, MAX_NAME_CHARS } from './configs.js'

export const MAX_HEADER_ROW = 50
export const MAX_SEPARATOR_CHARS = 5
export const MAX_LIST_VALUES = 20
export const MAX_VALUE_CHARS = 100
export const MAX_SHEETS = 50
export const MAX_SAMPLE_SIZE = 200
export const DEFAULT_SAMPLE_SIZE = 50
// A request can outlive the gateway, so the page asks the list until the new evaluation shows.
export const POLL_MS = 5000
export const POLL_LIMIT_MS = 10 * 60 * 1000

// The columns of a gold file, in the order of the form. The first three are required.
export const COLUMN_ROLES = [
  { key: 'number', label: 'Question number', required: true },
  { key: 'question', label: 'Question', required: true },
  { key: 'answer', label: 'Approved answer', required: true },
  { key: 'documents', label: 'Documents', required: false },
  { key: 'locations', label: 'Pages or sections', required: false },
  { key: 'group', label: 'Group', required: false },
]

const COLUMN = /^[A-Za-z]{1,3}$/
// The last column of a workbook is XFD.
const MAX_COLUMN_INDEX = 16384
const columnIndex = letters => [...letters.toUpperCase()].reduce((total, ch) => total * 26 + ch.charCodeAt(0) - 64, 0)
export const isColumn = value => COLUMN.test(String(value ?? '').trim()) && columnIndex(String(value).trim()) <= MAX_COLUMN_INDEX

// ---------------------------------------------------------------- the mapping form

// The values repeat DEFAULT_MAPPING of core/evaluation/gold.py (the layout of the first reviewed gold file); the two must match.
export const emptyMappingForm = () => ({
  name: '', description: '', sheetMode: 'all_but_first', pickedSheets: [], headerRow: '1',
  number: 'D', question: 'E', answer: 'G', documents: 'H', locations: 'I', group: '',
  separator: ';;', notFoundText: 'not found', gapText: 'no_info_found',
})

const lines = text => [...new Set(String(text ?? '').split(/\r?\n/).map(line => line.trim()).filter(Boolean))]

// The mapping of the create request. A column the form leaves empty is left out, so the server reads no such item.
export function mappingFromForm(form) {
  const columns = {}
  for (const { key } of COLUMN_ROLES) {
    const letter = String(form[key] ?? '').trim()
    if (letter) columns[key] = letter.toUpperCase()
  }
  return {
    sheets: form.sheetMode === 'pick' ? [...(form.pickedSheets || [])] : form.sheetMode,
    header_row: Number(form.headerRow),
    separator: form.separator,
    not_found_values: lines(form.notFoundText),
    gap_values: lines(form.gapText),
    ...columns,
  }
}

// The messages for what the server would refuse, so the form says so before the request.
export function mappingProblems(form) {
  const problems = []
  const name = String(form.name ?? '').trim()
  if (!name) problems.push('Give the gold set a name.')
  if (name.length > MAX_NAME_CHARS) problems.push(`The name is at most ${MAX_NAME_CHARS} characters.`)
  if (String(form.description ?? '').length > MAX_DESCRIPTION_CHARS) problems.push(`The description is at most ${MAX_DESCRIPTION_CHARS} characters.`)
  const header = Number(form.headerRow)
  if (String(form.headerRow ?? '').trim() === '' || !Number.isInteger(header) || header < 1 || header > MAX_HEADER_ROW) {
    problems.push(`The header row is a whole number from 1 to ${MAX_HEADER_ROW}.`)
  }
  const used = []
  for (const { key, label, required } of COLUMN_ROLES) {
    const letter = String(form[key] ?? '').trim()
    if (!letter) {
      if (required) problems.push(`Pick the column of ${label.toLowerCase()}.`)
    } else if (!isColumn(letter)) {
      problems.push(`${label} is a column letter from A to XFD.`)
    } else {
      used.push(letter.toUpperCase())
    }
  }
  if (new Set(used).size !== used.length) problems.push('Each item needs its own column.')
  if (form.sheetMode === 'pick') {
    if ((form.pickedSheets || []).length === 0) problems.push('Pick at least one sheet.')
    if ((form.pickedSheets || []).length > MAX_SHEETS) problems.push(`Pick at most ${MAX_SHEETS} sheets.`)
  }
  const separator = String(form.separator ?? '')
  if (separator.length < 1 || separator.length > MAX_SEPARATOR_CHARS) problems.push(`The separator is 1 to ${MAX_SEPARATOR_CHARS} characters.`)
  const notFound = lines(form.notFoundText).map(text => text.toLowerCase())
  const gap = lines(form.gapText).map(text => text.toLowerCase())
  for (const list of [notFound, gap]) {
    if (list.length > MAX_LIST_VALUES || list.some(text => text.length > MAX_VALUE_CHARS)) {
      problems.push(`Each list of cell texts holds at most ${MAX_LIST_VALUES} lines of at most ${MAX_VALUE_CHARS} characters.`)
      break
    }
  }
  if (notFound.some(text => gap.includes(text))) problems.push('A text cannot be both "not found" and a gap.')
  return problems
}

// The answer of POST /gold-sets/preview as one table per sheet: the column letters used in its first rows, in order.
export function previewColumns(sheet) {
  const letters = new Set()
  for (const row of sheet?.rows || []) for (const letter of Object.keys(row.cells || {})) letters.add(letter)
  return [...letters].sort((a, b) => columnIndex(a) - columnIndex(b))
}

// ---------------------------------------------------------------- scores

const pct = value => (typeof value === 'number' ? `${(value * 100).toFixed(1)}%` : 'n/a')

export const formatMetric = (value, kind) => (typeof value !== 'number' ? 'n/a' : kind === 'rate' ? pct(value) : String(value))

// A change of a rate is shown in points, of a count as a signed whole number.
export const formatChange = (change, kind) => {
  if (typeof change !== 'number') return 'n/a'
  if (kind === 'rate') return `${change >= 0 ? '+' : '-'}${Math.abs(change * 100).toFixed(1)} points`
  return `${change >= 0 ? '+' : '-'}${Math.abs(change)}`
}

// The three grades of the judge. `null` when the evaluation has no judge grades.
export function gradeRows(scores) {
  const judged = scores?.correctness
  if (!judged || typeof judged !== 'object') return null
  return [
    { grade: 'Correct', count: judged.correct ?? 0, rate: pct(judged.correct_rate) },
    { grade: 'Partly correct', count: judged.partly_correct ?? 0, rate: pct(judged.partly_correct_rate) },
    { grade: 'Wrong', count: judged.wrong ?? 0, rate: pct(judged.wrong_rate) },
  ]
}

// The rows of the score table of one evaluation. A gap is not scored and a question the gold set meant to find nothing for is
// a separate count: the two never mix.
export function scoreRows(scores) {
  if (!scores) return []
  return [
    { label: 'Coverage', value: pct(scores.coverage), note: `${scores.gold_with_answer ?? 0} questions with an approved answer` },
    { label: 'Reference accuracy', value: pct(scores.reference_accuracy), note: `${scores.references_cited ?? 0} references cited` },
    { label: 'Flag rate', value: pct(scores.flag_rate), note: '' },
    { label: 'Error rate', value: pct(scores.error_rate), note: '' },
    { label: 'Not-found agreement', value: pct(scores.not_found_agreement), note: `${scores.gold_no_info ?? 0} intended not found` },
    { label: 'False not-found', value: pct(scores.false_not_found_rate), note: `${scores.false_not_found ?? 0} questions` },
    { label: 'False positive', value: pct(scores.false_positive_rate), note: `${scores.false_positive ?? 0} questions` },
  ]
}

// The two counts of questions the evaluation does not score as answers: gaps (no approved answer) and intended not found.
export const gapCounts = scores => ({
  gaps: scores?.gold_gaps ?? 0, gapsAnswered: scores?.gaps_answered ?? 0, intendedNotFound: scores?.gold_no_info ?? 0,
})

const OUTCOMES = {
  ok: 'Fine', gap: 'Gap', no_result: 'No result', wrong: 'Wrong', false_positive: 'Answered, gold says not found',
  false_not_found: 'Not found, gold has an answer', partly_correct: 'Partly correct', reference_miss: 'Reference missed',
}
export const outcomeLabel = outcome => OUTCOMES[outcome] ?? (outcome || 'n/a')

// The worst questions of one evaluation, in the order the server sorted them. An evaluation of an older score version has no list.
export const worstRows = scores => (Array.isArray(scores?.worst) ? scores.worst : []).map(item => ({
  id: `${item.group}/${item.client_number}`, group: item.group, number: item.client_number,
  outcome: outcomeLabel(item.outcome), grade: item.grade || 'n/a',
}))

// The groups of the gold file that have no scored question (every row is a gap), each with its question count.
export const unscoredRows = scores => (Array.isArray(scores?.unscored_groups) ? scores.unscored_groups : []).map(item => ({
  group: item.group || '(no group)', questions: item.questions ?? 0,
}))

// ---------------------------------------------------------------- compare

export const SAME_GOLD_SET_MESSAGE = 'Pick two evaluations of the same gold set. Their questions differ, so a side-by-side view would mislead.'

// The reason a pair cannot be compared, or null.
export function compareProblem(a, b) {
  if (!a || !b) return 'Pick two evaluations.'
  if (a.id === b.id) return 'Pick two different evaluations.'
  if (a.gold_set_id !== b.gold_set_id) return SAME_GOLD_SET_MESSAGE
  return null
}

// The answer of GET /evaluations/compare as table rows. A missing value stays n/a, never a zero.
export function compareRows(answer) {
  return (answer?.metrics || []).map(row => ({
    key: row.key, label: row.label, a: formatMetric(row.a, row.kind), b: formatMetric(row.b, row.kind),
    change: formatChange(row.change, row.kind),
    direction: typeof row.change !== 'number' || row.change === 0 ? 'same' : row.change > 0 ? 'up' : 'down',
  }))
}

// One side of a changed question: the outcome decides the change, so it is always shown; the grade follows when one exists.
const sideLabel = (outcome, grade) => (grade ? `${outcomeLabel(outcome)} (${grade})` : outcomeLabel(outcome))

// The questions that changed between two evaluations, with the line that counts the rest.
export function questionRows(answer) {
  const questions = answer?.questions || {}
  return {
    rows: (questions.rows || []).map(row => ({
      id: `${row.group}/${row.client_number}`, group: row.group, number: row.client_number, change: row.change,
      a: sideLabel(row.a, row.a_grade), b: sideLabel(row.b, row.b_grade),
    })),
    summary: `Better ${questions.better ?? 0}, worse ${questions.worse ?? 0}, same ${questions.same ?? 0}`
      + `${questions.only_a || questions.only_b ? `; only in the first ${questions.only_a ?? 0}, only in the second ${questions.only_b ?? 0}` : ''}`,
  }
}

// ---------------------------------------------------------------- waiting for a new evaluation

// The highest evaluation id of this gold set and run in a list; 0 when there is none. Taken before Start.
export const newestId = (items, goldSetId, runId) => Math.max(0, ...(items || [])
  .filter(item => item.gold_set_id === goldSetId && item.run_id === runId).map(item => item.id))

// A gateway cut leaves the evaluation running on the server. It is done when the list holds an evaluation of the same gold
// set and run with an id above the one seen before Start.
export const evaluationAppeared = (items, goldSetId, runId, knownId) => newestId(items, goldSetId, runId) > knownId

// True while the page should keep asking: under the time limit. The caller checks first that the evaluation has not appeared.
export const keepWaiting = waitedMs => waitedMs < POLL_LIMIT_MS

export const sampleSizeProblem = value => {
  const number = Number(value)
  return String(value ?? '').trim() === '' || !Number.isInteger(number) || number < 0 || number > MAX_SAMPLE_SIZE
    ? `The review sample is a whole number from 0 to ${MAX_SAMPLE_SIZE}.` : null
}
