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
