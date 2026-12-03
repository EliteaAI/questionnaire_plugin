import { useCallback, useEffect, useState } from 'react'
import {
  Alert, Box, Button, CircularProgress, FormControlLabel, MenuItem, Paper, Switch, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, TextField, Typography,
} from '@mui/material'
import AtlassianSourceFields, { atlassianComplete, atlassianForm, atlassianSettings, isAtlassianType } from './AtlassianSourceFields.jsx'
import DropZone from './DropZone.jsx'
import Field from './Field.jsx'
import FileTypesField from './FileTypesField.jsx'
import ToolkitIndexFields from './ToolkitIndexFields.jsx'
import { apiGet, apiPatch, apiPost, uploadToPlatform } from '../lib/api.js'
import { exclusionKey } from '../lib/configs.js'
import { formatDate, formatLabel, formatSize } from '../lib/format.js'
import { sameTypes } from '../lib/sourceFileTypes.js'
import { clampPage } from '../lib/syncState.js'

const ACCEPT = '.pdf,.docx,.txt,.md,.xlsx,.csv,.pptx,.json'
const HISTORY_ROWS = 10
const CATALOG_PAGE = 50
const SEARCH_DELAY_MS = 300
const sr = { position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)' }
const SYNCING_LINE = 'Syncing now.'
const PARTIAL_LINE = 'Partly indexed.'
const STATUS_LINES = {
  error: 'The last sync failed.',
  ok: 'Synced.',
  needs_sync: 'Not synced yet, or the settings changed. Sync now to index the source.',
}

function changes(sync) {
  return `${sync.added ?? 0} added · ${sync.changed ?? 0} changed · ${sync.removed ?? 0} removed · ${sync.unchanged ?? 0} unchanged`
}

// Name, role and the settings of the source's own type. A credential shows its title, never a secret.
function SourceSettings({ source, onSaved }) {
  const [name, setName] = useState(source.name)
  const [role, setRole] = useState(source.role)
  const [enabled, setEnabled] = useState(source.enabled !== false)
  const [settings, setSettings] = useState(source.settings || {})
  const [toolkit, setToolkit] = useState({ toolkitId: source.settings?.toolkit_id ?? '', indexName: source.settings?.index_name || '' })
  // A source with no stored file types indexes every type, so no box is checked until the user picks.
  const storedTypes = source.settings?.file_types || []
  const [fileTypes, setFileTypes] = useState(storedTypes)
  const [credential, setCredential] = useState(source.credential?.elitea_title || '')
  const [credentials, setCredentials] = useState([])
  const [atlassianValues, setAtlassianValues] = useState(() => atlassianForm(source.settings || {}, source.credential?.elitea_title || ''))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const sharepoint = source.type === 'sharepoint'
  const atlassian = isAtlassianType(source.type)
  const otherToolkit = source.type === 'other_toolkit'
  const running = source.syncing === true
  const toolkitChanged = otherToolkit && (toolkit.toolkitId !== source.settings?.toolkit_id || toolkit.indexName !== source.settings?.index_name)

  useEffect(() => {
    if (!sharepoint) return undefined
    const controller = new AbortController()
    apiGet('/sources/credentials', { signal: controller.signal })
      .then(data => setCredentials(data.items || []))
      .catch(() => {})
    return () => controller.abort()
  }, [sharepoint])

  async function save(event) {
    event.preventDefault()
    setBusy(true)
    setError(null)
    const body = { name: name.trim(), role, enabled }
    if (sharepoint) {
      body.settings = {
        site_url: settings.site_url, path: settings.path, library: settings.library,
        category_field: (settings.category_field || '').trim(), credential,
      }
      // Untouched boxes send nothing, so an old source keeps indexing every file type.
      if (!sameTypes(fileTypes, storedTypes)) body.settings.file_types = fileTypes
    }
    if (atlassian) body.settings = atlassianSettings(source.type, atlassianValues)
    // Sent only when changed, so a toolkit removed in ELITEA does not block a rename.
    if (toolkitChanged) body.settings = { toolkit_id: Number(toolkit.toolkitId), index_name: toolkit.indexName }
    try {
      onSaved(await apiPatch(`/sources/${source.id}`, body))
    } catch (err) {
      setError(err.message)
    }
    setBusy(false)
  }

  const setting = key => event => setSettings(prev => ({ ...prev, [key]: event.target.value }))

  return (
    <Box component="form" onSubmit={save} aria-label="Source settings" sx={{ mt: 2, display: 'flex', flexDirection: 'column', gap: 2, maxWidth: 560 }}>
      {error && <Alert severity="error" variant="outlined">{error}</Alert>}
      <Field id="d-name" label="Name">
        <TextField id="d-name" size="small" fullWidth value={name} onChange={event => setName(event.target.value)} />
      </Field>
      <Field id="d-role" label="Role">
        <TextField id="d-role" select size="small" fullWidth value={role} onChange={event => setRole(event.target.value)}>
          <MenuItem value="primary">Primary</MenuItem>
          <MenuItem value="additional">Additional</MenuItem>
        </TextField>
      </Field>
      <FormControlLabel label="Enabled" control={<Switch checked={enabled} onChange={event => setEnabled(event.target.checked)} />} />
      {otherToolkit && <ToolkitIndexFields idPrefix="d" toolkitId={toolkit.toolkitId} indexName={toolkit.indexName} onChange={setToolkit} />}
      {sharepoint && (
        <>
          <Field id="d-site" label="Site address">
            <TextField id="d-site" size="small" fullWidth value={settings.site_url || ''} onChange={setting('site_url')} />
          </Field>
          <Field id="d-credential" label="SharePoint credential">
            <TextField id="d-credential" select size="small" fullWidth value={credential} onChange={event => setCredential(event.target.value)}>
              {credentials.map(item => <MenuItem key={item.elitea_title} value={item.elitea_title}>{item.label}{item.shared ? ' (shared)' : ''}</MenuItem>)}
            </TextField>
          </Field>
          <Field id="d-library" label="Library (optional)">
            <TextField id="d-library" size="small" fullWidth value={settings.library || ''} onChange={setting('library')} />
          </Field>
          <Field id="d-category" label="Category column (optional)">
            <TextField id="d-category" size="small" fullWidth value={settings.category_field || ''} onChange={setting('category_field')}
              helperText="A column of the library, for example _Category. It needs the library name." />
          </Field>
          <Field id="d-path" label="Folder (optional)">
            <TextField id="d-path" size="small" fullWidth value={settings.path || ''} onChange={setting('path')} />
          </Field>
          <FileTypesField idPrefix="d" value={fileTypes} onChange={setFileTypes} />
        </>
      )}
      {atlassian && <AtlassianSourceFields idPrefix="d" type={source.type} value={atlassianValues} onChange={setAtlassianValues} />}
      {running && <Typography color="text.secondary">Settings can change when the sync ends.</Typography>}
      <Box>
        <Button type="submit" variant="contained" disabled={busy || running || !name.trim() || (otherToolkit && !toolkit.indexName)
          || (atlassian && !atlassianComplete(source.type, atlassianValues))}>Save settings</Button>
      </Box>
    </Box>
  )
}

