import { useEffect, useState } from 'react'
import { Alert, Box, Button, InputAdornment, MenuItem, Select, TextField, Typography } from '@mui/material'
import SearchIcon from '@mui/icons-material/Search'
import AnswersTable from './AnswersTable.jsx'
import EventsList from './EventsList.jsx'
import Field from './Field.jsx'
import SourcesUsed from './SourcesUsed.jsx'
import SummaryTiles from './SummaryTiles.jsx'
import { ACCESS_DENIED_MESSAGE, apiGet } from '../lib/api.js'
import { LIVE_STATUSES } from '../lib/runs.js'

const PAGE_SIZE = 50
const RECENT_LIMIT = 10
const DEBOUNCE_MS = 400
const STATUS_OPTIONS = [['answered', 'Answered'], ['suggested', 'Suggested'], ['not_found', 'Not found'], ['error', 'Error']]

export default function ResultsSection({ run }) {
  const [status, setStatus] = useState('all')
  const [group, setGroup] = useState('all')
  const [search, setSearch] = useState('')
  const [q, setQ] = useState('')
  const [offset, setOffset] = useState(0)
  const [showEvents, setShowEvents] = useState(false)
  const [page, setPage] = useState({ items: [], total: 0, counts: null, groups: [] })
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)

  const live = LIVE_STATUSES.includes(run.status)
  // Refetch when the run moves on, so the table follows the live progress.
  const refreshKey = `${run.status}:${run.progress?.done}:${run.progress?.errors}`

  useEffect(() => {
    const timer = setTimeout(() => { setQ(search.trim()); setOffset(0) }, DEBOUNCE_MS)
    return () => clearTimeout(timer)
  }, [search])

  useEffect(() => {
    const controller = new AbortController()
    // While the run works the section shows its newest answers only: no filters, no paging.
    const params = live ? new URLSearchParams({ order: 'recent', limit: RECENT_LIMIT }) : new URLSearchParams({ limit: PAGE_SIZE, offset })
    if (!live && status !== 'all') params.set('status', status)
    if (!live && group !== 'all') params.set('group', group)
    if (!live && q) params.set('q', q)
    setLoading(true)
    apiGet(`/runs/${run.id}/answers?${params}`, { signal: controller.signal })
      .then(data => { setPage(data); setError(null); setLoading(false) })
      .catch(err => {
        if (err.name === 'AbortError') return
        setError(err.isAccessDenied ? ACCESS_DENIED_MESSAGE : 'Could not load the answers. Try again in a moment.')
        setLoading(false)
      })
    return () => controller.abort()
  }, [run.id, live, status, group, q, offset, refreshKey])

  const select = setter => event => { setter(event.target.value); setOffset(0) }
  const total = page.total ?? 0
  const items = page.items || []

  return (
    <Box component="section" aria-labelledby="results-h" sx={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
      <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 2 }}>
        <Typography id="results-h" component="h2" variant="h2">{live ? 'Last answered' : 'Results'}</Typography>
        <Button variant="outlined" aria-expanded={showEvents} onClick={() => setShowEvents(v => !v)}>
          {showEvents ? 'Hide events' : 'Show events'}
        </Button>
      </Box>
      {showEvents && <EventsList events={run.events || []} />}
      <SummaryTiles
        counts={page.counts}
        selected={status}
        onSelect={live ? undefined : key => { setStatus(prev => (prev === key ? 'all' : key)); setOffset(0) }}
      />
      {!live && <SourcesUsed runId={run.id} sources={run.sources} summary={run.sources_summary} inline />}
      {!live && (
        <Box sx={{ display: 'flex', gap: 1.5, flexWrap: 'wrap', alignItems: 'flex-end' }}>
          <Field id="r-status" label="Status" sx={{ width: 170 }}>
            <Select id="r-status" value={status} onChange={select(setStatus)} fullWidth size="small" inputProps={{ 'aria-labelledby': 'r-status-label' }}>
              <MenuItem value="all">All statuses</MenuItem>
              {STATUS_OPTIONS.map(([value, label]) => <MenuItem key={value} value={value}>{label}</MenuItem>)}
            </Select>
          </Field>
          <Field id="r-group" label="Group" sx={{ width: 170 }}>
            <Select id="r-group" value={group} onChange={select(setGroup)} fullWidth size="small" inputProps={{ 'aria-labelledby': 'r-group-label' }}>
              <MenuItem value="all">All groups</MenuItem>
              {(page.groups || []).map(name => <MenuItem key={name} value={name}>{name}</MenuItem>)}
            </Select>
          </Field>
          <Field id="r-search" label="Search" sx={{ width: 240 }}>
            <TextField
              id="r-search" type="search" size="small" fullWidth placeholder="Search questions and answers"
              value={search} onChange={event => setSearch(event.target.value)}
              InputProps={{ startAdornment: <InputAdornment position="start"><SearchIcon sx={{ fontSize: 18 }} /></InputAdornment> }}
            />
          </Field>
        </Box>
      )}
      {error && <Alert severity="error" variant="outlined">{error}</Alert>}
      {!error && !loading && items.length === 0 && <Typography color="text.secondary">{live ? 'No answers yet.' : 'No questions match these filters.'}</Typography>}
      {items.length > 0 && (
        <AnswersTable rows={items} busy={loading}>
          {!live && (
            <>
              <Typography variant="caption" color="text.secondary" aria-live="polite">
                {offset + 1}–{Math.min(offset + PAGE_SIZE, total)} of {total}
              </Typography>
              <Box sx={{ display: 'flex', gap: 1 }}>
                <Button variant="outlined" size="small" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>Previous</Button>
                <Button variant="outlined" size="small" disabled={offset + PAGE_SIZE >= total} onClick={() => setOffset(offset + PAGE_SIZE)}>Next</Button>
              </Box>
            </>
          )}
        </AnswersTable>
      )}
    </Box>
  )
}
