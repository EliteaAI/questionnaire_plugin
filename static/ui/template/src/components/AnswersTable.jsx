import { Paper, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, Typography } from '@mui/material'
import StatusChip from './StatusChip.jsx'
import { formatLabel } from '../lib/format.js'

const DASH = '–'
const HEADERS = ['No.', 'Question', 'Answer (English)', 'References', 'Status', 'Flags', 'Step']

function AnswerText({ answer }) {
  if (!answer) return <Typography variant="body2" color="text.secondary">Not answered yet</Typography>
  if (answer.status === 'error') {
    return <Typography variant="body2" sx={{ color: t => t.custom.redInk }}>{answer.error || 'The answer failed.'}</Typography>
  }
  if (answer.status === 'not_found') {
    return <Typography variant="body2" color="text.secondary">{answer.not_found_reason || 'No source states this.'}</Typography>
  }
  return <Typography variant="body2" sx={{ whiteSpace: 'pre-line' }}>{answer.answer_en || DASH}</Typography>
}

export default function AnswersTable({ rows, busy }) {
  return (
    <Paper variant="outlined">
      <TableContainer aria-busy={busy}>
        <Table>
          <caption style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)' }}>Answers</caption>
          <TableHead>
            <TableRow>
              {HEADERS.map(h => <TableCell key={h} component="th" scope="col">{h}</TableCell>)}
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map(({ question, answer }) => {
              const references = answer?.references || []
              const flags = answer?.flags || []
              const step = answer?.search_step
              return (
                <TableRow key={question.id} hover sx={question.excluded_by_user ? { opacity: 0.6 } : undefined}>
                  <TableCell sx={{ fontWeight: 600, whiteSpace: 'nowrap' }}>{question.client_number || question.ordinal}</TableCell>
                  <TableCell sx={{ minWidth: 240 }}>
                    <Typography variant="body2">{question.text_original}</Typography>
                    {question.text_english && question.text_english !== question.text_original && (
                      <Typography variant="caption" color="text.secondary">{question.text_english}</Typography>
                    )}
                  </TableCell>
                  <TableCell sx={{ minWidth: 280 }}><AnswerText answer={answer} /></TableCell>
                  <TableCell sx={{ minWidth: 180 }}>
                    {references.length === 0 ? DASH : references.map((ref, index) => (
                      <Typography key={index} variant="body2">{ref.page_number != null ? `${ref.name} · p. ${ref.page_number}` : ref.name}</Typography>
                    ))}
                  </TableCell>
                  <TableCell sx={{ whiteSpace: 'nowrap' }}>
                    <StatusChip status={question.excluded_by_user ? 'excluded' : answer?.status || 'pending'} />
                  </TableCell>
                  <TableCell>
                    {flags.length === 0 ? DASH : flags.map(flag => <Typography key={flag} variant="body2">{formatLabel(flag)}</Typography>)}
                  </TableCell>
                  <TableCell sx={{ minWidth: 120 }}>{step == null ? DASH : typeof step === 'number' ? `Step ${step}` : step}</TableCell>
                </TableRow>
              )
            })}
          </TableBody>
        </Table>
      </TableContainer>
    </Paper>
  )
}
