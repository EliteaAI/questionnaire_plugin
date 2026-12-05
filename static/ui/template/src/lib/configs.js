// Pure helpers of the Configs pages, the New run page and the run label. No React and no imports, so node runs this file in the tests.
// The limits repeat the ones of core/configs/service.py and core/contexts/service.py; the server checks them again.

export const MAX_SOURCES = 10
export const MAX_EXCLUSIONS = 200
export const MAX_EXCLUSION_CHARS = 2000
export const MAX_GUIDANCE_CHARS = 20000
export const MAX_NOTE_CHARS = 500
export const MAX_NAME_CHARS = 255
export const MAX_DESCRIPTION_CHARS = 2000
export const MAX_GROUP_CHARS = 255
export const MAX_GROUPS = 200
export const MAX_CONTEXTS_PER_LEVEL = 20
export const MIN_REFERENCES = 1
export const MAX_REFERENCES = 10
// The value of the project setting run.max_references until the defaults arrive.
const FALLBACK_REFERENCES = 3

const ID = /^[1-9]\d{0,14}$/
const RUN_ID = /^\d+$/

// The id as text when `value` is a text or a number that reads as a whole number from 1 up, else null. A list, a boolean
// and a fraction give null, so a wrong type never reaches a URL or a request body.
export const idText = value => ((typeof value === 'string' || typeof value === 'number') && ID.test(String(value)) ? String(value) : null)

// ---------------------------------------------------------------- routes

