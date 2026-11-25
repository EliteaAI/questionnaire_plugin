import { useEffect, useState } from 'react'
import {
  Alert, Box, Button, LinearProgress, MenuItem, Paper, Select, Table, TableBody, TableCell, TableContainer,
  TableHead, TableRow, TextField, Typography, CircularProgress, InputAdornment,
} from '@mui/material'
import AddIcon from '@mui/icons-material/Add'
import SearchIcon from '@mui/icons-material/Search'
import StorageOutlined from '@mui/icons-material/StorageOutlined'
import TuneOutlined from '@mui/icons-material/TuneOutlined'
import UploadFileOutlined from '@mui/icons-material/UploadFileOutlined'
import FileDownloadOutlined from '@mui/icons-material/FileDownloadOutlined'
import PageHeader from '../components/PageHeader.jsx'
import StatusChip from '../components/StatusChip.jsx'
import { ACCESS_DENIED_MESSAGE, apiGet } from '../lib/api.js'
import { formatDate, formatDuration, formatLanguage, formatMoney } from '../lib/format.js'

const DESCRIPTION = 'Every questionnaire you processed, with its files, config, results and Excel.'
const PAGE_SIZE = 50
const DASH = '–'
const PAUSE_NOTES = { cost_limit: 'project cost limit reached', credential_expired: 'session expired' }

function NewRunButton() {
  return (
    <Button variant="contained" startIcon={<AddIcon />} component="a" href="#runs/new">
      New run
    </Button>
  )
}

function FilterSelect({ id, label, value, width = 170 }) {
  return (
    <Box sx={{ width }}>
      <Typography component="label" id={`${id}-label`} htmlFor={id} variant="caption" color="text.secondary" sx={{ display: 'block', fontWeight: 600, mb: 0.75 }}>
        {label}
      </Typography>
      <Select id={id} value="all" disabled fullWidth size="small" inputProps={{ 'aria-labelledby': `${id}-label` }}>
        <MenuItem value="all">{value}</MenuItem>
      </Select>
    </Box>
  )
}

function Filters() {
  return (
    <Box sx={{ display: 'flex', gap: 1.5, flexWrap: 'wrap', alignItems: 'flex-end', mb: 2 }}>
      <FilterSelect id="f-status" label="Status" value="All statuses" />
      <FilterSelect id="f-config" label="Config" value="All configs" />
      <FilterSelect id="f-by" label="Started by" value="Anyone" />
      <FilterSelect id="f-date" label="Date range" value="Any time" />
      <Box sx={{ width: 240 }}>
        <Typography component="label" htmlFor="f-search" variant="caption" color="text.secondary" sx={{ display: 'block', fontWeight: 600, mb: 0.75 }}>
          Search
        </Typography>
        <TextField
          id="f-search" type="search" size="small" fullWidth disabled placeholder="Search runs"
          InputProps={{ startAdornment: <InputAdornment position="start"><SearchIcon sx={{ fontSize: 18 }} /></InputAdornment> }}
        />
      </Box>
    </Box>
  )
}

function questionsText(run) {
  const p = run.progress
  if (!p) return DASH
  if (String(run.status).toLowerCase().replace(/[\s-]+/g, '_') === 'review_questions') {
    return p.total ? `${p.total} found` : DASH
  }
  if (!p.answered && !p.suggested && !p.not_found && !p.errors) return DASH
  const parts = [`${p.answered || 0} answered`, `${p.suggested || 0} suggested`, `${p.not_found || 0} not found`]
  if (p.errors) parts.push(`${p.errors} ${p.errors === 1 ? 'error' : 'errors'}`)
  return parts.join(' · ')
}

function StatusCell({ run }) {
  const answering = String(run.status).toLowerCase() === 'answering'
  const total = run.progress?.total || 0
  const done = run.progress?.done || 0
  const percent = total ? Math.min(100, Math.round((done / total) * 100)) : 0
  const detail = answering && total ? `${done} / ${total}` : run.status === 'queued' && run.queue_position ? `position ${run.queue_position}` : undefined
  return (
    <>
      <StatusChip status={run.status} detail={detail} />
      {run.status === 'paused' && PAUSE_NOTES[run.pause_reason] && (
        <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 0.5 }}>{PAUSE_NOTES[run.pause_reason]}</Typography>
      )}
      {answering && total > 0 && (
        <LinearProgress
          variant="determinate" value={percent} aria-label="Run progress"
          sx={{ mt: 1, height: 6, borderRadius: 999, bgcolor: t => t.custom.neutral }}
        />
      )}
    </>
  )
}

