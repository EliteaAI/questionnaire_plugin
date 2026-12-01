import { useEffect, useState } from 'react'
import {
  Alert, Box, Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle, FormControlLabel, Paper,
  Table, TableBody, TableCell, TableContainer, TableHead, TableRow, TextField, Typography,
} from '@mui/material'
import Field from './Field.jsx'
import StatusChip, { ToneChip } from './StatusChip.jsx'
import { ACCESS_DENIED_MESSAGE, apiGet, apiPatch, apiPost, apiPut } from '../lib/api.js'
import { canMerge } from '../lib/review.js'
import { clampPage } from '../lib/syncState.js'

// The server pages the rows, so a long questionnaire never renders at once.
const PAGE_SIZE = 50
const DEBOUNCE_MS = 400
// The limits of the server for one field, one search and one level of contexts.
const TEXT_MAX = 4000
const NUMBER_MAX = 64
const GROUP_MAX = 255
const SEARCH_MAX = 200
const CONTEXTS_MAX = 20
// The largest page of the contexts list.
const CONTEXTS_PAGE = 200
const DASH = '–'
const NO_QUERY = { group: '', file: '', duplicates: false, excluded: false, q: '', offset: 0 }
const COLUMNS = [
  { label: 'No.', minWidth: 56 }, { label: 'Question', width: '38%' }, { label: 'Group', minWidth: 100 },
  { label: 'File context', width: '18%' }, { label: 'Source location', minWidth: 140 },
]
const BULK_ACTIONS = [['delete', 'Delete'], ['exclude', 'Exclude'], ['include', 'Include']]
const ROW_ACTIONS = [
  ['edit', 'Edit', number => `Edit question ${number}`],
  ['split', 'Split', number => `Split question ${number}`],
  ['add', 'Add', number => `Add a question after ${number}`],
  ['rowContexts', 'Contexts', number => `Contexts of question ${number}`],
]
const TITLES = { edit: 'Edit question', add: 'Add a question', split: 'Split question' }
const MULTILINE = { '& .MuiOutlinedInput-root': { height: 'auto', alignItems: 'flex-start' } }

const numberOf = row => row.client_number || row.ordinal

const sourcePlace = location => {
  const { file, sheet, row } = location || {}
  return [file, sheet, row != null ? `row ${row}` : null].filter(Boolean).join(', ')
}

function startValues(kind, row) {
  if (kind === 'split') return { first: row.text_original, second: '' }
  const group = row.group || ''
  if (kind === 'add') return { text: '', number: '', group }
  return { text: row.text_original, number: row.client_number || '', group }
}

// The write of a question dialog as [path, body, method], or null while there is nothing the server would take.
function questionWrite(kind, row, values) {
  if (kind === 'split') {
    const texts = [values.first.trim(), values.second.trim()]
    return texts.every(Boolean) ? ['split', { id: row.id, texts }] : null
  }
  const text = values.text.trim()
  const number = values.number.trim()
  const group = values.group.trim() || null
  if (!text) return null
  if (kind === 'add') return ['questions', { after_id: row.id, text, group, ...(number && { number }) }]
  // A number can be replaced, but the server has no way to remove one.
  if (!number && row.client_number) return null
  const before = startValues(kind, row)
  const body = {}
  if (text !== before.text.trim()) body.text = text
  if (number !== before.number.trim()) body.number = number
  if (values.group.trim() !== before.group.trim()) body.group = group
  return Object.keys(body).length > 0 ? [`questions/${row.id}`, body, apiPatch] : null
}

// The refusal of the last write stays in the dialog, next to what the user typed or is about to confirm.
function ReviewDialog({ title, error, saveLabel = 'Save', saveDisabled, onSave, onClose, children }) {
  return (
    <Dialog open onClose={onClose} fullWidth maxWidth="sm" aria-labelledby="review-dialog-title">
      <DialogTitle id="review-dialog-title">{title}</DialogTitle>
      <DialogContent sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
        {error && <Alert severity="error" variant="outlined">{error}</Alert>}
        {children}
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Cancel</Button>
        <Button variant="contained" disabled={saveDisabled} onClick={onSave}>{saveLabel}</Button>
      </DialogActions>
    </Dialog>
  )
}

