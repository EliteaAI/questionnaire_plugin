import { Alert, AlertTitle, Box, Button } from '@mui/material'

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
          <li key={item.name}>{item.name}: {item.error} {item.keepsIndex ? 'Its last index can be used.' : 'It has no index to use and is left out.'}</li>
        ))}
      </Box>
      {canContinue
        ? 'Continue answers from the sources that have an index. The run is marked as using older sources.'
        : 'No source of this run has an index to answer from. Cancel the run and fix the sources.'}
    </Alert>
  )
}

// Paused and failed runs: say why and offer Resume and Cancel to editors. Such a run has not ended, so a
// source it uses cannot be synced again until the run finishes or is cancelled.
export default function RunNotice({ run, canEdit, busy, onResume, onContinue, onCancel }) {
  if (run.status === 'waiting_user') return <SyncFailedNotice run={run} canEdit={canEdit} busy={busy} onContinue={onContinue} onCancel={onCancel} />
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
