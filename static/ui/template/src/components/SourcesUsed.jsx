import { useEffect, useState } from 'react'
import { Alert, Box, Button, Link, Paper, Typography } from '@mui/material'
import { apiGet } from '../lib/api.js'
import { formatDate } from '../lib/format.js'
import { clampPage, itemsNote } from '../lib/syncState.js'

const ITEMS_PAGE = 50

// The items and versions one source had in the sync the run used, one page at a time.
function RunSourceItems({ runId, sourceId }) {
  const [page, setPage] = useState(0)
  const [result, setResult] = useState(null)
  const [error, setError] = useState(null)

  useEffect(() => {
    const controller = new AbortController()
    apiGet(`/runs/${runId}/sources/${sourceId}/items?limit=${ITEMS_PAGE}&offset=${page * ITEMS_PAGE}`, { signal: controller.signal })
      .then(data => { setResult(data); setError(null) })
      .catch(err => { if (err.name !== 'AbortError') setError('Could not load the items.') })
    return () => controller.abort()
  }, [runId, sourceId, page])

  const shown = result ? clampPage(page, result.total, ITEMS_PAGE) : page
  useEffect(() => { if (page !== shown) setPage(shown) }, [page, shown])

  if (error) return <Alert severity="error" variant="outlined" sx={{ mt: 1 }}>{error}</Alert>
  if (!result) return <Typography color="text.secondary" sx={{ mt: 1 }}>Loading items.</Typography>
  const last = Math.max(0, Math.ceil(result.total / ITEMS_PAGE) - 1)
  return (
    <Box sx={{ mt: 1 }}>
      <Typography color="text.secondary">{itemsNote(result)}</Typography>
      <Box component="ul" sx={{ m: 0, pl: 3 }}>
        {result.items.map(item => (
          <li key={item.key}>
            {item.url ? <Link href={item.url} target="_blank" rel="noopener noreferrer">{item.name}</Link> : item.name}
            {item.version ? ` (${item.version})` : ''}
          </li>
        ))}
      </Box>
      {result.listed && result.total > ITEMS_PAGE && (
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, mt: 1 }}>
          <Button size="small" disabled={page === 0} onClick={() => setPage(page - 1)}>Previous</Button>
          <Typography color="text.secondary">page {page + 1} of {last + 1}</Typography>
          <Button size="small" disabled={page >= last} onClick={() => setPage(page + 1)}>Next</Button>
        </Box>
      )}
    </Box>
  )
}

function SourceRow({ runId, id, source }) {
  const [open, setOpen] = useState(false)
  return (
    <Box component="li" sx={{ py: 1.5, borderTop: 1, borderColor: 'divider' }}>
      <Box sx={{ display: 'flex', alignItems: 'center', gap: 2 }}>
        <Typography sx={{ fontWeight: 600, flex: 1 }}>{source.name}</Typography>
        <Typography color="text.secondary">Synced {formatDate(source.synced_at)}, {source.item_count ?? 0} items</Typography>
        <Button size="small" onClick={() => setOpen(!open)}>{open ? 'Hide items' : 'Show items'}</Button>
      </Box>
      {open && <RunSourceItems runId={runId} sourceId={id} />}
    </Box>
  )
}

// run.sources is keyed by source id: {name, item_count, decision, synced_at}. run.sources_summary holds the title
// ("Sources up to date" or "Sources synced") and one line per source, also for a source that kept its last index
// because the change check failed.
// Collapsed card while the run works; once it ends, muted lines above the results table and a collapsed
// "Items and versions" block, so the items stay reachable on a finished run.
export default function SourcesUsed({ runId, sources, summary, inline = false }) {
  const items = Object.entries(sources || {})
  if (items.length === 0) return null
  const lines = summary?.lines || []
  // A source that kept its last index (change check failed, or another run used it) shows without a click.
  const warnings = (summary?.warnings || []).map(line => (
    <Alert key={line} severity="warning" variant="outlined" sx={{ mb: 1 }}>{line}</Alert>
  ))
  if (inline) {
    return (
      <Box>
        {warnings}
        <Typography variant="caption" color="text.secondary" component="div">
          {summary?.title ? `${summary.title}. ` : ''}Sources used: {items.map(([, source]) => `${source.name} (${source.item_count ?? 0} items, synced ${formatDate(source.synced_at)})`).join(' · ')}
        </Typography>
        {lines.map(line => <Typography key={line} variant="caption" color="text.secondary" component="div">{line}</Typography>)}
        <Box component="details" sx={{ mt: 0.5 }}>
          <Typography component="summary" variant="caption" sx={{ cursor: 'pointer' }}>Items and versions</Typography>
          <Box component="ul" sx={{ listStyle: 'none', m: 0, p: 0 }}>
            {items.map(([id, source]) => <SourceRow key={id} runId={runId} id={id} source={source} />)}
          </Box>
        </Box>
      </Box>
    )
  }
  return (
    <>
      {warnings}
      <Paper component="details" variant="outlined" sx={{ p: 2.5 }}>
        <Typography component="summary" sx={{ fontWeight: 600, cursor: 'pointer' }}>{summary?.title || 'Sources used in this run'}</Typography>
        {lines.length > 0 && (
          <Box component="ul" sx={{ m: 0, mt: 1, pl: 3 }}>
            {lines.map(line => <li key={line}>{line}</li>)}
          </Box>
        )}
        <Box component="ul" sx={{ listStyle: 'none', m: 0, mt: 1.5, p: 0 }}>
          {items.map(([id, source]) => <SourceRow key={id} runId={runId} id={id} source={source} />)}
        </Box>
      </Paper>
    </>
  )
}
