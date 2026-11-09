import { Box, Typography } from '@mui/material'
import CheckIcon from '@mui/icons-material/Check'

const STEPS = ['Config', 'Upload', 'Sync and extract', 'Review questions', 'Answer', 'Results']

// Steps before `active` are done (green check), `active` is outlined with a dark number, the rest are grey.
// `note` is an optional muted line under the steps.
export default function Stepper({ active, note }) {
  return (
    <Box component="nav" aria-label="Run steps" sx={{ mb: 3 }}>
      <Box component="ol" sx={{ display: 'flex', flexWrap: 'wrap', gap: 1, listStyle: 'none', m: 0, p: 0 }}>
        {STEPS.map((label, index) => {
          const number = index + 1
          const done = number < active
          const current = number === active
          return (
            <Box
              component="li"
              key={label}
              aria-current={current ? 'step' : undefined}
              sx={theme => ({
                display: 'flex', alignItems: 'center', gap: 1.25, height: 38, pl: 0.75, pr: 2, borderRadius: 999,
                bgcolor: 'background.paper', border: current ? '1.5px solid' : '1px solid',
                borderColor: current ? 'text.primary' : 'divider',
                color: current || done ? 'text.primary' : 'text.secondary', fontWeight: current ? 600 : 500,
                '& .step-n': {
                  display: 'grid', placeItems: 'center', width: 26, height: 26, borderRadius: '50%', fontSize: 12, fontWeight: 600,
                  bgcolor: done ? 'success.main' : current ? 'text.primary' : theme.custom.neutral,
                  color: done ? '#FFFFFF' : current ? 'background.paper' : 'text.secondary',
                },
              })}
            >
              <Box component="span" className="step-n">{done ? <CheckIcon sx={{ fontSize: 14 }} aria-hidden /> : number}</Box>
              {label}
            </Box>
          )
        })}
      </Box>
      {note && <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 1 }}>{note}</Typography>}
    </Box>
  )
}
