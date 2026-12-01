// Runs the pure helpers of the UI and prints one JSON object. The pytest file test_ui_logic.py reads it.
import { tokensForCredential } from '../../static/ui/template/src/lib/oauthTokens.js'
import { canMerge, isReadOnly, lockText, summaryText } from '../../static/ui/template/src/lib/review.js'
import { clampPage, isSyncStillRunning } from '../../static/ui/template/src/lib/syncState.js'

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

console.log(JSON.stringify({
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
}))
