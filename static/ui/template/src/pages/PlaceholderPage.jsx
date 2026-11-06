import { Box, Paper, Typography } from '@mui/material'
import InfoOutlined from '@mui/icons-material/InfoOutlined'
import PageHeader from '../components/PageHeader.jsx'

export const PAGES = {
  configs: { title: 'Configs', description: 'A config says which sources to search, what to leave out and how to answer. Each save creates a new version.' },
  contexts: { title: 'Contexts', description: 'Short background notes that help the app understand your questions.' },
  sources: { title: 'Sources', description: 'Where answers come from. Shared by every config in this project.' },
  chat: { title: 'Chat', description: 'Ask a single question and get the same honest answer a run would give.' },
  settings: { title: 'Settings', description: 'For project admins. Prompts, models and run limits.' },
}

export default function PlaceholderPage({ page, restricted = false }) {
  const { title, description } = PAGES[page]
  return (
    <Box component="section" aria-labelledby={`${page}-h`}>
      <PageHeader id={`${page}-h`} title={title} description={description} />
      {page === 'settings' && !restricted && (
        <Box
          sx={theme => ({
            display: 'flex', gap: 1.25, alignItems: 'flex-start', px: 2, py: 1.5, mb: 2, borderRadius: 2,
            bgcolor: theme.custom.blueTint, border: 1, borderColor: 'divider',
          })}
        >
          <InfoOutlined color="primary" sx={{ fontSize: 18, mt: '3px' }} aria-hidden />
          <Typography>Changes apply to new runs only. Each run records the prompt and model versions it used.</Typography>
        </Box>
      )}
      <Paper variant="outlined" sx={{ p: 4 }}>
        <Typography component="h2" variant="h2">{restricted ? 'Admins only' : 'Coming in a later milestone'}</Typography>
        <Typography color="text.secondary" sx={{ mt: 1 }}>
          {restricted
            ? 'Settings are available to project admins.'
            : `The ${title} area is not available yet. It arrives in a later milestone.`}
        </Typography>
      </Paper>
    </Box>
  )
}
