// Run statuses the UI groups on (see core/runs/lifecycle.py).
export const LIVE_STATUSES = ['created', 'queued', 'syncing', 'extracting', 'checking_config', 'answering', 'checking', 'translating', 'exporting']
export const SETTLED_STATUSES = ['finished', 'failed', 'cancelled', 'paused', 'review_pending', 'waiting_user', 'waiting_clarification']
// The server clones a run only in these states (CLONABLE in core/runs/lifecycle.py).
export const CLONABLE_STATUSES = ['finished', 'failed', 'cancelled', 'review_pending']

// Statuses in which the run has no detected language yet or the detection may still overwrite the choice
// (LANGUAGE_LOCKED_STATUSES in routes/runs.py). The server answers 409 there.
const LANGUAGE_LOCKED_STATUSES = ['draft', 'queued', 'syncing', 'extracting']

// The answer language can be changed once the questions are extracted and the extraction is over.
export const canChangeLanguage = run => run.progress?.total > 0 && !LANGUAGE_LOCKED_STATUSES.includes(run.status)

// The export header and the summary of a stored file name the language of the time it was built, so a file
// older than the last language change shows the old language.
export const isStaleExport = (item, languageChangedAt) => (
  Boolean(languageChangedAt) && Date.parse(item.created_at) < Date.parse(languageChangedAt)
)

// Newest export of a run (highest id) that is not stale, or null. `languageChangedAt` is run.language_changed_at.
export const latestExport = (exports, languageChangedAt) => (exports || [])
  .filter(item => !isStaleExport(item, languageChangedAt))
  .reduce((best, item) => (!best || item.id > best.id ? item : best), null)

// The seven choices of the Status filter; "All statuses" is no key. The keys are the `state` values of GET /backend/runs
// (STATE_GROUPS in core/runs/history.py). The labels are the filter's own, the chip labels stay in StatusChip.jsx.
export const STATUS_FILTERS = [
  { key: 'review', label: 'Review questions' },
  { key: 'running', label: 'Running' },
  { key: 'paused', label: 'Paused' },
  { key: 'waiting', label: 'Waiting for you' },
  { key: 'finished', label: 'Finished' },
  { key: 'cancelled', label: 'Cancelled' },
  { key: 'failed', label: 'Failed' },
]

// The choices of the Date range filter: the number of UTC days back from today, today included. "Any time" sends no date.
export const DATE_PRESETS = [
  { key: 'any', label: 'Any time', days: null },
  { key: 'today', label: 'Today', days: 1 },
  { key: 'last7', label: 'Last 7 days', days: 7 },
  { key: 'last30', label: 'Last 30 days', days: 30 },
  { key: 'last90', label: 'Last 90 days', days: 90 },
]

// The server cuts a search at this many characters and refuses a longer text (MAX_SEARCH_CHARS in core/runs/history.py).
export const MAX_SEARCH_CHARS = 200
// The server takes ids up to this value (MAX_ID in core/sources/service.py).
const MAX_FILTER_ID = 2 ** 31 - 1

const DAY_MS = 24 * 60 * 60 * 1000
const ID_TEXT = /^[1-9]\d{0,9}$/
// A control character, a lone surrogate or U+FFFE and U+FFFF: the server answers 400 for each of them.
const UNSAFE_CHARS = /[\p{Cc}\p{Cs}￾￿]/gu

const idFilter = value => {
  if (typeof value !== 'string' && typeof value !== 'number') return null
  const text = String(value)
  return ID_TEXT.test(text) && Number(text) <= MAX_FILTER_ID ? text : null
}

// The query text of GET /backend/runs for the filters of the Runs page, without a leading "?" ("" when nothing is set).
// filters: {state, configId, startedBy, datePreset, search}. A value that the server would refuse is left out, so
// the list never answers 400 for a filter the screen offered. `now` is a Date, the clock of the day presets.
export function runFilterQuery(filters, now = new Date()) {
  const { state, configId, startedBy, datePreset, search } = filters || {}
  const params = new URLSearchParams()
  if (STATUS_FILTERS.some(item => item.key === state)) params.set('state', state)
  const config = idFilter(configId)
  if (config) params.set('config_id', config)
  const starter = idFilter(startedBy)
  if (starter) params.set('started_by', starter)
  const preset = DATE_PRESETS.find(item => item.key === datePreset)
  if (preset?.days) params.set('from', new Date(now.getTime() - (preset.days - 1) * DAY_MS).toISOString().slice(0, 10))
  if (typeof search === 'string') {
    const text = Array.from(search.replace(UNSAFE_CHARS, ' ').trim()).slice(0, MAX_SEARCH_CHARS).join('').trim()
    if (text) params.set('q', text)
  }
  return params.toString()
}

// "Started by" of a run: the stored name, else "User <id>" for a run made before names were stored, else a dash.
export function starterLabel(run) {
  const name = typeof run?.started_by_name === 'string' ? run.started_by_name.trim() : ''
  if (name) return name
  return run?.started_by == null ? '–' : `User ${run.started_by}`
}

// Starts a browser download without leaving the page.
export function startDownload(url) {
  const link = document.createElement('a')
  link.href = url
  link.download = ''
  document.body.appendChild(link)
  link.click()
  link.remove()
}

// Step of the six-step run stepper a run is on (1 Config ... 6 Results).
export function runStep(run) {
  const { status } = run
  if (status === 'draft') return 2
  if (status === 'finished') return 6
  if (['answering', 'checking', 'translating', 'exporting'].includes(status)) return 5
  if (['paused', 'failed', 'cancelled'].includes(status)) return run.progress?.total > 0 ? 5 : 3
  return 3
}
