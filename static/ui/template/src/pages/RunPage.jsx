import { useCallback, useEffect, useRef, useState } from 'react'
import { Alert, Box, Button, CircularProgress, Link, Paper, Typography } from '@mui/material'
import ContentCopyOutlined from '@mui/icons-material/ContentCopyOutlined'
import FileDownloadOutlined from '@mui/icons-material/FileDownloadOutlined'
import PageHeader from '../components/PageHeader.jsx'
import StatusChip from '../components/StatusChip.jsx'
import ProgressCard from '../components/ProgressCard.jsx'
import ResultsSection from '../components/ResultsSection.jsx'
import ReviewTable from '../components/ReviewTable.jsx'
import RunNotice from '../components/RunNotice.jsx'
import Stepper from '../components/Stepper.jsx'
import SourcesUsed from '../components/SourcesUsed.jsx'
import SkippedRows from '../components/SkippedRows.jsx'
import LanguagePicker from '../components/LanguagePicker.jsx'
import { ACCESS_DENIED_MESSAGE, apiDownloadUrl, apiGet, apiPost } from '../lib/api.js'
import { formatDate, formatDuration, formatLanguage } from '../lib/format.js'
import { isReadOnly, lockText, summaryText } from '../lib/review.js'
import {
  CLONABLE_STATUSES, LIVE_STATUSES, SETTLED_STATUSES, canChangeLanguage, latestExport, runStep, startDownload,
} from '../lib/runs.js'

const POLL_MS = 3000
const NOTICES = { pause: 'Pause requested. It takes effect between batches.', cancel: 'Cancel requested. Finished answers are kept.' }
// The server frees a review lock that nobody renewed for this long (REVIEW_LOCK_SECONDS in core/runs/review.py).
const LOCK_LIFETIME_MS = 120000
// Well inside the lifetime of the lock.
const LOCK_MS = 45000
// The release by the review that was left last. It outlives the page, because the next claim must reach the server
// after it: a release that arrived later would free the new lock.
let releasing = Promise.resolve()

