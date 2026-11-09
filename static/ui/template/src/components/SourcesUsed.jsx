import { Box, Paper, Typography } from '@mui/material'
import { formatDate } from '../lib/format.js'

// run.sources is keyed by source id: {name, item_count, decision, synced_at}.
// Collapsed card while the run works, one muted line above the results table.
export default function SourcesUsed({ sources, inline = false }) {
  const items = Object.entries(sources || {})
  if (items.length === 0) return null
  if (inline) {
    return (
      <Typography variant="caption" color="text.secondary">
        Sources used: {items.map(([, source]) => `${source.name} (${source.item_count ?? 0} items, synced ${formatDate(source.synced_at)})`).join(' · ')}
      </Typography>
    )
  }
  return (
    <Paper component="details" variant="outlined" sx={{ p: 2.5 }}>
      <Typography component="summary" sx={{ fontWeight: 600, cursor: 'pointer' }}>Sources used in this run</Typography>
      <Box component="ul" sx={{ listStyle: 'none', m: 0, mt: 1.5, p: 0 }}>
        {items.map(([id, source]) => (
          <Box component="li" key={id} sx={{ display: 'flex', alignItems: 'center', gap: 2, py: 1.5, borderTop: 1, borderColor: 'divider' }}>
            <Typography sx={{ fontWeight: 600, flex: 1 }}>{source.name}</Typography>
            <Typography color="text.secondary">Synced {formatDate(source.synced_at)}, {source.item_count ?? 0} items</Typography>
          </Box>
        ))}
      </Box>
    </Paper>
  )
}
