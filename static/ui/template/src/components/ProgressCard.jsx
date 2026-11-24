import { Box, Button, LinearProgress, Paper, Typography } from '@mui/material'
import InfoOutlined from '@mui/icons-material/InfoOutlined'
import FileDownloadOutlined from '@mui/icons-material/FileDownloadOutlined'
import { ToneChip } from './StatusChip.jsx'
import { formatDuration, formatMoney } from '../lib/format.js'

const STAGES = ['Sync', 'Extract', 'Answer', 'Translate', 'Export']
// Index of the stage a status belongs to. Queued runs have not reached any stage yet.
const ACTIVE_STAGE = { syncing: 0, extracting: 1, checking_config: 1, answering: 2, checking: 2, translating: 3, exporting: 4 }

function Stat({ label, value }) {
  return (
    <Box>
      <Typography component="dt" variant="caption" color="text.secondary">{label}</Typography>
      <Typography component="dd" sx={{ m: 0, fontWeight: 600 }}>{value}</Typography>
    </Box>
  )
}

export default function ProgressCard({ run, canEdit, busy, notice, onAction, onExport, partialHref }) {
  const active = ACTIVE_STAGE[run.status] ?? -1
  const { total = 0, done = 0 } = run.progress || {}
  const percent = total ? Math.min(100, Math.round((done / total) * 100)) : 0

  return (
    <Paper variant="outlined" sx={{ p: 2.5 }}>
      <Box role="group" aria-label="Stages" sx={{ display: 'flex', flexWrap: 'wrap', gap: 1 }}>
        {STAGES.map((stage, index) => (
          <ToneChip
            key={stage} label={stage}
            tone={index < active ? 'green' : index === active ? 'blue' : 'neutral'}
            done={index < active} spin={index === active}
          />
        ))}
      </Box>
      {/* The live region stays mounted: many screen readers skip a region that appears already filled. */}
      <Box role="status" aria-live="polite">
        {run.status === 'queued' && (
          <Typography component="h2" variant="h2" sx={{ mt: 3 }}>
            {run.queue_position
              ? `Queued: position ${run.queue_position}. The run starts by itself when a slot is free.`
              : 'Queued. The run starts by itself.'}
          </Typography>
        )}
      </Box>
      {run.status === 'answering' && total > 0 && (
        <Box sx={{ mt: 3 }}>
          <Box sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline' }}>
            <Typography component="h2" variant="h2" aria-live="polite">{done} / {total} answered</Typography>
            <Typography color="text.secondary">{percent}%</Typography>
          </Box>
          <LinearProgress
            variant="determinate" value={percent} aria-label="Answered questions"
            sx={{ mt: 1, height: 12, borderRadius: 999, bgcolor: t => t.custom.neutral }}
          />
        </Box>
      )}
      <Box component="dl" sx={{ display: 'flex', gap: 5, m: 0, mt: 2 }}>
        <Stat label="Elapsed" value={formatDuration(run.duration_seconds)} />
        <Stat label="Cost so far" value={formatMoney(run.cost)} />
      </Box>
      <Box
        sx={theme => ({ display: 'flex', gap: 1.25, alignItems: 'flex-start', px: 2, py: 1.5, mt: 2, borderRadius: 2, bgcolor: theme.custom.blueTint, border: 1, borderColor: 'divider' })}
      >
        <InfoOutlined color="primary" sx={{ fontSize: 18, mt: '3px' }} aria-hidden />
        <Typography>You can close this page. The run continues in the background and resumes by itself after an interruption.</Typography>
      </Box>
      {notice && <Typography role="status" color="text.secondary" sx={{ mt: 1.5 }}>{notice}</Typography>}
      <Box sx={{ display: 'flex', flexWrap: 'wrap', gap: 1.5, mt: 2 }}>
        {canEdit && <Button variant="outlined" disabled={busy} onClick={() => onAction('pause')}>Pause</Button>}
        {canEdit && <Button variant="outlined" disabled={busy} onClick={() => onAction('cancel')}>Cancel (keeps finished answers)</Button>}
        {canEdit && total > 0 && (
          <Button variant="outlined" startIcon={<FileDownloadOutlined />} disabled={busy} onClick={onExport}>Download partial Excel</Button>
        )}
        {!canEdit && partialHref && (
          <Button variant="outlined" component="a" href={partialHref} startIcon={<FileDownloadOutlined />}>Download partial Excel</Button>
        )}
      </Box>
    </Paper>
  )
}
