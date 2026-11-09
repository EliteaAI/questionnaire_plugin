import { Box, Paper, Typography } from '@mui/material'
import { formatDate, formatLabel } from '../lib/format.js'

// run.sources is keyed by source id: {name, item_count, decision, synced_at}.
export default function SourcesUsed({ sources }) {
  const items = Object.entries(sources || {})
  if (items.length === 0) return null
  return (
    <Paper variant="outlined" sx={{ p: 3 }}>
      <Typography component="h2" variant="h2">Sources used</Typography>
      <Box component="ul" sx={{ listStyle: 'none', m: 0, mt: 1, p: 0 }}>
        {items.map(([id, source]) => (
          <Box component="li" key={id} sx={{ display: 'flex', flexWrap: 'wrap', gap: 3, py: 1, borderBottom: 1, borderColor: 'divider', '&:last-child': { borderBottom: 0 } }}>
            <Typography sx={{ fontWeight: 600, flex: '1 1 200px' }}>{source.name}</Typography>
            <Typography color="text.secondary">{source.item_count ?? 0} items</Typography>
            <Typography color="text.secondary">Synced {formatDate(source.synced_at)}</Typography>
            {source.decision && <Typography color="text.secondary">{formatLabel(source.decision)}</Typography>}
          </Box>
        ))}
      </Box>
    </Paper>
  )
}
