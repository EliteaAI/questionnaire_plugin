import { useCallback, useEffect, useState } from 'react'
import { Alert, Box, Button, CircularProgress, Link, Paper, Typography } from '@mui/material'
import ContentCopyOutlined from '@mui/icons-material/ContentCopyOutlined'
import FileDownloadOutlined from '@mui/icons-material/FileDownloadOutlined'
import PageHeader from '../components/PageHeader.jsx'
import StatusChip from '../components/StatusChip.jsx'
import ProgressCard from '../components/ProgressCard.jsx'
import ResultsSection from '../components/ResultsSection.jsx'
import RunNotice from '../components/RunNotice.jsx'
import Stepper from '../components/Stepper.jsx'
import SourcesUsed from '../components/SourcesUsed.jsx'
import SkippedRows from '../components/SkippedRows.jsx'
import LanguagePicker from '../components/LanguagePicker.jsx'
import { ACCESS_DENIED_MESSAGE, apiDownloadUrl, apiGet, apiPost } from '../lib/api.js'
import { configLabel } from '../lib/configs.js'
import { formatDate, formatDuration, formatLanguage } from '../lib/format.js'
import {
  CLONABLE_STATUSES, LIVE_STATUSES, SETTLED_STATUSES, canChangeLanguage, latestExport, runStep, startDownload,
} from '../lib/runs.js'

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

  async function cloneRun() {
    setBusy(true)
    setActionError(null)
    try {
      const copy = await apiPost(`/runs/${id}/clone`)
      window.location.hash = `runs/${copy.id}`
    } catch (error) {
      setActionError(error.message)
      setBusy(false)
    }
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

  const configLine = configLabel(run)
  const live = LIVE_STATUSES.includes(run.status)
  const hasQuestions = run.progress?.total > 0
  // A viewer cannot store an export (the platform refuses file writes for that role). The
  // viewer downloads the newest stored export, or else an Excel file that the server builds
  // on the fly from the current answers and does not save.
  // A file built before the last language change is left out, so every download below builds a new one.
  const stored = latestExport(run.exports, run.language_changed_at)
  const storedHref = stored ? apiDownloadUrl(`/runs/${id}/exports/${stored.id}/download`) : null
  const viewerHref = storedHref || (hasQuestions ? apiDownloadUrl(`/runs/${id}/workbook`) : null)
  const newest = run.status === 'finished' ? stored : null
  let download
  if (me.can_edit && newest) {
    download = <Button variant="contained" component="a" href={storedHref} startIcon={<FileDownloadOutlined />}>Download Excel</Button>
  } else if (me.can_edit) {
    download = <Button variant="contained" startIcon={<FileDownloadOutlined />} disabled={busy} onClick={exportExcel}>Download Excel</Button>
  } else if (viewerHref) {
    download = <Button variant="contained" component="a" href={viewerHref} startIcon={<FileDownloadOutlined />}>Download Excel</Button>
  } else {
    download = <Typography color="text.secondary">No answers to download yet.</Typography>
  }

  // Working runs show the status chip at the right; otherwise it sits beside the title, next to the download.
  return (
    <Box component="section" aria-labelledby="run-h">
      <PageHeader
        id="run-h" title={run.name} description={meta}
        badge={live ? undefined : <StatusChip status={run.status} />}
        action={live ? <StatusChip status={run.status} /> : hasQuestions ? download : null}
      />
      <Stepper active={runStep(run)} />
      <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2.5 }}>
        {actionError && <Alert severity="error" variant="outlined" onClose={() => setActionError(null)}>{actionError}</Alert>}
        <Typography color="text.secondary">
          {configLine.href ? <Link href={configLine.href}>{configLine.text}</Link> : configLine.text}
        </Typography>
        {run.relation === 'clone' && run.parent_run_id && (
          <Typography color="text.secondary">
            <Link href={`#runs/${run.parent_run_id}`}>Cloned from #{run.parent_run_id}</Link>
          </Typography>
        )}
        {me.can_edit && CLONABLE_STATUSES.includes(run.status) && (
          <Box>
            <Button variant="outlined" size="small" startIcon={<ContentCopyOutlined />} disabled={busy} onClick={cloneRun}>Clone run</Button>
          </Box>
        )}
        {run.status === 'draft' && (
          <Alert
            severity="info" variant="outlined"
            action={me.can_edit ? (
              <Box sx={{ display: 'flex', gap: 1 }}>
                {run.files_count > 0 && <Button color="inherit" size="small" disabled={busy} onClick={() => act('start')}>Start run</Button>}
                <Button color="inherit" size="small" disabled={busy} onClick={() => act('cancel')}>Cancel</Button>
              </Box>
            ) : null}
          >
            {run.files_count > 0 ? 'This run has not started yet. Check it, then start it.' : 'This run has not started yet. Files are still being added.'}
          </Alert>
        )}
        {run.status === 'review_pending' && (
          <Alert
            severity="info" variant="outlined"
            action={me.can_edit ? (
              <Box sx={{ display: 'flex', gap: 1 }}>
                <Button color="inherit" size="small" disabled={busy} onClick={() => act('start')}>Start answering</Button>
                <Button color="inherit" size="small" disabled={busy} onClick={() => act('cancel')}>Cancel</Button>
              </Box>
            ) : null}
          >
            The questions are ready. Check them, then start answering.
          </Alert>
        )}
        {me.can_edit && (run.status === 'waiting_clarification' || run.status === 'waiting_user') && (
          <Box>
            <Button variant="outlined" size="small" disabled={busy} onClick={() => act('cancel')}>Cancel</Button>
          </Box>
        )}
        {live && (
          <ProgressCard run={run} canEdit={me.can_edit} busy={busy} notice={notice} onAction={act} onExport={exportExcel} partialHref={viewerHref} />
        )}
        {(run.status === 'paused' || run.status === 'failed') && (
          <RunNotice run={run} canEdit={me.can_edit} busy={busy} onResume={() => act('resume')} onCancel={() => act('cancel')} />
        )}
        {/* ResultsSection shows the items of an ended run with questions; with none, this card keeps them reachable. */}
        {(live || !hasQuestions) && <SourcesUsed runId={run.id} sources={run.sources} summary={run.sources_summary} />}
        {me.can_edit && canChangeLanguage(run) && (
          <LanguagePicker runId={id} language={run.language} onChanged={updated => setState(prev => ({ ...prev, run: { ...prev.run, ...updated } }))} />
        )}
        {hasQuestions && <ResultsSection run={run} />}
        {!hasQuestions && ['finished', 'cancelled'].includes(run.status) && (
          <Paper variant="outlined" sx={{ px: 4, py: 6 }}>
            <Typography component="h2" variant="h2">No questions in this run.</Typography>
          </Paper>
        )}
        <SkippedRows skipped={run.progress?.extraction?.skipped} total={run.progress?.extraction?.skipped_total} />
      </Box>
    </Box>
  )
}