function QuestionDialog({ kind, row, blocked, error, onSave, onClose }) {
  const [values, setValues] = useState(() => startValues(kind, row))
  const write = questionWrite(kind, row, values)
  const input = (id, label, key, maxLength, multiline) => (
    <Field id={id} label={label}>
      <TextField
        id={id} size="small" fullWidth multiline={multiline} minRows={multiline ? 3 : undefined} sx={multiline ? MULTILINE : undefined}
        value={values[key]} onChange={event => setValues(prev => ({ ...prev, [key]: event.target.value }))} inputProps={{ maxLength }}
      />
    </Field>
  )
  return (
    <ReviewDialog title={TITLES[kind]} error={error} saveDisabled={blocked || !write} onSave={() => onSave(...write)} onClose={onClose}>
      {kind === 'split' ? (
        <>
          {input('review-first', 'First question', 'first', TEXT_MAX, true)}
          {input('review-second', 'Second question', 'second', TEXT_MAX, true)}
        </>
      ) : (
        <>
          {input('review-text', 'Question', 'text', TEXT_MAX, true)}
          {input('review-number', kind === 'add' ? 'Number (leave empty to generate one)' : 'Number', 'number', NUMBER_MAX)}
          {input('review-question-group', 'Group', 'group', GROUP_MAX)}
        </>
      )}
    </ReviewDialog>
  )
}