function RunsTable({ runs, total }) {
  return (
    <>
      <Paper variant="outlined">
        <TableContainer>
          <Table>
            <caption style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)' }}>Runs</caption>
            <TableHead>
              <TableRow>
                {['Name', 'Config', 'Files', 'Language', 'Status', 'Questions', 'Started by', 'Started', 'Duration'].map(h => (
                  <TableCell key={h} component="th" scope="col">{h}</TableCell>
                ))}
                <TableCell component="th" scope="col" align="right">Cost</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {runs.map(run => (
                <TableRow key={run.id} hover onClick={() => { window.location.hash = `runs/${run.id}` }} sx={{ cursor: 'pointer' }}>
                  <TableCell sx={{ minWidth: 230, fontWeight: 600 }}>
                    <Box component="a" href={`#runs/${run.id}`} sx={{ color: 'primary.main', textDecoration: 'none', '&:hover': { textDecoration: 'underline' } }}>
                      {run.name}
                    </Box>
                  </TableCell>
                  <TableCell sx={{ whiteSpace: 'nowrap' }}>
                    {run.config_name ? `${run.config_name}${run.config_version ? ` · v${run.config_version}` : ''}` : DASH}
                  </TableCell>
                  <TableCell>{run.files_count ?? DASH}</TableCell>
                  <TableCell>{formatLanguage(run.language)}</TableCell>
                  <TableCell sx={{ minWidth: 170 }}><StatusCell run={run} /></TableCell>
                  <TableCell sx={{ minWidth: 200 }}>{questionsText(run)}</TableCell>
                  <TableCell sx={{ whiteSpace: 'nowrap' }}>{run.started_by || DASH}</TableCell>
                  <TableCell sx={{ whiteSpace: 'nowrap' }}>{formatDate(run.started_at || run.created_at)}</TableCell>
                  <TableCell sx={{ whiteSpace: 'nowrap' }}>{formatDuration(run.duration_seconds)}</TableCell>
                  <TableCell align="right" sx={{ whiteSpace: 'nowrap' }}>{formatMoney(run.cost)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      </Paper>
      <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 1.5 }}>
        {total > runs.length ? `Showing ${runs.length} of ${total} runs. ` : ''}
        Counts in the Questions column read answered, suggested, not found and errors.
      </Typography>
    </>
  )
}

const STEPS = [
  { Icon: StorageOutlined, title: 'Sources', text: 'Connect SharePoint, Confluence, Jira or files.' },
  { Icon: TuneOutlined, title: 'Config', text: 'Pick sources, exclusions, guidance and contexts.' },
  { Icon: UploadFileOutlined, title: 'New run', text: 'Upload the questionnaire and review the questions.' },
  { Icon: FileDownloadOutlined, title: 'Results', text: 'Review flagged answers and download the Excel.' },
]

function EmptyState({ canEdit }) {
  return (
    <Paper variant="outlined" sx={{ px: 4, py: 6 }}>
      <Box sx={{ maxWidth: 560 }}>
        <Typography component="h2" variant="h2">No runs yet</Typography>
        <Typography color="text.secondary" sx={{ mt: 1 }}>
          A run answers one questionnaire from your project's sources. Set up a source once, then start your first run.
        </Typography>
        {canEdit && (
          <Box sx={{ display: 'flex', gap: 1.5, mt: 2 }}>
            <NewRunButton />
            <Button variant="outlined" component="a" href="#sources">Add a source</Button>
          </Box>
        )}
      </Box>
      <Box sx={{ mt: 3, pt: 2, borderTop: 1, borderColor: 'divider' }}>
        <Typography component="h3" variant="h3">How it works</Typography>
        <Box sx={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: 3, mt: 1.5 }}>
          {STEPS.map(({ Icon, title, text }) => (
            <Box key={title}>
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5 }}>
                <Icon color="primary" sx={{ fontSize: 16 }} aria-hidden />
                <Typography sx={{ fontWeight: 600 }}>{title}</Typography>
              </Box>
              <Typography color="text.secondary" sx={{ mt: 0.5 }}>{text}</Typography>
            </Box>
          ))}
        </Box>
      </Box>
    </Paper>
  )
}

export default function RunsPage({ me }) {
  const [state, setState] = useState({ status: 'loading', items: [], total: 0, error: null })

  useEffect(() => {
    const controller = new AbortController()
    apiGet(`/runs?limit=${PAGE_SIZE}&offset=0`, { signal: controller.signal })
      .then(data => setState({ status: 'ready', items: data.items || [], total: data.total ?? (data.items || []).length, error: null }))
      .catch(error => {
        if (error.name === 'AbortError') return
        setState({ status: 'error', items: [], total: 0, error: error.isAccessDenied ? ACCESS_DENIED_MESSAGE : 'Could not load runs. Try again in a moment.' })
      })
    return () => controller.abort()
  }, [])

  const empty = state.status === 'ready' && state.total === 0

  return (
    <Box component="section" aria-labelledby="runs-h">
      <PageHeader id="runs-h" title="Runs" description={DESCRIPTION} action={me.can_edit ? <NewRunButton /> : null} />
      {state.status === 'loading' && (
        <Box role="status" sx={{ display: 'flex', alignItems: 'center', gap: 1.5, color: 'text.secondary' }}>
          <CircularProgress size={16} aria-hidden /> Loading runs
        </Box>
      )}
      {state.status === 'error' && <Alert severity="error" variant="outlined">{state.error}</Alert>}
      {empty && <EmptyState canEdit={me.can_edit} />}
      {state.status === 'ready' && !empty && (
        <>
          <Filters />
          <RunsTable runs={state.items} total={state.total} />
        </>
      )}
    </Box>
  )
}
