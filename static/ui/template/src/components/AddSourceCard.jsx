import { useEffect, useState } from 'react'
import { Alert, Box, Button, FormControl, FormControlLabel, FormLabel, MenuItem, Paper, Radio, RadioGroup, TextField, Typography } from '@mui/material'
import Field from './Field.jsx'
import { apiGet, apiPost } from '../lib/api.js'

const TYPE_OPTIONS = [
  { value: 'uploaded_files', label: 'Uploaded files' },
  { value: 'sharepoint', label: 'SharePoint' },
  { value: 'other_toolkit', label: 'Existing toolkit' },
]

// Inline card for a new source. SharePoint and toolkit sources ask the platform for their pickers.
export default function AddSourceCard({ onCreated, onCancel }) {
  const [name, setName] = useState('')
  const [type, setType] = useState('uploaded_files')
  const [role, setRole] = useState('primary')
  const [sp, setSp] = useState({ site_url: '', path: '', library: '', credential: '' })
  const [toolkitId, setToolkitId] = useState('')
  const [indexName, setIndexName] = useState('')
  const [choices, setChoices] = useState({ credentials: [], toolkits: [], indexes: [] })
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)

  useEffect(() => {
    if (type === 'uploaded_files') return undefined
    const controller = new AbortController()
    const path = type === 'sharepoint' ? '/sources/credentials' : '/sources/toolkits'
    apiGet(path, { signal: controller.signal })
      .then(data => setChoices(prev => ({ ...prev, [type === 'sharepoint' ? 'credentials' : 'toolkits']: data.items || [] })))
      .catch(err => { if (err.name !== 'AbortError') setError(err.message) })
    return () => controller.abort()
  }, [type])

  useEffect(() => {
    if (type !== 'other_toolkit' || !toolkitId) return undefined
    const controller = new AbortController()
    apiGet(`/sources/toolkits/${toolkitId}/indexes`, { signal: controller.signal })
      .then(data => setChoices(prev => ({ ...prev, indexes: data.items || [] })))
      .catch(err => { if (err.name !== 'AbortError') setError(err.message) })
    return () => controller.abort()
  }, [type, toolkitId])

  function pickType(value) {
    setType(value)
    setError(null)
  }

  function pickToolkit(value) {
    setToolkitId(value)
    setIndexName('')
    setChoices(prev => ({ ...prev, indexes: [] }))
  }

  function settings() {
    if (type === 'sharepoint') return { ...sp, site_url: sp.site_url.trim() }
    if (type === 'other_toolkit') return { toolkit_id: Number(toolkitId), index_name: indexName }
    return {}
  }

  const complete = name.trim() && (
    type === 'uploaded_files'
    || (type === 'sharepoint' && sp.site_url.trim() && sp.credential)
    || (type === 'other_toolkit' && toolkitId && indexName)
  )

  async function create(event) {
    event.preventDefault()
    setBusy(true)
    setError(null)
    try {
      onCreated(await apiPost('/sources', { name: name.trim(), type, role, settings: settings() }))
    } catch (err) {
      setError(err.message)
      setBusy(false)
    }
  }

  const setSharepoint = key => event => setSp(prev => ({ ...prev, [key]: event.target.value }))

  return (
    <Paper component="form" variant="outlined" onSubmit={create} sx={{ p: 3, mb: 2.5, maxWidth: 560 }}>
      <Typography component="h2" variant="h2" sx={{ mb: 2 }}>Add source</Typography>
      {error && <Alert severity="error" variant="outlined" sx={{ mb: 2 }}>{error}</Alert>}
      <Box sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
        <Field id="s-name" label="Name">
          <TextField id="s-name" size="small" fullWidth autoFocus value={name} onChange={event => setName(event.target.value)} />
        </Field>
        <Field id="s-type" label="Type">
          <TextField id="s-type" select size="small" fullWidth value={type} onChange={event => pickType(event.target.value)}>
            {TYPE_OPTIONS.map(option => <MenuItem key={option.value} value={option.value}>{option.label}</MenuItem>)}
          </TextField>
        </Field>
        {type === 'sharepoint' && (
          <>
            <Field id="s-site" label="Site address">
              <TextField id="s-site" size="small" fullWidth placeholder="https://company.sharepoint.com/sites/team" value={sp.site_url} onChange={setSharepoint('site_url')} />
            </Field>
            <Field id="s-credential" label="SharePoint credential">
              <TextField id="s-credential" select size="small" fullWidth value={sp.credential} onChange={setSharepoint('credential')}
                helperText={choices.credentials.length === 0 ? 'Add a project or shared SharePoint credential in ELITEA first.' : 'Project and shared credentials only.'}>
                {choices.credentials.map(item => (
                  <MenuItem key={item.elitea_title} value={item.elitea_title}>{item.label}{item.shared ? ' (shared)' : ''}</MenuItem>
                ))}
              </TextField>
            </Field>
            <Field id="s-library" label="Library (optional)">
              <TextField id="s-library" size="small" fullWidth value={sp.library} onChange={setSharepoint('library')} />
            </Field>
            <Field id="s-path" label="Folder (optional)">
              <TextField id="s-path" size="small" fullWidth value={sp.path} onChange={setSharepoint('path')} />
            </Field>
          </>
        )}
        {type === 'other_toolkit' && (
          <>
            <Field id="s-toolkit" label="Toolkit">
              <TextField id="s-toolkit" select size="small" fullWidth value={toolkitId} onChange={event => pickToolkit(event.target.value)}>
                {choices.toolkits.map(item => <MenuItem key={item.id} value={item.id}>{item.name} ({item.type})</MenuItem>)}
              </TextField>
            </Field>
            <Field id="s-index" label="Index">
              <TextField id="s-index" select size="small" fullWidth disabled={!toolkitId} value={indexName} onChange={event => setIndexName(event.target.value)}
                helperText="The app reads this index. It does not index or change the toolkit.">
                {choices.indexes.map(item => <MenuItem key={item.index_name} value={item.index_name}>{item.index_name} ({item.indexed ?? 0} items)</MenuItem>)}
              </TextField>
            </Field>
          </>
        )}
        <FormControl>
          <FormLabel id="s-role-label" sx={{ fontSize: 12, fontWeight: 600, mb: 0.5 }}>Role</FormLabel>
          <RadioGroup row aria-labelledby="s-role-label" value={role} onChange={event => setRole(event.target.value)}>
            <FormControlLabel value="primary" control={<Radio />} label="Primary" />
            <FormControlLabel value="additional" control={<Radio />} label="Additional" />
          </RadioGroup>
        </FormControl>
      </Box>
      <Box sx={{ display: 'flex', gap: 1.5, mt: 2.5 }}>
        <Button type="submit" variant="contained" disabled={!complete || busy}>Create</Button>
        <Button variant="outlined" disabled={busy} onClick={onCancel}>Cancel</Button>
      </Box>
    </Paper>
  )
}