// With `ids` the chosen contexts are added to those rows. With `row` they replace the contexts of that question. With
// neither they replace the contexts of one group. `row.context_ids` and `groupContexts` (a map by group) hold the ids
// of the contexts that a question or a group has, deleted ones included. Each of them that is not deleted has a tick,
// also when a cut list leaves it out.
function ContextsDialog({ ids, row, groups, groupContexts, blocked, error, onSave, onClose }) {
  const [list, setList] = useState({ items: null, total: 0, error: null })
  // Null until the user changes a tick, so the ticks are the stored contexts until then.
  const [picked, setPicked] = useState(null)
  const [group, setGroup] = useState(groups[0] || '')
  // By context id, for the contexts that a cut list does not show: the context, or null when it was deleted.
  const [asked, setAsked] = useState({})
  const failed = err => {
    if (err.name === 'AbortError') return
    setList(prev => ({ ...prev, error: err.isAccessDenied ? ACCESS_DENIED_MESSAGE : 'Could not load the contexts. Close this and try again.' }))
  }

  useEffect(() => {
    const controller = new AbortController()
    apiGet(`/contexts?limit=${CONTEXTS_PAGE}`, { signal: controller.signal })
      .then(data => setList({ items: data.items || [], total: data.total, error: null }))
      .catch(failed)
    return () => controller.abort()
  }, [])

  const byGroup = !ids && !row
  // A group name is user text, so only an own key of the map counts.
  const stored = row?.context_ids ?? (byGroup && Object.hasOwn(groupContexts, group) ? groupContexts[group] : [])
  const owner = row ? 'question' : 'group'
  // The list has live contexts only. One that a cut list does not show can still be live, so it is asked for by id.
  const unlisted = list.items ? stored.filter(id => !list.items.some(item => item.id === id)) : []
  const cut = list.total > (list.items?.length ?? 0)
  const unchecked = cut ? unlisted.filter(id => !(id in asked)).join() : ''
  // The server refuses a deleted context, so it is never ticked and never sent.
  const gone = cut ? unlisted.filter(id => asked[id] === null) : unlisted
  const entries = [...(list.items || []), ...unlisted.filter(id => asked[id]).map(id => ({ id, name: asked[id].name }))]
  const held = stored.filter(id => !gone.includes(id))
  const chosen = (picked ?? held).filter(id => !gone.includes(id))
  // Compared with all the stored ids: a save drops a deleted context, so that alone is a change.
  const changed = chosen.length !== stored.length || chosen.some(id => !stored.includes(id))

  useEffect(() => {
    if (!unchecked) return undefined
    const controller = new AbortController()
    Promise.all(unchecked.split(',').map(id => apiGet(`/contexts/${id}`, { signal: controller.signal })
      .then(context => [id, context], err => {
        if (err.status !== 404) throw err
        return [id, null]
      })))
      .then(found => setAsked(prev => ({ ...prev, ...Object.fromEntries(found) })))
      .catch(failed)
    return () => controller.abort()
  }, [unchecked])

  const pick = (id, on) => setPicked(on ? [...chosen, id] : chosen.filter(item => item !== id))
  const choose = name => {
    setGroup(name)
    setPicked(null)
  }
  const save = () => {
    if (ids) return onSave('contexts', { ids, context_ids: chosen })
    // The route that replaces the contexts of one question is not one of the review routes.
    if (row) return onSave(`questions/${row.id}/contexts`, { context_ids: chosen }, apiPut, '')
    return onSave('group-contexts', { group, context_ids: chosen })
  }

  return (
    <ReviewDialog
      title={ids ? 'Add contexts' : `${row ? 'Question' : 'Group'} contexts`} error={error || list.error}
      saveDisabled={blocked || !changed || Boolean(unchecked)} onSave={save} onClose={onClose}
    >
      {byGroup && (
        <Field id="review-context-group" label="Group">
          <TextField id="review-context-group" select SelectProps={{ native: true }} size="small" fullWidth value={group} onChange={event => choose(event.target.value)}>
            {groups.map(name => <option key={name} value={name}>{name}</option>)}
          </TextField>
        </Field>
      )}
      {stored.length > 0 && (
        <Typography variant="body2">
          This {owner} has {stored.length === 1 ? '1 context' : `${stored.length} contexts`}. Saving replaces them. Choose none to remove them.
        </Typography>
      )}
      {gone.length > 0 && (
        <Typography variant="body2">
          {gone.length === 1 ? `1 context of this ${owner} was deleted. Saving drops it.` : `${gone.length} contexts of this ${owner} were deleted. Saving drops them.`}
        </Typography>
      )}
      {(!list.items || unchecked) && !list.error && <Typography role="status" color="text.secondary">Loading contexts</Typography>}
      {list.items?.length === 0 && <Typography color="text.secondary">No contexts yet. Add them on the Contexts page.</Typography>}
      <Box sx={{ display: 'flex', flexDirection: 'column' }}>
        {entries.map(item => (
          <FormControlLabel
            key={item.id} label={item.name}
            control={(
              <Checkbox
                size="small" checked={chosen.includes(item.id)} disabled={!chosen.includes(item.id) && chosen.length >= CONTEXTS_MAX}
                onChange={event => pick(item.id, event.target.checked)}
              />
            )}
          />
        ))}
      </Box>
      {list.items && list.total > list.items.length && (
        <Typography variant="caption" color="text.secondary">Showing the {list.items.length} last updated of {list.total} contexts.</Typography>
      )}
    </ReviewDialog>
  )
}

function ReviewRow({ row, readOnly, blocked, selected, onSelect, onOpen }) {
  const number = numberOf(row)
  const contexts = row.context_version_ids?.length || 0
  return (
    <TableRow hover selected={selected}>
      {!readOnly && (
        <TableCell padding="checkbox">
          <Checkbox
            size="small" checked={selected} onChange={event => onSelect(row.id, event.target.checked)}
            inputProps={{ 'aria-label': `Select question ${number}` }}
          />
        </TableCell>
      )}
      <TableCell sx={{ fontWeight: 600, whiteSpace: 'nowrap' }}>
        {number}
        {row.number_generated && <Typography variant="caption" color="text.secondary" sx={{ display: 'block' }}>Generated</Typography>}
      </TableCell>
      <TableCell>
        <Typography variant="body2" sx={{ whiteSpace: 'pre-line' }}>{row.text_original}</Typography>
        {row.text_english && row.text_english !== row.text_original && (
          <Typography variant="caption" color="text.secondary" sx={{ display: 'block' }}>{row.text_english}</Typography>
        )}
        {row.note && <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 0.5 }}>{row.note}</Typography>}
        <Box sx={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 1, mt: 0.5 }}>
          {row.duplicate_of_id != null && <ToneChip label="Possible duplicate" tone="orange" />}
          {row.excluded_by_user && <StatusChip status="excluded" />}
          {contexts > 0 && <Typography variant="caption" color="text.secondary">{contexts === 1 ? '1 context' : `${contexts} contexts`}</Typography>}
        </Box>
      </TableCell>
      <TableCell>{row.group || DASH}</TableCell>
      <TableCell>{row.file_context || DASH}</TableCell>
      <TableCell>{sourcePlace(row.location) || DASH}</TableCell>
      {!readOnly && (
        <TableCell>
          {ROW_ACTIONS.map(([kind, label, name]) => (
            <Button key={kind} size="small" aria-label={name(number)} disabled={blocked} onClick={() => onOpen({ kind, row })}>{label}</Button>
          ))}
        </TableCell>
      )}
    </TableRow>
  )
}

