import { Box, Checkbox, FormControlLabel, FormGroup, FormLabel, Typography } from '@mui/material'
import { DOCUMENT_TYPES, MORE_TYPES, orderedTypes } from '../lib/sourceFileTypes.js'

function TypeGroup({ id, label, types, value, onChange }) {
  const toggle = type => onChange(orderedTypes(value.includes(type) ? value.filter(item => item !== type) : [...value, type]))
  return (
    <Box role="group" aria-labelledby={`${id}-label`} sx={{ mb: 1 }}>
      <FormLabel id={`${id}-label`} sx={{ display: 'block', fontSize: 12, fontWeight: 600, mb: 0.5 }}>{label}</FormLabel>
      <FormGroup row>
        {types.map(type => (
          <FormControlLabel
            key={type} label={type} sx={{ minWidth: 88 }}
            control={<Checkbox size="small" checked={value.includes(type)} onChange={() => toggle(type)} />}
          />
        ))}
      </FormGroup>
    </Box>
  )
}

// Checkboxes for the file types a SharePoint source indexes. No box checked means every file type.
export default function FileTypesField({ idPrefix, value, onChange }) {
  return (
    <Box>
      <TypeGroup id={`${idPrefix}-file-types`} label="File types" types={DOCUMENT_TYPES} value={value} onChange={onChange} />
      <TypeGroup id={`${idPrefix}-more-file-types`} label="More file types" types={MORE_TYPES} value={value} onChange={onChange} />
      {value.length === 0 && <Typography variant="caption" color="text.secondary">All file types</Typography>}
    </Box>
  )
}
