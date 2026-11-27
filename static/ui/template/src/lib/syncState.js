// A sync request can outlive the proxy: the gateway answers 502 or 504 while the provider still works on the sync.
// That is "still running", so the page reloads the row status instead of showing a failure.
export const isSyncStillRunning = error => error?.status === 502 || error?.status === 504

// The catalog can shrink after a re-sync, so a page past the new end moves to the last page.
export const clampPage = (page, total, pageSize) => Math.min(page, Math.max(0, Math.ceil(total / pageSize) - 1))
