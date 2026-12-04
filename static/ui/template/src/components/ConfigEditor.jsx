import { useEffect, useRef, useState } from 'react'
import { Alert, Box, Button, Checkbox, FormControlLabel, IconButton, MenuItem, Paper, TextField, Typography } from '@mui/material'
import AddIcon from '@mui/icons-material/Add'
import ArrowDownwardIcon from '@mui/icons-material/ArrowDownward'
import ArrowUpwardIcon from '@mui/icons-material/ArrowUpward'
import CloseIcon from '@mui/icons-material/Close'
import DragIndicatorIcon from '@mui/icons-material/DragIndicator'
import ExclusionCheck from './ExclusionCheck.jsx'
import Field from './Field.jsx'
import { CatalogSearch } from './SourceDetail.jsx'
import { apiPost, apiPut } from '../lib/api.js'
import {
  MAX_CONTEXTS_PER_LEVEL, MAX_DESCRIPTION_CHARS, MAX_EXCLUSION_CHARS, MAX_GROUP_CHARS, MAX_GUIDANCE_CHARS, MAX_NAME_CHARS,
  MAX_NOTE_CHARS, MAX_REFERENCES, MAX_SOURCES, MIN_REFERENCES, MISSING_EXCLUSION, ORDER_REFUSED, addGroup, arrowAfterMove,
  catalogSources, changeSources, createBody, emptyForm, exclusionKey, exclusionLabel, formFromConfig, formProblems, moveSource,
  orderRows, pickExclusion, saveNotice, saveRequest,
} from '../lib/configs.js'

export const CONFLICT_TEXT = 'This config was changed by someone else. Reload to see the latest version, then save again.'

const toggle = (list, id) => (list.includes(id) ? list.filter(x => x !== id) : [...list, id])

// A group of checkboxes with a legend. `items` is [{id, label, hint?}]; a checked id that is not in the list stays visible with a note.
function CheckList({ legend, items, value, onChange, max, readOnly, empty }) {
  const known = new Set(items.map(item => item.id))
  const all = [...items, ...value.filter(id => !known.has(id)).map(id => ({ id, label: `Item #${id}`, hint: 'No longer available. Clear it to save.' }))]
  return (
    <Box component="fieldset" disabled={readOnly} sx={{ border: 0, m: 0, p: 0, minWidth: 0 }}>
      <Typography component="legend" variant="caption" color="text.secondary" sx={{ fontWeight: 600, mb: 0.75, p: 0 }}>{legend}</Typography>
      <Paper variant="outlined" sx={{ px: 2, py: 1 }}>
        {all.length === 0 && <Typography color="text.secondary" sx={{ py: 1 }}>{empty}</Typography>}
        {all.map(item => (
          <Box key={item.id} sx={{ display: 'flex', alignItems: 'center', gap: 2 }}>
            <FormControlLabel
              sx={{ flex: 1 }}
              control={(
                <Checkbox
                  checked={value.includes(item.id)} onChange={() => onChange(toggle(value, item.id))}
                  disabled={item.disabled || (!value.includes(item.id) && value.length >= max)}
                />
              )}
              label={item.label}
            />
            {item.hint && <Typography variant="caption" color="text.secondary">{item.hint}</Typography>}
          </Box>
        ))}
      </Paper>
      <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 0.5 }}>{value.length} of {max} selected</Typography>
    </Box>
  )
}

