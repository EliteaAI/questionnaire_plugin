import { Box, Link, Paper, Typography } from '@mui/material'
import { apiDownloadUrl } from '../lib/api.js'
import { formatDate, formatSize } from '../lib/format.js'

function FileList({ id, title, empty, children, count }) {
  return (
    <Box>
      <Typography id={id} component="h3" variant="h3">{title}</Typography>
      {count === 0 ? (
        <Typography color="text.secondary" sx={{ mt: 0.5 }}>{empty}</Typography>
      ) : (
        <Box component="ul" aria-labelledby={id} sx={{ m: 0, mt: 0.5, pl: 3 }}>{children}</Box>
      )}
    </Box>
  )
}

// The files of a run that is not a draft: the questionnaire files it was given and every stored Excel. A failed or
// cancelled run keeps the Excel of its partial results, so the list is not limited to finished runs. Every member
// reads the lists: the downloads are plain GET links.
export default function RunFilesSection({ run }) {
  if (run.status === 'draft') return null
  const files = run.files || []
  const exports = run.exports || []
  return (
    <Paper component="section" aria-labelledby="run-files-h" variant="outlined" sx={{ px: 3, py: 2, display: 'flex', flexDirection: 'column', gap: 2 }}>
      <Typography id="run-files-h" component="h2" variant="h2">Files</Typography>
      <FileList id="run-input-files-h" title="Input files" empty="No input files." count={files.length}>
        {files.map((file, index) => (
          // The position in the stored list is the address of the file: the name may repeat or hold any character.
          <li key={index}>
            <Link href={apiDownloadUrl(`/runs/${run.id}/files/${index}/download`)}>{file.name}</Link>
            {file.size != null ? ` (${formatSize(file.size)})` : ''}
          </li>
        ))}
      </FileList>
      <FileList id="run-excel-files-h" title="Excel files" empty="No Excel file has been built yet." count={exports.length}>
        {exports.map(item => (
          <li key={item.id}>
            <Link href={apiDownloadUrl(`/runs/${run.id}/exports/${item.id}/download`)}>{item.filename}</Link>
            {` · ${formatDate(item.created_at)} · ${item.row_count ?? 0} rows`}
          </li>
        ))}
      </FileList>
    </Paper>
  )
}
