import { Alert, AlertTitle, Box, Button } from '@mui/material'

const PAUSE_MESSAGES = {
  credential_expired: 'Your ELITEA session expired. Sign in and resume.',
  cost_limit: 'Project cost limit reached.',
  user: 'Paused on request.',
}

// Paused and failed runs: say why and offer Resume and Cancel to editors. Such a run has not ended, so a
// source it uses cannot be synced again until the run finishes or is cancelled.
export default function RunNotice({ run, canEdit, busy, onResume, onCancel }) {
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
