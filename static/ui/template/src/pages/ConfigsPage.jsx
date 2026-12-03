import { useCallback, useEffect, useState } from 'react'
import {
  Alert, Box, Button, CircularProgress, Link, Paper, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, Typography,
} from '@mui/material'
import AddIcon from '@mui/icons-material/Add'
import ConfigEditor from '../components/ConfigEditor.jsx'
import PageHeader from '../components/PageHeader.jsx'
import { ACCESS_DENIED_MESSAGE, apiGet, apiPost } from '../lib/api.js'
import { configActions } from '../lib/configs.js'
import { formatDate } from '../lib/format.js'

const DESCRIPTION = 'A config says which sources to search, what to leave out and how to answer. Each save creates a new version.'
const SR_ONLY = { position: 'absolute', width: '1px', height: '1px', overflow: 'hidden', clip: 'rect(0 0 0 0)', whiteSpace: 'nowrap' }
const LIST_LIMIT = 'limit=200'

const loadError = (error, text) => (error.isAccessDenied ? ACCESS_DENIED_MESSAGE : error.status === 404 ? 'This config does not exist.' : text)

function Loading({ text }) {
  return (
    <Box role="status" sx={{ display: 'flex', alignItems: 'center', gap: 1.5, color: 'text.secondary' }}>
      <CircularProgress size={16} aria-hidden /> {text}
    </Box>
  )
}

// Copies a config and opens the copy. The error stays on the page that asked.
async function copyConfig(id, setError) {
  setError(null)
  try {
    const copy = await apiPost(`/configs/${id}/copy`, {})
    window.location.hash = `configs/${copy.id}`
  } catch (error) {
    setError(error.message)
  }
}

