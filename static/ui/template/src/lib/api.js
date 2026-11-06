// Runtime config and API client. The app is served through the platform proxy at
// <prefix>/ui_host/questionnaire/ui/<project_id>/ and its API lives at the same path with /api/.

const UI_PATH_RE = /^(.*\/ui_host\/questionnaire)\/ui\/([^/]+)/

export const ACCESS_DENIED_MESSAGE = "You don't have access to this project's Questionnaire app."
export const SESSION_EXPIRED_MESSAGE = 'Your session has ended. Sign in to ELITEA again and reload this page.'

export class ApiError extends Error {
  constructor(status, message) {
    super(message)
    this.status = status
  }

  get isAccessDenied() {
    return this.status === 401 || this.status === 403
  }
}

function pathMatch() {
  return window.location.pathname.match(UI_PATH_RE)
}

export function getConfig() {
  const injected = window.questionnaire_ui_config
  if (injected && injected.project_id != null) return injected
  const query = new URLSearchParams(window.location.search)
  const match = pathMatch()
  const fromPath = window.location.pathname.split('/').filter(Boolean).find(s => /^\d+$/.test(s))
  return {
    project_id: match ? match[2] : fromPath || import.meta.env.VITE_DEFAULT_PROJECT_ID || null,
    toolkit_id: query.get('toolkit_id') || import.meta.env.VITE_DEFAULT_TOOLKIT_ID || null,
    provider: 'questionnaire',
    user: null,
    ...(injected || {}),
  }
}

export function getApiBase() {
  const match = pathMatch()
  if (match) return `${match[1]}/api/${match[2]}`
  // Dev mode: the page is not served by the platform proxy, so call it explicitly.
  return `/app/ui_host/questionnaire/api/${getConfig().project_id}`
}

async function request(path, options = {}) {
  const response = await fetch(`${getApiBase()}${path}`, {
    credentials: 'same-origin',
    ...options,
    headers: { Accept: 'application/json', ...(options.headers || {}) },
  })
  if (response.status === 401 || response.status === 403) {
    throw new ApiError(response.status, ACCESS_DENIED_MESSAGE)
  }
  if (!response.ok) {
    throw new ApiError(response.status, `Request failed (${response.status}).`)
  }
  if (response.status === 204) return null
  // The platform answers an expired session with a redirect to its login page (HTML).
  const contentType = response.headers.get('content-type') || ''
  if (response.redirected || !contentType.includes('application/json')) {
    throw new ApiError(401, SESSION_EXPIRED_MESSAGE)
  }
  return response.json()
}

export const apiGet = (path, options) => request(path, options)

export const apiPost = (path, body, options) =>
  request(path, {
    ...options,
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body ?? {}),
  })

export const apiDelete = (path, options) => request(path, { ...options, method: 'DELETE' })