// The form of one config. A new config is created with POST. A saved one is sent whole with the version it was loaded from and
// makes a new version, unless only the name or the description changed: that is a rename and makes no version (saveRequest).
// A viewer gets the same form with read-only fields and no Save.
// `sources` and `contexts` are the lists of the project; `defaults` is the answer in GET /configs/defaults.
// The roles of `sources` decide the order rule: every primary source comes before every additional one.
export default function ConfigEditor({ config, defaults, sources, contexts, canEdit, onSaved, onConflict }) {
  const create = config == null
  const roles = Object.fromEntries(sources.map(source => [source.id, source.role]))
  const names = Object.fromEntries(sources.map(source => [source.id, source.name]))
  const [form, setForm] = useState(() => (config ? formFromConfig(config, defaults, roles) : emptyForm(defaults)))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const [conflict, setConflict] = useState(false)
  const [notice, setNotice] = useState(null)
  const [orderStatus, setOrderStatus] = useState('')
  const [droppedNotice, setDroppedNotice] = useState(null)
  const [catalogSourceId, setCatalogSourceId] = useState(null)
  const arrowButtons = useRef(new Map())
  const focusAfterMove = useRef(null)
  const dragFrom = useRef(null)
  const readOnly = !canEdit
  const set = (key, value) => {
    setNotice(null)
    setForm(prev => ({ ...prev, [key]: value }))
  }

  const sourceItems = sources.map(source => ({
    id: source.id, label: source.name,
    hint: ['ok', 'partial'].includes(source.status) ? undefined : 'Sync first',
  }))
  const contextItems = contexts.map(context => ({ id: context.id, label: context.name }))
  const setGroup = (index, patch) => set('groups', form.groups.map((group, i) => (i === index ? { ...group, ...patch } : group)))
  const rows = orderRows(form.sources, roles, names, canEdit)
  const withCatalog = catalogSources(form.sources, sources)
  const catalogSource = withCatalog.find(source => source.id === catalogSourceId) || withCatalog[0] || null

  // A disabled button drops the focus, so the focus moves after React has drawn the new order and the new disabled states.
  useEffect(() => {
    const target = focusAfterMove.current
    focusAfterMove.current = null
    if (target) arrowButtons.current.get(`${target.id}:${target.arrow}`)?.focus()
  }, [form.sources])

  function changeSourceList(ids) {
    const next = changeSources(form, ids, roles, names)
    setDroppedNotice(next.notice)
    setNotice(null)
    setForm(prev => ({ ...prev, sources: next.sources, catalogExclusions: next.catalogExclusions }))
  }

  // moveSource gives back the same list for a refused move, so the order stays and the status line says why.
  function move(from, to, arrow) {
    const next = moveSource(form.sources, from, to, roles)
    if (next === form.sources) {
      if (from !== to) setOrderStatus(ORDER_REFUSED)
      return
    }
    if (arrow) focusAfterMove.current = { id: form.sources[from], arrow: arrowAfterMove(next, to, arrow, roles) }
    setOrderStatus(`${names[form.sources[from]] ?? `Source #${form.sources[from]}`} is now number ${to + 1} of ${next.length}.`)
    set('sources', next)
  }

  function drop(event, to) {
    event.preventDefault()
    const from = dragFrom.current
    dragFrom.current = null
    if (from != null) move(from, to, null)
  }

  const arrowRef = key => node => {
    if (node) arrowButtons.current.set(key, node)
    else arrowButtons.current.delete(key)
  }

  async function save(event) {
    event.preventDefault()
    const found = formProblems(form, roles)
    if (found.length > 0) {
      setError(found.join(' '))
      return
    }
    setBusy(true)
    setError(null)
    setConflict(false)
    setNotice(null)
    try {
      const request = create ? null : saveRequest(form, config, defaults, roles)
      const saved = create ? await apiPost('/configs', createBody(form)) : await apiPut(`/configs/${config.id}`, request.body)
      // A rename keeps this form on screen (the page key only changes with the version), so it needs its own message and a free Save.
      setNotice(saveNotice(request))
      setBusy(false)
      onSaved(saved)
    } catch (caught) {
      if (caught.status === 409) setConflict(true)
      else setError(caught.message)
      setBusy(false)
    }
  }

  return (
    <Paper variant="outlined" component="form" onSubmit={save} aria-label={create ? 'New config' : readOnly ? 'View config' : 'Edit config'} sx={{ p: 3, mb: 3, display: 'grid', gap: 2.5, maxWidth: 880 }}>
      {error && <Alert severity="error" variant="outlined">{error}</Alert>}
      {notice && <Alert severity="success" variant="outlined" role="status">{notice}</Alert>}
      {conflict && (
        <Alert severity="warning" variant="outlined" action={onConflict ? <Button color="inherit" size="small" onClick={onConflict}>Reload</Button> : null}>
          {CONFLICT_TEXT}
        </Alert>
      )}
      <Field id="config-name" label="Name">
        <TextField
          id="config-name" fullWidth required size="small" value={form.name} onChange={event => set('name', event.target.value)}
          inputProps={{ maxLength: MAX_NAME_CHARS }} InputProps={{ readOnly }}
          helperText={create ? undefined : 'A new name or description does not make a new version.'}
        />
      </Field>
      <Field id="config-description" label="Description">
        <TextField
          id="config-description" fullWidth size="small" value={form.description} onChange={event => set('description', event.target.value)}
          inputProps={{ maxLength: MAX_DESCRIPTION_CHARS }} InputProps={{ readOnly }}
        />
      </Field>

      <CheckList
        legend="Sources" items={sourceItems} value={form.sources} onChange={changeSourceList} max={MAX_SOURCES}
        readOnly={readOnly} empty="No sources yet. Add a source first."
      />
      {droppedNotice && <Alert severity="info" variant="outlined" role="status">{droppedNotice}</Alert>}

      {rows.length > 0 && (
        <Box sx={{ display: 'grid', gap: 1 }}>
          <Typography component="h2" variant="h2">Order of sources</Typography>
          {!readOnly && (
            <Typography variant="caption" color="text.secondary">
              Drag a source or use its arrows. A primary source stays above the additional sources.
            </Typography>
          )}
          <Paper variant="outlined" component="ol" aria-label="Order of sources" sx={{ m: 0, px: 2, py: 1, listStyle: 'none' }}>
            {rows.map((row, position) => (
              <Box
                component="li" key={row.id} draggable={row.draggable}
                // Firefox starts no drag without data, so the source id goes in as plain text.
                onDragStart={row.draggable ? event => {
                  dragFrom.current = position
                  event.dataTransfer.effectAllowed = 'move'
                  event.dataTransfer.setData('text/plain', String(row.id))
                } : undefined}
                onDragOver={row.draggable ? event => event.preventDefault() : undefined}
                onDrop={row.draggable ? event => drop(event, position) : undefined}
                onDragEnd={row.draggable ? () => { dragFrom.current = null } : undefined}
                sx={{ display: 'flex', alignItems: 'center', gap: 1.5, py: 0.5, cursor: row.draggable ? 'grab' : 'default' }}
              >
                {row.draggable && <DragIndicatorIcon fontSize="small" color="action" aria-hidden />}
                <Typography sx={{ flex: 1 }}>{position + 1}. {row.name}</Typography>
                <Typography variant="caption" color="text.secondary">{row.role === 'additional' ? 'Additional' : 'Primary'}</Typography>
                {row.up && (
                  <IconButton
                    size="small" aria-label={row.up.label} disabled={!row.up.enabled} ref={arrowRef(`${row.id}:up`)}
                    onClick={() => move(position, position - 1, 'up')}
                  >
                    <ArrowUpwardIcon sx={{ fontSize: 16 }} />
                  </IconButton>
                )}
                {row.down && (
                  <IconButton
                    size="small" aria-label={row.down.label} disabled={!row.down.enabled} ref={arrowRef(`${row.id}:down`)}
                    onClick={() => move(position, position + 1, 'down')}
                  >
                    <ArrowDownwardIcon sx={{ fontSize: 16 }} />
                  </IconButton>
                )}
              </Box>
            ))}
          </Paper>
          <Typography role="status" variant="caption" color="text.secondary">{orderStatus}</Typography>
        </Box>
      )}

      <Field id="config-exclusions" label="Exclusions, one per line">
        <TextField
          id="config-exclusions" multiline minRows={3} fullWidth value={form.exclusionsText} onChange={event => set('exclusionsText', event.target.value)}
          InputProps={{ readOnly }} placeholder="Name a document or a category to leave out. After you save, each line is matched against the catalogs of the sources."
          helperText={`Each line is at most ${MAX_EXCLUSION_CHARS.toLocaleString('en-US')} characters.`}
          sx={{ '& .MuiOutlinedInput-root': { height: 'auto', alignItems: 'flex-start' } }}
        />
      </Field>

      {!create && (
        <ExclusionCheck
          configId={config.id} baseVersion={config.current_version} check={config.exclusion_check} canEdit={canEdit}
          onAnswered={onSaved} onConflict={onConflict}
        />
      )}

      <Box sx={{ display: 'grid', gap: 1.5 }}>
        <Typography component="h2" variant="h2">Exclusions from the catalog</Typography>
        {form.catalogExclusions.length === 0
          ? <Typography color="text.secondary">No catalog exclusions.</Typography>
          : (
            <Paper variant="outlined" component="ul" aria-label="Exclusions from the catalog" sx={{ m: 0, px: 2, py: 1, listStyle: 'none' }}>
              {form.catalogExclusions.map(entry => (
                <Box component="li" key={exclusionKey(entry)} sx={{ display: 'flex', alignItems: 'center', gap: 1.5, py: 0.25 }}>
                  <Typography sx={{ flex: 1 }}>{exclusionLabel(entry)} · {names[entry.source_id] ?? `Source #${entry.source_id}`}</Typography>
                  {entry.missing && <Typography variant="caption" color="text.secondary">{MISSING_EXCLUSION}</Typography>}
                  {!readOnly && (
                    <IconButton
                      size="small" aria-label={`Remove exclusion ${exclusionLabel(entry)}`}
                      onClick={() => set('catalogExclusions', form.catalogExclusions.filter(item => exclusionKey(item) !== exclusionKey(entry)))}
                    >
                      <CloseIcon sx={{ fontSize: 16 }} />
                    </IconButton>
                  )}
                </Box>
              ))}
            </Paper>
          )}
        {!readOnly && withCatalog.length === 0 && (
          <Typography variant="caption" color="text.secondary">Pick a source with a catalog above to exclude its documents or categories.</Typography>
        )}
        {!readOnly && catalogSource && (
          <>
            <Field id="config-catalog-source" label="Catalog of">
              <TextField
                id="config-catalog-source" select size="small" sx={{ minWidth: 240 }} value={catalogSource.id}
                onChange={event => setCatalogSourceId(Number(event.target.value))} SelectProps={{ labelId: 'config-catalog-source-label' }}
              >
                {withCatalog.map(source => <MenuItem key={source.id} value={source.id}>{source.name}</MenuItem>)}
              </TextField>
            </Field>
            <CatalogSearch
              key={catalogSource.id} source={catalogSource} picked={form.catalogExclusions}
              onPick={entry => set('catalogExclusions', pickExclusion(form.catalogExclusions, entry))}
            />
          </>
        )}
      </Box>

      <Field id="config-guidance" label="Guidance">
        <TextField
          id="config-guidance" multiline minRows={4} fullWidth value={form.guidance} onChange={event => set('guidance', event.target.value)}
          inputProps={{ maxLength: MAX_GUIDANCE_CHARS }} InputProps={{ readOnly }}
          placeholder="Notes on how to answer. They are stored for later use and do not change answers yet."
          helperText={`${form.guidance.length.toLocaleString('en-US')} of ${MAX_GUIDANCE_CHARS.toLocaleString('en-US')} characters`}
          sx={{ '& .MuiOutlinedInput-root': { height: 'auto', alignItems: 'flex-start' } }}
        />
      </Field>

      <CheckList
        legend="Overall contexts" items={contextItems} value={form.overallIds} onChange={value => set('overallIds', value)}
        max={MAX_CONTEXTS_PER_LEVEL} readOnly={readOnly} empty="No contexts yet. Add one on the Contexts page."
      />
      {form.skippedContexts.length > 0 && (
        <Alert severity="info" variant="outlined">
          {form.skippedContexts.join(', ')} was deleted and is left out of this form. Saving removes it from the config.
        </Alert>
      )}

      <Box sx={{ display: 'grid', gap: 2 }}>
        <Typography component="h2" variant="h2">Group contexts</Typography>
        {form.groups.map((group, index) => (
          <Paper key={group.uid} variant="outlined" sx={{ p: 2, display: 'grid', gap: 1.5 }}>
            <Box sx={{ display: 'flex', gap: 1, alignItems: 'flex-end' }}>
              <Field id={`config-group-${index}`} label="Group name" sx={{ flex: 1 }}>
                <TextField
                  id={`config-group-${index}`} size="small" fullWidth value={group.group} onChange={event => setGroup(index, { group: event.target.value })}
                  inputProps={{ maxLength: MAX_GROUP_CHARS }} InputProps={{ readOnly }}
                />
              </Field>
              {!readOnly && (
                <IconButton size="small" aria-label={`Remove group ${group.group || index + 1}`} onClick={() => set('groups', form.groups.filter((_, i) => i !== index))}>
                  <CloseIcon sx={{ fontSize: 16 }} />
                </IconButton>
              )}
            </Box>
            <CheckList
              legend={`Contexts of group ${group.group || index + 1}`} items={contextItems} value={group.contextIds}
              onChange={value => setGroup(index, { contextIds: value })} max={MAX_CONTEXTS_PER_LEVEL} readOnly={readOnly} empty="No contexts yet."
            />
          </Paper>
        ))}
        {!readOnly && (
          <Box>
            <Button size="small" variant="outlined" startIcon={<AddIcon />} onClick={() => set('groups', addGroup(form.groups))}>Add group</Button>
          </Box>
        )}
      </Box>

      <Box sx={{ display: 'grid', gap: 1.5 }}>
        <Typography component="h2" variant="h2">Answers</Typography>
        <Field id="config-max-references" label="Most references per answer" sx={{ maxWidth: 240 }}>
          <TextField
            id="config-max-references" type="number" size="small" fullWidth value={form.maxReferences}
            onChange={event => set('maxReferences', event.target.value)} InputProps={{ readOnly }}
            inputProps={{ min: MIN_REFERENCES, max: MAX_REFERENCES, step: 1 }}
          />
        </Field>
        <FormControlLabel
          control={<Checkbox checked={form.showSuggestions} disabled={readOnly} onChange={event => set('showSuggestions', event.target.checked)} />}
          label="Show suggested answers"
        />
      </Box>

      {!readOnly && (
        <Field id="config-note" label="Note about this change (optional)">
          <TextField
            id="config-note" size="small" fullWidth value={form.changeNote} onChange={event => set('changeNote', event.target.value)}
            inputProps={{ maxLength: MAX_NOTE_CHARS }}
          />
        </Field>
      )}

      {!readOnly && (
        <Box sx={{ display: 'flex', gap: 1.5, alignItems: 'center' }}>
          <Button type="submit" variant="contained" disabled={busy || !form.name.trim()}>{busy ? 'Saving' : create ? 'Create config' : 'Save'}</Button>
          {!create && (
            <Typography variant="caption" color="text.secondary">
              A change to the sources, exclusions, guidance, contexts or answers makes version {config.current_version + 1}. A new name or description alone makes no version.
              Earlier versions and past runs stay as they were.
            </Typography>
          )}
        </Box>
      )}
    </Paper>
  )
}
