import { Box, Chip, Paper, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, Typography } from '@mui/material'
import StatusChip from './StatusChip.jsx'
import { groupReferences } from '../lib/references.js'

const DASH = '–'
// Question, answer and references share the free width; the other columns keep a compact minimum.
const COLUMNS = [
  { label: 'No.', minWidth: 56 }, { label: 'Question', width: '26%' }, { label: 'Answer (English)', width: '36%' },
  { label: 'References', width: '24%' }, { label: 'Status', minWidth: 120 }, { label: 'Flags', minWidth: 164 }, { label: 'Step', minWidth: 100 },
]

function AnswerText({ answer }) {
  if (!answer) return <Typography variant="body2" color="text.secondary">Not answered yet</Typography>
  if (answer.status === 'error') {
    return <Typography variant="body2" sx={{ color: t => t.custom.redInk }}>{answer.error || 'The answer failed.'}</Typography>
  }
  if (answer.status === 'not_found') {
    return <Typography variant="body2" color="text.secondary">{answer.not_found_reason || 'No source states this.'}</Typography>
  }
  return (
    <>
      <Typography variant="body2" sx={{ whiteSpace: 'pre-line' }}>{answer.answer_en || DASH}</Typography>
      {/* An answer that rests on a context text only is shown with that reason, so nobody reads it as sourced. */}
      {answer.status === 'suggested' && (answer.flags || []).includes('context_only') && (
        <Typography variant="caption" color="text.secondary" sx={{ display: 'block', mt: 0.5 }}>{answer.not_found_reason}</Typography>
      )}
    </>
  )
}

function References({ references }) {
  const files = groupReferences(references)
  if (files.length === 0) return DASH
  return files.map(({ name, detail }, index) => (
    <Box key={name} sx={{ mt: index ? 0.5 : 0 }}>
      <Typography variant="body2">{name}</Typography>
      {detail && <Typography variant="caption" color="text.secondary" sx={{ display: 'block' }}>{detail}</Typography>}
    </Box>
  ))
}

function Flags({ flags }) {
  if (flags.length === 0) return DASH
  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-start', gap: 0.5 }}>
      {flags.map(flag => (
        <Chip
          key={flag} label={flag} variant="outlined"
          sx={{
            height: 'auto', minHeight: 22, maxWidth: '100%', borderRadius: 999, borderColor: 'divider', color: 'text.secondary', fontSize: 12, fontWeight: 500,
            '& .MuiChip-label': { whiteSpace: 'normal', wordBreak: 'break-word', px: 1.25, py: '2px' },
          }}
        />
      ))}
    </Box>
  )
}

// children is the table footer (pagination).
export default function AnswersTable({ rows, busy, children }) {
  return (
    <Paper variant="outlined">
      <TableContainer aria-busy={busy}>
        <Table sx={{ '& .MuiTableBody-root .MuiTableCell-root': { wordBreak: 'break-word' } }}>
          <caption style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)' }}>Answers</caption>
          <TableHead>
            <TableRow>
              {COLUMNS.map(({ label, ...size }) => <TableCell key={label} component="th" scope="col" sx={size}>{label}</TableCell>)}
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map(({ question, answer }) => {
              const step = answer?.search_step
              return (
                <TableRow key={question.id} hover sx={question.excluded_by_user ? { opacity: 0.6 } : undefined}>
                  <TableCell sx={{ fontWeight: 600, whiteSpace: 'nowrap' }}>{question.client_number || question.ordinal}</TableCell>
                  <TableCell>
                    <Typography variant="body2">{question.text_original}</Typography>
                    {question.text_english && question.text_english !== question.text_original && (
                      <Typography variant="caption" color="text.secondary">{question.text_english}</Typography>
                    )}
                  </TableCell>
                  <TableCell><AnswerText answer={answer} /></TableCell>
                  <TableCell><References references={answer?.references} /></TableCell>
                  <TableCell sx={{ whiteSpace: 'nowrap' }}>
                    <StatusChip status={question.excluded_by_user ? 'excluded' : answer?.status || 'pending'} />
                  </TableCell>
                  <TableCell><Flags flags={answer?.flags || []} /></TableCell>
                  <TableCell>{step == null ? DASH : typeof step === 'number' ? `Step ${step}` : step}</TableCell>
                </TableRow>
              )
            })}
          </TableBody>
        </Table>
      </TableContainer>
      {children && (
        <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 2, px: 2, py: 1.5, borderTop: 1, borderColor: 'divider' }}>
          {children}
        </Box>
      )}
    </Paper>
  )
}
