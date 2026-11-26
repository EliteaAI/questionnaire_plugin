import { useState } from 'react'
import { Alert, Box, CircularProgress, TextField } from '@mui/material'
import Field from './Field.jsx'
import { apiPost } from '../lib/api.js'
import { formatLanguage } from '../lib/format.js'

// The keys of LANGUAGE_NAMES in core/export/xlsx.py. The browser cannot import that list, so a test compares the two.
export const LANGUAGE_CODES = ['hu', 'en', 'de', 'fr', 'es', 'it', 'pl', 'cs', 'sk', 'ro', 'uk', 'ru', 'nl', 'pt']

// Select of the answer language of one run. The route changes only the language, so nothing is extracted again.
// onChanged gets the run body the route answers with.
export default function LanguagePicker({ runId, language, onChanged }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const current = String(language || '').toLowerCase()
  // A code the detection stored that the list does not know stays selectable, so the select never shows a wrong value.
  const codes = current && !LANGUAGE_CODES.includes(current) ? [current, ...LANGUAGE_CODES] : LANGUAGE_CODES

  async function change(event) {
    const next = event.target.value
    if (next === current) return
    setBusy(true)
    setError(null)
    try {
      const run = await apiPost(`/runs/${runId}/language`, { language: next })
      if (onChanged) onChanged(run)
    } catch (err) {
      setError(err.message)
    } finally {
      setBusy(false)
    }
  }

  return (
    <Box sx={{ maxWidth: 280 }}>
      <Field id="run-language" label="Answer language">
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
          <TextField
            id="run-language" select size="small" fullWidth disabled={busy} value={current} onChange={change}
            SelectProps={{ native: true }}
          >
            {current === '' && <option value="" disabled>Not detected yet</option>}
            {codes.map(code => <option key={code} value={code}>{formatLanguage(code)}</option>)}
          </TextField>
          {busy && <CircularProgress size={16} aria-label="Saving the language" />}
        </Box>
      </Field>
      {error && <Alert severity="error" variant="outlined" sx={{ mt: 1 }}>{error}</Alert>}
    </Box>
  )
}
