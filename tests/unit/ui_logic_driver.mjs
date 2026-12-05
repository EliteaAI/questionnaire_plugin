// Runs the pure helpers of the UI and prints one JSON object. The pytest file test_ui_logic.py reads it.
import { tokensForCredential } from '../../static/ui/template/src/lib/oauthTokens.js'
import { canMerge, isReadOnly, lockText, summaryText } from '../../static/ui/template/src/lib/review.js'
import { clampPage, failedSources, isSyncStillRunning, itemsNote } from '../../static/ui/template/src/lib/syncState.js'
import * as configs from '../../static/ui/template/src/lib/configs.js'
import * as evaluations from '../../static/ui/template/src/lib/evaluations.js'
import { formatCost } from '../../static/ui/template/src/lib/format.js'
import { DATE_PRESETS, STATUS_FILTERS, runFilterQuery, starterLabel } from '../../static/ui/template/src/lib/runs.js'

const NOW = 1_000_000
const store = value => ({ getItem: () => JSON.stringify(value) })
const entries = {
  'u1:auth': { access_token: 'fresh', expires_at: NOW + 1 },
  'u1:old': { access_token: 'stale', expires_at: NOW - 1 },
  'u1:none': { access_token: 'no-expiry' },
  'u1:text': { access_token: 'text-expiry', expires_at: String(NOW + 5) },
  'u1:empty': { access_token: '', expires_at: NOW + 5 },
  'u2:auth': { access_token: 'other', expires_at: NOW + 5 },
}

const row = (file, sheet, group) => ({ group, location: { file, sheet, row: 1 } })
const sameRows = total => Array.from({ length: total }, () => row('q.xlsx', 'S1', 'G'))
const summary = (questions, groups, files, language) => ({ questions, groups, files, excluded: 0, duplicates: 0, language })
const lock = (editorId, editorName, mine) => ({ editor_id: editorId, editor_name: editorName, until: null, mine })
const editor = { can_edit: true }
const viewer = { can_edit: false }

const ROUTE_NAMES = ['runs', 'sources', 'contexts', 'configs', 'chat', 'settings', 'evaluations']

const fullForm = {
  name: ' Bank ', description: ' ', sources: [4, 2, 4], exclusionsText: ' no prices \r\n\n  ', guidance: 'Be formal',
  overallIds: [7, 7], groups: [{ uid: 0, group: ' Legal ', contextIds: [8, 8, 9] }, { uid: 1, group: '  ', contextIds: [1] }],
  maxReferences: '5', showSuggestions: false, changeNote: '  ', model: 'gpt', prompt: 'x', temperature: 1, owner_user_id: 3,
}
// fullForm keeps a nameless group with contexts to show that a save drops it; the form refuses such a group, so the
// problem checks start from the form without it.
const namedForm = { ...fullForm, groups: [fullForm.groups[0]] }

const savedConfig = {
  id: 3, name: 'Bank', description: 'For banks', current_version: 2,
  latest: {
    sources: [5, 6], exclusions: [{ kind: 'text', text: 'no prices' }, { kind: 'text', text: 'no dates' }], guidance: 'Be formal',
    answer_settings: { max_references: 4, show_suggestions: false },
  },
  contexts: {
    overall: [{ context_id: 1, version_id: 11, name: 'Company', deleted: false }, { context_id: 2, version_id: 12, name: 'Gone', deleted: true },
      { context_id: null, version_id: 13, name: null, deleted: true }],
    groups: [{ group: 'Legal', contexts: [{ context_id: 3, version_id: 14, name: 'Law', deleted: false }] }],
  },
}

// The same config with every context live, so a rename alone is possible.
const cleanConfig = {
  ...savedConfig,
  contexts: { overall: [savedConfig.contexts.overall[0]], groups: savedConfig.contexts.groups },
}
const emptyConfig = { id: 9, name: 'Empty', description: null, current_version: 0, latest: null, contexts: { overall: [], groups: [] } }

const requestsFor = (config, edit) => configs.saveRequest({ ...configs.formFromConfig(config, {}), ...edit }, config, {})
const withNotice = request => ({ ...request, notice: configs.saveNotice(request) })

const changes = [
  { field: 'sources', old: [1], new: [1, 2], added: [2], removed: [] },
  { field: 'exclusions', old: [], new: [{ kind: 'text', text: 'no prices' }], added: [{ kind: 'text', text: 'no prices' }], removed: [] },
  { field: 'guidance', old: null, new: 'Be formal' },
  { field: 'overall_context_version_ids', old: [11], new: [12], added: [12], removed: [11] },
  { field: 'group_contexts', old: [], new: [{ group: 'Legal', context_version_ids: [12, 99] }], added: [{ group: 'Legal', context_version_ids: [12, 99] }], removed: [] },
  { field: 'answer_settings', old: {}, new: { max_references: 5, show_suggestions: false } },
  { field: 'sources', old: [1, 2], new: [2, 1], added: [], removed: [] },
  { field: 'overall_context_version_ids', old: [11], new: [12], added: [], removed: [], updated: [{ context_id: 1, old: 11, new: 12 }] },
]

