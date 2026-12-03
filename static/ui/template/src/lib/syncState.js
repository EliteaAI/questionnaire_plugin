// A sync request can outlive the proxy: the gateway answers 502 or 504 while the provider still works on the sync.
// That is "still running", so the page reloads the row status instead of showing a failure.
// A gateway answer has no JSON body; the backend's own 502 (a refused listing, a platform failure) carries one and is a real error.
export const isSyncStillRunning = error => (error?.status === 502 || error?.status === 504) && error.body == null

// The catalog can shrink after a re-sync, so a page past the new end moves to the last page.
export const clampPage = (page, total, pageSize) => Math.min(page, Math.max(0, Math.ceil(total / pageSize) - 1))

// The line under one page of the items a run used. ``listed`` is false when the sync kept no item list
// (an Other toolkit source, or a sync from before the lists existed).
export const itemsNote = page => {
  if (!page || !page.listed) return 'No item list was kept for this sync.'
  if (page.total === 0) return 'The source had no items.'
  if (page.items.length === 0) return `No items on this page, ${page.total} in all.`
  return `Items ${page.offset + 1}-${page.offset + page.items.length} of ${page.total}`
}