// The extracted questions of a run before they are confirmed. `version` changes when the rows must be read again.
// `onBusy` gets true when a write starts and false when it ends, so the page can hold back what must come after it.
// `heldUntil` is a ref with the time, on the browser clock, when the lock of the last successful renewal runs out.
// `onExpired` renews that lock when a write finds that the time has passed.
// `summaryRead` is true when `groups`, `files` and `groupContexts` come from a read that is still current.
// `onUnread` gets true while the rows are being read and after a read that failed, and false when they are current.
export default function ReviewTable({
  runId, readOnly, heldUntil, summaryRead, groups = [], files = [], groupContexts = {}, version, onChanged, onRefused,
  onExpired, onBusy, onUnread,
}) {
  const [query, setQuery] = useState(NO_QUERY)
  const [search, setSearch] = useState('')
  const [page, setPage] = useState({ items: [], total: 0 })
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState(null)
  const [picked, setPicked] = useState([])
  const [dialog, setDialog] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)

  useEffect(() => {
    const timer = setTimeout(() => {
      const q = search.trim()
      // A new search drops the ticks like a filter, so a row that it hid does not come back ticked.
      if (q !== query.q) show({ q })
    }, DEBOUNCE_MS)
    return () => clearTimeout(timer)
  }, [search])

  // A dialog that was open while the page had no lock can hold values from before the changes of another editor,
  // so it never saves again: the user opens it again.
  useEffect(() => {
    if (readOnly) setDialog(prev => prev && { ...prev, stale: true })
  }, [readOnly])

  useEffect(() => {
    const controller = new AbortController()
    const { offset, group, file, duplicates, excluded, q } = query
    const params = new URLSearchParams({ limit: PAGE_SIZE, offset })
    if (group) params.set('group', group)
    if (file) params.set('file', file)
    if (duplicates) params.set('duplicates', '1')
    if (excluded) params.set('excluded', '1')
    if (q) params.set('q', q)
    setLoading(true)
    apiGet(`/runs/${runId}/review/questions?${params}`, { signal: controller.signal })
      .then(data => {
        // A delete or a merge can leave this page past the end of the list.
        const last = clampPage(offset / PAGE_SIZE, data.total, PAGE_SIZE) * PAGE_SIZE
        if (last < offset) {
          setQuery(prev => ({ ...prev, offset: last }))
          return
        }
        setPage(data)
        setLoadError(null)
        setLoading(false)
      })
      .catch(err => {
        if (err.name === 'AbortError') return
        setLoadError(err.isAccessDenied ? ACCESS_DENIED_MESSAGE : 'Could not load the questions. Try again in a moment.')
        setLoading(false)
      })
    return () => controller.abort()
  }, [runId, query, version])

  // Only rows on screen count as selected, so no action reaches a row the user cannot see.
  const rows = page.items.filter(row => picked.includes(row.id))
  const ids = rows.map(row => row.id)
  const mergeable = canMerge(rows)
  const filtered = Boolean(query.group || query.file || query.duplicates || query.excluded || query.q)
  // No dialog opens and no bulk action runs while the rows are being read, or after a read that failed: the user
  // would act on old rows, and a dialog from an old row could save old values over newer ones.
  const unread = loading || Boolean(loadError)
  useEffect(() => { onUnread(unread) }, [unread])

  const show = change => {
    setQuery(prev => ({ ...prev, offset: 0, ...change }))
    setPicked([])
  }
  const select = (id, on) => setPicked(prev => (on ? [...prev, id] : prev.filter(item => item !== id)))
  const openDialog = next => {
    setError(null)
    setDialog(next)
  }

  // A refused write keeps the dialog open. The rows are read again after every write that was sent. No write is sent
  // once the lock has run out: a dialog is marked as outdated, a write without a dialog says that nothing changed, and
  // the lock is renewed at once, so that the user can try again without waiting for the next renewal of the page.
  // `section` is the part of the run routes in front of `path`.
  async function save(path, body, method = apiPost, section = 'review/') {
    // Checked at the time of the write: after a sleep it can come before any renewal, or after a late answer to a
    // renewal that was sent before the sleep.
    if (Date.now() > heldUntil.current) {
      if (dialog) setDialog({ ...dialog, stale: true })
      else setError('The edit lock was too old, so nothing was changed. Check the list and try again.')
      onExpired()
      return
    }
    setBusy(true)
    onBusy(true)
    setError(null)
    try {
      await method(`/runs/${runId}/${section}${path}`, body)
      setDialog(null)
      setPicked([])
    } catch (err) {
      setError(err.message)
      onRefused(err)
    }
    setBusy(false)
    onBusy(false)
    onChanged()
  }

  const lost = dialog?.stale && 'The edit lock was lost while this dialog was open. Close it and open it again to save.'
  // While the lock is gone, the refusal of a write says more than the note about the lost lock.
  const frame = {
    blocked: readOnly || busy || Boolean(dialog?.stale), error: (readOnly && error) || lost || error,
    onSave: save, onClose: () => openDialog(null),
  }

  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
      <Box sx={{ display: 'flex', gap: 1.5, flexWrap: 'wrap', alignItems: 'flex-end' }}>
        {[['group', 'Group', 'All groups', groups], ['file', 'File', 'All files', files]].map(([key, label, any, names]) => (
          <Field key={key} id={`review-${key}`} label={label} sx={{ width: 190 }}>
            <TextField
              id={`review-${key}`} select SelectProps={{ native: true }} size="small" fullWidth
              value={query[key]} onChange={event => show({ [key]: event.target.value })}
            >
              <option value="">{any}</option>
              {/* A chosen value stays listed after its last row is gone, so the filter can be seen and cleared. */}
              {(!query[key] || names.includes(query[key]) ? names : [query[key], ...names]).map(name => <option key={name} value={name}>{name}</option>)}
            </TextField>
          </Field>
        ))}
        <Field id="review-search" label="Search" sx={{ width: 240 }}>
          <TextField
            id="review-search" type="search" size="small" fullWidth placeholder="Search questions and numbers"
            value={search} onChange={event => setSearch(event.target.value)} inputProps={{ maxLength: SEARCH_MAX }}
          />
        </Field>
        <FormControlLabel
          label="Possible duplicates"
          control={<Checkbox size="small" checked={query.duplicates} onChange={event => show({ duplicates: event.target.checked })} />}
        />
        <FormControlLabel
          label="Excluded only"
          control={<Checkbox size="small" checked={query.excluded} onChange={event => show({ excluded: event.target.checked })} />}
        />
      </Box>
      {!readOnly && (
        <Box sx={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 1 }}>
          <Typography variant="body2" aria-live="polite">{rows.length} selected</Typography>
          {BULK_ACTIONS.map(([path, label]) => (
            <Button
              key={path} variant="outlined" size="small" disabled={busy || unread || rows.length === 0}
              onClick={() => (path === 'delete' ? openDialog({ kind: path, ids }) : save(path, { ids }))}
            >
              {label}
            </Button>
          ))}
          <Button variant="outlined" size="small" disabled={busy || unread || !mergeable} onClick={() => openDialog({ kind: 'merge', ids })}>Merge</Button>
          <Button variant="outlined" size="small" disabled={busy || unread || rows.length === 0} onClick={() => openDialog({ kind: 'rowContexts', ids })}>Add contexts</Button>
          {/* The ticks of this dialog come from the summary, so it waits for that read too. */}
          <Button variant="outlined" size="small" disabled={busy || unread || !summaryRead || groups.length === 0} onClick={() => openDialog({ kind: 'groupContexts' })}>Group contexts</Button>
          {rows.length > 1 && !mergeable && (
            <Typography variant="caption" color="text.secondary">Merge needs rows of one file and sheet (Word: one group).</Typography>
          )}
        </Box>
      )}
      {error && !dialog && <Alert severity="error" variant="outlined" onClose={() => setError(null)}>{error}</Alert>}
      {loadError && (
        <Alert
          severity="error" variant="outlined"
          // A new query object reads the same page again.
          action={<Button color="inherit" size="small" disabled={loading} onClick={() => setQuery(prev => ({ ...prev }))}>Retry</Button>}
        >
          {loadError}
        </Alert>
      )}
      {!loadError && !loading && page.items.length === 0 && (
        <Typography color="text.secondary">{filtered ? 'No questions match these filters.' : 'No questions in this run.'}</Typography>
      )}
      {page.items.length > 0 && (
        <Paper variant="outlined">
          <TableContainer aria-busy={loading}>
            <Table sx={{ '& .MuiTableBody-root .MuiTableCell-root': { wordBreak: 'break-word' } }}>
              <caption style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)' }}>Questions to review</caption>
              <TableHead>
                <TableRow>
                  {!readOnly && (
                    <TableCell padding="checkbox">
                      <Checkbox
                        size="small" checked={rows.length === page.items.length} indeterminate={rows.length > 0 && rows.length < page.items.length}
                        onChange={event => setPicked(event.target.checked ? page.items.map(row => row.id) : [])}
                        inputProps={{ 'aria-label': 'Select all questions on this page' }}
                      />
                    </TableCell>
                  )}
                  {COLUMNS.map(({ label, ...size }) => <TableCell key={label} component="th" scope="col" sx={size}>{label}</TableCell>)}
                  {!readOnly && <TableCell component="th" scope="col">Actions</TableCell>}
                </TableRow>
              </TableHead>
              <TableBody>
                {page.items.map(row => (
                  <ReviewRow
                    key={row.id} row={row} readOnly={readOnly} blocked={busy || unread} selected={picked.includes(row.id)}
                    onSelect={select} onOpen={openDialog}
                  />
                ))}
              </TableBody>
            </Table>
          </TableContainer>
          <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 2, px: 2, py: 1.5, borderTop: 1, borderColor: 'divider' }}>
            <Typography variant="caption" color="text.secondary" aria-live="polite">
              {query.offset + 1}–{Math.min(query.offset + PAGE_SIZE, page.total)} of {page.total}
            </Typography>
            <Box sx={{ display: 'flex', gap: 1 }}>
              <Button variant="outlined" size="small" disabled={query.offset === 0} onClick={() => show({ offset: Math.max(0, query.offset - PAGE_SIZE) })}>Previous</Button>
              <Button variant="outlined" size="small" disabled={query.offset + PAGE_SIZE >= page.total} onClick={() => show({ offset: query.offset + PAGE_SIZE })}>Next</Button>
            </Box>
          </Box>
        </Paper>
      )}
      {dialog?.kind === 'delete' || dialog?.kind === 'merge' ? (
        // A delete or a merge cannot be undone, so each is sent only from here.
        <ReviewDialog
          title={dialog.kind === 'delete' ? 'Delete questions' : 'Merge questions'} error={frame.error}
          saveLabel={dialog.kind === 'delete' ? 'Confirm delete' : 'Confirm merge'} saveDisabled={frame.blocked}
          onSave={() => save(dialog.kind, { ids: dialog.ids })} onClose={frame.onClose}
        >
          <Typography>
            {dialog.kind === 'delete'
              ? `${dialog.ids.length === 1 ? '1 question' : `${dialog.ids.length} questions`} will be deleted.`
              : `${dialog.ids.length} rows will be merged into one question.`}
          </Typography>
        </ReviewDialog>
      ) : dialog && (dialog.kind in TITLES
        ? <QuestionDialog key={`${dialog.kind}:${dialog.row.id}`} kind={dialog.kind} row={dialog.row} {...frame} />
        : <ContextsDialog ids={dialog.ids} row={dialog.row} groups={groups} groupContexts={groupContexts} {...frame} />)}
    </Box>
  )
}