// Sources 1 and 2 are primary, 3 and 4 additional; a source with no known role counts as primary.
const roles = { 1: 'primary', 2: 'primary', 3: 'additional', 4: 'additional' }
const ordered = [1, 2, 3, 4]
const doc = (sourceId, key, name) => ({ kind: 'document', source_id: sourceId, key, name })
const cat = (sourceId, category) => ({ kind: 'category', source_id: sourceId, category })
// The stored order 3, 1 broke the rule after a role change; position 4 is a document that a re-sync removed.
const catalogConfig = {
  id: 5, name: 'Catalog', description: null, current_version: 3,
  latest: {
    sources: [3, 1],
    exclusions: [{ kind: 'text', text: 'a' }, doc(1, 'k1', 'Doc 1'), { kind: 'text', text: 'b' }, cat(3, 'Légal'), doc(1, 'k2', 'Gone doc')],
    guidance: '', answer_settings: { max_references: 3, show_suggestions: true },
  },
  missing_exclusions: [4],
  contexts: { overall: [], groups: [] },
}
const catalogForm = configs.formFromConfig(catalogConfig, {}, roles)
const moved = (ids, from, to) => {
  const next = configs.moveSource(ids, from, to, roles)
  return { order: next, refused: next === ids, can: configs.canMoveSource(ids, from, to, roles) }
}
// The arrow that keeps the focus after the move: the new order and the new place of the moved source.
const focusAfter = (ids, from, to, arrow) => configs.arrowAfterMove(configs.moveSource(ids, from, to, roles), to, arrow, roles)
const projectSources = [
  { id: 1, name: 'Files', type: 'uploaded_files' }, { id: 3, name: 'SharePoint', type: 'sharepoint' },
  { id: 4, name: 'Toolkit', type: 'other_toolkit' }, { id: 2, name: 'Wiki', type: 'confluence' },
]
const sourceNames = { 1: 'Files', 2: 'Wiki', 3: 'SharePoint', 4: 'Toolkit' }
const pickedForm = { sources: [1, 3], catalogExclusions: [doc(1, 'k1', 'Doc 1'), cat(3, 'Légal'), doc(1, 'k2', 'Doc 2')] }
const textLines = count => Array.from({ length: count }, (_, i) => `x${i}`).join('\n')
const picks = count => Array.from({ length: count }, (_, i) => doc(1, `k${i}`, `Doc ${i}`))

function catalogAnswers() {
  return {
    order: [
      configs.orderSources([3, 1, 4, 2], roles), configs.orderSources(ordered, roles), configs.orderSources([4, 3], roles),
      configs.orderSources([], roles), configs.orderSources(null, roles), configs.orderSources([9, 3, 8], roles),
      configs.orderSources([3, 1], undefined),
    ],
    ordered: [[], [1], [3], ordered, [3, 1], [1, 3, 2], [2, 1, 4, 3]].map(ids => configs.sourcesOrdered(ids, roles)),
    moves: {
      primaryDown: moved(ordered, 0, 1),
      primaryUp: moved(ordered, 1, 0),
      additionalDown: moved(ordered, 2, 3),
      additionalAbovePrimary: moved(ordered, 2, 1),
      primaryBelowAdditional: moved(ordered, 1, 2),
      dropOnTop: moved(ordered, 3, 0),
      dropPrimaryLast: moved(ordered, 0, 3),
      samePlace: moved(ordered, 1, 1),
      pastTheEnd: moved(ordered, 3, 4),
      beforeTheStart: moved(ordered, 0, -1),
      notANumber: moved(ordered, '1', 0),
      oneSource: moved([1], 0, 1),
      empty: moved([], 0, 0),
      allAdditional: moved([3, 4], 1, 0),
    },
    focus: {
      middle: focusAfter([1, 2, 5, 6], 2, 1, 'up'),
      middleDown: focusAfter([1, 2, 5, 6], 1, 2, 'down'),
      toFirst: focusAfter(ordered, 1, 0, 'up'),
      toLast: focusAfter(ordered, 2, 3, 'down'),
      belowLastPrimary: focusAfter([1, 2, 4, 3], 3, 2, 'up'),
      lastPrimary: focusAfter(ordered, 0, 1, 'down'),
      twoSources: focusAfter([1, 2], 1, 0, 'up'),
      noOtherMove: configs.arrowAfterMove([1, 3], 0, 'down', roles),
    },
    rows: {
      editor: configs.orderRows(ordered, roles, sourceNames, true),
      viewer: configs.orderRows([3, 1], roles, sourceNames, false),
      unknown: configs.orderRows([7], roles, {}, true),
      none: [configs.orderRows([], roles, sourceNames, true), configs.orderRows(null, roles, sourceNames, true)],
    },
    form: catalogForm,
    formNoRoles: configs.formFromConfig(catalogConfig, {}, undefined).sources,
    save: configs.saveBody(catalogForm, 3),
    rename: withNotice(configs.saveRequest({ ...catalogForm, name: 'New name' }, catalogConfig, {}, roles)),
    guidance: configs.saveRequest({ ...catalogForm, guidance: 'Be short' }, catalogConfig, {}, roles),
    removedPick: configs.saveRequest({ ...catalogForm, catalogExclusions: catalogForm.catalogExclusions.slice(1) }, catalogConfig, {}, roles),
    create: configs.createBody({ ...configs.emptyForm({}), name: 'N', sources: [1], catalogExclusions: [doc(1, 'k1', 'Doc 1')] }),
    drop: [
      configs.dropSourceExclusions(pickedForm.catalogExclusions, [3]),
      configs.dropSourceExclusions(pickedForm.catalogExclusions, []),
      configs.dropSourceExclusions(pickedForm.catalogExclusions, [1, 3]),
      configs.dropSourceExclusions(null, [1]),
      configs.dropSourceExclusions([cat(3, 'x')], null),
    ],
    change: {
      dropOne: configs.changeSources(pickedForm, [1], roles, sourceNames),
      dropTwo: configs.changeSources(pickedForm, [3], roles, sourceNames),
      addAdditional: configs.changeSources({ sources: [3], catalogExclusions: [] }, [3, 2], roles, sourceNames),
      addPrimary: configs.changeSources(pickedForm, [1, 3, 2], roles, sourceNames),
      dropAll: configs.changeSources(pickedForm, [], roles, sourceNames),
      noPicks: configs.changeSources({ sources: [1, 3] }, [1], roles, sourceNames),
    },
    pick: {
      added: configs.pickExclusion([doc(1, 'k1', 'Doc 1')], cat(3, 'Légal')),
      sameKeyOtherName: configs.pickExclusion([doc(1, 'k1', 'Doc 1')], doc(1, 'k1', 'Renamed')),
      sameKeyOtherSource: configs.pickExclusion([doc(1, 'k1', 'Doc 1')], doc(2, 'k1', 'Doc 1')),
      sameCategory: configs.pickExclusion([cat(3, 'Légal')], cat(3, 'Légal')),
      categoryCase: configs.pickExclusion([cat(3, 'Légal')], cat(3, 'LÉGAL')),
      first: configs.pickExclusion(null, doc(1, 'k1', 'Doc 1')),
    },
    labels: [
      { kind: 'text', text: 'no prices' }, doc(1, 'k1', 'Kérdőív 日本'), doc(1, 'k1', ''), cat(3, 'Légal'), cat(3, ''), null, {},
    ].map(configs.exclusionLabel),
    lines: [
      configs.exclusionLines(catalogConfig.latest.exclusions, catalogConfig.missing_exclusions),
      configs.exclusionLines([doc(1, 'k1', 'Doc 1')], undefined),
      configs.exclusionLines(null, [0]),
      configs.exclusionLines([cat(3, 'x')], [0, 7]),
    ],
    catalogSources: [
      configs.catalogSources([3, 4, 9, 1, 2], projectSources).map(source => source.id),
      configs.catalogSources([4], projectSources),
      configs.catalogSources(null, projectSources),
      configs.catalogSources([1], null),
    ],
    problems: {
      outOfOrder: configs.formProblems({ ...namedForm, sources: [3, 1] }, roles),
      inOrder: configs.formProblems({ ...namedForm, sources: [1, 3] }, roles),
      noRoles: configs.formProblems({ ...namedForm, sources: [3, 1] }),
      atCap: configs.formProblems({ ...namedForm, sources: [1], exclusionsText: textLines(150), catalogExclusions: picks(50) }, roles),
      overCap: configs.formProblems({ ...namedForm, sources: [1], exclusionsText: textLines(150), catalogExclusions: picks(51) }, roles),
      onlyPicksOverCap: configs.formProblems({ ...namedForm, sources: [1], exclusionsText: '', catalogExclusions: picks(201) }, roles),
      textOnlyOverCap: configs.formProblems({ ...namedForm, sources: [1], exclusionsText: textLines(201) }, roles),
    },
    compare: configs.compareRows([{
      field: 'exclusions', old: [cat(3, 'Légal')], new: [doc(1, 'k1', 'Doc 1')], added: [doc(1, 'k1', 'Doc 1')], removed: [cat(3, 'Légal')],
    }], {}),
  }
}

