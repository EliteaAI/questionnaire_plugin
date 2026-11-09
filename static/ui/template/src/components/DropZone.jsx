import { useRef, useState } from 'react'
import { Box, Typography } from '@mui/material'
import UploadFileOutlined from '@mui/icons-material/UploadFileOutlined'

const extension = name => `.${String(name).split('.').pop().toLowerCase()}`

// accept is a comma separated extension list. onFiles(accepted, rejected) gets the picked or dropped files.
export default function DropZone({ title, subtitle, accept, large = false, disabled = false, onFiles }) {
  const inputRef = useRef(null)
  const [over, setOver] = useState(false)
  const allowed = accept.split(',')

  const take = list => {
    const files = Array.from(list || [])
    onFiles(files.filter(f => allowed.includes(extension(f.name))), files.filter(f => !allowed.includes(extension(f.name))))
  }

  return (
    <>
      <Box
        component="button"
        type="button"
        disabled={disabled}
        onClick={() => inputRef.current.click()}
        onDragOver={event => { event.preventDefault(); setOver(true) }}
        onDragLeave={() => setOver(false)}
        onDrop={event => { event.preventDefault(); setOver(false); take(event.dataTransfer.files) }}
        sx={theme => ({
          display: 'flex', flexDirection: 'column', alignItems: 'center', width: '100%', py: large ? 6 : 3, px: 3,
          border: '1.5px dashed', borderColor: over ? 'primary.main' : 'text.disabled', borderRadius: 2,
          bgcolor: over ? theme.custom.selected : 'background.paper', color: 'text.primary', font: 'inherit', textAlign: 'center',
          cursor: disabled ? 'not-allowed' : 'pointer', opacity: disabled ? 0.6 : 1,
          '&:hover:not(:disabled)': { borderColor: 'primary.main', bgcolor: theme.custom.selected },
        })}
      >
        <UploadFileOutlined color="primary" sx={{ fontSize: large ? 28 : 22 }} aria-hidden />
        <Typography component="span" sx={{ fontSize: large ? 18 : 14, fontWeight: 600, mt: 1 }}>{title}</Typography>
        {subtitle && <Typography component="span" color="text.secondary" sx={{ mt: 0.5 }}>{subtitle}</Typography>}
      </Box>
      <input
        ref={inputRef} type="file" multiple hidden accept={accept} tabIndex={-1}
        onChange={event => { take(event.target.files); event.target.value = '' }}
      />
    </>
  )
}
