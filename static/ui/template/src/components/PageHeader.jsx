import { Box, Typography } from '@mui/material'

export default function PageHeader({ id, title, badge, description, action }) {
  return (
    <Box component="header" sx={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 3, mb: 2.5 }}>
      <Box>
        <Box sx={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 1.5 }}>
          <Typography id={id} component="h1" variant="h1">{title}</Typography>
          {badge}
        </Box>
        {description && <Typography color="text.secondary" sx={{ mt: 0.5 }}>{description}</Typography>}
      </Box>
      {action}
    </Box>
  )
}