// A helper that throws gives its message in place of the answers, so the other answers of the driver still print.
const guarded = answers => {
  try {
    return answers()
  } catch (error) {
    return { error: String(error) }
  }
}

// The labels, the questions and the answer body of the exclusion check.
function checkAnswers() {
  const doc = (key, name) => ({ kind: 'document', source_id: 3, key, name, score: 0.9 })
  const category = count => ({ kind: 'category', source_id: 4, category: 'Policies', count })
  const lines = [
    { position: 0, text: 'SoA', outcome: 'clear', options: [doc('a', 'Statement of Applicability')] },
    { position: 2, text: 'policy', outcome: 'choose', options: [doc('p1', 'Policy A'), doc('p2', 'Policy B')] },
    { position: 3, text: 'xyz', outcome: 'none', options: [] },
    { position: 5, text: 'Ünï', outcome: 'choose', options: [category(2)] },
  ]
  const body = choices => configs.answersBody(4, lines, choices)
  return {
    labels: [
      configs.checkLineLabel(lines[0]), configs.checkLineLabel({ position: 1, text: 'P', outcome: 'clear', options: [category(1), category(12)] }),
      configs.checkLineLabel(lines[1]), configs.checkLineLabel(null), configs.checkLineLabel({ text: 'no outcome' }),
    ],
    optionLabels: [configs.checkOptionLabel(category(1)), configs.checkOptionLabel(category(0)), configs.checkOptionLabel(doc('k', ''))],
    questions: lines.map(configs.checkQuestion).concat([configs.checkQuestion(null)]),
    nothing: [body({}), body(null), body(undefined), configs.answersBody(4, null, {}), configs.answersBody(4, [], {})],
    pick: body({ 2: { pick: [doc('p2', 'Policy B')] } }),
    pickEmpty: body({ 2: { pick: [] } }),
    remove: body({ 3: { remove: true }, 2: { remove: false } }),
    rephrase: body({ 3: { rephrase: '  Information Security Policy  ' } }),
    rephraseBlank: body({ 3: { rephrase: '   ' } }),
    removeWins: body({ 3: { remove: true, rephrase: 'x', pick: [doc('p1', 'A')] } }),
    clearIgnored: body({ 0: { remove: true } }),
    category: body({ 5: { pick: [category(2)] } }),
    order: body({ 3: { remove: true }, 2: { pick: [doc('p1', 'Policy A')] }, 5: { remove: true } }).answers.map(a => a.position),
  }
}

// The conflict rows, the sheet limit rows and the picks that hold a sheet.
function conflictAnswers() {
  const conflict = { guidance_line: 1, guidance_text: 'Use the SoA.', position: 0, exclusion: 'SoA', name: 'SoA 2024.pdf', sheet: null, lifts: true }
  const second = { ...conflict, position: 2 }
  const limits = [{ target: 'guidance', guidance_line: 0, sheet: 'Legacy' }, { target: 'exclusion', position: 3, sheet: 'Régi 日本' }]
  const key = configs.conflictKey(conflict)
  const body = (choices, conflicts = [conflict, second], written = limits) => configs.answersBody(4, [], choices, conflicts, written)
  const missing = choice => configs.sheetMissing([conflict, second], { [key]: choice })
  const limited = { ...doc(1, 'k1', 'Doc 1'), sheet: 'Legacy' }
  const stored = [limited, doc(1, 'k1', 'Doc 1'), { ...cat(3, 'Légal'), sheet: 'Page 1' }, cat(3, 'x')]
  const form = configs.formFromConfig({ ...catalogConfig, latest: { ...catalogConfig.latest, exclusions: stored }, missing_exclusions: [] }, {}, roles)
  return {
    label: configs.conflictLabel(conflict),
    values: configs.CONFLICT_CHOICES.map(choice => choice.value),
    labels: configs.CONFLICT_CHOICES.map(choice => choice.label),
    questions: limits.map(configs.limitQuestion),
    summaries: [
      configs.checkSummary({ lines: [{ outcome: 'clear' }], conflicts: [] }, null),
      configs.checkSummary({ lines: [{ outcome: 'none' }, { outcome: 'clear' }], conflicts: [conflict] }, { limits: [limits[0]] }),
      configs.checkSummary({ lines: [{ outcome: 'none' }, { outcome: 'choose' }], conflicts: [conflict, second] }, { limits }),
      configs.checkSummary(undefined, undefined),
    ],
    pickLabels: [limited, stored[2], stored[1]].map(configs.exclusionLabel),
    twoSheets: configs.pickExclusion([limited], doc(1, 'k1', 'Doc 1')).length,
    sameSheet: configs.pickExclusion([limited], { ...limited, name: 'Renamed' }).length,
    saved: configs.saveBody(form, 3).exclusions,
    none: body({}),
    keep: body({ [key]: { keep: 'exclusion', typed: 'not sent' } }),
    noSheet: body({ [key]: { keep: 'limit_guidance', typed: '  ' } }),
    typed: body({ [key]: { keep: 'limit_exclusion', typed: ' Legacy ' } }),
    picked: body({ [configs.conflictKey(second)]: { keep: 'limit_guidance', picked: 'Page 1', typed: '' } }),
    limits: body({ [configs.limitKey(limits[0])]: { typed: ' Page 250 ' }, [configs.limitKey(limits[1])]: { remove: true } }),
    limitUnset: body({ [configs.limitKey(limits[0])]: { remove: false }, [configs.limitKey(limits[1])]: { picked: '' } }),
    stale: body({ [key]: { keep: 'exclusion' } }, [{ ...conflict, guidance_text: 'Use the SoA 2024.' }], []),
    lostLift: body({ [key]: { keep: 'limit_guidance', typed: 'Legacy' } }, [{ ...conflict, lifts: false }], []),
    missing: [missing(undefined), missing({ keep: 'guidance' }), missing({ keep: 'limit_guidance' }), missing({ keep: 'limit_exclusion', picked: 'A' })],
    counts: [body({}), body({ [key]: { keep: 'guidance' }, [configs.limitKey(limits[0])]: { remove: true } })].map(configs.answerCount),
  }
}

