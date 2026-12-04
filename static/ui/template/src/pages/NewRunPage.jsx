import { useEffect, useRef, useState } from 'react'
import {
  Alert, Box, Button, Checkbox, Chip, CircularProgress, FormControlLabel, IconButton, Link, Paper, Switch, TextField, Typography,
} from '@mui/material'
import CloseIcon from '@mui/icons-material/Close'
import InsertDriveFileOutlined from '@mui/icons-material/InsertDriveFileOutlined'
import DropZone from '../components/DropZone.jsx'
import Field from '../components/Field.jsx'
import PageHeader from '../components/PageHeader.jsx'
import Stepper from '../components/Stepper.jsx'
import { ACCESS_DENIED_MESSAGE, apiGet, apiPost, uploadToPlatform } from '../lib/api.js'
import { createFailure, runBody, runSources } from '../lib/configs.js'
import { formatDate, formatSize } from '../lib/format.js'

// Same limit as the backend: a context text is at most 20,000 characters.
const EXTRA_MAX = 20000
const ACCEPTED_TYPES = ['.xlsx', '.docx', '.pdf', '.png', '.jpg', '.jpeg']

const syncable = source => ['ok', 'partial'].includes(source.status) && source.sync_state !== 'indexing'
const NO_VERSION = { status: 'idle', detail: null, error: null }

