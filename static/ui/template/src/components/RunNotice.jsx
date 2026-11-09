import { Alert, AlertTitle, Button } from '@mui/material'

const PAUSE_MESSAGES = {
  credential_expired: 'Your ELITEA session expired. Sign in and resume.',
  cost_limit: 'Project cost limit reached.',
  user: 'Paused on request.',
}

// Paused and failed runs: say why and offer Resume to editors.
export default function RunNotice({ run, canEdit, busy, onResume }) {
  const failed = run.status === 'failed'
  const message = failed ? run.error || 'The run failed.' : PAUSE_MESSAGES[run.pause_reason] || 'The run is paused.'
  return (
    <Alert
      severity={failed ? 'error' : 'warning'} variant="outlined"
      action={canEdit ? <Button size="small" variant="outlined" disabled={busy} onClick={onResume}>Resume</Button> : null}
    >
      <AlertTitle>{failed ? 'Run failed' : 'Run paused'}</AlertTitle>
      {message}
    </Alert>
  )
}
