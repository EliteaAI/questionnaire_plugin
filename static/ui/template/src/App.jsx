import { useEffect, useMemo, useState } from 'react'
import { Alert, Box, CssBaseline, ThemeProvider, Typography } from '@mui/material'
import { createAppTheme, getThemeMode } from './theme.js'
import { ACCESS_DENIED_MESSAGE, apiGet, getConfig } from './lib/api.js'
import Rail from './components/Rail.jsx'
import RunsPage from './pages/RunsPage.jsx'
import PlaceholderPage, { PAGES } from './pages/PlaceholderPage.jsx'

const ROUTES = ['runs', ...Object.keys(PAGES)]

function useHashRoute() {
  const read = () => {
    const name = window.location.hash.replace(/^#\/?/, '')
    return ROUTES.includes(name) ? name : 'runs'
  }
  const [route, setRoute] = useState(read)
  useEffect(() => {
    const onChange = () => setRoute(read())
    window.addEventListener('hashchange', onChange)
    return () => window.removeEventListener('hashchange', onChange)
  }, [])
  return route
}

function Page({ route, me }) {
  if (route === 'runs') return <RunsPage me={me} />
  return <PlaceholderPage page={route} restricted={route === 'settings' && !me.is_admin} />
}

function Shell({ me }) {
  const route = useHashRoute()
  return (
    <Box sx={{ display: 'grid', gridTemplateColumns: '240px minmax(0, 1fr)', minHeight: '100vh' }}>
      <Rail projectLabel={`Project ${me.project_id ?? getConfig().project_id ?? ''}`.trim()} current={route} isAdmin={me.is_admin} />
      <Box component="main" sx={{ px: { xs: 3, lg: 4 }, pt: 3, pb: 12, minWidth: 0 }}>
        <Page route={route} me={me} />
      </Box>
    </Box>
  )
}

export default function App() {
  const theme = useMemo(() => createAppTheme(getThemeMode()), [])
  const [state, setState] = useState({ status: 'loading', me: null, error: null })

  useEffect(() => {
    const controller = new AbortController()
    apiGet('/me', { signal: controller.signal })
      .then(me => setState({ status: 'ready', me, error: null }))
      .catch(error => {
        if (error.name === 'AbortError') return
        setState({ status: 'error', me: null, error: error.isAccessDenied ? ACCESS_DENIED_MESSAGE : 'Could not load the Questionnaire app. Try again in a moment.' })
      })
    return () => controller.abort()
  }, [])

  return (
    <ThemeProvider theme={theme}>
      <CssBaseline />
      {state.status === 'ready' && <Shell me={state.me} />}
      {state.status === 'loading' && (
        <Typography role="status" color="text.secondary" sx={{ p: 4 }}>Loading Questionnaire</Typography>
      )}
      {state.status === 'error' && (
        <Box component="main" sx={{ p: 4, maxWidth: 560 }}>
          <Alert severity="error" variant="outlined">{state.error}</Alert>
        </Box>
      )}
    </ThemeProvider>
  )
}
