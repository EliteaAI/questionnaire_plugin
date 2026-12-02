import { useState } from 'react'
import { Alert, Box, CircularProgress, TextField } from '@mui/material'
import Field from './Field.jsx'
import { apiPost } from '../lib/api.js'
import { formatLanguage } from '../lib/format.js'

// The keys of LANGUAGE_NAMES in core/export/xlsx.py. The browser cannot import that list, so a test compares the two.
export const LANGUAGE_CODES = ['hu', 'en', 'de', 'fr', 'es', 'it', 'pl', 'cs', 'sk', 'ro', 'uk', 'ru', 'nl', 'pt']

// Select of the answer language of one run. The route changes only the language, so nothing is extracted again.
// onChanged gets the run body the route answers with. In review the route is a review write: the page passes the
// `revision` of its last read, which goes into the query string, and `onRefused` gets the refused call (a 409 tells the
// page to read the review again). `disabled` holds the select while the page is read only or not read yet, and
// `onBusy(true|false)` tells the page that a write is in flight, so it never releases the lock under it.
export default function LanguagePicker({ runId, language, onChanged, revision = null, disabled = false, onRefused, onBusy }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const current = String(language || '').toLowerCase()
  // A code the detection stored that the list does not know stays selectable, so the select never shows a wrong value.
  const codes = current && !LANGUAGE_CODES.includes(current) ? [current, ...LANGUAGE_CODES] : LANGUAGE_CODES

  async function change(event) {
    const next = event.target.value
    if (next === current) return
    setBusy(true)
    if (onBusy) onBusy(true)
    setError(null)
    try {
      const query = revision == null ? '' : `?revision=${revision}`
      const run = await apiPost(`/runs/${runId}/language${query}`, { language: next })
      if (onChanged) onChanged(run)
    } catch (err) {
      setError(err.message)
      if (onRefused) onRefused(err)
    } finally {
      setBusy(false)
      if (onBusy) onBusy(false)
    }
  }

  return (
    <Box sx={{ maxWidth: 280 }}>
      <Field id="run-language" label="Answer language">
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
          <TextField
            id="run-language" select size="small" fullWidth disabled={busy || disabled} value={current} onChange={change}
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
