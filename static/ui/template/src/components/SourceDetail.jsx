import { useCallback, useEffect, useState } from 'react'
import {
  Alert, Box, Button, CircularProgress, Paper, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, Typography,
} from '@mui/material'
import DropZone from './DropZone.jsx'
import { apiGet, apiPost, uploadToPlatform } from '../lib/api.js'
import { formatDate, formatLabel, formatSize } from '../lib/format.js'

const ACCEPT = '.pdf,.docx,.txt,.md,.xlsx,.csv,.pptx,.json'
const HISTORY_ROWS = 10
const sr = { position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)' }

function changes(sync) {
  return `${sync.added ?? 0} added · ${sync.changed ?? 0} changed · ${sync.removed ?? 0} removed · ${sync.unchanged ?? 0} unchanged`
}

export default function SourceDetail({ source, canEdit, onSync, onChanged, onClose }) {
  const [data, setData] = useState({ files: [], syncs: [], upload: null })
  const [loadError, setLoadError] = useState(null)
  const [uploading, setUploading] = useState(null)
  const [uploadError, setUploadError] = useState(null)
  const [uploaded, setUploaded] = useState(false)
  const indexing = source.sync_state === 'indexing'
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
      {source.status === 'error' && source.error && (
        <Alert severity="error" variant="outlined" sx={{ mt: 2 }}>{source.error}</Alert>
      )}
      {loadError && <Alert severity="error" variant="outlined" sx={{ mt: 2 }}>{loadError}</Alert>}

      <Typography component="h3" variant="h3" sx={{ mt: 3, mb: 1 }}>Files</Typography>
      {canEdit && (
        <Box sx={{ mb: 2 }}>
          <DropZone title="Drop files here or click to browse" subtitle="PDF, Word, text, Markdown, Excel, CSV, PowerPoint and JSON" accept={ACCEPT} disabled={Boolean(uploading) || !data.upload} onFiles={upload} />
          <Box aria-live="polite" sx={{ mt: 1 }}>
            {uploading && <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, color: 'text.secondary' }}><CircularProgress size={16} aria-hidden /> {uploading}</Box>}
            {uploaded && <Typography color="text.secondary">Files uploaded. Sync now to index them.</Typography>}
          </Box>
          {uploadError && <Alert severity="error" variant="outlined" sx={{ mt: 1 }}>{uploadError}</Alert>}
        </Box>
      )}
      {data.files.length === 0 ? (
        <Typography color="text.secondary">No files yet.</Typography>
      ) : (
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
