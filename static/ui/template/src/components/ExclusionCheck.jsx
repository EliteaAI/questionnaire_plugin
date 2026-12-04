import { useState } from 'react'
import { Alert, Box, Button, Checkbox, FormControlLabel, MenuItem, Radio, RadioGroup, TextField, Typography } from '@mui/material'

import { apiPost } from '../lib/api.js'
import {
  CHECK_CONFLICT_TEXT, CHECK_REMOVE_LABEL, CONFLICT_CHOICES, LIMIT_REMOVE_LABEL, answerCount, answersBody, checkLineLabel,
  checkOptionLabel, checkQuestion, checkSummary, conflictKey, conflictLabel, exclusionKey, limitKey, limitQuestion, needsSheet,
  sheetMissing,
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

// A sheet name: chosen from the sheets of the run when they are known, or written. The run keeps only the first
// names of a long list, so the text field is always there.
function SheetField({ id, sheets, choice, disabled, onChange }) {
  const listed = sheets.length > 0
  return (
    <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1 }}>
      {listed && (
        <TextField
          select id={`${id}-pick`} size="small" label="Sheet of this questionnaire" disabled={disabled} sx={{ minWidth: 240 }}
          value={choice.picked || ''} onChange={event => onChange({ picked: event.target.value, typed: '' })}
        >
          {sheets.map(name => <MenuItem key={name} value={name}>{name}</MenuItem>)}
        </TextField>
      )}
      <TextField
        id={`${id}-name`} size="small" label={listed ? 'Or write the sheet name' : 'Sheet name'} required={!listed}
        disabled={disabled} value={choice.typed || ''} onChange={event => onChange({ picked: '', typed: event.target.value })}
        inputProps={{ maxLength: 255 }}
      />
    </Box>
  )
}

// A guidance line that names an excluded document: choose the side that stays, or limit one side to a sheet.
// A limit of the guidance line is offered only when that line would then lift the exclusion.
function ConflictRow({ conflict, choice, sheets, canEdit, busy, onChange }) {
  const id = `check-conflict-${conflict.guidance_line}-${conflict.position}`
  return (
    <Box component="li" sx={{ display: 'grid', gap: 0.5, py: 1 }}>
      <Typography id={`${id}-text`} sx={{ fontWeight: 600 }}>{conflictLabel(conflict)}</Typography>
      {canEdit && (
        <RadioGroup aria-labelledby={`${id}-text`} value={choice.keep || ''} onChange={event => onChange({ ...choice, keep: event.target.value })}>
          {CONFLICT_CHOICES.filter(option => conflict.lifts || option.value !== 'limit_guidance').map(option => (
            <FormControlLabel key={option.value} value={option.value} label={option.label} control={<Radio size="small" disabled={busy} />} />
          ))}
        </RadioGroup>
      )}
      {canEdit && needsSheet(choice.keep) && (
        <SheetField id={id} sheets={sheets} choice={choice} disabled={busy} onChange={patch => onChange({ keep: choice.keep, ...patch })} />
      )}
    </Box>
  )
}

// A sheet limit that names no sheet of the run: name another sheet or remove the limit.
function LimitRow({ limit, choice, sheets, canEdit, busy, onChange }) {
  const id = `check-limit-${limit.target}-${limit.target === 'guidance' ? limit.guidance_line : limit.position}`
  return (
    <Box component="li" sx={{ display: 'grid', gap: 0.5, py: 1 }}>
      <Typography sx={{ fontWeight: 600 }}>{limitQuestion(limit)}</Typography>
      {canEdit && <SheetField id={id} sheets={sheets} choice={choice} disabled={busy || Boolean(choice.remove)} onChange={onChange} />}
      {canEdit && (
        <FormControlLabel
          label={LIMIT_REMOVE_LABEL}
          control={<Checkbox size="small" disabled={busy} checked={Boolean(choice.remove)} onChange={event => onChange({ remove: event.target.checked })} />}
        />
      )}
    </Box>
  )
}

// The check of the exclusions of a saved version: one row per text line, per conflict with the guidance and, on a run
// page, per sheet limit that names no sheet. `check` is the `exclusion_check` of the config detail, `baseVersion` its
// current version and `sheetCheck` the sheet check of the run, only while it was computed on that version.
// `onAnswered` gets the config detail the answer route returns.
export default function ExclusionCheck({ configId, baseVersion, check, sheetCheck, canEdit, onAnswered, onConflict }) {
  const [choices, setChoices] = useState({})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const [conflict, setConflict] = useState(false)
  const lines = check?.lines || []
  const conflicts = check?.conflicts || []
  const limits = sheetCheck?.limits || []
  const sheets = sheetCheck?.sheets || []
  if (lines.length + conflicts.length + limits.length === 0) return null

  const body = answersBody(baseVersion, lines, choices, conflicts, limits)
  const ready = answerCount(body) > 0 && !sheetMissing(conflicts, choices)
  const change = (key, patch) => setChoices(prev => ({ ...prev, [key]: patch }))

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
      <Typography color="text.secondary">{checkSummary(check, sheetCheck)}</Typography>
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
        {conflicts.map(item => (
          <ConflictRow
            key={conflictKey(item)} conflict={item} choice={choices[conflictKey(item)] || {}} sheets={sheets}
            canEdit={canEdit} busy={busy} onChange={patch => change(conflictKey(item), patch)}
          />
        ))}
        {limits.map(limit => (
          <LimitRow
            key={limitKey(limit)} limit={limit} choice={choices[limitKey(limit)] || {}} sheets={sheets}
            canEdit={canEdit} busy={busy} onChange={patch => change(limitKey(limit), patch)}
          />
        ))}
      </Box>
      {canEdit && (check?.open > 0 || limits.length > 0) && (
        <Box><Button variant="contained" disabled={busy || !ready} onClick={save}>Save answers</Button></Box>
      )}
    </Box>
  )
}
