import { Box, Typography } from '@mui/material'

const TILES = [
  { key: 'answered', label: 'Answered', tone: 'green' },
  { key: 'suggested', label: 'Suggested', tone: 'orange' },
  { key: 'not_found', label: 'Not found', tone: 'neutral' },
  { key: 'error', label: 'Error', tone: 'red' },
  { key: 'pending', label: 'Pending', tone: 'outline' },
]

const DIST = { answered: 'success.main', suggested: 'warning.main', not_found: 'text.disabled', error: 'error.main', pending: 'divider' }

const TONES = {
  green: t => [t.custom.greenTint, t.custom.greenInk],
  orange: t => [t.custom.orangeTint, t.custom.orangeInk],
  red: t => [t.custom.redTint, t.custom.redInk],
  neutral: t => [t.custom.neutral, t.palette.text.secondary],
  outline: t => [t.palette.background.paper, t.palette.text.secondary],
}

// Counts per answer status. Tiles filter the table when clicked, except Pending or when onSelect is not given.
export default function SummaryTiles({ counts, selected, onSelect }) {
  const parts = TILES.filter(({ key }) => counts?.[key] > 0)
  return (
    <Box>
      <Box sx={{ display: 'grid', gridTemplateColumns: 'repeat(5, minmax(0, 1fr))', gap: 1.5 }}>
        {TILES.map(({ key, label, tone }) => {
          const filterable = key !== 'pending' && Boolean(onSelect)
          const on = selected === key
          return (
            <Box
              key={key}
              component={filterable ? 'button' : 'div'}
              type={filterable ? 'button' : undefined}
              aria-pressed={filterable ? on : undefined}
              onClick={filterable ? () => onSelect(key) : undefined}
              sx={theme => {
                const [bg, ink] = TONES[tone](theme)
                return {
                  display: 'flex', flexDirection: 'column', gap: '2px', textAlign: 'left', font: 'inherit', bgcolor: bg, color: ink,
                  border: on ? '2px solid' : '1px solid', borderColor: on ? 'text.primary' : 'divider', borderRadius: 2,
                  p: on ? '13px 15px' : '14px 16px', cursor: filterable ? 'pointer' : 'default',
                }
              }}
            >
              <Typography component="span" sx={{ fontSize: 32, lineHeight: '40px', fontWeight: 700 }}>{counts?.[key] ?? 0}</Typography>
              <Typography component="span" sx={{ fontWeight: 600 }}>{label}</Typography>
            </Box>
          )
        })}
      </Box>
      {parts.length > 0 && (
        <Box
          role="img" aria-label={parts.map(({ key, label }) => `${counts[key]} ${label.toLowerCase()}`).join(', ')}
          sx={{ display: 'flex', height: 8, borderRadius: 999, overflow: 'hidden', gap: '2px', mt: 1.5 }}
        >
          {parts.map(({ key }) => <Box key={key} sx={{ flex: counts[key], bgcolor: DIST[key] }} />)}
        </Box>
      )}
    </Box>
  )
}
