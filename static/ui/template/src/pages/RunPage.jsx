import { useCallback, useEffect, useRef, useState } from 'react'
import { Alert, Box, Button, CircularProgress, Link, Paper, Typography } from '@mui/material'
import ContentCopyOutlined from '@mui/icons-material/ContentCopyOutlined'
import FileDownloadOutlined from '@mui/icons-material/FileDownloadOutlined'
import AddIcon from '@mui/icons-material/Add'
import DeleteNotice from '../components/DeleteNotice.jsx'
import PageHeader from '../components/PageHeader.jsx'
import StatusChip from '../components/StatusChip.jsx'
import ProgressCard from '../components/ProgressCard.jsx'
import ResultsSection from '../components/ResultsSection.jsx'
import ReviewTable from '../components/ReviewTable.jsx'
import RunFilesSection from '../components/RunFilesSection.jsx'
import RunNotice from '../components/RunNotice.jsx'
import Stepper from '../components/Stepper.jsx'
import SourcesUsed from '../components/SourcesUsed.jsx'
import SkippedRows from '../components/SkippedRows.jsx'
import LanguagePicker from '../components/LanguagePicker.jsx'
import { ACCESS_DENIED_MESSAGE, apiDelete, apiDownloadUrl, apiGet, apiPost } from '../lib/api.js'
import { configLabel } from '../lib/configs.js'
import { formatCost, formatDate, formatDuration, formatLanguage } from '../lib/format.js'
import { isReadOnly, lockText, summaryText } from '../lib/review.js'
import {
  CLONABLE_STATUSES, LIVE_STATUSES, SETTLED_STATUSES, canChangeLanguage, latestExport, runStep, startDownload, starterLabel,
} from '../lib/runs.js'

const POLL_MS = 3000
const NOTICES = { pause: 'Pause requested. It takes effect between batches.', cancel: 'Cancel requested. Finished answers are kept.' }
// Well inside the lifetime of the lock (REVIEW_LOCK_SECONDS in core/runs/review.py).
const LOCK_MS = 45000
// The longest a leaving review waits for its claim and its writes before it releases the lock. A request that never
// answers must not hold back the claim of the next review.
const RELEASE_WAIT_MS = 10000
// The release by the review that was left last. It outlives the page, because the next claim must reach the server
// after it: a release that arrived later would free the new lock.
let releasing = Promise.resolve()