function ConfigList({ me }) {
  const [state, setState] = useState({ status: 'loading', items: [], error: null })
  const [actionError, setActionError] = useState(null)
  const actions = configActions(me)

  useEffect(() => {
    const controller = new AbortController()
    apiGet(`/configs?${LIST_LIMIT}`, { signal: controller.signal })
      .then(data => setState({ status: 'ready', items: data.items || [], error: null }))
      .catch(error => {
        if (error.name === 'AbortError') return
        setState({ status: 'error', items: [], error: loadError(error, 'Could not load configs. Try again in a moment.') })
      })
    return () => controller.abort()
  }, [])

  return (
    <Box component="section" aria-labelledby="configs-h">
      <PageHeader
        id="configs-h" title="Configs" description={DESCRIPTION}
        action={actions.save ? <Button variant="contained" startIcon={<AddIcon />} component="a" href="#configs/new">New config</Button> : null}
      />
      {actionError && <Alert severity="error" variant="outlined" onClose={() => setActionError(null)} sx={{ mb: 2 }}>{actionError}</Alert>}
      {state.status === 'loading' && <Loading text="Loading configs" />}
      {state.status === 'error' && <Alert severity="error" variant="outlined">{state.error}</Alert>}
      {state.status === 'ready' && state.items.length === 0 && (
        <Paper variant="outlined" sx={{ px: 4, py: 6 }}>
          <Typography component="h2" variant="h2">No configs yet</Typography>
          <Typography color="text.secondary" sx={{ mt: 1 }}>
            {actions.save ? 'Create a config to keep your sources, exclusions and guidance together, then start runs from it.' : 'An editor needs to create a config first.'}
          </Typography>
        </Paper>
      )}
      {state.status === 'ready' && state.items.length > 0 && (
        <Paper variant="outlined">
          <TableContainer>
            <Table>
              <caption style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)' }}>Configs</caption>
              <TableHead>
                <TableRow>
                  {['Name', 'Version', 'Updated'].map(h => <TableCell key={h} component="th" scope="col">{h}</TableCell>)}
                  <TableCell component="th" scope="col" align="right"><Box component="span" sx={SR_ONLY}>Actions</Box></TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {state.items.map(config => (
                  <TableRow key={config.id} hover>
                    <TableCell sx={{ fontWeight: 600 }}>
                      <Link href={`#configs/${config.id}`}>{config.name}</Link>
                      {config.description && <Typography variant="caption" color="text.secondary" sx={{ display: 'block', fontWeight: 400 }}>{config.description}</Typography>}
                    </TableCell>
                    <TableCell>{config.current_version === 0 ? 'No version yet' : `v${config.current_version}`}</TableCell>
                    <TableCell sx={{ whiteSpace: 'nowrap' }}>{formatDate(config.updated_at)}</TableCell>
                    <TableCell align="right" sx={{ whiteSpace: 'nowrap' }}>
                      <Button size="small" variant="text" component="a" href={`#configs/${config.id}`}>{actions.save ? 'Edit' : 'View'}</Button>
                      {actions.copy && <Button size="small" variant="text" onClick={() => copyConfig(config.id, setActionError)}>Copy</Button>}
                      {actions.startRun && <Button size="small" variant="text" component="a" href={`#runs/new?config=${config.id}`}>Start a run</Button>}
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

// One config, or the form for a new one (`id` is null).
function ConfigScreen({ me, id }) {
  const [state, setState] = useState({ status: 'loading', config: null, defaults: null, sources: [], contexts: [], error: null })
  const [actionError, setActionError] = useState(null)
  const actions = configActions(me)

  const load = useCallback(signal => Promise.all([
    id ? apiGet(`/configs/${id}`, { signal }) : Promise.resolve(null),
    apiGet('/configs/defaults', { signal }),
    apiGet(`/sources?${LIST_LIMIT}`, { signal }),
    apiGet(`/contexts?${LIST_LIMIT}`, { signal }),
  ])
    .then(([config, defaults, sources, contexts]) => setState({
      status: 'ready', config, defaults, sources: sources.items || [], contexts: contexts.items || [], error: null,
    }))
    .catch(error => {
      if (error.name === 'AbortError') return
      setState(prev => ({ ...prev, status: 'error', error: loadError(error, 'Could not load the config. Try again in a moment.') }))
    }), [id])

  useEffect(() => {
    const controller = new AbortController()
    load(controller.signal)
    return () => controller.abort()
  }, [load])

  const reload = () => {
    setState(prev => ({ ...prev, status: 'loading' }))
    load()
  }
  const { config } = state
  // A saved config stays on the page with the new version; a new one opens at its own address.
  const saved = detail => {
    if (id) setState(prev => ({ ...prev, config: detail, status: 'ready' }))
    else window.location.hash = `configs/${detail.id}`
  }

  return (
    <Box component="section" aria-labelledby="config-h">
      <PageHeader
        id="config-h" title={config ? config.name : 'New config'}
        description={config ? `Version ${config.current_version || 'none yet'} · updated ${formatDate(config.updated_at)}` : DESCRIPTION}
        action={config ? (
          <Box sx={{ display: 'flex', gap: 1, flexWrap: 'wrap' }}>
            {config.current_version > 0 && <Button variant="outlined" component="a" href={`#configs/${config.id}/versions/${config.current_version}`}>Versions</Button>}
            {actions.copy && <Button variant="outlined" onClick={() => copyConfig(config.id, setActionError)}>Copy</Button>}
            {actions.startRun && <Button variant="contained" component="a" href={`#runs/new?config=${config.id}`}>Start a run</Button>}
          </Box>
        ) : null}
      />
      <Link href="#configs" sx={{ display: 'inline-block', mb: 2 }}>All configs</Link>
      {actionError && <Alert severity="error" variant="outlined" onClose={() => setActionError(null)} sx={{ mb: 2 }}>{actionError}</Alert>}
      {state.status === 'loading' && <Loading text="Loading config" />}
      {state.status === 'error' && <Alert severity="error" variant="outlined">{state.error}</Alert>}
      {state.status === 'ready' && !actions.save && !config && <Alert severity="info" variant="outlined">You have view access only. Ask an editor to create a config.</Alert>}
      {state.status === 'ready' && (config || actions.save) && (
        <ConfigEditor
          key={config ? `${config.id}-${config.current_version}` : 'new'} config={config} defaults={state.defaults}
          sources={state.sources} contexts={state.contexts} canEdit={actions.save} onSaved={saved} onConflict={reload}
        />
      )}
    </Box>
  )
}

export default function ConfigsPage({ me, view, id }) {
  if (view === 'new') return <ConfigScreen key="new" me={me} id={null} />
  if (view === 'config') return <ConfigScreen key={id} me={me} id={id} />
  return <ConfigList me={me} />
}
