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
