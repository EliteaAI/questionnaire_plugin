// Run statuses the UI groups on (see core/runs/lifecycle.py).
export const LIVE_STATUSES = ['created', 'queued', 'syncing', 'extracting', 'checking_config', 'answering', 'checking', 'translating', 'exporting']
export const SETTLED_STATUSES = ['finished', 'failed', 'cancelled', 'paused']

// Newest export of a run (highest id), or null.
export const latestExport = exports => (exports || []).reduce((best, item) => (!best || item.id > best.id ? item : best), null)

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
