import { useCallback, useEffect, useState } from 'react'
import {
  Alert, Box, Button, CircularProgress, Dialog, DialogActions, DialogContent, DialogContentText, DialogTitle, Paper,
  Table, TableBody, TableCell, TableContainer, TableHead, TableRow, TextField, Typography,
} from '@mui/material'
import AddIcon from '@mui/icons-material/Add'
import Field from '../components/Field.jsx'
import PageHeader from '../components/PageHeader.jsx'
import { ACCESS_DENIED_MESSAGE, apiDelete, apiGet, apiPost, apiPut } from '../lib/api.js'
import { formatDate } from '../lib/format.js'

const DESCRIPTION = 'Short background notes that help the app understand your questions. Shared by every config in this project.'
// Same limit as the backend: a context text is at most 20,000 characters.
const TEXT_MAX = 20000
const SR_ONLY = { position: 'absolute', width: '1px', height: '1px', overflow: 'hidden', clip: 'rect(0 0 0 0)', whiteSpace: 'nowrap' }

const toTags = value => value.split(',').map(tag => tag.trim()).filter(Boolean)

// A blank form for a new context, or the stored values of the one being edited. A viewer gets the same form with read-only fields and no Save.
function ContextForm({ context, readOnly = false, onSaved, onCancel }) {
  const [name, setName] = useState(context?.name || '')
  const [description, setDescription] = useState(context?.description || '')
  const [tags, setTags] = useState((context?.tags || []).join(', '))
  const [text, setText] = useState(context?.text || '')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)

  async function save(event) {
    event.preventDefault()
    setBusy(true)
    setError(null)
    const body = { name: name.trim(), description: description.trim() || null, tags: toTags(tags), text }
    try {
      const saved = context ? await apiPut(`/contexts/${context.id}`, body) : await apiPost('/contexts', body)
      onSaved(saved)
    } catch (caught) {
      setError(caught.message)
      setBusy(false)
    }
  }

  return (
    <Paper variant="outlined" component="form" onSubmit={save} aria-label={readOnly ? 'View context' : context ? 'Edit context' : 'New context'} sx={{ p: 3, mb: 3, display: 'grid', gap: 2 }}>
      <Typography component="h2" variant="h2">{readOnly ? context.name : context ? `Edit ${context.name}` : 'New context'}</Typography>
      {error && <Alert severity="error" variant="outlined">{error}</Alert>}
      <Field id="context-name" label="Name">
        <TextField id="context-name" fullWidth required value={name} onChange={event => setName(event.target.value)} inputProps={{ maxLength: 255 }} InputProps={{ readOnly }} />
      </Field>
      <Field id="context-description" label="Description">
        <TextField id="context-description" fullWidth value={description} onChange={event => setDescription(event.target.value)} inputProps={{ maxLength: 2000 }} InputProps={{ readOnly }} />
      </Field>
      <Field id="context-tags" label="Tags, separated by commas">
        <TextField id="context-tags" fullWidth value={tags} onChange={event => setTags(event.target.value)} InputProps={{ readOnly }} />
      </Field>
      <Field id="context-text" label="Text">
        <TextField
          id="context-text" multiline minRows={6} fullWidth required value={text} onChange={event => setText(event.target.value)}
          inputProps={{ maxLength: TEXT_MAX }} InputProps={{ readOnly }}
          helperText={readOnly
            ? `${text.length.toLocaleString('en-US')} characters. Version ${context.version}.`
            : `${text.length.toLocaleString('en-US')} of ${TEXT_MAX.toLocaleString('en-US')} characters. A text change saves a new version; runs already started keep the old text.`}
          sx={{ '& .MuiOutlinedInput-root': { height: 'auto', alignItems: 'flex-start' } }}
        />
      </Field>
      <Box sx={{ display: 'flex', gap: 1.5 }}>
        {!readOnly && <Button type="submit" variant="contained" disabled={busy || !name.trim() || !text.trim()}>{busy ? 'Saving' : 'Save'}</Button>}
        <Button type="button" variant="text" disabled={busy} onClick={onCancel}>{readOnly ? 'Close' : 'Cancel'}</Button>
      </Box>
    </Paper>
  )
}

// Shown when the delete was refused because configs use the context; an admin can confirm.
// Focus starts on Keep, so a stray Enter keeps the context.
function DeleteNotice({ refusal, onConfirm, onCancel }) {
  return (
    <Dialog open onClose={onCancel} aria-labelledby="delete-context-title" aria-describedby="delete-context-body">
      <DialogTitle id="delete-context-title">Delete context?</DialogTitle>
      <DialogContent>
        <DialogContentText id="delete-context-body">
          {refusal.name} is used by {refusal.configs.map(config => config.name).join(', ')}. Those configs keep the name of the deleted context, and a run that starts with it is refused until the config is fixed.
        </DialogContentText>
      </DialogContent>
      <DialogActions>
        <Button color="error" onClick={onConfirm}>Delete anyway</Button>
        <Button autoFocus onClick={onCancel}>Keep</Button>
      </DialogActions>
    </Dialog>
  )
}

