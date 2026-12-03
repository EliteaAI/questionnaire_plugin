import { useEffect, useState } from 'react'
import { Alert, Box, Button, CircularProgress, Link, List, ListItem, Paper, TextField, Typography } from '@mui/material'
import Field from '../components/Field.jsx'
import PageHeader from '../components/PageHeader.jsx'
import { ACCESS_DENIED_MESSAGE, apiGet } from '../lib/api.js'
import { compareRows, contextNames, exclusionLines } from '../lib/configs.js'
import { formatDate } from '../lib/format.js'

const LIST_LIMIT = 'limit=200'

const loadError = (error, text) => (error.isAccessDenied ? ACCESS_DENIED_MESSAGE : error.status === 404 ? 'This version does not exist.' : text)

function Loading({ text }) {
  return (
    <Box role="status" sx={{ display: 'flex', alignItems: 'center', gap: 1.5, color: 'text.secondary' }}>
      <CircularProgress size={16} aria-hidden /> {text}
    </Box>
  )
}

function Section({ title, children }) {
  return (
    <Box>
      <Typography component="h3" variant="caption" color="text.secondary" sx={{ fontWeight: 600, mb: 0.5, display: 'block' }}>{title}</Typography>
      {children}
    </Box>
  )
}

const Items = ({ items, empty }) => (items.length === 0
  ? <Typography color="text.secondary">{empty}</Typography>
  // The list is fixed text of a saved version and the same text can appear twice, so the position is part of the key.
  : <List dense disablePadding>{items.map((text, position) => <ListItem key={`${position}:${text}`} disableGutters sx={{ py: 0.25 }}>{text}</ListItem>)}</List>)

const entryName = entry => `${entry.name || 'Deleted context'}${entry.deleted ? ' (deleted)' : ''}`

// One version, read only: it shows the saved values and has no control that changes them.
function VersionView({ version, sourceNames }) {
  const contexts = version.contexts || { overall: [], groups: [] }
  const settings = version.answer_settings || {}
  return (
    <Paper variant="outlined" sx={{ p: 3, display: 'grid', gap: 2.5, maxWidth: 880 }} aria-label={`Version ${version.version}`}>
      <Section title="Sources">
        <Items items={(version.sources || []).map(id => sourceNames[id] ?? `Source #${id}`)} empty="No sources" />
      </Section>
      <Section title="Exclusions">
        <Items items={exclusionLines(version.exclusions, version.missing_exclusions)} empty="No exclusions" />
      </Section>
      <Section title="Guidance">
        <Typography sx={{ whiteSpace: 'pre-wrap' }} color={version.guidance ? 'text.primary' : 'text.secondary'}>{version.guidance || 'No guidance'}</Typography>
      </Section>
      <Section title="Overall contexts">
        <Items items={contexts.overall.map(entryName)} empty="No contexts" />
      </Section>
      <Section title="Group contexts">
        <Items items={contexts.groups.map(group => `${group.group}: ${group.contexts.map(entryName).join(', ') || 'no contexts'}`)} empty="No groups" />
      </Section>
      <Section title="Answers">
        <Typography>
          Most references per answer: {settings.max_references ?? 'project default'}. Suggested answers: {settings.show_suggestions === undefined ? 'project default' : settings.show_suggestions ? 'shown' : 'hidden'}.
        </Typography>
      </Section>
      {version.change_note && <Section title="Note"><Typography>{version.change_note}</Typography></Section>}
    </Paper>
  )
}

function CompareRow({ row }) {
  return (
    <Box component="li" sx={{ listStyle: 'none', py: 1.25, borderTop: 1, borderColor: 'divider' }}>
      <Typography sx={{ fontWeight: 600 }}>{row.label}</Typography>
      {row.kind === 'text' && (
        <>
          <Typography color="text.secondary" sx={{ whiteSpace: 'pre-wrap' }}>Before: {row.before}</Typography>
          <Typography sx={{ whiteSpace: 'pre-wrap' }}>After: {row.after}</Typography>
        </>
      )}
      {row.kind === 'list' && (
        <>
          {row.reordered && <Typography color="text.secondary">Same items in another order.</Typography>}
          {row.added.map((text, position) => <Typography key={`a-${position}:${text}`}>Added: {text}</Typography>)}
          {row.removed.map((text, position) => <Typography key={`r-${position}:${text}`} color="text.secondary">Removed: {text}</Typography>)}
          {row.updated.map((text, position) => <Typography key={`u-${position}:${text}`}>Updated: {text}</Typography>)}
        </>
      )}
    </Box>
  )
}

