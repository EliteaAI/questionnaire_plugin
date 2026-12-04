import { useState } from 'react'
import { Alert, Box, Button, Checkbox, FormControlLabel, TextField, Typography } from '@mui/material'

import { apiPost } from '../lib/api.js'
import {
  CHECK_CONFLICT_TEXT, CHECK_REMOVE_LABEL, answersBody, checkLineLabel, checkOptionLabel, checkQuestion, exclusionKey,
} from '../lib/configs.js'

// One text line of the exclusions that needs an answer: tick the matches, remove the line, or write it again.
function OpenLine({ line, choice, disabled, onChange }) {
  const picked = choice.pick || []
  const toggle = option => {
    const has = picked.some(item => exclusionKey(item) === exclusionKey(option))
    onChange({ pick: has ? picked.filter(item => exclusionKey(item) !== exclusionKey(option)) : [...picked, option] })
  }
  return (
    <Box component="li" sx={{ display: 'grid', gap: 0.5, py: 1 }}>
      <Typography sx={{ fontWeight: 600 }}>{line.text}</Typography>
      <Typography variant="body2" color="text.secondary">{checkQuestion(line)}</Typography>
      {line.options.map(option => (
        <FormControlLabel
          key={exclusionKey(option)} label={checkOptionLabel(option)}
          control={<Checkbox size="small" disabled={disabled} checked={picked.some(item => exclusionKey(item) === exclusionKey(option))} onChange={() => toggle(option)} />}
        />
      ))}
      <FormControlLabel
        label={CHECK_REMOVE_LABEL}
        control={<Checkbox size="small" disabled={disabled} checked={Boolean(choice.remove)} onChange={event => onChange({ remove: event.target.checked })} />}
      />
      {line.outcome === 'none' && (
        <TextField
          id={`check-rephrase-${line.position}`} size="small" label="Write the line again" disabled={disabled}
          value={choice.rephrase || ''} onChange={event => onChange({ rephrase: event.target.value })}
          inputProps={{ maxLength: 2000 }}
        />
      )}
    </Box>
  )
}

// The check of the text exclusions of a saved version: one row per line. `check` is `{ lines, open }` of the config
// detail and `baseVersion` its current version. `onAnswered` gets the config detail the answer route returns.
export default function ExclusionCheck({ configId, baseVersion, check, canEdit, onAnswered, onConflict }) {
  const [choices, setChoices] = useState({})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const [conflict, setConflict] = useState(false)
  const lines = check?.lines || []
  if (lines.length === 0) return null

  const body = answersBody(baseVersion, lines, choices)
  const change = (position, patch) => setChoices(prev => ({ ...prev, [position]: patch }))

  async function save() {
    setBusy(true)
    setError(null)
    setConflict(false)
    try {
      const detail = await apiPost(`/configs/${configId}/exclusions/answers`, body)
      setChoices({})
      setBusy(false)
      onAnswered?.(detail)
    } catch (caught) {
      if (caught.status === 409) setConflict(true)
      else setError(caught.message)
      setBusy(false)
    }
  }

  return (
    <Box sx={{ display: 'grid', gap: 1 }}>
      <Typography component="h2" variant="h2">Check of the exclusions</Typography>
      <Typography color="text.secondary">
        {check.open > 0 ? `${check.open} ${check.open === 1 ? 'line needs' : 'lines need'} an answer.` : 'Every line matches a document or a category.'}
      </Typography>
      {conflict && (
        <Alert severity="warning" variant="outlined" action={onConflict ? <Button color="inherit" size="small" onClick={onConflict}>Reload</Button> : null}>
          {CHECK_CONFLICT_TEXT}
        </Alert>
      )}
      {error && <Alert severity="error" variant="outlined">{error}</Alert>}
      <Box component="ul" aria-label="Check of the exclusions" sx={{ m: 0, p: 0, listStyle: 'none' }}>
        {lines.map(line => (line.outcome === 'clear'
          ? <Box component="li" key={line.position} sx={{ py: 0.5 }}><Typography>{checkLineLabel(line)}</Typography></Box>
          : (
            <OpenLine
              key={line.position} line={line} choice={choices[line.position] || {}} disabled={!canEdit || busy}
              onChange={patch => change(line.position, patch)}
            />
          )))}
      </Box>
      {canEdit && check.open > 0 && (
        <Box><Button variant="contained" disabled={busy || body.answers.length === 0} onClick={save}>Save answers</Button></Box>
      )}
    </Box>
  )
}