function configsAnswers() {
  return {
    conflicts: guarded(conflictAnswers),
    catalog: guarded(catalogAnswers),
    routes: ['#runs', '#runs/new', '#runs/new?config=5', '#runs/new?config=abc', '#runs/new?config=0', '#runs/12', '#runs/x', '#configs',
      '#configs/new', '#configs/7', '#configs/abc', '#configs/3/versions/2', '#configs/3/versions/0', '#configs/3/versions/x',
      '#configs/3/other/2', '#sources', '#bogus', '', null,
      '#evaluations', '#evaluations/5', '#evaluations/abc', '#evaluations/0', '#evaluations/compare?a=3&b=4',
      '#evaluations/compare', '#evaluations/compare?a=3', '#evaluations/compare?a=x&b=4', '#evaluations/compare?a=3&b=0'].map(hash => configs.parseHashRoute(hash, ROUTE_NAMES)),
    actions: [{ can_edit: true }, { can_edit: false }, {}, null, undefined].map(me => configs.configActions(me)),
    check: checkAnswers(),
    exclusions: {
      split: configs.textToExclusions('  a \r\n\n b\n   \nÜnï — 日本語'),
      empty: [configs.textToExclusions(''), configs.textToExclusions(null), configs.textToExclusions('\n \r\n')],
      back: configs.exclusionsToText([{ kind: 'text', text: 'a' }, { kind: 'text', text: 'b' }, { kind: 'x' }, null]),
      none: [configs.exclusionsToText(null), configs.exclusionsToText([])],
    },
    emptyForm: [undefined, {}, { 'run.max_references': 50, 'run.show_suggestions': false }, { 'run.max_references': 0 },
      { 'run.max_references': 'x' }, { 'run.max_references': 4.6 }].map(defaults => {
      const form = configs.emptyForm(defaults)
      return [form.maxReferences, form.showSuggestions]
    }),
    create: configs.createBody(fullForm),
    save: configs.saveBody(fullForm, 2),
    saveKeys: Object.keys(configs.saveBody(fullForm, 2)).sort(),
    references: ['5', 99, 0, -3, 'x', null, 7.4].map(maxReferences => configs.saveBody({ ...fullForm, maxReferences }, 0).answer_settings.max_references),
    noteKept: configs.saveBody({ ...fullForm, changeNote: ' typo fix ' }, 1).change_note,
    fromConfig: configs.formFromConfig(savedConfig, {}),
    fromNothing: configs.formFromConfig({ id: 9, name: 'Empty', description: null, current_version: 0, latest: null, contexts: { overall: [], groups: [] } },
      { 'run.max_references': 5, 'run.show_suggestions': false }),
    roundTrip: configs.saveBody(configs.formFromConfig(savedConfig, {}), 2),
    problems: {
      clean: configs.formProblems(namedForm, { create: true }),
      noName: configs.formProblems({ ...namedForm, name: ' ' }, { create: true }),
      noNameOnSave: configs.formProblems({ ...namedForm, name: '' }),
      spacesName: configs.formProblems({ ...namedForm, name: '   ' }),
      elevenSources: configs.formProblems({ ...namedForm, sources: Array.from({ length: 11 }, (_, i) => i + 1) }),
      tenSources: configs.formProblems({ ...namedForm, sources: Array.from({ length: 10 }, (_, i) => i + 1) }),
      manyExclusions: configs.formProblems({ ...namedForm, exclusionsText: Array.from({ length: 201 }, (_, i) => `x${i}`).join('\n') }),
      exactExclusions: configs.formProblems({ ...namedForm, exclusionsText: Array.from({ length: 200 }, (_, i) => `x${i}`).join('\n') }),
      longLine: configs.formProblems({ ...namedForm, exclusionsText: 'y'.repeat(2001) }),
      okLine: configs.formProblems({ ...namedForm, exclusionsText: 'y'.repeat(2000) }),
      guidance: configs.formProblems({ ...namedForm, guidance: 'g'.repeat(20001) }),
      note: configs.formProblems({ ...namedForm, changeNote: 'n'.repeat(501) }),
      duplicateGroup: configs.formProblems({ ...namedForm, groups: [{ group: 'A', contextIds: [] }, { group: ' A ', contextIds: [] }] }),
      unnamedGroupWithContexts: configs.formProblems({ ...namedForm, groups: [{ group: 'A', contextIds: [1] }, { group: '  ', contextIds: [5, 6] }] }),
      unnamedEmptyGroup: configs.formProblems({ ...namedForm, groups: [{ group: '', contextIds: [] }] }),
      blankReferences: configs.formProblems({ ...namedForm, maxReferences: '' }),
      zeroReferences: configs.formProblems({ ...namedForm, maxReferences: '0' }),
      elevenReferences: configs.formProblems({ ...namedForm, maxReferences: 11 }),
      fractionReferences: configs.formProblems({ ...namedForm, maxReferences: '2.5' }),
      textReferences: configs.formProblems({ ...namedForm, maxReferences: 'many' }),
      edgeReferences: [configs.formProblems({ ...namedForm, maxReferences: 1 }), configs.formProblems({ ...namedForm, maxReferences: '10' })],
      tooManyContexts: configs.formProblems({ ...namedForm, overallIds: Array.from({ length: 21 }, (_, i) => i + 1) }),
    },
    saveRequests: {
      renameName: withNotice(requestsFor(cleanConfig, { name: ' Bänk 日本 ' })),
      renameDescription: withNotice(requestsFor(cleanConfig, { description: 'New text' })),
      clearDescription: withNotice(requestsFor(cleanConfig, { description: '  ' })),
      renameAndGuidance: withNotice(requestsFor(cleanConfig, { name: 'Other', guidance: 'Be short' })),
      renameAndNote: withNotice(requestsFor(cleanConfig, { name: 'Other', changeNote: 'why' })),
      renameAndReferences: withNotice(requestsFor(cleanConfig, { name: 'Other', maxReferences: '5' })),
      guidanceOnly: withNotice(requestsFor(cleanConfig, { guidance: 'Be short' })),
      noChange: withNotice(requestsFor(cleanConfig, {})),
      spacesOnly: withNotice(requestsFor(cleanConfig, { name: '  Bank  ', description: ' For banks ' })),
      deletedContext: withNotice(requestsFor(savedConfig, { name: 'Other' })),
      renameNoVersion: withNotice(requestsFor(emptyConfig, { name: 'Still empty' })),
      noChangeNoVersion: withNotice(requestsFor(emptyConfig, {})),
      noNotice: [configs.saveNotice(null), configs.saveNotice(undefined)],
      text: configs.RENAME_NOTICE,
    },
    groupAdded: [configs.addGroup([]), configs.addGroup([{ uid: 4, group: 'a', contextIds: [] }, { uid: 2 }])],
    contextNames: configs.contextNames([
      { contexts: { overall: [{ version_id: 11, name: 'Company' }, { version_id: 12, name: null }], groups: [{ group: 'g', contexts: [{ version_id: 14, name: 'Law' }] }] } },
      {}, null,
    ]),
    compare: configs.compareRows(changes, { sources: { 2: 'Wiki' }, contexts: { 11: 'Company', 12: 'Law' } }),
    compareNone: [configs.compareRows([], {}), configs.compareRows(null, null)],
    labels: [
      { config_id: null }, { config_id: 4, config_name: 'Bank', config_version: 3, status: 'finished' },
      { config_id: 4, config_name: 'Bank', config_version: 3, status: 'draft' }, { config_id: 4, config_name: 'Bank', config_version: null, status: 'draft' },
      { config_id: 4, config_name: null, config_version: 2, status: 'finished' },
    ].map(run => configs.configLabel(run)).concat([configs.configLabel(null), configs.configLabel({})]),
    runSources: [
      configs.runSources(null, [1, 2]), configs.runSources({ latest: null }, [1]), configs.runSources({ latest: { sources: [] } }, [3]),
      configs.runSources({ latest: { sources: [7, 8] } }, [1, 2]),
    ],
    createFailure: [
      configs.createFailure({ status: 400, message: 'unknown sources: [7]' }, true),
      configs.createFailure({ status: 400, message: 'unknown sources: [7]' }, false),
      configs.createFailure({ status: 500, message: 'Server error' }, true),
      configs.createFailure({ status: 400 }, true),
      configs.createFailure(null, true),
    ],
    runBody: [
      configs.runBody({ name: ' Q1 ', config: { id: 4, latest: { sources: [7] } }, picked: [1], extra: ' ' }),
      configs.runBody({ name: 'Q2', config: null, picked: [1, 2], extra: 'bank' }),
      configs.runBody({ name: 'Q3', config: { id: 5, latest: null }, picked: [2], extra: '' }),
    ],
  }
}