// "#runs" -> {name}, "#runs/new?config=5" -> {name, view: 'new', configId: '5'}, "#runs/12" -> {name, view: 'run', id: '12'},
// "#runs/new?config=5&version=2" -> {name, view: 'new', configId: '5', version: '2'},
// "#configs/3" -> {name, view: 'config', id: '3'}, "#configs/3/versions/2" -> {name, view: 'version', id: '3', version: '2'},
// "#evaluations/5" -> {name, view: 'evaluation', id: '5'}, "#evaluations/compare?a=5&b=6" -> {name, view: 'compare', a: '5', b: '6'}.
// An unknown first part gives the runs list. A part that is not a number from 1 up falls back to the list of its page.
// On the new-run route `version` has no meaning without a config and is left out when it is not a number from 1 up to
// 2**31-1, so the page never asks the server for a version that cannot exist.
export function parseHashRoute(hash, names) {
  const [path, query = ''] = String(hash ?? '').replace(/^#\/?/, '').split('?', 2)
  const [name, arg, third, fourth] = path.split('/')
  if (!names.includes(name)) return { name: 'runs' }
  if (name === 'runs') {
    if (arg === 'new') {
      const params = new URLSearchParams(query)
      const configId = idText(params.get('config'))
      const text = configId ? idText(params.get('version')) : null
      // The server refuses a config_version over MAX_ID (2**31-1, as idFilter of lib/runs.js), so such a version is dropped here.
      const version = text && Number(text) <= 2 ** 31 - 1 ? text : null
      return version ? { name, view: 'new', configId, version } : { name, view: 'new', configId }
    }
    if (RUN_ID.test(arg ?? '')) return { name, view: 'run', id: arg }
    return { name }
  }
  if (name === 'configs') {
    if (arg === 'new') return { name, view: 'new' }
    if (!ID.test(arg ?? '')) return { name }
    if (third === 'versions' && ID.test(fourth ?? '')) return { name, view: 'version', id: arg, version: fourth }
    return { name, view: 'config', id: arg }
  }
  if (name === 'evaluations') {
    // "#evaluations/compare?a=3&b=4": a bad id falls back to the list, so a mistyped link never asks the server for nothing.
    if (arg === 'compare') {
      const params = new URLSearchParams(query)
      const [a, b] = [params.get('a'), params.get('b')]
      return ID.test(a ?? '') && ID.test(b ?? '') ? { name, view: 'compare', a, b } : { name }
    }
    return ID.test(arg ?? '') ? { name, view: 'evaluation', id: arg } : { name }
  }
  return { name }
}

// ---------------------------------------------------------------- permissions

// Saving, copying and starting a run from a config are for editors; a viewer only reads.
export const configActions = me => {
  const allowed = Boolean(me?.can_edit)
  return { save: allowed, copy: allowed, startRun: allowed }
}

// ---------------------------------------------------------------- exclusions

// One exclusion text per line. A blank line is dropped and each line is trimmed.
export const textToExclusions = text => String(text ?? '')
  .split(/\r?\n/)
  .map(line => line.trim())
  .filter(Boolean)
  .map(line => ({ kind: 'text', text: line }))

export const exclusionsToText = exclusions => (exclusions || [])
  .filter(item => item && typeof item.text === 'string')
  .map(item => item.text)
  .join('\n')

export const MISSING_EXCLUSION = 'No longer in the catalog'

// A document or a category picked from the catalog of a source. Any other entry is free text.
export const isCatalogExclusion = entry => entry?.kind === 'document' || entry?.kind === 'category'

const sheetSuffix = entry => (entry.sheet ? ` (sheet: ${entry.sheet})` : '')

// The text of one exclusion: the text, the document name (the key when the name is missing), or "Category: <value>".
// A pick that is limited to one sheet names it; a text line holds its limit in the text.
export function exclusionLabel(entry) {
  if (entry?.kind === 'document') return `${entry.name || entry.key || ''}${sheetSuffix(entry)}`
  if (entry?.kind === 'category') return `Category: ${entry.category ?? ''}${sheetSuffix(entry)}`
  return entry?.text ?? ''
}

// One string per entry, so the form can tell that an entry is picked already and React has a stable key. One document
// can be excluded on two sheets, so the sheet is part of it.
export const exclusionKey = entry => JSON.stringify(entry?.kind === 'document' ? ['document', entry.source_id, entry.key, entry.sheet ?? null]
  : entry?.kind === 'category' ? ['category', entry.source_id, entry.category, entry.sheet ?? null] : ['text', entry?.text ?? ''])

// ---------------------------------------------------------------- exclusion check
// The server matches each text line against the catalogs: a line is clear (one match), needs a choice (several) or has no match.
export const CHECK_REMOVE_LABEL = 'Remove the line'
export const CHECK_CONFLICT_TEXT = 'The exclusions or the catalog changed. Reload to see the latest check, then answer again.'

const documentCount = count => `${count} ${count === 1 ? 'document' : 'documents'}`

// One match of a line: the document name, or "Category: <name> (<n> documents)".
export const checkOptionLabel = option => (option?.kind === 'category'
  ? `${exclusionLabel(option)} (${documentCount(option.count ?? 0)})` : exclusionLabel(option))

// The row text of a clear line, "<line> → <match>"; any other line shows its text.
export const checkLineLabel = line => (line?.outcome === 'clear' && line.options?.length > 0
  ? `${line.text} → ${line.options.map(checkOptionLabel).join(', ')}` : (line?.text ?? ''))

export const checkQuestion = line => (line?.outcome === 'choose' ? 'Which documents does this line mean?'
  : line?.outcome === 'none' ? 'No document matches this line. Remove it or write it again.' : null)

// The identity of a match, as the answer route reads it (no name, score or count).
const pickIdentity = option => (option.kind === 'category'
  ? { kind: 'category', source_id: option.source_id, category: option.category }
  : { kind: 'document', source_id: option.source_id, key: option.key })

// The answer of one open line from its choice `{ pick, remove, rephrase }`, or null when nothing is chosen.
function checkAnswer(line, choice) {
  if (line.outcome === 'clear' || !choice) return null
  const base = { position: line.position, text: line.text }
  if (choice.remove) return { ...base, remove: true }
  const rephrased = String(choice.rephrase ?? '').trim()
  if (rephrased) return { ...base, rephrase: rephrased }
  if (choice.pick?.length > 0) return { ...base, pick: choice.pick.map(pickIdentity) }
  return null
}

// ---------------------------------------------------------------- guidance conflicts and sheet limits
// A conflict is a guidance line that names an excluded document. A sheet limit is open when no sheet of the run has its name.
export const LIMIT_REMOVE_LABEL = 'Remove the limit'
export const CONFLICT_CHOICES = [
  { value: 'exclusion', label: 'Keep the exclusion and remove the guidance line' },
  { value: 'guidance', label: 'Keep the guidance line and remove the exclusion' },
  { value: 'limit_exclusion', label: 'Limit the exclusion to one sheet' },
  { value: 'limit_guidance', label: 'Limit the guidance line to one sheet' },
]
export const needsSheet = keep => String(keep ?? '').startsWith('limit_')

export const conflictLabel = conflict => `Guidance: "${conflict.guidance_text}" names ${conflict.name}, which the exclusion "${conflict.exclusion}" leaves out.`
export const limitQuestion = limit => `No sheet of this questionnaire is named "${limit.sheet}".`

const limitPlace = limit => (limit.target === 'guidance' ? { guidance_line: limit.guidance_line } : { position: limit.position })

// The keys of the choices hold the texts too, so a choice never moves to another item after a reload.
// A conflict key also holds `lifts`, so a guidance limit is never sent after the line stops lifting the exclusion.
export const conflictKey = conflict => JSON.stringify(['conflict', conflict.guidance_line, conflict.position, conflict.guidance_text, conflict.exclusion, conflict.lifts])
export const limitKey = limit => JSON.stringify(['limit', limit.target, limitPlace(limit), limit.sheet])

// The sheet of a choice `{ picked, typed }`: the written name, else the one chosen from the list.
const sheetName = choice => String(choice?.typed ?? '').trim() || choice?.picked || ''

// The answer of one conflict from its choice `{ keep, picked, typed }`, or null when it is not complete.
function conflictAnswer(conflict, choice) {
  if (!choice?.keep) return null
  const answer = { guidance_line: conflict.guidance_line, position: conflict.position, text: conflict.guidance_text, keep: choice.keep }
  if (!needsSheet(choice.keep)) return answer
  const sheet = sheetName(choice)
  return sheet ? { ...answer, sheet } : null
}

// The answer of one sheet limit from its choice `{ picked, typed, remove }`: `to` is null when the limit is removed.
function limitAnswer(limit, choice) {
  const to = choice?.remove ? null : sheetName(choice)
  return to === '' ? null : { target: limit.target, ...limitPlace(limit), sheet: limit.sheet, to }
}

// True while a choice limits a side of a conflict and names no sheet, so a save would drop it.
export const sheetMissing = (conflicts, choices) => (conflicts || []).some(conflict => {
  const choice = choices?.[conflictKey(conflict)]
  return needsSheet(choice?.keep) && !sheetName(choice)
})

// The body of the answer route: one answer per open line, conflict and sheet limit that has a complete choice.
export function answersBody(baseVersion, lines, choices, conflicts, limits) {
  const body = {
    base_version: baseVersion,
    answers: (lines || []).map(line => checkAnswer(line, choices?.[line.position])).filter(Boolean),
  }
  const kept = (conflicts || []).map(conflict => conflictAnswer(conflict, choices?.[conflictKey(conflict)])).filter(Boolean)
  const moved = (limits || []).map(limit => limitAnswer(limit, choices?.[limitKey(limit)])).filter(Boolean)
  if (kept.length > 0) body.conflicts = kept
  if (moved.length > 0) body.limits = moved
  return body
}

export const answerCount = body => body.answers.length + (body.conflicts?.length ?? 0) + (body.limits?.length ?? 0)

const counted = (count, one, many) => (count > 0 ? `${count} ${count === 1 ? one : many}` : null)

// What is still open: the lines that are not clear, the conflicts and, on a run page, the sheet limits of its sheet check.
export function checkSummary(check, sheetCheck) {
  const parts = [
    counted((check?.lines || []).filter(line => line.outcome !== 'clear').length, 'line needs an answer.', 'lines need an answer.'),
    counted(check?.conflicts?.length ?? 0, 'conflict needs a choice.', 'conflicts need a choice.'),
    counted(sheetCheck?.limits?.length ?? 0, 'sheet limit names no sheet.', 'sheet limits name no sheet.'),
  ].filter(Boolean)
  return parts.length > 0 ? parts.join(' ') : 'Every line matches a document or a category.'
}

// A pick that is in the list already changes nothing, so the same document cannot be excluded twice.
export const pickExclusion = (entries, entry) => {
  const list = entries || []
  return list.some(item => exclusionKey(item) === exclusionKey(entry)) ? list : [...list, entry]
}

// The catalog entries of the sources still in the config, and how many left with a source.
export function dropSourceExclusions(entries, ids) {
  const list = entries || []
  const keep = new Set(ids || [])
  const kept = list.filter(entry => keep.has(entry.source_id))
  return { kept, dropped: list.length - kept.length }
}

// The sources and catalog picks after the Sources checkboxes changed. A new source takes its place by role; a source that left
// takes its catalog picks with it, and `notice` says how many (null when none left).
export function changeSources(form, ids, roles, names) {
  const { kept, dropped } = dropSourceExclusions(form.catalogExclusions, ids)
  const gone = (form.sources || []).filter(id => !(ids || []).includes(id)).map(id => names?.[id] ?? `Source #${id}`).join(', ')
  const notice = dropped === 0 ? null
    : `${dropped} ${dropped === 1 ? 'exclusion' : 'exclusions'} of ${gone} ${dropped === 1 ? 'was' : 'were'} removed with the source.`
  return { sources: orderSources(ids, roles), catalogExclusions: kept, notice }
}

// The sources of the form, in form order, that have a catalog to pick from: a toolkit source reads an index and lists no items.
export function catalogSources(ids, sources) {
  const byId = new Map((sources || []).map(source => [source.id, source]))
  return (ids || []).map(id => byId.get(id)).filter(source => source && source.type !== 'other_toolkit')
}

// The exclusion lines of a saved version. `missing` holds the positions whose catalog row left the catalog after a re-sync.
export function exclusionLines(exclusions, missing) {
  const gone = new Set(missing || [])
  return (exclusions || []).map((entry, position) => (gone.has(position)
    ? `${exclusionLabel(entry)} · ${MISSING_EXCLUSION}` : exclusionLabel(entry)))
}

// The stored shape of a catalog entry. The server sets the document name, and the `missing` mark is for the view only.
const catalogFields = entry => ({
  ...(entry.kind === 'document'
    ? { kind: 'document', source_id: entry.source_id, key: entry.key }
    : { kind: 'category', source_id: entry.source_id, category: entry.category }),
  ...(entry.sheet ? { sheet: entry.sheet } : {}),
})

// ---------------------------------------------------------------- source order

export const ORDER_REFUSED = 'A primary source stays above the additional sources.'
export const ORDER_PROBLEM = 'Primary sources come first.'

// `roles` is {source id: role}. A source with no known role counts as primary, as the server stores a new source.
const roleOf = (roles, id) => (roles?.[id] === 'additional' ? 'additional' : 'primary')

// True when no primary source comes after an additional one. No primary or only primary sources: any order.
export function sourcesOrdered(ids, roles) {
  let additionalSeen = false
  for (const id of ids || []) {
    if (roleOf(roles, id) === 'additional') additionalSeen = true
    else if (additionalSeen) return false
  }
  return true
}

// Primary sources first. The order inside each role stays, so a valid order comes back unchanged.
export function orderSources(ids, roles) {
  const list = ids || []
  return [...list.filter(id => roleOf(roles, id) === 'primary'), ...list.filter(id => roleOf(roles, id) === 'additional')]
}

// The order after the source at `from` moves to `to`. A move out of range, to the same place, or one that puts an additional
// source above a primary one gives back the same list object, so the caller can tell a refused move.
export function moveSource(ids, from, to, roles) {
  const list = ids || []
  const inRange = position => Number.isInteger(position) && position >= 0 && position < list.length
  if (!inRange(from) || !inRange(to) || from === to) return ids
  const next = [...list]
  const [moved] = next.splice(from, 1)
  next.splice(to, 0, moved)
  return sourcesOrdered(next, roles) ? next : ids
}

export const canMoveSource = (ids, from, to, roles) => moveSource(ids, from, to, roles) !== ids

const STEP = { up: -1, down: 1 }

// The arrow that gets the focus after an arrow move: the same arrow, or the other one of the row when the same one is now disabled,
// because a disabled button drops the focus. `ids` is the new order and `position` the new place of the moved source.
export function arrowAfterMove(ids, position, arrow, roles) {
  const can = name => canMoveSource(ids, position, position + STEP[name], roles)
  if (can(arrow)) return arrow
  const other = arrow === 'up' ? 'down' : 'up'
  return can(other) ? other : null
}

// One row of "Order of sources" per form source. A viewer gets no arrows and no drag.
export function orderRows(ids, roles, names, canEdit) {
  const list = ids || []
  return list.map((id, position) => {
    const name = names?.[id] ?? `Source #${id}`
    const arrow = (direction, to) => (canEdit ? { label: `Move ${name} ${direction}`, enabled: canMoveSource(list, position, to, roles) } : null)
    return { id, name, role: roleOf(roles, id), draggable: Boolean(canEdit), up: arrow('up', position - 1), down: arrow('down', position + 1) }
  })
}

// ---------------------------------------------------------------- the form

const validReferences = value => value !== '' && value != null
  && Number.isInteger(Number(value)) && Number(value) >= MIN_REFERENCES && Number(value) <= MAX_REFERENCES

// Only for a value that came from the server or the defaults; the form refuses a bad number before it sends (formProblems).
const clampReferences = value => {
  if (value === '' || value == null) return FALLBACK_REFERENCES
  const number = Math.round(Number(value))
  if (!Number.isFinite(number)) return FALLBACK_REFERENCES
  return Math.min(MAX_REFERENCES, Math.max(MIN_REFERENCES, number))
}

// A new form starts from the admin values of GET /configs/defaults (keys "run.max_references" and "run.show_suggestions").
export function emptyForm(defaults) {
  return {
    name: '', description: '', sources: [], exclusionsText: '', catalogExclusions: [], guidance: '', overallIds: [], groups: [],
    maxReferences: clampReferences(defaults?.['run.max_references'] ?? FALLBACK_REFERENCES),
    showSuggestions: defaults?.['run.show_suggestions'] !== false,
    changeNote: '', skippedContexts: [],
  }
}

const liveEntry = entry => entry != null && entry.context_id != null && !entry.deleted

// The form of the latest version of a config (the answer of GET /configs/<id>). A deleted context cannot be saved again,
// so it leaves the form and its name goes to `skippedContexts` for a notice. `roles` is {source id: role}: the sources open
// primary first, so a version that a later role change put out of order is saved in order next time. A catalog entry whose
// position is in `missing_exclusions` gets `missing: true` for the view.
export function formFromConfig(detail, defaults, roles) {
  const base = emptyForm(defaults)
  const latest = detail?.latest
  const missing = new Set(detail?.missing_exclusions || [])
  const stored = latest?.exclusions || []
  const contexts = detail?.contexts || { overall: [], groups: [] }
  const groups = (contexts.groups || []).map((item, uid) => ({
    uid, group: item.group || '', contextIds: (item.contexts || []).filter(liveEntry).map(entry => entry.context_id),
  }))
  const everyEntry = [...(contexts.overall || []), ...(contexts.groups || []).flatMap(item => item.contexts || [])]
  return {
    ...base,
    name: detail?.name || '', description: detail?.description || '',
    sources: orderSources(latest?.sources, roles),
    exclusionsText: exclusionsToText(stored),
    catalogExclusions: stored.flatMap((entry, position) => (isCatalogExclusion(entry) ? [{ ...entry, missing: missing.has(position) }] : [])),
    guidance: latest?.guidance || '',
    overallIds: (contexts.overall || []).filter(liveEntry).map(entry => entry.context_id),
    groups,
    maxReferences: clampReferences(latest?.answer_settings?.max_references ?? base.maxReferences),
    showSuggestions: latest?.answer_settings?.show_suggestions ?? base.showSuggestions,
    skippedContexts: everyEntry.filter(entry => !liveEntry(entry)).map(entry => entry.name || 'a deleted context'),
  }
}

// A new empty group. `uid` is a key for the list in the page; it never goes to the server.
export const addGroup = groups => [...groups, { uid: Math.max(-1, ...groups.map(item => item.uid ?? -1)) + 1, group: '', contextIds: [] }]

const unique = list => [...new Set(list)]

// The versioned fields of a save. An allow-list: the form has no other key, so no technical field can reach the server.
// The text lines go first, then the catalog entries in the order they were picked.
function versionFields(form) {
  const note = (form.changeNote || '').trim()
  return {
    sources: unique(form.sources || []),
    exclusions: [...textToExclusions(form.exclusionsText), ...(form.catalogExclusions || []).map(catalogFields)],
    guidance: form.guidance || '',
    overall_context_ids: unique(form.overallIds || []),
    group_contexts: (form.groups || [])
      .map(item => ({ group: (item.group || '').trim(), context_ids: unique(item.contextIds || []) }))
      .filter(item => item.group),
    answer_settings: { max_references: clampReferences(form.maxReferences), show_suggestions: Boolean(form.showSuggestions) },
    ...(note ? { change_note: note } : {}),
  }
}

// POST /configs: name and description are only sent on create. The server keeps them out of the versions.
export const createBody = form => ({
  name: (form.name || '').trim(), description: (form.description || '').trim() || null, ...versionFields(form),
})

// PUT /configs/<id>: the whole field set and the version the form was loaded from. This body is always a new version.
export const saveBody = (form, baseVersion) => ({ ...versionFields(form), base_version: baseVersion })

export const RENAME_NOTICE = 'Name and description saved. No new version was made.'

// What Save sends for a saved config. Only a new name or description, with every version field as loaded, is a rename:
// the server changes the config and makes no version, and `base_version` is not needed. Any other change, or no change at all,
// is a new version, and a new name or description rides in the same body. A deleted context counts as a change, because
// a save removes it from the version. Only the field the user changed is sent, so the other field keeps the value that
// another user may have saved since this form was loaded. A description cleared to blank is sent as null.
// `roles` are the ones the form opened with, so both sides of the compare are sorted the same way: a rename of a version
// that is out of order stays a rename.
export function saveRequest(form, config, defaults, roles) {
  const name = (form.name || '').trim()
  const description = (form.description || '').trim() || null
  const nameChanged = name !== (config?.name || '')
  const descriptionChanged = description !== ((config?.description || '').trim() || null)
  const changed = { ...(nameChanged ? { name } : {}), ...(descriptionChanged ? { description } : {}) }
  const loaded = formFromConfig(config, defaults, roles)
  const versionChanged = loaded.skippedContexts.length > 0 || JSON.stringify(versionFields(loaded)) !== JSON.stringify(versionFields(form))
  if ((nameChanged || descriptionChanged) && !versionChanged) return { renameOnly: true, body: changed }
  return { renameOnly: false, body: { ...saveBody(form, config.current_version), ...changed } }
}

// The message above the form after a save. A new version needs none: the page shows the new version number.
export const saveNotice = request => (request?.renameOnly ? RENAME_NOTICE : null)

// The messages for what the server would refuse, so the form can say so before the request. `roles` is {source id: role}.
export function formProblems(form, roles) {
  const problems = []
  if (!(form.name || '').trim()) problems.push('Give the config a name.')
  if (!validReferences(form.maxReferences)) problems.push(`Most references is a whole number from ${MIN_REFERENCES} to ${MAX_REFERENCES}.`)
  if ((form.sources || []).length > MAX_SOURCES) problems.push(`Pick at most ${MAX_SOURCES} sources.`)
  if (!sourcesOrdered(form.sources, roles)) problems.push(ORDER_PROBLEM)
  const lines = textToExclusions(form.exclusionsText)
  // The server counts the text lines and the catalog picks of a version together.
  const catalogCount = (form.catalogExclusions || []).length
  if (lines.length + catalogCount > MAX_EXCLUSIONS) {
    problems.push(catalogCount === 0 ? `Use at most ${MAX_EXCLUSIONS} exclusions, one per line.`
      : `Use at most ${MAX_EXCLUSIONS} exclusions, text lines and catalog picks together.`)
  }
  if (lines.some(line => line.text.length > MAX_EXCLUSION_CHARS)) problems.push(`Each exclusion is at most ${MAX_EXCLUSION_CHARS} characters.`)
  if ((form.guidance || '').length > MAX_GUIDANCE_CHARS) problems.push(`Guidance is at most ${MAX_GUIDANCE_CHARS} characters.`)
  if ((form.changeNote || '').length > MAX_NOTE_CHARS) problems.push(`The note is at most ${MAX_NOTE_CHARS} characters.`)
  if ((form.overallIds || []).length > MAX_CONTEXTS_PER_LEVEL) problems.push(`Pick at most ${MAX_CONTEXTS_PER_LEVEL} overall contexts.`)
  const names = (form.groups || []).map(item => (item.group || '').trim()).filter(Boolean)
  if (names.length > MAX_GROUPS) problems.push(`Use at most ${MAX_GROUPS} groups.`)
  if (new Set(names).size !== names.length) problems.push('Each group name appears once.')
  // versionFields drops a group with no name, so a nameless group that holds contexts must be refused, not saved without them.
  const groups = form.groups || []
  for (let position = 0; position < groups.length; position += 1) {
    if (!(groups[position].group || '').trim() && (groups[position].contextIds || []).length > 0) {
      problems.push(`Group ${position + 1} has contexts but no name. Give the group a name or remove its contexts.`)
    }
  }
  if ((form.groups || []).some(item => (item.contextIds || []).length > MAX_CONTEXTS_PER_LEVEL)) {
    problems.push(`Pick at most ${MAX_CONTEXTS_PER_LEVEL} contexts for a group.`)
  }
  return problems
}

// ---------------------------------------------------------------- compare

const LABELS = {
  sources: 'Sources', exclusions: 'Exclusions', guidance: 'Guidance', overall_context_version_ids: 'Overall contexts',
  group_contexts: 'Group contexts', answer_settings: 'Answer settings',
}
const NO_VALUE = '(empty)'

// {version id: context name} of the versions that GET /configs/<id>/versions/<n> returned (each holds `contexts` with names).
export function contextNames(versions) {
  const names = {}
  const add = entry => { if (entry && entry.version_id != null) names[entry.version_id] = entry.name || 'Deleted context' }
  for (const version of versions || []) {
    for (const entry of version?.contexts?.overall || []) add(entry)
    for (const group of version?.contexts?.groups || []) for (const entry of group.contexts || []) add(entry)
  }
  return names
}

const settingsText = value => {
  const refs = value?.max_references
  const shown = value?.show_suggestions
  const parts = []
  parts.push(`Max references ${refs ?? 'default'}`)
  parts.push(`Show suggestions ${shown === undefined ? 'default' : shown ? 'yes' : 'no'}`)
  return parts.join(' · ')
}

function itemText(field, item, names) {
  const context = id => names?.contexts?.[id] ?? `Context #${id}`
  if (field === 'sources') return names?.sources?.[item] ?? `Source #${item}`
  if (field === 'exclusions') return exclusionLabel(item)
  if (field === 'overall_context_version_ids') return context(item)
  if (field === 'group_contexts') {
    const list = (item?.context_version_ids || []).map(context).join(', ')
    return `${item?.group}: ${list || 'no contexts'}`
  }
  return String(item)
}

// The answer of GET /configs/<id>/compare turned into rows to show. `names` is {sources: {id: name}, contexts: {version id: name}}.
export function compareRows(changes, names) {
  return (changes || []).map(change => {
    const label = LABELS[change.field] || change.field
    if (Array.isArray(change.added) && Array.isArray(change.removed)) {
      // `updated` is the same context saved at another version: shown by its newer entry. An older answer has none.
      const updated = (change.updated || []).map(entry => itemText(change.field, entry?.new, names))
      return {
        field: change.field, label, kind: 'list',
        added: change.added.map(item => itemText(change.field, item, names)),
        removed: change.removed.map(item => itemText(change.field, item, names)),
        updated,
        reordered: change.added.length === 0 && change.removed.length === 0 && updated.length === 0,
      }
    }
    const show = value => (change.field === 'answer_settings' ? settingsText(value) : (value || NO_VALUE))
    return { field: change.field, label, kind: 'text', before: show(change.old), after: show(change.new) }
  })
}

// ---------------------------------------------------------------- runs

// The config line of a run: "No config", the name with the version and a link to the version page, or the name alone.
// A draft with no pinned version shows the latest one and may take a newer one at start, so it says "(at start)".
// A draft that holds a pinned version (made from a chosen version, or cloned) keeps it, so it says nothing more.
export function configLabel(run) {
  if (!run || run.config_id == null) return { text: 'No config', href: null }
  const name = run.config_name || `#${run.config_id}`
  if (run.config_version == null) return { text: `Config: ${name}`, href: null }
  const suffix = run.status === 'draft' && run.config_version_id == null ? ' (at start)' : ''
  return { text: `Config: ${name} · v${run.config_version}${suffix}`, href: `#configs/${run.config_id}/versions/${run.config_version}` }
}

// Sources and body of a new run. A config that lists sources fixes them: the server refuses other sources then.
// A config with no sources, or no config, leaves the picked sources.
export function runSources(config, picked) {
  const fromConfig = config?.latest?.sources || []
  if (fromConfig.length > 0) return { fromConfig: true, ids: [...fromConfig] }
  return { fromConfig: false, ids: [...(picked || [])] }
}

// What the New run page does when creating the draft fails. A 400 while the config fixes the sources means the config
// may have changed since the page loaded it (a source gone), so the page loads it again. The user presses Create again.
export function createFailure(err, fromConfig) {
  const text = err?.message || ''
  if (err?.status !== 400 || !fromConfig) return { reload: false, message: text }
  return { reload: true, message: `${text} The config may have changed since you opened this page. Check its sources and press Create again.`.trim() }
}

// `version` is the config version the page asks for (the switch of the New run page); the server pins it. It goes out only
// with a config and only as a number from 1 up, and the server refuses an unknown one.
export function runBody({ name, config, picked, extra, version }) {
  const { ids } = runSources(config, picked)
  const pinned = config?.id != null ? idText(version) : null
  return {
    name: (name || '').trim(), source_ids: ids, extra_context: (extra || '').trim() || undefined,
    config_id: config?.id ?? undefined, config_version: pinned ? Number(pinned) : undefined,
  }
}