// Items a source listed (uploaded files, SharePoint, Confluence and Jira). The category filter shows only when the
// items carry categories. With `onPick` (the config form) each row can be excluded, and so can the chosen category;
// `picked` holds the exclusions of the form, so a picked one shows "Excluded" instead of a button.
export function CatalogSearch({ source, onPick, picked }) {
  const [query, setQuery] = useState('')
  const [category, setCategory] = useState('')
  const [page, setPage] = useState(0)
  const [result, setResult] = useState({ items: [], total: 0, categories: [] })
  const [error, setError] = useState(null)
  const refreshKey = `${source.last_sync_at}|${source.item_count}`

  useEffect(() => {
    const controller = new AbortController()
    const timer = setTimeout(() => {
      const params = new URLSearchParams({ limit: String(CATALOG_PAGE), offset: String(page * CATALOG_PAGE) })
      if (query.trim()) params.set('q', query.trim())
      if (category) params.set('category', category)
      apiGet(`/sources/${source.id}/catalog?${params}`, { signal: controller.signal })
        .then(data => {
          setResult(data); setError(null)
          // The filter select hides without categories, so a category the source lost would filter with no way to clear it.
          if (category && !(data.categories || []).includes(category)) { setCategory(''); setPage(0) }
        })
        .catch(err => { if (err.name !== 'AbortError') setError('Could not load the items.') })
    }, SEARCH_DELAY_MS)
    return () => { clearTimeout(timer); controller.abort() }
  }, [source.id, query, category, page, refreshKey])

  const last = Math.max(0, Math.ceil(result.total / CATALOG_PAGE) - 1)
  const shown = clampPage(page, result.total, CATALOG_PAGE)
  // A re-sync can shrink the catalog under the page the user is on; the effect then loads the last page.
  useEffect(() => { if (page !== shown) setPage(shown) }, [page, shown])

  const pickedKeys = new Set((picked || []).map(exclusionKey))
  const isPicked = entry => pickedKeys.has(exclusionKey(entry))
  const documentEntry = item => ({ kind: 'document', source_id: source.id, key: item.key, name: item.name })
  const categoryEntry = { kind: 'category', source_id: source.id, category }

  return (
    <>
      <Typography component="h3" variant="h3" sx={{ mt: 3, mb: 1 }}>Items</Typography>
      <Box sx={{ display: 'flex', gap: 1.5, mb: 1.5, flexWrap: 'wrap' }}>
        <TextField
          size="small" label="Search by name" value={query} onChange={event => { setQuery(event.target.value); setPage(0) }}
          // In the config form the search sits inside the form, where Enter would save the config.
          onKeyDown={onPick ? event => { if (event.key === 'Enter') event.preventDefault() } : undefined}
        />
        {result.categories.length > 0 && (
          <TextField size="small" select label="Category" value={category} sx={{ minWidth: 180 }} onChange={event => { setCategory(event.target.value); setPage(0) }}>
            <MenuItem value="">All categories</MenuItem>
            {result.categories.map(item => <MenuItem key={item} value={item}>{item}</MenuItem>)}
          </TextField>
        )}
        {onPick && category && (isPicked(categoryEntry)
          ? <Typography color="text.secondary" sx={{ alignSelf: 'center' }}>Category excluded</Typography>
          : <Button size="small" variant="outlined" onClick={() => onPick(categoryEntry)}>Exclude category</Button>)}
      </Box>
      {error && <Alert severity="error" variant="outlined" sx={{ mb: 1 }}>{error}</Alert>}
      {result.items.length === 0 ? (
        <Typography color="text.secondary">No items found.</Typography>
      ) : (
        <TableContainer>
          <Table size="small">
            <caption style={sr}>Items in this source</caption>
            <TableHead>
              <TableRow>
                <TableCell component="th" scope="col">Name</TableCell>
                <TableCell component="th" scope="col">Category</TableCell>
                {onPick && <TableCell component="th" scope="col">Exclusion</TableCell>}
              </TableRow>
            </TableHead>
            <TableBody>
              {result.items.map(item => (
                <TableRow key={item.id}>
                  <TableCell>{item.name}</TableCell>
                  <TableCell>{item.category || ''}</TableCell>
                  {onPick && (
                    <TableCell>
                      {isPicked(documentEntry(item))
                        ? <Typography color="text.secondary">Excluded</Typography>
                        : <Button size="small" aria-label={`Exclude ${item.name}`} onClick={() => onPick(documentEntry(item))}>Exclude</Button>}
                    </TableCell>
                  )}
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}
      <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, mt: 1 }}>
        <Button size="small" disabled={page === 0} onClick={() => setPage(page - 1)}>Previous</Button>
        <Typography color="text.secondary">{result.total} items · page {page + 1} of {last + 1}</Typography>
        <Button size="small" disabled={page >= last} onClick={() => setPage(page + 1)}>Next</Button>
      </Box>
    </>
  )
}

export default function SourceDetail({ source, canEdit, onSync, onChanged, onClose }) {
  const [data, setData] = useState({ files: [], syncs: [], upload: null })
  const [loadError, setLoadError] = useState(null)
  const [uploading, setUploading] = useState(null)
  const [uploadError, setUploadError] = useState(null)
  const [uploaded, setUploaded] = useState(false)
  const indexing = source.syncing === true
  const uploadsFiles = source.type === 'uploaded_files'
  // Reload files and history whenever the polled list row changes.
  const refreshKey = `${source.status}|${source.sync_state}|${source.last_sync_at}|${source.item_count}`

  const load = useCallback(signal => Promise.all([
    apiGet(`/sources/${source.id}`, { signal }),
    apiGet(`/sources/${source.id}/syncs`, { signal }),
  ])
    .then(([detail, syncs]) => { setData({ files: detail.files || [], syncs: syncs.items || [], upload: detail.upload || null }); setLoadError(null) })
    .catch(error => {
      if (error.name !== 'AbortError') setLoadError('Could not load the files and sync history.')
    }), [source.id])

  useEffect(() => {
    const controller = new AbortController()
    load(controller.signal)
    return () => controller.abort()
  }, [load, refreshKey])

  async function upload(files, rejected) {
    setUploaded(false)
    setUploadError(rejected.length ? `Unsupported file type: ${rejected.map(f => f.name).join(', ')}.` : null)
    if (files.length === 0) return
    // The platform takes one file per request; the provider then learns the names in one call.
    const done = []
    let failed = false
    try {
      for (const [index, file] of files.entries()) {
        setUploading(`Uploading ${index + 1} of ${files.length}: ${file.name}`)
        await uploadToPlatform(data.upload.path, file)
        done.push({ name: file.name, size: file.size })
      }
    } catch (error) {
      failed = true
      setUploadError(error.message)
    }
    if (done.length > 0) {
      try {
        await apiPost(`/sources/${source.id}/files`, { files: done })
        setUploaded(!failed)
      } catch (error) {
        setUploadError(error.message)
      }
    }
    setUploading(null)
    load()
    onChanged()
  }

  const history = [...data.syncs].sort((a, b) => String(b.started_at).localeCompare(String(a.started_at))).slice(0, HISTORY_ROWS)

  return (
    <Paper component="section" variant="outlined" aria-labelledby="source-detail-h" sx={{ p: 3, mt: 2.5 }}>
      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 2 }}>
        <Typography id="source-detail-h" component="h2" variant="h2">{source.name}</Typography>
        <Box sx={{ display: 'flex', gap: 1.5 }}>
          {canEdit && <Button variant="contained" disabled={indexing} onClick={() => onSync(source.id)}>Sync now</Button>}
          <Button variant="outlined" onClick={onClose}>Close</Button>
        </Box>
      </Box>
      <Typography color="text.secondary" aria-live="polite" sx={{ mt: 1 }}>{indexing ? SYNCING_LINE : source.status === 'partial' ? PARTIAL_LINE : STATUS_LINES[source.status_line] || ''}</Typography>
      {source.type === 'other_toolkit' && (
        <Typography color="text.secondary" sx={{ mt: 0.5 }}>
          Last index of the toolkit: {source.toolkit_indexed_at ? formatDate(source.toolkit_indexed_at) : 'unknown'}
        </Typography>
      )}
      {source.error && (
        <Alert severity={source.status === 'error' ? 'error' : 'warning'} variant="outlined" sx={{ mt: 2 }}>{source.error}</Alert>
      )}
      {loadError && <Alert severity="error" variant="outlined" sx={{ mt: 2 }}>{loadError}</Alert>}
      {canEdit && (
        <>
          <Typography component="h3" variant="h3" sx={{ mt: 3 }}>Settings</Typography>
          <SourceSettings source={source} onSaved={() => onChanged()} />
        </>
      )}
      {source.type === 'other_toolkit' ? (
        <>
          <Typography component="h3" variant="h3" sx={{ mt: 3, mb: 1 }}>Items</Typography>
          <Typography color="text.secondary">This source reads an existing index and has no item list.</Typography>
        </>
      ) : <CatalogSearch source={source} />}

      {uploadsFiles && <Typography component="h3" variant="h3" sx={{ mt: 3, mb: 1 }}>Files</Typography>}
      {uploadsFiles && canEdit && (
        <Box sx={{ mb: 2 }}>
          <DropZone title="Drop files here or click to browse" subtitle="PDF, Word, text, Markdown, Excel, CSV, PowerPoint and JSON" accept={ACCEPT} disabled={Boolean(uploading) || !data.upload} onFiles={upload} />
          <Box aria-live="polite" sx={{ mt: 1 }}>
            {uploading && <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, color: 'text.secondary' }}><CircularProgress size={16} aria-hidden /> {uploading}</Box>}
            {uploaded && <Typography color="text.secondary">Files uploaded. Sync now to index them.</Typography>}
          </Box>
          {uploadError && <Alert severity="error" variant="outlined" sx={{ mt: 1 }}>{uploadError}</Alert>}
        </Box>
      )}
      {uploadsFiles && data.files.length === 0 && <Typography color="text.secondary">No files yet.</Typography>}
      {uploadsFiles && data.files.length > 0 && (
        <TableContainer>
          <Table size="small">
            <caption style={sr}>Files in this source</caption>
            <TableHead>
              <TableRow>
                <TableCell component="th" scope="col">Name</TableCell>
                <TableCell component="th" scope="col">Size</TableCell>
                <TableCell component="th" scope="col">Modified</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {data.files.map(file => (
                <TableRow key={file.name}>
                  <TableCell>{file.name}</TableCell>
                  <TableCell sx={{ whiteSpace: 'nowrap' }}>{formatSize(file.size)}</TableCell>
                  <TableCell sx={{ whiteSpace: 'nowrap' }}>{formatDate(file.modified)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}

      <Typography component="h3" variant="h3" sx={{ mt: 3, mb: 1 }}>Sync history</Typography>
      {history.length === 0 ? (
        <Typography color="text.secondary">This source has not been synced yet.</Typography>
      ) : (
        <TableContainer>
          <Table size="small">
            <caption style={sr}>Last syncs</caption>
            <TableHead>
              <TableRow>
                {['Started', 'Trigger', 'Decision', 'Result', 'Changes'].map(h => <TableCell key={h} component="th" scope="col">{h}</TableCell>)}
              </TableRow>
            </TableHead>
            <TableBody>
              {history.map(sync => (
                <TableRow key={sync.id}>
                  <TableCell sx={{ whiteSpace: 'nowrap' }}>{formatDate(sync.started_at)}</TableCell>
                  <TableCell>{formatLabel(sync.trigger)}</TableCell>
                  <TableCell>{formatLabel(sync.decision)}</TableCell>
                  <TableCell>{formatLabel(sync.status)}</TableCell>
                  <TableCell>{changes(sync)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}
    </Paper>
  )
}
