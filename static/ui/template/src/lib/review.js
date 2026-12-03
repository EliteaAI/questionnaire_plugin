// Node runs this module in the unit tests, so the import keeps its file extension.
import { formatLanguage } from './format.js'

// The server takes at most this many ids in one call (MAX_PAGE_SIZE in core/runs/serialize.py).
const MAX_MERGE_ROWS = 200

const count = (value, noun) => `${value.toLocaleString('en-US')} ${noun}${value === 1 ? '' : 's'}`

// `summary` is the one of GET /review.
export const summaryText = summary => (summary
  ? `${count(summary.questions, 'question')} in ${count(summary.groups, 'group')}, from ${count(summary.files, 'file')}. Language: ${formatLanguage(summary.language)}.`
  : '')

// Excel rows stay within one sheet. Word extraction gives each table and the plain text a sheet name of its own,
// so Word rows are held together by their group instead. Other file types have no merge rule.
export function canMerge(rows) {
  if (!(rows?.length >= 2 && rows.length <= MAX_MERGE_ROWS)) return false
  const [first] = rows
  const file = first.location?.file
  const name = String(file).toLowerCase()
  if (!rows.every(row => row.location?.file === file)) return false
  if (name.endsWith('.xlsx')) return rows.every(row => row.location.sheet === first.location.sheet)
  if (name.endsWith('.docx')) return rows.every(row => row.group === first.group)
  return false
}

// `lock` is the one of GET /review. Only the server decides whether a lock is still live, so the browser clock is
// never compared with `until`: another editor holds the list when there is an editor and the lock is not mine.
export function lockText(lock) {
  if (lock?.editor_id == null || lock.mine) return ''
  return `${lock.editor_name || `User ${lock.editor_id}`} is editing the questions. You can only read them.`
}

// The lock keeps a second editor out, so the page stays read only until its first claim answers and after a first
// claim that fails. A renewal that fails keeps the claim. A write built on an older read is refused by the server's
// revision check, so the browser never compares the age of the lock.
export const isReadOnly = (me, lock) => !(me?.can_edit && lock?.mine)
