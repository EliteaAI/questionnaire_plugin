import { useEffect, useState } from 'react'
import { Alert, MenuItem, TextField } from '@mui/material'
import Field from './Field.jsx'
import { apiGet } from '../lib/api.js'

// The toolkit and index pickers of an "Existing toolkit" source, for the add card and the edit form.
// The parent keeps the choice; picking another toolkit clears the index.
export default function ToolkitIndexFields({ idPrefix, toolkitId, indexName, onChange }) {
  const [toolkits, setToolkits] = useState([])
  const [indexes, setIndexes] = useState([])
  const [error, setError] = useState(null)

  useEffect(() => {
    const controller = new AbortController()
    apiGet('/sources/toolkits', { signal: controller.signal })
      .then(data => setToolkits(data.items || []))
      .catch(err => { if (err.name !== 'AbortError') setError(err.message) })
    return () => controller.abort()
  }, [])

  useEffect(() => {
    if (!toolkitId) { setIndexes([]); return undefined }
    const controller = new AbortController()
    apiGet(`/sources/toolkits/${toolkitId}/indexes`, { signal: controller.signal })
      .then(data => setIndexes(data.items || []))
      .catch(err => { if (err.name !== 'AbortError') setError(err.message) })
    return () => controller.abort()
  }, [toolkitId])

  // A value the list does not hold (still loading, or a toolkit removed in ELITEA) shows as empty.
  const toolkitValue = toolkits.some(item => item.id === toolkitId) ? toolkitId : ''
  const indexValue = indexes.some(item => item.index_name === indexName) ? indexName : ''

  return (
    <>
      {error && <Alert severity="error" variant="outlined">{error}</Alert>}
      <Field id={`${idPrefix}-toolkit`} label="Toolkit">
        <TextField id={`${idPrefix}-toolkit`} select size="small" fullWidth value={toolkitValue}
          onChange={event => onChange({ toolkitId: event.target.value, indexName: '' })}>
          {toolkits.map(item => <MenuItem key={item.id} value={item.id}>{item.name} ({item.type})</MenuItem>)}
        </TextField>
      </Field>
      <Field id={`${idPrefix}-index`} label="Index">
        <TextField id={`${idPrefix}-index`} select size="small" fullWidth disabled={!toolkitId} value={indexValue}
          onChange={event => onChange({ toolkitId, indexName: event.target.value })}
          helperText="The app reads this index. It does not index or change the toolkit.">
          {indexes.map(item => <MenuItem key={item.index_name} value={item.index_name}>{item.index_name} ({item.indexed ?? 0} items)</MenuItem>)}
        </TextField>
      </Field>
    </>
  )
}