// A field-by-field comparison of two versions. `names` is {sources, contexts} for the readable text.
function Compare({ id, versions, names, current }) {
  const [from, setFrom] = useState(String(current > 1 ? current - 1 : current))
  const [to, setTo] = useState(String(current > 1 ? current : current + 1))
  const [state, setState] = useState({ status: 'idle', rows: [], error: null })

  function run(event) {
    event.preventDefault()
    setState({ status: 'loading', rows: [], error: null })
    Promise.all([
      apiGet(`/configs/${id}/compare?from=${from}&to=${to}`),
      apiGet(`/configs/${id}/versions/${from}`),
      apiGet(`/configs/${id}/versions/${to}`),
    ])
      .then(([diff, before, after]) => setState({
        status: 'ready', error: null, rows: compareRows(diff.changes, { sources: names.sources, contexts: contextNames([before, after]) }),
      }))
      .catch(error => setState({ status: 'error', rows: [], error: loadError(error, 'Could not compare the versions. Try again in a moment.') }))
  }

  const options = versions.map(item => <option key={item.version} value={item.version}>{`Version ${item.version}`}</option>)
  return (
    <Paper variant="outlined" component="form" onSubmit={run} aria-label="Compare versions" sx={{ p: 3, maxWidth: 880 }}>
      <Typography component="h2" variant="h2" sx={{ mb: 1.5 }}>Compare two versions</Typography>
      <Box sx={{ display: 'flex', gap: 2, alignItems: 'flex-end', flexWrap: 'wrap' }}>
        <Field id="compare-from" label="From">
          <TextField id="compare-from" select size="small" value={from} onChange={event => setFrom(event.target.value)} SelectProps={{ native: true }}>{options}</TextField>
        </Field>
        <Field id="compare-to" label="To">
          <TextField id="compare-to" select size="small" value={to} onChange={event => setTo(event.target.value)} SelectProps={{ native: true }}>{options}</TextField>
        </Field>
        <Button type="submit" variant="outlined" disabled={state.status === 'loading'}>Compare</Button>
      </Box>
      <Box aria-live="polite" sx={{ mt: 2 }}>
        {state.status === 'loading' && <Loading text="Comparing" />}
        {state.status === 'error' && <Alert severity="error" variant="outlined">{state.error}</Alert>}
        {state.status === 'ready' && state.rows.length === 0 && <Typography color="text.secondary">These versions hold the same values.</Typography>}
        {state.status === 'ready' && state.rows.length > 0 && <Box component="ul" sx={{ m: 0, p: 0 }}>{state.rows.map(row => <CompareRow key={row.field} row={row} />)}</Box>}
      </Box>
    </Paper>
  )
}

// The server caps a page at 200 rows, newest first. The version links and both compare menus need every version, so read page by page.
async function allVersions(id, signal) {
  const items = []
  let total = 0
  do {
    const page = await apiGet(`/configs/${id}/versions?${LIST_LIMIT}&offset=${items.length}`, { signal })
    const rows = page.items || []
    items.push(...rows)
    total = page.total ?? items.length
    // An empty page ends the loop even when `total` is larger, so a count that moved cannot repeat the request forever.
    if (rows.length === 0) break
  } while (items.length < total)
  return items
}

export default function ConfigVersionPage({ id, version }) {
  const [state, setState] = useState({ status: 'loading', config: null, versions: [], shown: null, sourceNames: {}, error: null })

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    setState(prev => ({ ...prev, status: 'loading' }))
    Promise.all([
      apiGet(`/configs/${id}`, { signal }),
      allVersions(id, signal),
      apiGet(`/configs/${id}/versions/${version}`, { signal }),
      apiGet(`/sources?${LIST_LIMIT}`, { signal }),
    ])
      .then(([config, versions, shown, sources]) => setState({
        status: 'ready', config, versions, shown,
        sourceNames: Object.fromEntries((sources.items || []).map(source => [source.id, source.name])), error: null,
      }))
      .catch(error => {
        if (error.name === 'AbortError') return
        setState(prev => ({ ...prev, status: 'error', error: loadError(error, 'Could not load the version. Try again in a moment.') }))
      })
    return () => controller.abort()
  }, [id, version])

  const { config, versions, shown } = state
  return (
    <Box component="section" aria-labelledby="version-h">
      <PageHeader
        id="version-h" title={config ? `${config.name} · version ${version}` : `Version ${version}`}
        description={shown ? `Saved ${formatDate(shown.created_at)}${shown.created_by == null ? '' : ` by user ${shown.created_by}`}. A saved version never changes.` : undefined}
      />
      <Link href={`#configs/${id}`} sx={{ display: 'inline-block', mb: 2 }}>Back to the config</Link>
      {state.status === 'loading' && <Loading text="Loading version" />}
      {state.status === 'error' && <Alert severity="error" variant="outlined">{state.error}</Alert>}
      {state.status === 'ready' && (
        <Box sx={{ display: 'grid', gap: 3 }}>
          <Box component="nav" aria-label="Versions">
            <Typography component="h2" variant="h2" sx={{ mb: 1 }}>Versions</Typography>
            <Box component="ul" sx={{ display: 'flex', flexWrap: 'wrap', gap: 1.5, listStyle: 'none', m: 0, p: 0 }}>
              {versions.map(item => (
                <li key={item.version}>
                  <Link href={`#configs/${id}/versions/${item.version}`} aria-current={String(item.version) === String(version) ? 'page' : undefined}>
                    {`v${item.version} · ${formatDate(item.created_at)}`}
                  </Link>
                </li>
              ))}
            </Box>
          </Box>
          <VersionView version={shown} sourceNames={state.sourceNames} />
          {versions.length > 1 && <Compare key={`${id}-${version}`} id={id} versions={versions} names={{ sources: state.sourceNames }} current={Number(version)} />}
        </Box>
      )}
    </Box>
  )
}
