const EMPTY = '–'

const dateFmt = new Intl.DateTimeFormat('en-GB', {
  day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
})

// "5 Nov 2026, 21:40"
export function formatDate(iso) {
  if (!iso) return EMPTY
  const date = new Date(iso)
  return Number.isNaN(date.getTime()) ? EMPTY : dateFmt.format(date).replace(' at ', ', ')
}

// "2 h 10 min", "1 h 05 min", "12 min", "45 s"
export function formatDuration(seconds) {
  if (seconds == null || Number.isNaN(Number(seconds))) return EMPTY
  const total = Math.round(Number(seconds))
  if (total < 60) return `${total} s`
  const hours = Math.floor(total / 3600)
  const minutes = Math.floor((total % 3600) / 60)
  if (hours === 0) return `${minutes} min`
  return `${hours} h ${String(minutes).padStart(2, '0')} min`
}

export function formatMoney(cost) {
  if (!cost || cost.amount == null) return EMPTY
  try {
    return new Intl.NumberFormat('en-US', { style: 'currency', currency: cost.currency || 'USD' }).format(cost.amount)
  } catch {
    return `${cost.amount} ${cost.currency || ''}`.trim()
  }
}

const tokenFmt = new Intl.NumberFormat('en-US')

// A token count from the server: a whole number from 0 up. Anything else counts as 0.
const tokenCount = value => {
  const number = Math.trunc(Number(value))
  return Number.isFinite(number) && number > 0 ? number : 0
}

// "$0.50 (estimate) · 1,500 tokens". The money is a price estimate, the tokens are measured, so the text says which is which.
// A run with no amount shows the tokens alone and a run with no tokens shows the estimate alone; nothing at all gives "–".
export function formatCost(cost) {
  if (!cost) return EMPTY
  const money = formatMoney(cost)
  const hasTokens = cost.tokens_in != null || cost.tokens_out != null
  const total = tokenCount(cost.tokens_in) + tokenCount(cost.tokens_out)
  const tokens = hasTokens ? `${tokenFmt.format(total)} ${total === 1 ? 'token' : 'tokens'}` : null
  if (money === EMPTY) return tokens || EMPTY
  return tokens ? `${money} (estimate) · ${tokens}` : `${money} (estimate)`
}

// Accepts a language name or an ISO code ("hu" -> "Hungarian").
export function formatLanguage(value) {
  if (!value) return EMPTY
  if (/^[a-z]{2,3}(-[A-Za-z]{2})?$/.test(value)) {
    try {
      return new Intl.DisplayNames(['en'], { type: 'language' }).of(value) || value
    } catch {
      return value
    }
  }
  return value
}

// "1.2 MB", "480 KB", "312 B"
export function formatSize(bytes) {
  if (bytes == null || Number.isNaN(Number(bytes))) return EMPTY
  const size = Number(bytes)
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${Math.round(size / 1024)} KB`
  return `${(size / 1024 / 1024).toFixed(1)} MB`
}

// "files_pending_sync" -> "Files pending sync"
export function formatLabel(value) {
  if (!value) return EMPTY
  const text = String(value).replace(/_/g, ' ')
  return text.charAt(0).toUpperCase() + text.slice(1)
}