const goldForm = {
  ...evaluations.emptyMappingForm(), sheetMode: 'all', name: ' Brind ', number: 'd', question: 'E', answer: 'g', documents: 'H', locations: 'I',
  notFoundText: ' Not Found \n\nnot found\n', gapText: 'n/a',
}

const scoresOf = overrides => ({
  coverage: 0.5, reference_accuracy: 0.25, flag_rate: 0, error_rate: 0.1, not_found_agreement: null, gold_with_answer: 8,
  gold_gaps: 3, gaps_answered: 1, gold_no_info: 2, false_not_found: 1, false_not_found_rate: 0.125, false_positive: 0,
  false_positive_rate: 0, references_cited: 4, ...overrides,
})

const listItem = (id, goldSetId, runId) => ({ id, gold_set_id: goldSetId, run_id: runId })

function evaluationsAnswers() {
  return {
    mapping: evaluations.mappingFromForm(goldForm),
    mappingDefault: evaluations.mappingFromForm(evaluations.emptyMappingForm()),
    mappingPicked: evaluations.mappingFromForm({ ...goldForm, sheetMode: 'pick', pickedSheets: ['Legal', 'Tech'], headerRow: '3', documents: '', group: 'b' }),
    mappingNoText: evaluations.mappingFromForm({ ...goldForm, notFoundText: '', gapText: '' }),
    problems: {
      clean: evaluations.mappingProblems(goldForm),
      empty: evaluations.mappingProblems({ ...evaluations.emptyMappingForm(), number: '', question: '', answer: '' }),
      noName: evaluations.mappingProblems({ ...goldForm, name: '   ' }),
      longName: [evaluations.mappingProblems({ ...goldForm, name: 'n'.repeat(255) }), evaluations.mappingProblems({ ...goldForm, name: 'n'.repeat(256) })],
      headerRows: ['0', '1', '50', '51', '', '2.5', 'x', '-1'].map(headerRow => evaluations.mappingProblems({ ...goldForm, headerRow })),
      columns: ['A', 'XFD', 'XFE', 'AB1', '1', 'ÄB', ' c '].map(question => evaluations.mappingProblems({ ...goldForm, question })),
      duplicateColumn: evaluations.mappingProblems({ ...goldForm, question: 'D' }),
      sameLettersOtherCase: evaluations.mappingProblems({ ...goldForm, answer: 'e' }),
      pickNothing: evaluations.mappingProblems({ ...goldForm, sheetMode: 'pick', pickedSheets: [] }),
      separators: ['', ';', ';;;;;', ';;;;;;'].map(separator => evaluations.mappingProblems({ ...goldForm, separator })),
      bothLists: evaluations.mappingProblems({ ...goldForm, notFoundText: 'None', gapText: ' none ' }),
      manyValues: [20, 21].map(count => evaluations.mappingProblems({ ...goldForm, gapText: Array.from({ length: count }, (_, i) => `g${i}`).join('\n') })),
      longValue: [100, 101].map(count => evaluations.mappingProblems({ ...goldForm, gapText: 'v'.repeat(count) })),
    },
    columnLetters: ['A', 'z', 'XFD', 'XFE', 'AAAA', '', null, 7, 'A1'].map(value => evaluations.isColumn(value)),
    preview: evaluations.previewColumns({ rows: [{ row: 1, cells: { AA: 'x', B: 'y' } }, { row: 2, cells: { A: 'z', B: 'w' } }] }),
    previewNone: [evaluations.previewColumns(null), evaluations.previewColumns({})],
    metrics: [
      evaluations.formatMetric(0.5, 'rate'), evaluations.formatMetric(0, 'rate'), evaluations.formatMetric(3, 'count'),
      evaluations.formatMetric(null, 'rate'), evaluations.formatMetric(undefined, 'count'), evaluations.formatMetric('0.5', 'rate'),
    ],
    changes: [
      evaluations.formatChange(0.05, 'rate'), evaluations.formatChange(-0.0123, 'rate'), evaluations.formatChange(0, 'rate'),
      evaluations.formatChange(2, 'count'), evaluations.formatChange(-3, 'count'), evaluations.formatChange(null, 'count'),
    ],
    grades: [
      evaluations.gradeRows(scoresOf({ correctness: { correct: 5, partly_correct: 2, wrong: 1, correct_rate: 0.625, partly_correct_rate: 0.25, wrong_rate: 0.125 } })),
      evaluations.gradeRows(scoresOf({ correctness: { correct: 0 } })),
      evaluations.gradeRows(scoresOf({})), evaluations.gradeRows(null),
    ],
    scoreRows: evaluations.scoreRows(scoresOf({})),
    scoreRowsNone: [evaluations.scoreRows(null), evaluations.scoreRows(undefined)],
    gapCounts: [evaluations.gapCounts(scoresOf({})), evaluations.gapCounts(null), evaluations.gapCounts({ gold_gaps: 0, gold_no_info: 4 })],
    compareProblems: [
      evaluations.compareProblem(listItem(1, 5, 9), listItem(2, 5, 10)), evaluations.compareProblem(listItem(1, 5, 9), listItem(2, 6, 9)),
      evaluations.compareProblem(listItem(1, 5, 9), listItem(1, 5, 9)), evaluations.compareProblem(null, listItem(1, 5, 9)),
      evaluations.compareProblem(listItem(1, 5, 9), undefined),
    ],
    compareRows: evaluations.compareRows({ metrics: [
      { key: 'coverage', label: 'Coverage', kind: 'rate', a: 0.5, b: 0.75, change: 0.25 },
      { key: 'flag_rate', label: 'Flag rate', kind: 'rate', a: 0.2, b: 0.1, change: -0.1 },
      { key: 'gold_gaps', label: 'Gaps (not scored)', kind: 'count', a: 3, b: 3, change: 0 },
      { key: 'error_rate', label: 'Error rate', kind: 'rate', a: null, b: 0.1, change: null },
    ] }),
    compareRowsNone: [evaluations.compareRows(null), evaluations.compareRows({})],
    questions: evaluations.questionRows({ questions: {
      better: 2, worse: 1, same: 5, only_a: 0, only_b: 3,
      rows: [
        { group: 'Legal', client_number: '1.1', a: 'wrong', b: 'ok', a_grade: 'Wrong', b_grade: 'Correct', change: 'better' },
        { group: '', client_number: '2', a: 'ok', b: 'false_not_found', a_grade: null, b_grade: null, change: 'worse' },
        { group: 'X', client_number: '3', a: 'strange', b: null, change: 'worse' },
        { group: 'Y', client_number: '4', a: 'ok', b: 'reference_miss', a_grade: 'Correct', b_grade: 'Correct', change: 'worse' },
      ],
    } }),
    questionsNone: [evaluations.questionRows(null), evaluations.questionRows({ questions: { better: 0, worse: 0, same: 0, only_a: 0, only_b: 0, rows: [] } })],
    worst: [
      evaluations.worstRows({ worst: [
        { group: 'Legal', client_number: '1.1', outcome: 'wrong', grade: 'Wrong' },
        { group: '', client_number: '2', outcome: 'reference_miss', grade: null },
        { group: 'X', client_number: '3', outcome: 'strange' },
      ] }),
      evaluations.worstRows({ worst: [] }), evaluations.worstRows({ version: 1 }), evaluations.worstRows(null), evaluations.worstRows({ worst: 'x' }),
    ],
    unscored: [
      evaluations.unscoredRows({ unscored_groups: [{ group: 'Site', questions: 3 }, { group: '', questions: 1 }, { group: 'Z' }] }),
      evaluations.unscoredRows({ unscored_groups: [] }), evaluations.unscoredRows({ version: 1 }), evaluations.unscoredRows(null),
    ],
    wait: {
      newest: [evaluations.newestId([listItem(4, 5, 9), listItem(7, 5, 9), listItem(9, 6, 9), listItem(8, 5, 10)], 5, 9),
        evaluations.newestId([], 5, 9), evaluations.newestId(null, 5, 9)],
      appeared: [
        evaluations.evaluationAppeared([listItem(8, 5, 9)], 5, 9, 7), evaluations.evaluationAppeared([listItem(7, 5, 9)], 5, 9, 7),
        evaluations.evaluationAppeared([listItem(12, 6, 9), listItem(13, 5, 10)], 5, 9, 7), evaluations.evaluationAppeared([], 5, 9, 0),
        evaluations.evaluationAppeared([listItem(1, 5, 9)], 5, 9, 0),
      ],
      keepWaiting: [0, evaluations.POLL_LIMIT_MS - 1, evaluations.POLL_LIMIT_MS].map(ms => evaluations.keepWaiting(ms)),
      limits: [evaluations.POLL_MS, evaluations.POLL_LIMIT_MS],
    },
    sampleSize: ['0', 0, 50, '200', 201, -1, '', null, '2.5', 'x'].map(value => evaluations.sampleSizeProblem(value)),
  }
}

