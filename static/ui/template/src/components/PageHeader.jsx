import { Box, Typography } from '@mui/material'

export default function PageHeader({ id, title, description, action }) {
  return (
    <Box component="header" sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 3, mb: 2.5 }}>
      <Box>
        <Typography id={id} component="h1" variant="h1">{title}</Typography>
        {description && <Typography color="text.secondary" sx={{ mt: 0.5 }}>{description}</Typography>}
      </Box>
      {action}
    </Box>
  )
}
