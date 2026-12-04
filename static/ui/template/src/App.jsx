import { useEffect, useMemo, useState } from 'react'
import { Alert, Box, CssBaseline, ThemeProvider, Typography } from '@mui/material'
import { createAppTheme, getThemeMode } from './theme.js'
import { ACCESS_DENIED_MESSAGE, apiGet, getConfig } from './lib/api.js'
import Rail from './components/Rail.jsx'
import RunsPage from './pages/RunsPage.jsx'
import RunPage from './pages/RunPage.jsx'
import NewRunPage from './pages/NewRunPage.jsx'
import SourcesPage from './pages/SourcesPage.jsx'
import ContextsPage from './pages/ContextsPage.jsx'
import ConfigsPage from './pages/ConfigsPage.jsx'
import ConfigVersionPage from './pages/ConfigVersionPage.jsx'
import EvaluationsPage from './pages/EvaluationsPage.jsx'
import PlaceholderPage, { PAGES } from './pages/PlaceholderPage.jsx'
import { parseHashRoute } from './lib/configs.js'

const ROUTES = ['runs', 'sources', 'contexts', 'configs', 'evaluations', ...Object.keys(PAGES)]

const parseRoute = () => parseHashRoute(window.location.hash, ROUTES)

function useHashRoute() {
  const [route, setRoute] = useState(parseRoute)
  useEffect(() => {
    const onChange = () => setRoute(parseRoute())
    window.addEventListener('hashchange', onChange)
    return () => window.removeEventListener('hashchange', onChange)
  }, [])
  return route
}

function Page({ route, me }) {
  if (route.name === 'runs') {
    if (route.view === 'new') {
      return <NewRunPage key={`${route.configId ?? 'none'}-${route.version ?? 'latest'}`} me={me} configId={route.configId} version={route.version} />
    }
    if (route.view === 'run') return <RunPage key={route.id} id={route.id} me={me} />
    return <RunsPage me={me} />
  }
  if (route.name === 'sources') return <SourcesPage me={me} />
  if (route.name === 'contexts') return <ContextsPage me={me} />
  if (route.name === 'configs') {
    if (route.view === 'version') return <ConfigVersionPage key={`${route.id}-${route.version}`} id={route.id} version={route.version} />
    return <ConfigsPage me={me} view={route.view} id={route.id} />
  }
  if (route.name === 'evaluations') return <EvaluationsPage me={me} view={route.view} id={route.id} a={route.a} b={route.b} />
  const restricted = (route.name === 'settings' && !me.is_admin) || (route.name === 'chat' && !me.can_edit)
  return <PlaceholderPage page={route.name} restricted={restricted} />
}

function Shell({ me }) {
  const route = useHashRoute()
  return (
    <Box sx={{ display: 'grid', gridTemplateColumns: '280px minmax(0, 1fr)', minHeight: '100vh' }}>
      <Rail projectLabel={`Project ${me.project_id ?? getConfig().project_id ?? ''}`.trim()} current={route.name} isAdmin={me.is_admin} canEdit={me.can_edit} />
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