// The history helpers of the Runs page. `now` is a fixed instant, so the day presets do not depend on the clock.
function historyAnswers() {
  const now = new Date('2026-12-04T23:30:00Z')
  const query = (filters, at = now) => runFilterQuery(filters, at)
  const cost = (amount, tokensIn, tokensOut, currency = 'USD') => formatCost({ amount, currency, tokens_in: tokensIn, tokens_out: tokensOut })
  return {
    statusFilters: STATUS_FILTERS.map(item => [item.key, item.label]),
    datePresets: DATE_PRESETS.map(item => [item.key, item.label]),
    query: {
      none: [query({}), query(null), query(undefined), query({ state: 'all', datePreset: 'any', search: '   ' })],
      full: query({ state: 'running', configId: '4', startedBy: 7, datePreset: 'last7', search: ' Bank ' }),
      presets: ['today', 'last7', 'last30', 'last90'].map(datePreset => query({ datePreset })),
      // 00:10 at +02:00 is still the day before in UTC; the year boundary moves the day back into December
      utcDay: query({ datePreset: 'today' }, new Date('2026-12-04T00:10:00+02:00')),
      yearBoundary: query({ datePreset: 'last7' }, new Date('2027-01-03T12:00:00Z')),
      unknownState: query({ state: 'draft' }),
      wrongTypes: query({ state: ['running'], configId: [3], startedBy: { id: 1 }, datePreset: ['today'], search: ['x'] }),
      badIds: ['0', '-1', 'abc', '1e3', '3.5', ' 3', '1234567890123456', '', null, true].map(configId => query({ configId })),
      goodIds: ['1', '999999999999999', 5].map(startedBy => query({ startedBy })),
      unknownPreset: query({ datePreset: 'last365' }),
      // the text is cut at 200 characters, a character counted once also when it is outside the Basic Multilingual Plane
      searchLimit: [200, 201, 2000].map(count => new URLSearchParams(query({ search: 'a'.repeat(count) })).get('q').length),
      searchWide: new URLSearchParams(query({ search: '😀'.repeat(201) })).get('q').length / 2,
      searchTexts: ['Zsófia 日本', '50%_off', 'a&b=c', 'tab\there', 'nul\u0000byte'].map(search => query({ search })),
    },
    cost: {
      usual: cost(0.5, 1200, 300),
      zero: cost(0, 0, 0),
      oneToken: cost(0.01, 1, 0),
      large: cost(12.3456, 12_000_000, 345_678),
      badTokens: cost(1, 'x', null),
      negativeTokens: cost(1, -5, 10),
      noAmount: [formatCost({ currency: 'USD', tokens_in: 4, tokens_out: 1 }), formatCost({ amount: null, tokens_in: 4, tokens_out: 1 })],
      noTokens: [formatCost({ amount: 0.5, currency: 'USD' }), formatCost({ amount: 0.5, currency: 'USD', tokens_in: null, tokens_out: null })],
      badCurrency: cost(0.5, 1, 1, 'ZZZZ'),
      empty: [formatCost(null), formatCost(undefined), formatCost({})],
    },
    starter: [
      starterLabel({ started_by: 7, started_by_name: 'Zsófia Őri' }),
      starterLabel({ started_by: 7, started_by_name: '  Ann  ' }),
      starterLabel({ started_by: 7, started_by_name: null }),
      starterLabel({ started_by: 7, started_by_name: '   ' }),
      starterLabel({ started_by: 0 }),
      starterLabel({ started_by: null, started_by_name: null }),
      starterLabel({}),
      starterLabel(null),
    ],
    newRunRoutes: [
      '#runs/new?config=3&version=2', '#runs/new?version=2&config=3', '#runs/new?config=3&version=0', '#runs/new?config=3&version=x',
      '#runs/new?config=3&version=2.5', '#runs/new?config=3&version=', '#runs/new?version=2', '#runs/new?config=abc&version=2',
      '#runs/new?config=3&version=1234567890123456', '#runs/new?config=3',
      '#runs/new?config=3&version=3000000000', '#runs/new?config=3&version=2147483647', '#runs/new?config=3&version=2147483648',
    ].map(hash => configs.parseHashRoute(hash, ROUTE_NAMES)),
    pinnedLabels: [
      { config_id: 4, config_name: 'Bank', config_version: 3, config_version_id: 11, status: 'draft' },
      { config_id: 4, config_name: 'Bank', config_version: 3, config_version_id: null, status: 'draft' },
      { config_id: 4, config_name: 'Bank', config_version: 3, config_version_id: 11, status: 'finished' },
    ].map(run => configs.configLabel(run)),
    versionBodies: [
      configs.runBody({ name: 'Q', config: { id: 4, latest: { sources: [7] } }, picked: [], version: 2 }),
      configs.runBody({ name: 'Q', config: { id: 4, latest: { sources: [7] } }, picked: [], version: '2' }),
      configs.runBody({ name: 'Q', config: { id: 4, latest: { sources: [7] } }, picked: [], version: null }),
      configs.runBody({ name: 'Q', config: { id: 4, latest: { sources: [7] } }, picked: [], version: '0' }),
      configs.runBody({ name: 'Q', config: { id: 4, latest: { sources: [7] } }, picked: [], version: 'x' }),
      configs.runBody({ name: 'Q', config: null, picked: [1], version: 2 }),
    ],
  }
}

