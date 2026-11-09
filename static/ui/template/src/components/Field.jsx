import { Box, Typography } from '@mui/material'

// Label above a control. Selects pass aria-labelledby={`${id}-label`} to their input.
export default function Field({ id, label, sx, children }) {
  return (
    <Box sx={sx}>
      <Typography component="label" id={`${id}-label`} htmlFor={id} variant="caption" color="text.secondary" sx={{ display: 'block', fontWeight: 600, mb: 0.75 }}>
        {label}
      </Typography>
      {children}
    </Box>
  )
}
