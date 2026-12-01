import { useEffect, useState } from 'react'
import { Checkbox, FormControlLabel, MenuItem, TextField } from '@mui/material'
import Field from './Field.jsx'
import { apiGet } from '../lib/api.js'

const NAMES = { confluence: 'Confluence', jira: 'Jira' }

export const isAtlassianType = type => Object.hasOwn(NAMES, type)

// The form values of a source; the page ids are one text the user types.
export function atlassianForm(settings = {}, credential = '') {
  return {
    credential,
    space_key: settings.space_key || '',
    page_ids: (settings.page_ids || []).join(', '),
    include_children: settings.include_children === true,
    project_key: settings.project_key || '',
    jql: settings.jql || '',
  }
}

const pageIds = text => text.split(/[\s,]+/).filter(Boolean)

// Every scope field of the type goes out, so a change from a space to pages clears the other one.
export function atlassianSettings(type, form) {
  if (type === 'jira') return { project_key: form.project_key.trim(), jql: form.jql.trim(), credential: form.credential }
  const ids = pageIds(form.page_ids)
  return {
    space_key: form.space_key.trim(),
    page_ids: ids,
    include_children: ids.length > 0 && form.include_children,
    credential: form.credential,
  }
}

export function atlassianComplete(type, form) {
  if (!form.credential) return false
  if (type === 'jira') return Boolean(form.project_key.trim())
  return Boolean(form.space_key.trim()) !== (pageIds(form.page_ids).length > 0)
}

// The credential and the scope fields of a Confluence or Jira source. A credential shows its title, never a secret.
export default function AtlassianSourceFields({ idPrefix, type, value, onChange }) {
  const [credentials, setCredentials] = useState([])
  const [failed, setFailed] = useState(false)
  const name = NAMES[type]

  useEffect(() => {
    const controller = new AbortController()
    apiGet(`/sources/credentials?type=${type}`, { signal: controller.signal })
      .then(data => { setCredentials(data.items || []); setFailed(false) })
      .catch(err => { if (err.name !== 'AbortError') setFailed(true) })
    return () => controller.abort()
  }, [type])

  const set = key => event => onChange({ ...value, [key]: event.target.value })
  let credentialHelp = 'Project and shared credentials only.'
  if (failed) credentialHelp = 'Could not load the credentials.'
  else if (credentials.length === 0) credentialHelp = `Add a project or shared ${name} credential in ELITEA first.`

  return (
    <>
      <Field id={`${idPrefix}-atlassian-credential`} label={`${name} credential`}>
        <TextField id={`${idPrefix}-atlassian-credential`} select size="small" fullWidth value={value.credential}
          onChange={set('credential')} helperText={credentialHelp}>
          {credentials.map(item => (
            <MenuItem key={item.elitea_title} value={item.elitea_title}>{item.label}{item.shared ? ' (shared)' : ''}</MenuItem>
          ))}
        </TextField>
      </Field>
      {type === 'confluence' ? (
        <>
          <Field id={`${idPrefix}-space`} label="Space key">
            <TextField id={`${idPrefix}-space`} size="small" fullWidth value={value.space_key} onChange={set('space_key')}
              helperText="Give a space key or page ids, not both." />
          </Field>
          <Field id={`${idPrefix}-pages`} label="Page ids">
            <TextField id={`${idPrefix}-pages`} size="small" fullWidth value={value.page_ids} onChange={set('page_ids')}
              helperText="Up to 50 page numbers, separated by commas or spaces." />
          </Field>
          <FormControlLabel label="Include child pages" control={
            <Checkbox checked={value.include_children} disabled={pageIds(value.page_ids).length === 0}
              onChange={event => onChange({ ...value, include_children: event.target.checked })} />
          } />
        </>
      ) : (
        <>
          <Field id={`${idPrefix}-project`} label="Project key">
            <TextField id={`${idPrefix}-project`} size="small" fullWidth value={value.project_key} onChange={set('project_key')} />
          </Field>
          <Field id={`${idPrefix}-jql`} label="JQL filter (optional)">
            <TextField id={`${idPrefix}-jql`} size="small" fullWidth value={value.jql} onChange={set('jql')}
              helperText="It narrows the project, for example status = Done. No ORDER BY." />
          </Field>
        </>
      )}
    </>
  )
}
