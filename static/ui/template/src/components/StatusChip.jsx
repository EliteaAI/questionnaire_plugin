import { Box, Chip } from '@mui/material'
import CheckIcon from '@mui/icons-material/Check'

// Fixed status vocabulary: label, tone, optional spinner.
// Keys are the backend lifecycle statuses (core/runs/lifecycle.py).
const STATUSES = {
  draft: { label: 'Draft', tone: 'neutral' },
  created: { label: 'Created', tone: 'neutral' },
  queued: { label: 'Queued', tone: 'neutral' },
  syncing: { label: 'Syncing', tone: 'blue', spin: true },
  extracting: { label: 'Extracting questions', tone: 'blue', spin: true },
  review_pending: { label: 'Review questions', tone: 'orange' },
  checking_config: { label: 'Checking config', tone: 'blue', spin: true },
  waiting_clarification: { label: 'Waiting for clarification', tone: 'orange' },
  waiting_user: { label: 'Waiting for you', tone: 'orange' },
  answering: { label: 'Answering', tone: 'blue', spin: true },
  checking: { label: 'Checking answers', tone: 'blue', spin: true },
  translating: { label: 'Translating', tone: 'blue', spin: true },
  exporting: { label: 'Exporting', tone: 'blue', spin: true },
  paused: { label: 'Paused', tone: 'orange' },
  finished: { label: 'Finished', tone: 'green' },
  failed: { label: 'Failed', tone: 'red' },
  cancelled: { label: 'Cancelled', tone: 'neutral' },
  // Source sync states.
  new: { label: 'New', tone: 'neutral' },
  files_pending_sync: { label: 'Files not indexed', tone: 'orange' },
  settings_changed: { label: 'Settings changed', tone: 'orange' },
  indexing: { label: 'Indexing', tone: 'blue', spin: true },
  ok: { label: 'Synced', tone: 'green' },
  partial: { label: 'Partly indexed', tone: 'orange' },
  sync_failed: { label: 'Sync failed', tone: 'red' },
  // Answer states.
  answered: { label: 'Answered', tone: 'green' },
  suggested: { label: 'Suggested', tone: 'orange' },
  not_found: { label: 'Not found', tone: 'neutral' },
  error: { label: 'Error', tone: 'red' },
  excluded: { label: 'Excluded', tone: 'neutral' },
  pending: { label: 'Pending', tone: 'neutral' },
}

const TONES = {
  green: t => [t.custom.greenTint, t.custom.greenInk],
  orange: t => [t.custom.orangeTint, t.custom.orangeInk],
  red: t => [t.custom.redTint, t.custom.redInk],
  blue: t => [t.custom.blueTint, t.custom.blueInk],
  neutral: t => [t.custom.neutral, t.palette.text.secondary],
}

const normalize = status => String(status || '').toLowerCase().trim().replace(/[\s-]+/g, '_')

function Marker({ spin, done }) {
  if (done) return <CheckIcon sx={{ fontSize: 14 }} />
  if (!spin) return <Box component="span" sx={{ width: 6, height: 6, borderRadius: '50%', bgcolor: 'currentColor', flex: 'none' }} />
  return (
    <Box
      component="span"
      sx={{
        width: 12, height: 12, borderRadius: '50%', flex: 'none', border: '2px solid currentColor',
        borderRightColor: 'transparent', animation: 'q-spin .9s linear infinite',
        '@keyframes q-spin': { to: { transform: 'rotate(360deg)' } },
        '@media (prefers-reduced-motion: reduce)': { animation: 'none', opacity: 0.5, borderRightColor: 'currentColor' },
      }}
    />
  )
}

export function ToneChip({ label, tone, spin, done }) {
  return (
    <Chip
      icon={<Marker spin={spin} done={done} />}
      label={label}
      sx={theme => {
        const [bg, ink] = TONES[tone](theme)
        return {
          height: 24, borderRadius: 999, bgcolor: bg, color: ink, fontSize: 12, fontWeight: 600,
          '& .MuiChip-icon': { color: 'inherit', ml: 1.25, mr: -0.25 },
          '& .MuiChip-label': { px: 1.25, pl: 0.75 },
        }
      }}
    />
  )
}

export default function StatusChip({ status, detail }) {
  const known = STATUSES[normalize(status)]
  const { label, tone, spin } = known || { label: String(status || 'Unknown'), tone: 'neutral' }
  return <ToneChip label={detail ? `${label} ${detail}` : label} tone={tone} spin={spin} />
}