export default function ContextsPage({ me }) {
  const [state, setState] = useState({ status: 'loading', items: [], error: null })
  const [editing, setEditing] = useState(null)       // null, 'new' or a context
  const [actionError, setActionError] = useState(null)
  const [refusal, setRefusal] = useState(null)

  const load = useCallback(signal => apiGet('/contexts', { signal })
    .then(data => setState({ status: 'ready', items: data.items || [], error: null }))
    .catch(error => {
      if (error.name === 'AbortError') return
      setState({
        status: 'error', items: [],
        error: error.isAccessDenied ? ACCESS_DENIED_MESSAGE : 'Could not load contexts. Try again in a moment.',
      })
    }), [])

  useEffect(() => {
    const controller = new AbortController()
    load(controller.signal)
    return () => controller.abort()
  }, [load])

  async function edit(id) {
    setActionError(null)
    try {
      setEditing(await apiGet(`/contexts/${id}`))
    } catch (error) {
      setActionError(error.message)
    }
  }

  async function copy(id) {
    setActionError(null)
    try {
      await apiPost(`/contexts/${id}/copy`, {})
    } catch (error) {
      setActionError(error.message)
    }
    load()
  }

  async function remove(context, confirm) {
    setActionError(null)
    try {
      await apiDelete(`/contexts/${context.id}${confirm ? '?confirm=true' : ''}`)
      setRefusal(null)
    } catch (error) {
      if (error.status === 409 && error.body?.configs) setRefusal({ id: context.id, name: context.name, configs: error.body.configs })
      else setActionError(error.message)
    }
    load()
  }

  function saved() {
    setEditing(null)
    load()
  }

  return (
    <Box component="section" aria-labelledby="contexts-h">
      <PageHeader
        id="contexts-h" title="Contexts" description={DESCRIPTION}
        action={me.can_edit && !editing ? <Button variant="contained" startIcon={<AddIcon />} onClick={() => setEditing('new')}>Add context</Button> : null}
      />
      {editing && (
        <ContextForm
          key={editing === 'new' ? 'new' : editing.id} context={editing === 'new' ? null : editing} readOnly={!me.can_edit}
          onSaved={saved} onCancel={() => setEditing(null)}
        />
      )}
      {actionError && <Alert severity="error" variant="outlined" onClose={() => setActionError(null)} sx={{ mb: 2 }}>{actionError}</Alert>}
      {refusal && <DeleteNotice refusal={refusal} onConfirm={() => remove(refusal, true)} onCancel={() => setRefusal(null)} />}
      {state.status === 'loading' && (
        <Box role="status" sx={{ display: 'flex', alignItems: 'center', gap: 1.5, color: 'text.secondary' }}>
          <CircularProgress size={16} aria-hidden /> Loading contexts
        </Box>
      )}
      {state.status === 'error' && <Alert severity="error" variant="outlined">{state.error}</Alert>}
      {state.status === 'ready' && state.items.length === 0 && (
        <Paper variant="outlined" sx={{ px: 4, py: 6 }}>
          <Typography component="h2" variant="h2">No contexts yet</Typography>
          <Typography color="text.secondary" sx={{ mt: 1 }}>
            {me.can_edit ? 'Add a context, for example what your company does or what a term means.' : 'An editor needs to add a context first.'}
          </Typography>
        </Paper>
      )}
      {state.status === 'ready' && state.items.length > 0 && (
        <Paper variant="outlined">
          <TableContainer>
            <Table>
              <caption style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)' }}>Contexts</caption>
              <TableHead>
                <TableRow>
                  {['Name', 'Tags', 'Owner', 'Version', 'Updated'].map(h => <TableCell key={h} component="th" scope="col">{h}</TableCell>)}
                  <TableCell component="th" scope="col" align="right"><Box component="span" sx={SR_ONLY}>Actions</Box></TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {state.items.map(context => (
                  <TableRow key={context.id} hover>
                    <TableCell sx={{ fontWeight: 600 }}>
                      {context.name}
                      {context.description && <Typography variant="caption" color="text.secondary" sx={{ display: 'block', fontWeight: 400 }}>{context.description}</Typography>}
                    </TableCell>
                    <TableCell>{context.tags.join(', ') || '–'}</TableCell>
                    <TableCell>{context.owner_user_id == null ? '–' : `User ${context.owner_user_id}`}</TableCell>
                    <TableCell>{context.version}</TableCell>
                    <TableCell sx={{ whiteSpace: 'nowrap' }}>{formatDate(context.updated_at)}</TableCell>
                    <TableCell align="right" sx={{ whiteSpace: 'nowrap' }}>
                      {me.can_edit ? (
                        <>
                          <Button size="small" variant="text" onClick={() => edit(context.id)}>Edit</Button>
                          <Button size="small" variant="text" onClick={() => copy(context.id)}>Copy</Button>
                          {me.is_admin && <Button size="small" variant="text" color="error" onClick={() => remove(context, false)}>Delete</Button>}
                        </>
                      ) : (
                        <Button size="small" variant="text" onClick={() => edit(context.id)}>View</Button>
                      )}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        </Paper>
      )}
    </Box>
  )
}