// The review of the extracted questions. An editor holds the edit lock while this is on screen. A viewer takes no
// lock and reads the review again instead. Confirm waits while the table writes, so it never overtakes a change, and
// while the summary or the rows are not read. `onNotSent` gets the reason when a confirm is not sent.
function ReviewSection({ runId, me, language, busy, onConfirm, onNotSent, onClosed }) {
  const [writing, setWriting] = useState(false)
  const [rowsUnread, setRowsUnread] = useState(true)
  const [review, setReview] = useState(null)
  const [summaryRead, setSummaryRead] = useState(false)
  const [claimed, setClaimed] = useState(null)
  const [lockError, setLockError] = useState(null)
  const [loadError, setLoadError] = useState(null)
  const [version, setVersion] = useState(0)
  const claiming = useRef(null)
  // When the lock of the last successful renewal runs out, on this clock. A refused or failed renewal clears it,
  // because the page is then read-only anyway. A release by another tab sets it to the past.
  const heldUntil = useRef(Infinity)

  const claim = useCallback(() => {
    // A tab that slept runs no timer, so its lock can run out unnoticed and the next renewal can take it again. Another
    // tab can also release the lock. The page is therefore read-only until that renewal answers, which reads the review
    // again and marks an open dialog as outdated: it may hold values from before the changes of another editor.
    const sent = Date.now()
    if (sent > heldUntil.current) setClaimed(null)
    claiming.current = releasing
      .then(() => apiPost(`/runs/${runId}/review/lock`))
      .then(lock => {
        heldUntil.current = sent + LOCK_LIFETIME_MS
        setClaimed(lock)
        setLockError(null)
      })
      .catch(error => {
        heldUntil.current = Infinity
        const editor = error.body?.editor
        if (editor) {
          setClaimed({ editor_id: editor.id, editor_name: editor.name, mine: false })
          setLockError(null)
          // The holder may be changing the list that this page can only read.
          setVersion(value => value + 1)
        } else if (error.status === 409) {
          // A refusal without an editor means the questions are confirmed, so the run has moved on.
          onClosed()
        } else {
          setClaimed(null)
          setLockError(error.isAccessDenied ? ACCESS_DENIED_MESSAGE : 'Could not take the edit lock. Trying again in a moment.')
        }
      })
  }, [runId, onClosed])

  useEffect(() => {
    if (!me.can_edit) {
      // A run in review is not polled, so only this tells a viewer about a new editor, a changed list or a confirm.
      const timer = setInterval(() => {
        setVersion(value => value + 1)
        onClosed()
      }, LOCK_MS)
      return () => clearInterval(timer)
    }
    claim()
    const timer = setInterval(claim, LOCK_MS)
    // The tabs of one browser share the user, so a release by one tab also frees the lock that another tab shows as
    // its own. The channel opens after the earlier releases of this tab, which would otherwise reach this review too.
    // Not every browser has the channel.
    let tabs = null
    let left = false
    const opened = releasing.then(() => {
      if (typeof BroadcastChannel === 'undefined') return
      tabs = new BroadcastChannel(`questionnaire-review-${runId}`)
      tabs.onmessage = () => {
        // A review that was left must not take the lock again.
        if (left) return
        heldUntil.current = 0
        claim()
      }
    })
    // keepalive lets the request finish while the page closes. A failed unlock needs no action: the lock runs out.
    // The other tabs are told after the answer, so that their claim cannot reach the server before the release.
    const release = () => apiPost(`/runs/${runId}/review/unlock`, {}, { keepalive: true })
      .catch(() => {})
      .then(() => opened)
      .then(() => tabs?.postMessage('released'))
    window.addEventListener('pagehide', release)
    return () => {
      left = true
      clearInterval(timer)
      window.removeEventListener('pagehide', release)
      // Released after the claim in flight, which would otherwise take the lock again. The channel closes after it has
      // told the other tabs.
      releasing = claiming.current.then(release).then(() => tabs?.close())
    }
  }, [me.can_edit, runId, claim, onClosed])

  // A new holder or a new `version` means the list may have changed, so the summary and the rows are read again.
  // `summaryRead` is false while the summary is read and after a read that failed, when `review` may be old.
  const holder = claimed?.editor_id
  useEffect(() => {
    const controller = new AbortController()
    setSummaryRead(false)
    apiGet(`/runs/${runId}/review`, { signal: controller.signal })
      .then(data => {
        setReview(data)
        setLoadError(null)
        setSummaryRead(true)
      })
      .catch(error => {
        if (error.name === 'AbortError') return
        setLoadError(error.isAccessDenied ? ACCESS_DENIED_MESSAGE : 'Could not load the review summary. Try again in a moment.')
      })
    return () => controller.abort()
  }, [runId, language, version, holder])

  const lock = me.can_edit ? claimed : review?.lock
  const readOnly = isReadOnly(me, lock)
  const held = lockText(lock)
  const afterRefusal = error => { if (error.status === 409) claim() }

  async function confirmQuestions() {
    // After a sleep the list on screen can be old, and another editor may have changed it. The renewal reads it again.
    if (Date.now() > heldUntil.current) {
      onNotSent('The edit lock was too old, so the run was not started. Check the list and confirm again.')
      claim()
      return
    }
    const refused = await onConfirm()
    if (refused) afterRefusal(refused)
  }

  return (
    <Box component="section" aria-labelledby="review-h" sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 2 }}>
        <Box>
          <Typography id="review-h" component="h2" variant="h2">Review questions</Typography>
          <Typography color="text.secondary">{summaryText(review?.summary)}</Typography>
        </Box>
        {me.can_edit && <Button variant="contained" disabled={busy || writing || readOnly || !summaryRead || rowsUnread} onClick={confirmQuestions}>Confirm and start answering</Button>}
      </Box>
      {held && <Alert severity="warning" variant="outlined">{held}</Alert>}
      {lockError && <Alert severity="error" variant="outlined">{lockError}</Alert>}
      {loadError && (
        <Alert
          severity="error" variant="outlined"
          // A new `version` reads the summary and the rows again. The message comes back if the summary read fails.
          action={<Button color="inherit" size="small" onClick={() => { setLoadError(null); setVersion(value => value + 1) }}>Retry</Button>}
        >
          {loadError}
        </Alert>
      )}
      <ReviewTable
        runId={runId} readOnly={readOnly} heldUntil={heldUntil} summaryRead={summaryRead}
        groups={review?.groups} files={review?.files} groupContexts={review?.group_context_ids}
        version={`${version}:${holder}`} onChanged={() => setVersion(value => value + 1)} onRefused={afterRefusal}
        onExpired={claim} onBusy={setWriting} onUnread={setRowsUnread}
      />
    </Box>
  )
}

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
    let refused = null
    try {
      const updated = await apiPost(`/runs/${id}/${name}`)
      setState(prev => ({ ...prev, run: { ...prev.run, ...updated } }))
      setNotice(NOTICES[name] || null)
    } catch (error) {
      setActionError(error.message)
      refused = error
    }
    setBusy(false)
    return refused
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
            action={me.can_edit && run.files_count > 0 ? <Button color="inherit" size="small" disabled={busy} onClick={() => act('start')}>Start run</Button> : null}
          >
            {run.files_count > 0 ? 'This run has not started yet. Check it, then start it.' : 'This run has not started yet. Files are still being added.'}
          </Alert>
        )}
        {live && (
          <ProgressCard run={run} canEdit={me.can_edit} busy={busy} notice={notice} onAction={act} onExport={exportExcel} partialHref={viewerHref} />
        )}
        {(run.status === 'paused' || run.status === 'failed') && (
          <RunNotice run={run} canEdit={me.can_edit} busy={busy} onResume={() => act('resume')} />
        )}
        {live && <SourcesUsed sources={run.sources} />}
        {me.can_edit && canChangeLanguage(run) && (
          <LanguagePicker runId={id} language={run.language} onChanged={updated => setState(prev => ({ ...prev, run: { ...prev.run, ...updated } }))} />
        )}
        {run.status === 'review_pending' && (
          <ReviewSection
            key={run.id} runId={run.id} me={me} language={run.language} busy={busy} onClosed={load}
            onConfirm={() => act('start')} onNotSent={setActionError}
          />
        )}
        {hasQuestions && run.status !== 'review_pending' && <ResultsSection run={run} />}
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
