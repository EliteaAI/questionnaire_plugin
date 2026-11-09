import { useCallback, useEffect, useState } from 'react'
import { Alert, Box, CircularProgress } from '@mui/material'
import PageHeader from '../components/PageHeader.jsx'
import StatusChip from '../components/StatusChip.jsx'
import ProgressCard from '../components/ProgressCard.jsx'
import ResultsSection from '../components/ResultsSection.jsx'
import RunNotice from '../components/RunNotice.jsx'
import SourcesUsed from '../components/SourcesUsed.jsx'
import { ACCESS_DENIED_MESSAGE, apiDownloadUrl, apiGet, apiPost } from '../lib/api.js'
import { formatDate, formatDuration, formatLanguage } from '../lib/format.js'
import { LIVE_STATUSES, SETTLED_STATUSES, startDownload } from '../lib/runs.js'

const POLL_MS = 3000
const NOTICES = { pause: 'Pause requested. It takes effect between batches.', cancel: 'Cancel requested. Finished answers are kept.' }

export default function RunPage({ id, me }) {
  const [state, setState] = useState({ status: 'loading', run: null, error: null })
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState(null)
  const [notice, setNotice] = useState(null)

  const load = useCallback(signal => apiGet(`/runs/${id}`, { signal })
    .then(run => setState({ status: 'ready', run, error: null }))
    .catch(error => {
      if (error.name === 'AbortError') return
      // A failed poll keeps the run on screen; the next poll tries again.
      setState(prev => (prev.run ? prev : {
        status: 'error', run: null,
        error: error.isAccessDenied ? ACCESS_DENIED_MESSAGE : error.status === 404 ? 'This run does not exist.' : 'Could not load the run. Try again in a moment.',
      }))
    }), [id])

  useEffect(() => {
    const controller = new AbortController()
    load(controller.signal)
    return () => controller.abort()
  }, [load])

  const run = state.run
  const polling = Boolean(run) && !SETTLED_STATUSES.includes(run.status)
  useEffect(() => {
    if (!polling) return undefined
    const controller = new AbortController()
    const timer = setInterval(() => load(controller.signal), POLL_MS)
    return () => { clearInterval(timer); controller.abort() }
  }, [polling, load])

  async function act(name) {
    setBusy(true)
    setActionError(null)
    try {
      const updated = await apiPost(`/runs/${id}/${name}`)
      setState(prev => ({ ...prev, run: { ...prev.run, ...updated } }))
      setNotice(NOTICES[name] || null)
    } catch (error) {
      setActionError(error.message)
    }
    setBusy(false)
  }

  async function exportExcel() {
    setBusy(true)
    setActionError(null)
    try {
      const item = await apiPost(`/runs/${id}/exports`)
      startDownload(apiDownloadUrl(`/runs/${id}/exports/${item.id}/download`))
      load()
    } catch (error) {
      setActionError(error.message)
    }
    setBusy(false)
  }

  if (state.status === 'loading') {
    return (
      <Box role="status" sx={{ display: 'flex', alignItems: 'center', gap: 1.5, color: 'text.secondary' }}>
        <CircularProgress size={16} aria-hidden /> Loading run
      </Box>
    )
  }
  if (state.status === 'error') return <Alert severity="error" variant="outlined">{state.error}</Alert>

  const meta = [
    `Started by ${run.started_by || '–'}`,
    `Started ${formatDate(run.started_at || run.created_at)}`,
    `Duration ${formatDuration(run.duration_seconds)}`,
    `Language ${formatLanguage(run.language)}`,
  ].join(' · ')

  return (
    <Box component="section" aria-labelledby="run-h">
      <PageHeader id="run-h" title={run.name} description={meta} action={<StatusChip status={run.status} />} />
      <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2.5 }}>
        {actionError && <Alert severity="error" variant="outlined" onClose={() => setActionError(null)}>{actionError}</Alert>}
        {run.status === 'draft' && <Alert severity="info" variant="outlined">This run has not started yet. Files are still being added.</Alert>}
        {LIVE_STATUSES.includes(run.status) && (
          <ProgressCard run={run} canEdit={me.can_edit} busy={busy} notice={notice} onAction={act} onExport={exportExcel} />
        )}
        {(run.status === 'paused' || run.status === 'failed') && (
          <RunNotice run={run} canEdit={me.can_edit} busy={busy} onResume={() => act('resume')} />
        )}
        <SourcesUsed sources={run.sources} />
        {run.progress?.total > 0 && <ResultsSection run={run} busy={busy} onExport={exportExcel} />}
      </Box>
    </Box>
  )
}