// The review of the extracted questions. An editor holds the edit lock while this is on screen. A viewer takes no
// lock and reads the review again instead. Confirm waits while the table or the language picker writes, so it never
// overtakes a change, and while the summary or the rows are not read. It sends the revision of the summary read; the
// server refuses a revision that is not the current one, so a list that changed after the read is never confirmed. The
// language of the review is changed here and not above the section, because only this component holds the revision of
// the last read. Cancel is the way out of the review without answering; it needs no lock and no revision, so it stays
// active while another editor holds the lock.
function ReviewSection({ runId, me, language, languageEditable, busy, onConfirm, onCancel, onClosed, onRunChanged }) {
  const [writing, setWriting] = useState(false)
  // The table and the picker write on their own, so the writes in flight are counted.
  const writes = useRef(0)
  // Ends when no write is in flight any more, so a review that is left during a write releases the lock after it.
  const writeEnd = useRef(Promise.resolve())
  const endWrite = useRef(null)
  const onBusy = useCallback(on => {
    writes.current += on ? 1 : -1
    setWriting(writes.current > 0)
    if (on && writes.current === 1) writeEnd.current = new Promise(resolve => { endWrite.current = resolve })
    else if (writes.current === 0) endWrite.current?.()
  }, [])
  const [rowsUnread, setRowsUnread] = useState(true)
  const [review, setReview] = useState(null)
  const [summaryRead, setSummaryRead] = useState(false)
  const [claimed, setClaimed] = useState(null)
  const [lockError, setLockError] = useState(null)
  const [loadError, setLoadError] = useState(null)
  const [version, setVersion] = useState(0)
  const claiming = useRef(null)

  const claim = useCallback(() => {
    claiming.current = releasing
      .then(() => apiPost(`/runs/${runId}/review/lock`))
      .then(lock => {
        setClaimed(lock)
        setLockError(null)
      })
      .catch(error => {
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
          // A renewal that fails keeps the claim: a write claims the lock itself and the server refuses a stale
          // revision. Only the first claim, which has nothing to keep, leaves the page read only.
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
    // keepalive lets the request finish while the page closes. A failed unlock needs no action: the lock runs out.
    const release = () => apiPost(`/runs/${runId}/review/unlock`, {}, { keepalive: true }).catch(() => {})
    // A page that the browser keeps for the back button was released on pagehide, so a page that comes back from
    // there takes the lock again and reads the list again: another editor may have changed it meanwhile. The claim
    // waits for the release in flight, which would otherwise free the new lock.
    const leave = () => { releasing = release() }
    const restore = event => {
      if (!event.persisted) return
      claim()
      setVersion(value => value + 1)
    }
    window.addEventListener('pagehide', leave)
    window.addEventListener('pageshow', restore)
    return () => {
      clearInterval(timer)
      window.removeEventListener('pagehide', leave)
      window.removeEventListener('pageshow', restore)
      // Released after the claim and the writes in flight, which would otherwise take the lock again or change the
      // list without it. Past RELEASE_WAIT_MS the release goes out anyway.
      let limit
      const expired = new Promise(resolve => { limit = setTimeout(resolve, RELEASE_WAIT_MS) })
      releasing = Promise.race([Promise.all([claiming.current, writeEnd.current]), expired])
        .then(() => clearTimeout(limit))
        .then(release)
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
  // A 409 means another editor holds the lock or the list changed: the lock is claimed again, and a stale revision
  // also reads the summary and the rows again, so the next confirm carries the current revision.
  const afterRefusal = error => {
    if (error.status !== 409) return
    claim()
    if (error.body?.revision != null) setVersion(value => value + 1)
  }

  async function confirmQuestions() {
    const refused = await onConfirm(review.revision)
    if (refused) afterRefusal(refused)
  }

  return (
    <Box component="section" aria-labelledby="review-h" sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 2 }}>
        <Box>
          <Typography id="review-h" component="h2" variant="h2">Review questions</Typography>
          <Typography color="text.secondary">{summaryText(review?.summary)}</Typography>
        </Box>
        {me.can_edit && (
          <Box sx={{ display: 'flex', gap: 1 }}>
            <Button variant="contained" disabled={busy || writing || readOnly || !summaryRead || rowsUnread} onClick={confirmQuestions}>Confirm and start answering</Button>
            <Button variant="outlined" disabled={busy} onClick={onCancel}>Cancel</Button>
          </Box>
        )}
      </Box>
      {held && <Alert severity="warning" variant="outlined">{held}</Alert>}
      {lockError && <Alert severity="error" variant="outlined">{lockError}</Alert>}
      {me.can_edit && languageEditable && (
        <LanguagePicker
          runId={runId} language={language} revision={review?.revision}
          disabled={readOnly || writing || !summaryRead || rowsUnread}
          onRefused={afterRefusal} onBusy={onBusy}
          onChanged={updated => { onRunChanged(updated); setVersion(value => value + 1) }}
        />
      )}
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
        runId={runId} readOnly={readOnly} summaryRead={summaryRead} summaryRevision={review?.revision}
        groups={review?.groups} files={review?.files} groupContexts={review?.group_context_ids}
        version={`${version}:${holder}`} onChanged={() => setVersion(value => value + 1)} onRefused={afterRefusal}
        onBusy={onBusy} onUnread={setRowsUnread}
      />
    </Box>
  )
}

export default function RunPage({ id, me }) {
  const [state, setState] = useState({ status: 'loading', run: null, error: null })
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState(null)
  const [notice, setNotice] = useState(null)
  const [confirmDelete, setConfirmDelete] = useState(false)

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

  // `query` is the query string of the call, for example the revision that a confirm sends.
  async function act(name, query = '') {
    setBusy(true)
    setActionError(null)
    let refused = null
    try {
      const updated = await apiPost(`/runs/${id}/${name}${query}`)
      setState(prev => ({ ...prev, run: { ...prev.run, ...updated } }))
      setNotice(NOTICES[name] || null)
    } catch (error) {
      setActionError(error.message)
      refused = error
    }
    setBusy(false)
    return refused
  }

  const mergeRun = updated => setState(prev => ({ ...prev, run: { ...prev.run, ...updated } }))

  async function cloneRun(review) {
    setBusy(true)
    setActionError(null)
    try {
      const copy = await apiPost(`/runs/${id}/clone`, review ? { review_questions: true } : undefined)
      window.location.hash = `runs/${copy.id}`
    } catch (error) {
      setActionError(error.message)
      setBusy(false)
    }
  }

  // The server refuses a run that a worker holds (409) and a run that is gone (404); the page then shows its text.
  async function deleteRun() {
    setConfirmDelete(false)
    setBusy(true)
    setActionError(null)
    try {
      await apiDelete(`/runs/${id}`)
      window.location.hash = '#runs'
    } catch (error) {
      setActionError(error.isAccessDenied ? ACCESS_DENIED_MESSAGE : error.message)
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

  // In review the editor changes only the label of the review. The answers and the Excel keep the language of the run.
  const shownLanguage = run.status === 'review_pending' ? run.review_language || run.language : run.language
  const meta = [
    `Started by ${starterLabel(run)}`,
    `Started ${formatDate(run.started_at || run.created_at)}`,
    `Duration ${formatDuration(run.duration_seconds)}`,
    `Language ${formatLanguage(shownLanguage)}`,
    `Cost ${formatCost(run.cost)}`,
  ].join(' · ')

  const configLine = configLabel(run)
  // The new run starts from the config version of this run; a run with no version (a config with none saved) links the config only.
  const newRunHref = `#runs/new?config=${run.config_id}${run.config_version == null ? '' : `&version=${run.config_version}`}`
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
        {/* The original was deleted: its number is kept on the clone, but there is nothing to open. */}
        {run.relation === 'clone' && run.parent_deleted && run.cloned_from_id && (
          <Typography color="text.secondary">Cloned from #{run.cloned_from_id} (deleted)</Typography>
        )}
        {me.can_edit && CLONABLE_STATUSES.includes(run.status) && (
          <Box sx={{ display: 'flex', gap: 1 }}>
            <Button variant="outlined" size="small" startIcon={<ContentCopyOutlined />} disabled={busy} onClick={() => cloneRun(false)}>Clone run</Button>
            <Button variant="outlined" size="small" startIcon={<ContentCopyOutlined />} disabled={busy} onClick={() => cloneRun(true)}>Clone and review questions</Button>
          </Box>
        )}
        {me.can_edit && run.config_id != null && (
          <Box>
            <Button variant="outlined" size="small" startIcon={<AddIcon />} component="a" href={newRunHref}>New run from this config</Button>
          </Box>
        )}
        {me.is_admin && (
          <Box>
            <Button variant="outlined" size="small" color="error" disabled={busy} onClick={() => setConfirmDelete(true)}>Delete run</Button>
          </Box>
        )}
        {confirmDelete && (
          <DeleteNotice
            title="Delete run?"
            text={`Delete run #${run.id}? Runs cloned from it keep working.`}
            onConfirm={deleteRun} onCancel={() => setConfirmDelete(false)}
          />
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
        {live && (
          <ProgressCard run={run} canEdit={me.can_edit} busy={busy} notice={notice} onAction={act} onExport={exportExcel} partialHref={viewerHref} />
        )}
        {['paused', 'failed', 'waiting_user', 'waiting_clarification'].includes(run.status) && (
          <RunNotice
            run={run} canEdit={me.can_edit} busy={busy}
            onResume={() => act('resume')} onContinue={() => act('continue')} onCancel={() => act('cancel')}
          />
        )}
        {/* ResultsSection shows the items of an ended run with questions; with none, this card keeps them reachable. */}
        {(live || !hasQuestions) && <SourcesUsed runId={run.id} sources={run.sources} summary={run.sources_summary} />}
        {run.status !== 'review_pending' && me.can_edit && canChangeLanguage(run) && (
          <LanguagePicker runId={id} language={shownLanguage} onChanged={mergeRun} />
        )}
        {run.status === 'review_pending' && (
          <ReviewSection
            key={run.id} runId={run.id} me={me} language={shownLanguage} languageEditable={canChangeLanguage(run)}
            busy={busy} onClosed={load} onRunChanged={mergeRun} onCancel={() => act('cancel')}
            onConfirm={revision => act('start', revision == null ? '' : `?revision=${revision}`)}
          />
        )}
        {hasQuestions && run.status !== 'review_pending' && <ResultsSection run={run} />}
        {!hasQuestions && ['finished', 'cancelled'].includes(run.status) && (
          <Paper variant="outlined" sx={{ px: 4, py: 6 }}>
            <Typography component="h2" variant="h2">No questions in this run.</Typography>
          </Paper>
        )}
        <RunFilesSection run={run} />
        <SkippedRows skipped={run.progress?.extraction?.skipped} total={run.progress?.extraction?.skipped_total} />
      </Box>
    </Box>
  )
}
