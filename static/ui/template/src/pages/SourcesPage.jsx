import { useCallback, useEffect, useState } from 'react'
import {
  Alert, Box, Button, CircularProgress, Link, Paper, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, Typography,
} from '@mui/material'
import AddIcon from '@mui/icons-material/Add'
import AddSourceCard from '../components/AddSourceCard.jsx'
import DeleteNotice from '../components/DeleteNotice.jsx'
import PageHeader from '../components/PageHeader.jsx'
import SourceDetail from '../components/SourceDetail.jsx'
import { ToneChip } from '../components/StatusChip.jsx'
import { ACCESS_DENIED_MESSAGE, apiDelete, apiGet, apiPost } from '../lib/api.js'
import { formatDate, formatLabel } from '../lib/format.js'
import { syncPayload } from '../lib/oauthTokens.js'
import { deleteSourcePath, deleteWarningText } from '../lib/sourceDelete.js'
import { isSyncStillRunning } from '../lib/syncState.js'

const DESCRIPTION = 'Where answers come from. Shared by every config in this project.'
const POLL_MS = 5000
const SR_ONLY = { position: 'absolute', width: '1px', height: '1px', overflow: 'hidden', clip: 'rect(0 0 0 0)', whiteSpace: 'nowrap' }
const TYPES = {
  uploaded_files: 'Uploaded files', sharepoint: 'SharePoint', confluence: 'Confluence', jira: 'Jira', other_toolkit: 'Existing toolkit',
}

// The status line says if the index is usable; the syncing flag says if a sync runs now.
// The backend ignores an expired lock, so a dead sync does not read as running.
const isSyncing = source => source.syncing === true
const LINE_CHIPS = {
  ok: { label: 'OK', tone: 'green' },
  needs_sync: { label: 'Needs sync', tone: 'orange' },
  error: { label: 'Error', tone: 'red' },
}

function SourceStatus({ source, requesting }) {
  const line = LINE_CHIPS[source.status_line] || { label: 'Unknown', tone: 'neutral' }
  return (
    <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.75, flexWrap: 'wrap' }}>
      <ToneChip label={line.label} tone={line.tone} />
      {(requesting || isSyncing(source)) && <ToneChip label="Sync running" tone="blue" spin />}
    </Box>
  )
}