// `configId` is the config of the address (#runs/new?config=<id>), or null. `version` is the config version of the
// address (&version=<n>), the one of the earlier run: the page offers it with a switch that starts off, so a plain
// new run still takes the latest version.
export default function NewRunPage({ me, configId = null, version = null }) {
  const [sources, setSources] = useState({ status: 'loading', items: [], error: null })
  const [configs, setConfigs] = useState({ items: [], error: null })
  // The chosen config: its id as text ('' for none), and its latest version once loaded.
  const [configChoice, setConfigChoice] = useState(configId ?? '')
  const [config, setConfig] = useState({ status: 'idle', detail: null, error: null })
  // Counts the loads the page asks for after a refused create, so the config is read again.
  const [configReload, setConfigReload] = useState(0)
  // The version switch, and the version it loads (GET /configs/<id>/versions/<n>).
  const [useVersion, setUseVersion] = useState(false)
  const [pinned, setPinned] = useState(NO_VERSION)
  const [name, setName] = useState('')
  const [sourceIds, setSourceIds] = useState([])
  const [extra, setExtra] = useState('')
  const [files, setFiles] = useState([])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const [progress, setProgress] = useState(null)
  // Once the draft run exists the form is locked, so a retry continues the same run.
  const [draft, setDraft] = useState(null)
  const uploaded = useRef(new Set())
  const registered = useRef(false)

  useEffect(() => {
    const controller = new AbortController()
    apiGet('/sources', { signal: controller.signal })
      .then(data => setSources({ status: 'ready', items: data.items || [], error: null }))
      .catch(err => {
        if (err.name === 'AbortError') return
        setSources({ status: 'error', items: [], error: err.isAccessDenied ? ACCESS_DENIED_MESSAGE : 'Could not load sources. Try again in a moment.' })
      })
    return () => controller.abort()
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    apiGet('/configs?limit=200', { signal: controller.signal })
      .then(data => setConfigs({ items: data.items || [], error: null }))
      .catch(err => {
        if (err.name === 'AbortError') return
        setConfigs({ items: [], error: 'Could not load configs. You can still pick sources directly.' })
      })
    return () => controller.abort()
  }, [])

  useEffect(() => {
    if (!configChoice) {
      setConfig({ status: 'idle', detail: null, error: null })
      return undefined
    }
    const controller = new AbortController()
    setConfig({ status: 'loading', detail: null, error: null })
    apiGet(`/configs/${configChoice}`, { signal: controller.signal })
      .then(detail => setConfig({ status: 'ready', detail, error: null }))
      .catch(err => {
        if (err.name === 'AbortError') return
        setConfig({
          status: 'error', detail: null,
          error: err.isAccessDenied ? ACCESS_DENIED_MESSAGE : err.status === 404 ? 'This config does not exist.' : 'Could not load the config. Try again in a moment.',
        })
      })
    return () => controller.abort()
  }, [configChoice, configReload])

  // The switch is offered for the config of the address when its latest version is not the one asked for. After the
  // user picks another config the address version means nothing, so the switch goes away.
  const offerVersion = version != null && config.status === 'ready' && configChoice === configId
    && String(config.detail?.current_version) !== String(version)
  const pinOn = offerVersion && useVersion

  useEffect(() => {
    if (!pinOn) {
      setPinned(NO_VERSION)
      return undefined
    }
    const controller = new AbortController()
    setPinned({ status: 'loading', detail: null, error: null })
    apiGet(`/configs/${configChoice}/versions/${version}`, { signal: controller.signal })
      .then(detail => setPinned({ status: 'ready', detail, error: null }))
      .catch(err => {
        if (err.name === 'AbortError') return
        setPinned({
          status: 'error', detail: null,
          error: err.isAccessDenied ? ACCESS_DENIED_MESSAGE : err.status === 404 ? `Version ${version} of this config does not exist.` : 'Could not load that version. Try again in a moment.',
        })
      })
    return () => controller.abort()
  }, [pinOn, configChoice, version, configReload])

  const locked = busy || draft != null
  // A config that lists sources fixes them; the picked sources only count with no config or a config without sources.
  // With the version switch on, the sources are those of that version.
  const effective = pinOn && pinned.status === 'ready' ? { ...config.detail, latest: pinned.detail } : config.detail
  const chosen = runSources(effective, sourceIds)
  const versionReady = !pinOn || pinned.status === 'ready'
  const ready = name.trim() && chosen.ids.length > 0 && files.length > 0 && config.status !== 'loading' && config.status !== 'error' && versionReady

  const toggleSource = id => setSourceIds(prev => (prev.includes(id) ? prev.filter(x => x !== id) : [...prev, id]))

  function addFiles(accepted, rejected) {
    setError(rejected.length ? `Only ${ACCEPTED_TYPES.join(', ')} files are supported: ${rejected.map(f => f.name).join(', ')}.` : null)
    setFiles(prev => [...prev, ...accepted.filter(file => !prev.some(f => f.name === file.name))])
  }

  async function start() {
    setBusy(true)
    setError(null)
    // Only a refused create reloads the config: a later step fails for other reasons.
    let creating = false
    try {
      let current = draft
      if (current == null) {
        const body = runBody({ name, config: effective, picked: sourceIds, extra, version: pinOn ? version : undefined })
        creating = true
        const run = await apiPost('/runs', body)
        creating = false
        current = { id: run.id, upload: run.upload }
        setDraft(current)
      }
      const { id, upload } = current
      // The platform takes one file per request; the run learns the plain names in one call afterwards.
      for (const [index, file] of files.entries()) {
        if (uploaded.current.has(file)) continue
        setProgress(`Uploading ${index + 1} of ${files.length}: ${file.name}`)
        await uploadToPlatform(upload.path, file, upload.prefix + file.name)
        uploaded.current.add(file)
      }
      setProgress(null)
      if (!registered.current) {
        await apiPost(`/runs/${id}/files`, { files: files.map(file => ({ name: file.name, size: file.size })) })
        registered.current = true
      }
      await apiPost(`/runs/${id}/start`)
      window.location.hash = `runs/${id}`
    } catch (err) {
      const failure = creating ? createFailure(err, chosen.fromConfig) : { reload: false, message: err.message }
      setError(failure.message)
      if (failure.reload) setConfigReload(count => count + 1)
      setProgress(null)
      setBusy(false)
    }
  }

  return (
    <Box component="section" aria-labelledby="new-run-h">
      <PageHeader id="new-run-h" title="New run" description="Pick the sources, upload the questionnaire and let the app answer it from them." />
      <Stepper active={2} />
      {!me.can_edit ? (
        <Alert severity="info" variant="outlined">You have view access only. Ask an editor to start a run.</Alert>
      ) : (
        <Box sx={{ maxWidth: 880, display: 'flex', flexDirection: 'column', gap: 2.5 }}>
          <Field id="run-name" label="Run name">
            <TextField id="run-name" size="small" fullWidth disabled={locked} value={name} onChange={event => setName(event.target.value)} />
          </Field>

          <Field id="run-config" label="Config">
            <TextField
              id="run-config" select size="small" fullWidth disabled={locked} value={configChoice}
              onChange={event => setConfigChoice(event.target.value)} SelectProps={{ native: true }}
              helperText={pinOn
                ? `Version ${version} is used, as in the earlier run. Editing the config later does not change this run.`
                : config.status === 'ready' && config.detail.latest ? `Version ${config.detail.current_version} is used when the run starts. Editing the config later does not change this run.` : undefined}
            >
              <option value="">No config</option>
              {configChoice && !configs.items.some(item => String(item.id) === configChoice) && (
                <option value={configChoice}>{config.detail?.name ?? `Config #${configChoice}`}</option>
              )}
              {configs.items.map(item => <option key={item.id} value={String(item.id)}>{item.name}</option>)}
            </TextField>
          </Field>
          {configs.error && <Alert severity="warning" variant="outlined">{configs.error}</Alert>}
          {config.status === 'loading' && (
            <Box role="status" sx={{ display: 'flex', alignItems: 'center', gap: 1.5, color: 'text.secondary' }}>
              <CircularProgress size={16} aria-hidden /> Loading config
            </Box>
          )}
          {config.status === 'error' && <Alert severity="error" variant="outlined">{config.error}</Alert>}
          {offerVersion && (
            <FormControlLabel
              label={`Use version ${version}, as in the earlier run`}
              control={<Switch checked={useVersion} disabled={locked} onChange={event => setUseVersion(event.target.checked)} />}
            />
          )}
          {pinOn && pinned.status === 'loading' && (
            <Box role="status" sx={{ display: 'flex', alignItems: 'center', gap: 1.5, color: 'text.secondary' }}>
              <CircularProgress size={16} aria-hidden /> Loading version {version}
            </Box>
          )}
          {pinOn && pinned.status === 'error' && <Alert severity="error" variant="outlined">{pinned.error}</Alert>}

          <Box component="fieldset" disabled={locked} sx={{ border: 0, m: 0, p: 0, minWidth: 0 }}>
            <Typography component="legend" variant="caption" color="text.secondary" sx={{ fontWeight: 600, mb: 0.75, p: 0 }}>Sources</Typography>
            <Paper variant="outlined" sx={{ px: 2, py: 1 }}>
              {chosen.fromConfig && (
                <>
                  <Typography color="text.secondary" sx={{ py: 0.5 }}>The sources come from the config. Edit the config to change them.</Typography>
                  <Box component="ul" aria-label="Sources of the config" sx={{ m: 0, pl: 2.5, pb: 1 }}>
                    {chosen.ids.map(id => <li key={id}>{sources.items.find(source => source.id === id)?.name ?? `Source #${id}`}</li>)}
                  </Box>
                </>
              )}
              {!chosen.fromConfig && config.status === 'ready' && (
                <Typography color="text.secondary" sx={{ py: 0.5 }}>This config lists no sources. Pick them here.</Typography>
              )}
              {!chosen.fromConfig && sources.status === 'loading' && (
                <Box role="status" sx={{ display: 'flex', alignItems: 'center', gap: 1.5, color: 'text.secondary', py: 1 }}>
                  <CircularProgress size={16} aria-hidden /> Loading sources
                </Box>
              )}
              {!chosen.fromConfig && sources.status === 'error' && <Alert severity="error" variant="outlined" sx={{ my: 1 }}>{sources.error}</Alert>}
              {!chosen.fromConfig && sources.status === 'ready' && sources.items.length === 0 && (
                <Typography color="text.secondary" sx={{ py: 1 }}>No sources yet. <Link href="#sources">Add a source</Link> first.</Typography>
              )}
              {!chosen.fromConfig && sources.items.map(source => (
                <Box key={source.id} sx={{ display: 'flex', alignItems: 'center', gap: 2 }}>
                  <FormControlLabel
                    sx={{ flex: 1 }}
                    control={<Checkbox checked={sourceIds.includes(source.id)} disabled={!syncable(source)} onChange={() => toggleSource(source.id)} />}
                    label={source.name}
                  />
                  <Typography variant="caption" color="text.secondary">
                    {syncable(source) ? `${source.item_count ?? 0} items · synced ${formatDate(source.last_sync_at)}` : 'Sync first'}
                  </Typography>
                </Box>
              ))}
            </Paper>
          </Box>

          <Field id="run-extra" label="Extra context for this run only">
            <TextField
              id="run-extra" multiline minRows={3} fullWidth disabled={locked} value={extra} onChange={event => setExtra(event.target.value)}
              placeholder="Anything specific to this questionnaire, for example the client is a bank."
              inputProps={{ maxLength: EXTRA_MAX }}
              helperText={`${extra.length.toLocaleString('en-US')} of ${EXTRA_MAX.toLocaleString('en-US')} characters`}
              sx={{ '& .MuiOutlinedInput-root': { height: 'auto', alignItems: 'flex-start' } }}
            />
          </Field>

          <Box>
            <DropZone large title="Drop the questionnaire here or click to browse" accept={ACCEPTED_TYPES.join(',')} disabled={locked} onFiles={addFiles} />
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, mt: 1.5 }} aria-label="Accepted file types">
              {ACCEPTED_TYPES.map(type => (
                <Chip key={type} label={type} variant="outlined" sx={{ height: 26, borderRadius: 999, borderColor: 'divider', color: 'text.secondary', fontSize: 12, fontWeight: 500 }} />
              ))}
            </Box>
            {files.length > 0 && (
              <Box component="ul" sx={{ listStyle: 'none', m: 0, mt: 2, p: 0, display: 'flex', flexDirection: 'column', gap: 1 }}>
                {files.map(file => (
                  <Paper component="li" key={file.name} variant="outlined" sx={{ display: 'flex', alignItems: 'flex-start', gap: 1.5, px: 2, py: 1.75 }}>
                    <InsertDriveFileOutlined color="success" sx={{ fontSize: 18, mt: '3px' }} aria-hidden />
                    <Box sx={{ flex: 1, minWidth: 0, wordBreak: 'break-word' }}>
                      <Typography sx={{ fontWeight: 600 }}>{file.name}</Typography>
                      <Typography variant="caption" color="text.secondary">{formatSize(file.size)}</Typography>
                    </Box>
                    <IconButton size="small" aria-label={`Remove ${file.name}`} disabled={locked} onClick={() => setFiles(prev => prev.filter(f => f !== file))}>
                      <CloseIcon sx={{ fontSize: 16 }} />
                    </IconButton>
                  </Paper>
                ))}
              </Box>
            )}
            <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 1.5 }}>
              Files are stored with the run so you can download them later.
            </Typography>
          </Box>

          {error && <Alert severity="error" variant="outlined">{error}</Alert>}
          <Typography aria-live="polite" color="text.secondary">{progress}</Typography>
          <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 1.5, mt: 1.5 }}>
            <Button variant="outlined" component="a" href="#runs">Back</Button>
            <Button
              variant="contained" disabled={!ready || busy} onClick={start}
              startIcon={busy ? <CircularProgress size={14} color="inherit" aria-hidden /> : null}
            >
              Start sync and extraction
            </Button>
          </Box>
        </Box>
      )}
    </Box>
  )
}
