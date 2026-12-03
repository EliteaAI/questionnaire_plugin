// A sync request can outlive the proxy: the gateway answers 502 or 504 while the provider still works on the sync.
// That is "still running", so the page reloads the row status instead of showing a failure.
// A gateway answer has no JSON body; the backend's own 502 (a refused listing, a platform failure) carries one and is a real error.
export const isSyncStillRunning = error => (error?.status === 502 || error?.status === 504) && error.body == null

// The catalog can shrink after a re-sync, so a page past the new end moves to the last page.
export const clampPage = (page, total, pageSize) => Math.min(page, Math.max(0, Math.ceil(total / pageSize) - 1))

// The sources that failed to sync in a run that waits for the user, and whether Continue has an index to answer
// from. This mirrors the server rule: a failed source helps only when it kept a usable last index, and the run
// needs at least one source with an index.
export const failedSources = run => {
  const pairs = Object.entries(run?.sources || {}).filter(([, entry]) => entry && typeof entry === 'object')
  const failed = pairs.filter(([, entry]) => entry.decision === 'sync_failed')
  const usable = pairs.filter(([, entry]) => entry.index_name && (entry.decision !== 'sync_failed' || entry.reusable))
  return {
    // The id is the snapshot key: two failed sources can share a name, so the name cannot key a list row.
    items: failed.map(([id, entry]) => ({ id, name: entry.name || 'Source', error: entry.error || 'The sync failed.', keepsIndex: Boolean(entry.reusable) })),
    canContinue: usable.length > 0,
  }
}

// The line under one page of the items a run used. ``listed`` is false when the sync kept no item list
// (an Other toolkit source, or a sync from before the lists existed).
export const itemsNote = page => {
  if (!page || !page.listed) return 'No item list was kept for this sync.'
  if (page.total === 0) return 'The source had no items.'
  if (page.items.length === 0) return `No items on this page, ${page.total} in all.`
  return `Items ${page.offset + 1}-${page.offset + page.items.length} of ${page.total}`
}
