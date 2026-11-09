import { Box, Paper, Typography } from '@mui/material'
import { formatLabel } from '../lib/format.js'

const timeOf = ts => (ts ? new Date(ts).toLocaleTimeString('en-GB') : '–')

// Last events of the run, oldest first as the backend sends them.
export default function EventsList({ events }) {
  return (
    <Paper variant="outlined" sx={{ p: 2, mb: 2 }}>
      {events.length === 0 && <Typography color="text.secondary">No events yet.</Typography>}
      <Box component="ul" sx={{ listStyle: 'none', m: 0, p: 0 }}>
        {events.map((event, index) => (
          <Box component="li" key={index} sx={{ display: 'flex', gap: 2, py: 0.5 }}>
            <Typography variant="body2" color="text.secondary" sx={{ flex: 'none', width: 70 }}>{timeOf(event.ts)}</Typography>
            <Typography variant="body2" color="text.secondary" sx={{ flex: 'none', width: 110 }}>{event.stage ? formatLabel(event.stage) : '–'}</Typography>
            <Typography variant="body2" sx={event.level === 'error' ? { color: t => t.custom.redInk } : undefined}>{event.message}</Typography>
          </Box>
        ))}
      </Box>
    </Paper>
  )
}