console.log(JSON.stringify({
  history: historyAnswers(),
  evaluations: evaluationsAnswers(),
  summaries: {
    many: summaryText(summary(312, 3, 2, 'hu')),
    one: summaryText(summary(1, 1, 1, 'English')),
    none: summaryText(summary(0, 0, 0, null)),
    large: summaryText(summary(3400, 12, 1, 'de')),
    notLoaded: [summaryText(undefined), summaryText(null)],
  },
  merge: {
    excelAcrossGroups: canMerge([row('q.xlsx', 'S1', 'A'), row('q.xlsx', 'S1', 'B')]),
    excelAcrossSheets: canMerge([row('q.xlsx', 'S1', 'A'), row('q.xlsx', 'S2', 'A')]),
    wordAcrossParts: canMerge([row('q.docx', 'Text', 'Security'), row('q.docx', 'Table 1', 'Security'), row('q.docx', 'Table 2', 'Security')]),
    wordAcrossGroups: canMerge([row('q.docx', 'Table 1', 'Security'), row('q.docx', 'Table 1', 'Privacy')]),
    wordWithoutGroup: canMerge([row('q.docx', 'Text', null), row('q.docx', 'Table 1', null)]),
    wordOneWithoutGroup: canMerge([row('q.docx', 'Text', 'Security'), row('q.docx', 'Text', null)]),
    twoExcelFiles: canMerge([row('a.xlsx', 'S1', 'A'), row('b.xlsx', 'S1', 'A')]),
    twoWordFiles: canMerge([row('a.docx', 'Text', 'A'), row('b.docx', 'Text', 'A')]),
    lastRowDiffers: canMerge([...sameRows(2), row('q.xlsx', 'S2', 'G')]),
    upperCaseExcel: canMerge([row('İ.XLSX', 'S1', 'A'), row('İ.XLSX', 'S1', 'B')]),
    upperCaseWord: canMerge([row('Q.DOCX', 'Text', 'A'), row('Q.DOCX', 'Table 1', 'A')]),
    nonAscii: canMerge([row('Kérdőív.xlsx', 'Лист 1', 'A'), row('Kérdőív.xlsx', 'Лист 1', 'B')]),
    lastSuffixDecides: canMerge([row('q.xlsx.docx', 'Text', 'A'), row('q.xlsx.docx', 'Table 1', 'A')]),
    otherType: canMerge([row('q.pdf', 'S1', 'A'), row('q.pdf', 'S1', 'A')]),
    noLocation: canMerge([{ group: 'A', location: {} }, { group: 'A', location: {} }]),
    laterRowWithoutLocation: canMerge([row('q.docx', 'Text', 'A'), { group: 'A' }]),
    noRows: [canMerge([]), canMerge(undefined), canMerge(null)],
    oneRow: canMerge(sameRows(1)),
    twoRows: canMerge(sameRows(2)),
    atCap: canMerge(sameRows(200)),
    overCap: canMerge(sameRows(201)),
  },
  lockTexts: {
    free: lockText(lock(null, null, false)),
    mine: lockText(lock(7, 'Zsófia Őri', true)),
    other: lockText(lock(7, 'Zsófia Őri', false)),
    noName: lockText(lock(7, null, false)),
    emptyName: lockText(lock(0, '', false)),
    notLoaded: [lockText(undefined), lockText(null)],
  },
  readOnly: {
    holder: isReadOnly(editor, lock(7, 'A', true)),
    otherHolds: isReadOnly(editor, lock(8, 'B', false)),
    notClaimed: isReadOnly(editor, lock(null, null, false)),
    lockNotLoaded: isReadOnly(editor, undefined),
    viewer: isReadOnly(viewer, lock(null, null, false)),
    viewerMarkedMine: isReadOnly(viewer, lock(7, 'A', true)),
    userNotLoaded: isReadOnly(undefined, lock(7, 'A', true)),
  },
  configs: configsAnswers(),
  tokens: Object.keys(tokensForCredential('u1', store(entries), NOW)).sort(),
  atExpiry: Object.keys(tokensForCredential('u1', store({ 'u1:a': { access_token: 't', expires_at: NOW } }), NOW)),
  noCredential: tokensForCredential('', store(entries), NOW),
  clamp: [clampPage(3, 120, 50), clampPage(3, 101, 50), clampPage(0, 0, 50), clampPage(1, 50, 50), clampPage(2, 51, 50)],
  stillRunning: [502, 504, 500, 409, 400, 0].map(status => isSyncStillRunning({ status })),
  stillRunningBody: [
    isSyncStillRunning({ status: 502, body: { ok: false, error: 'platform down' } }),
    isSyncStillRunning({ status: 502, body: null }),
    isSyncStillRunning({ status: 504, body: null }),
    isSyncStillRunning({ status: 504, body: { ok: false, error: 'x' } }),
  ],
  stillRunningNone: [isSyncStillRunning(null), isSyncStillRunning(undefined), isSyncStillRunning(new Error('x'))],
  itemsNote: [
    itemsNote({ listed: true, total: 120, offset: 50, items: new Array(50).fill({}) }),
    itemsNote({ listed: true, total: 3, offset: 0, items: [{}, {}, {}] }),
    itemsNote({ listed: true, total: 0, offset: 0, items: [] }),
    itemsNote({ listed: true, total: 5, offset: 10, items: [] }),
    itemsNote({ listed: false, total: 0, offset: 0, items: [] }),
    itemsNote(null),
  ],
  failedSources: [
    failedSources({ sources: { 1: { name: 'A', decision: 'sync_failed', error: 'e1', reusable: true, index_name: 'i' }, 2: { name: 'B', decision: 'clean_reindex', index_name: 'j' } } }),
    failedSources({ sources: { 1: { name: 'A', decision: 'sync_failed', error: 'e1', reusable: false, index_name: 'stale' } } }),
    failedSources({ sources: { 1: { name: 'A', decision: 'sync_failed', reusable: false }, 2: { name: 'B', decision: 'clean_reindex', index_name: 'j' } } }),
    failedSources({ sources: { 1: { decision: 'sync_failed', reusable: true } } }),
    failedSources({ sources: {} }),
    failedSources(null),
    failedSources({ sources: { 4: { name: 'Same', decision: 'sync_failed', reusable: true, index_name: 'i' }, 7: { name: 'Same', decision: 'sync_failed', reusable: false } } }),
  ],
}))