export default function SourcesPage({ me }) {
  const [state, setState] = useState({ status: 'loading', items: [], error: null })
  const [selectedId, setSelectedId] = useState(null)
  const [adding, setAdding] = useState(false)
  const [actionError, setActionError] = useState(null)
  const [refusal, setRefusal] = useState(null)
  // Sources whose sync request is still open: the row reads "Sync running" before the list shows the flag.
  const [posting, setPosting] = useState(() => new Set())

  const load = useCallback(signal => apiGet('/sources', { signal })
    .then(data => setState({ status: 'ready', items: data.items || [], error: null }))
    .catch(error => {
      if (error.name === 'AbortError') return
      // A failed poll keeps the table on screen.
      setState(prev => (prev.status === 'ready' ? prev : {
        status: 'error', items: [],
        error: error.isAccessDenied ? ACCESS_DENIED_MESSAGE : 'Could not load sources. Try again in a moment.',
      }))
    }), [])

  useEffect(() => {
    const controller = new AbortController()
    load(controller.signal)
    return () => controller.abort()
  }, [load])

  const indexing = state.items.some(isSyncing)
  useEffect(() => {
    if (!indexing) return undefined
    const controller = new AbortController()
    const timer = setInterval(() => load(controller.signal), POLL_MS)
    return () => { clearInterval(timer); controller.abort() }
  }, [indexing, load])

  async function sync(id) {
    setActionError(null)
    setPosting(prev => new Set(prev).add(id))
    try {
      await apiPost(`/sources/${id}/sync`, await syncPayload(state.items.find(source => source.id === id)))
    } catch (error) {
      if (!isSyncStillRunning(error)) setActionError(error.message)
    }
    setPosting(prev => { const next = new Set(prev); next.delete(id); return next })
    load()
  }

  // The first call asks; a 409 that lists configs opens the warning. The confirm sends the ids the warning showed,
  // so a config added after that is refused again with the new list.
  async function remove(source, confirmed) {
    setActionError(null)
    try {
      await apiDelete(deleteSourcePath(source.id, confirmed ? source.configs : null))
      setRefusal(null)
      if (selectedId === source.id) setSelectedId(null)
    } catch (error) {
      if (error.status === 409 && error.body?.configs) setRefusal({ id: source.id, name: source.name, configs: error.body.configs })
      else {
        setRefusal(null)
        setActionError(error.message)
      }
    }
    load()
  }

  function created(source) {
    setAdding(false)
    setSelectedId(source.id)
    load()
  }

  const selected = state.items.find(source => source.id === selectedId)

  return (
    <Box component="section" aria-labelledby="sources-h">
      <PageHeader
        id="sources-h" title="Sources" description={DESCRIPTION}
        action={me.can_edit && !adding ? <Button variant="contained" startIcon={<AddIcon />} onClick={() => setAdding(true)}>Add source</Button> : null}
      />
      {adding && <AddSourceCard onCreated={created} onCancel={() => setAdding(false)} />}
      {actionError && <Alert severity="error" variant="outlined" onClose={() => setActionError(null)} sx={{ mb: 2 }}>{actionError}</Alert>}
      {refusal && (
        <DeleteNotice
          title="Delete source?"
          text={deleteWarningText(refusal)}
          onConfirm={() => remove(refusal, true)} onCancel={() => setRefusal(null)}
        />
      )}
      {state.status === 'loading' && (
        <Box role="status" sx={{ display: 'flex', alignItems: 'center', gap: 1.5, color: 'text.secondary' }}>
          <CircularProgress size={16} aria-hidden /> Loading sources
        </Box>
      )}
      {state.status === 'error' && <Alert severity="error" variant="outlined">{state.error}</Alert>}
      {state.status === 'ready' && state.items.length === 0 && (
        <Paper variant="outlined" sx={{ px: 4, py: 6 }}>
          <Typography component="h2" variant="h2">No sources yet</Typography>
          <Typography color="text.secondary" sx={{ mt: 1 }}>
            {me.can_edit ? 'Add a source: upload documents, connect SharePoint, Confluence or Jira, or use an existing toolkit.' : 'An editor needs to add a source first.'}
          </Typography>
        </Paper>
      )}
      {state.status === 'ready' && state.items.length > 0 && (
        <Paper variant="outlined">
          <TableContainer>
            <Table>
              <caption style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)' }}>Sources</caption>
              <TableHead>
                <TableRow>
                  {['Name', 'Type', 'Role', 'Last sync', 'Items', 'Status'].map(h => <TableCell key={h} component="th" scope="col">{h}</TableCell>)}
                  {me.can_edit && <TableCell component="th" scope="col" align="right"><Box component="span" sx={SR_ONLY}>Actions</Box></TableCell>}
                </TableRow>
              </TableHead>
              <TableBody>
                {state.items.map(source => {
                  const open = source.id === selectedId
                  return (
                    <TableRow key={source.id} hover selected={open} onClick={() => setSelectedId(open ? null : source.id)} sx={{ cursor: 'pointer' }}>
                      <TableCell sx={{ fontWeight: 600 }}>
                        <Link component="button" type="button" underline="hover" aria-expanded={open} sx={{ font: 'inherit', fontWeight: 600, textAlign: 'left' }}>
                          {source.name}
                        </Link>
                      </TableCell>
                      <TableCell>{TYPES[source.type] || formatLabel(source.type)}</TableCell>
                      <TableCell>{formatLabel(source.role)}</TableCell>
                      <TableCell sx={{ whiteSpace: 'nowrap' }}>{formatDate(source.last_sync_at)}</TableCell>
                      <TableCell>{source.item_count ?? 0}</TableCell>
                      <TableCell><SourceStatus source={source} requesting={posting.has(source.id)} /></TableCell>
                      {me.can_edit && (
                        <TableCell align="right" sx={{ whiteSpace: 'nowrap' }}>
                          {source.type === 'uploaded_files' && (
                            <Button size="small" variant="text" onClick={event => { event.stopPropagation(); setSelectedId(source.id) }}>
                              Upload files
                            </Button>
                          )}
                          <Button size="small" variant="text" disabled={isSyncing(source) || posting.has(source.id)} onClick={event => { event.stopPropagation(); void sync(source.id) }}>
                            Sync now
                          </Button>
                          {me.is_admin && (
                            <Button size="small" variant="text" color="error" disabled={isSyncing(source) || posting.has(source.id)} onClick={event => { event.stopPropagation(); void remove(source, false) }}>
                              Delete
                            </Button>
                          )}
                        </TableCell>
                      )}
                    </TableRow>
                  )
                })}
              </TableBody>
            </Table>
          </TableContainer>
        </Paper>
      )}
      {selected && (
        <SourceDetail
          key={selected.id} source={selected} canEdit={me.can_edit}
          onSync={sync} onChanged={load} onClose={() => setSelectedId(null)}
        />
      )}
    </Box>
  )
}
