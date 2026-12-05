import { useCallback, useEffect, useState } from 'react'
import { Alert, AlertTitle, Box, Button } from '@mui/material'

import ExclusionCheck from './ExclusionCheck.jsx'
import { apiGet } from '../lib/api.js'
import { failedSources } from '../lib/syncState.js'

const PAUSE_MESSAGES = {
  credential_expired: 'Your ELITEA session expired. Sign in and resume.',
  cost_limit: 'Project cost limit reached.',
  user: 'Paused on request.',
}

// A run that waits for the user after a sync failed: name each failed source and its error, then offer Continue
// (answer from the sources that have an index) and Cancel. Continue is off when no source has an index.
function SyncFailedNotice({ run, canEdit, busy, onContinue, onCancel }) {
  const { items, canContinue } = failedSources(run)
  return (
    <Alert
      severity="warning" variant="outlined"
      action={canEdit ? (
        <Box sx={{ display: 'flex', gap: 1 }}>
          <Button size="small" variant="outlined" disabled={busy || !canContinue} onClick={onContinue}>Continue</Button>
          <Button size="small" variant="outlined" disabled={busy} onClick={onCancel}>Cancel</Button>
        </Box>
      ) : null}
    >
      <AlertTitle>{items.length === 1 ? 'A source failed to sync' : 'Some sources failed to sync'}</AlertTitle>
      <Box component="ul" sx={{ m: 0, pl: 2.5 }}>
        {items.map(item => (
          <li key={item.id}>{item.name}: {item.error} {item.keepsIndex ? 'Its last index can be used.' : 'It has no index to use and is left out.'}</li>
        ))}
      </Box>
      {canContinue
        ? 'Continue answers from the sources that have an index. The run is marked as using older sources.'
        : 'No source of this run has an index to answer from. Cancel the run and fix the sources.'}
    </Alert>
  )
}

export const CONFIG_DELETED_TEXT = 'The config of this run was deleted.'

// A run that waits for answers about the exclusions of its config: the lines of the latest version that are not clear,
// its conflicts with the guidance, and the sheet limits that name no sheet of the run. Continue is off while one is
// open; a deleted config leaves Cancel only.
function ClarificationNotice({ run, canEdit, busy, onContinue, onCancel }) {
  const [state, setState] = useState({ status: 'loading', config: null, error: null })
  const load = useCallback(signal => apiGet(`/configs/${run.config_id}`, { signal })
    .then(config => setState({ status: 'ready', config, error: null }))
    .catch(error => {
      if (error.name === 'AbortError') return
      setState({ status: error.status === 404 ? 'deleted' : 'error', config: null, error: error.message })
    }), [run.config_id])
  useEffect(() => {
    const controller = new AbortController()
    load(controller.signal)
    return () => controller.abort()
  }, [load])

  const check = state.config?.exclusion_check
  // The sheet check of the run names items of one config version; the answer route refuses them on a newer one, and
  // Continue computes them again.
  const stored = run.progress?.sheet_check
  const sheetCheck = stored && stored.version === state.config?.current_version ? stored : null
  const canContinue = state.status === 'ready' && !(check?.open > 0) && !(sheetCheck?.limits?.length > 0)
  return (
    <Alert
      severity="warning" variant="outlined"
      action={canEdit ? (
        <Box sx={{ display: 'flex', gap: 1 }}>
          {state.status !== 'deleted' && <Button size="small" variant="outlined" disabled={busy || !canContinue} onClick={onContinue}>Continue</Button>}
          <Button size="small" variant="outlined" disabled={busy} onClick={onCancel}>Cancel</Button>
        </Box>
      ) : null}
    >
      <AlertTitle>Waiting for clarification</AlertTitle>
      {state.status === 'deleted' && CONFIG_DELETED_TEXT}
      {state.status === 'error' && 'The questions could not be loaded. Try again in a moment.'}
      {state.status === 'loading' && 'Loading the questions.'}
      {state.status === 'ready' && (
        <ExclusionCheck
          configId={state.config.id} baseVersion={state.config.current_version} check={check} sheetCheck={sheetCheck}
          canEdit={canEdit} onAnswered={config => setState({ status: 'ready', config, error: null })} onConflict={() => load()}
        />
      )}
    </Alert>
  )
}

// Paused and failed runs: say why and offer Resume and Cancel to editors. Such a run has not ended, so a
// source it uses cannot be synced again until the run finishes or is cancelled.
export default function RunNotice({ run, canEdit, busy, onResume, onContinue, onCancel }) {
  if (run.status === 'waiting_user') return <SyncFailedNotice run={run} canEdit={canEdit} busy={busy} onContinue={onContinue} onCancel={onCancel} />
  if (run.status === 'waiting_clarification') return <ClarificationNotice run={run} canEdit={canEdit} busy={busy} onContinue={onContinue} onCancel={onCancel} />
  const failed = run.status === 'failed'
  const message = failed ? run.error || 'The run failed.' : PAUSE_MESSAGES[run.pause_reason] || 'The run is paused.'
  return (
    <Alert
      severity={failed ? 'error' : 'warning'} variant="outlined"
      action={canEdit ? (
        <Box sx={{ display: 'flex', gap: 1 }}>
          <Button size="small" variant="outlined" disabled={busy} onClick={onResume}>Resume</Button>
          <Button size="small" variant="outlined" disabled={busy} onClick={onCancel}>Cancel</Button>
        </Box>
      ) : null}
    >
      <AlertTitle>{failed ? 'Run failed' : 'Run paused'}</AlertTitle>
      {message}
    </Alert>
  )
}
