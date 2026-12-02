import { Box, Paper, Typography } from '@mui/material'

const REASONS = {
  heading: 'Heading',
  not_a_question: 'Not a question',
  page_failed: 'Page could not be read',
  page_image_not_supported: 'Page image format not supported',
  image_too_large: 'Image larger than 5 MB',
}

const place = location => {
  const { file, sheet, row } = location || {}
  return [file, sheet, row != null ? `row ${row}` : null].filter(Boolean).join(', ')
}

// Rows of the questionnaire that did not become a question. `skipped` is progress.extraction.skipped,
// `total` is progress.extraction.skipped_total (more than the list when the list is capped).
export default function SkippedRows({ skipped, total }) {
  const items = Array.isArray(skipped) ? skipped : []
  const count = Math.max(Number(total) || 0, items.length)
  if (count === 0) return null
  return (
    <Paper component="details" variant="outlined" sx={{ p: 2.5 }}>
      <Typography component="summary" sx={{ fontWeight: 600, cursor: 'pointer' }}>Skipped rows ({count})</Typography>
      <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 1 }}>
        These rows of the questionnaire were read but not taken as questions.
        {count > items.length && ` Showing the first ${items.length} of ${count}.`}
      </Typography>
      <Box component="ul" sx={{ listStyle: 'none', m: 0, mt: 1.5, p: 0 }}>
        {items.map((entry, index) => (
          <Box component="li" key={index} sx={{ display: 'flex', alignItems: 'baseline', gap: 2, py: 1.5, borderTop: 1, borderColor: 'divider' }}>
            <Typography variant="caption" color="text.secondary" sx={{ flex: '0 0 190px', wordBreak: 'break-word' }}>{place(entry.location)}</Typography>
            <Typography sx={{ flex: 1, minWidth: 0, wordBreak: 'break-word' }}>{entry.text}</Typography>
            <Typography variant="caption" color="text.secondary">{REASONS[entry.reason] || entry.reason}</Typography>
          </Box>
        ))}
      </Box>
    </Paper>
  )
}
