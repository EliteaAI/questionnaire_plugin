import { useState } from 'react'
import { Alert, Box, Button, FormControl, FormControlLabel, FormLabel, Paper, Radio, RadioGroup, TextField, Typography } from '@mui/material'
import Field from './Field.jsx'
import { apiPost } from '../lib/api.js'

// Inline card for a new source. M1 supports uploaded files only.
export default function AddSourceCard({ onCreated, onCancel }) {
  const [name, setName] = useState('')
  const [role, setRole] = useState('primary')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)

  async function create(event) {
    event.preventDefault()
    setBusy(true)
    setError(null)
    try {
      onCreated(await apiPost('/sources', { name: name.trim(), type: 'uploaded_files', role }))
    } catch (err) {
      setError(err.message)
      setBusy(false)
    }
  }

  return (
    <Paper component="form" variant="outlined" onSubmit={create} sx={{ p: 3, mb: 2.5, maxWidth: 560 }}>
      <Typography component="h2" variant="h2" sx={{ mb: 2 }}>Add source</Typography>
      {error && <Alert severity="error" variant="outlined" sx={{ mb: 2 }}>{error}</Alert>}
      <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
        <Field id="s-name" label="Name">
          <TextField id="s-name" size="small" fullWidth autoFocus value={name} onChange={event => setName(event.target.value)} />
        </Field>
        <Field id="s-type" label="Type">
          <TextField id="s-type" size="small" fullWidth disabled value="Uploaded files" />
        </Field>
        <FormControl>
          <FormLabel id="s-role-label" sx={{ fontSize: 12, fontWeight: 600, mb: 0.5 }}>Role</FormLabel>
          <RadioGroup row aria-labelledby="s-role-label" value={role} onChange={event => setRole(event.target.value)}>
            <FormControlLabel value="primary" control={<Radio />} label="Primary" />
            <FormControlLabel value="additional" control={<Radio />} label="Additional" />
          </RadioGroup>
        </FormControl>
      </Box>
      <Box sx={{ display: 'flex', gap: 1.5, mt: 2.5 }}>
        <Button type="submit" variant="contained" disabled={!name.trim() || busy}>Create</Button>
        <Button variant="outlined" disabled={busy} onClick={onCancel}>Cancel</Button>
      </Box>
    </Paper>
  )
}
