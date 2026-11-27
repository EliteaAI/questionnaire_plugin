import { apiGet } from './api.js'

// The ELITEA page keeps each Microsoft sign-in of the user in the session storage of the tab, under
// "<credential uuid>:<authority>". The app is served from the same origin, so it can read the entries
// of one credential and send them with a SharePoint sync. They are never stored by the app.
export const TOKENS_STORAGE_KEY = 'elitea_mcp_tokens_v1'

// The platform treats a token as expired when its expiry time (ms since epoch) has passed; an entry with no expiry stays valid.
const isExpired = (entry, now) => Boolean(entry?.expires_at) && now > Number(entry.expires_at)

export function tokensForCredential(configurationUuid, storage = window.sessionStorage, now = Date.now()) {
  if (!configurationUuid) return {}
  let stored
  try {
    stored = JSON.parse(storage.getItem(TOKENS_STORAGE_KEY) || '{}')
  } catch {
    return {}
  }
  const prefix = `${configurationUuid}:`
  const tokens = {}
  for (const [key, entry] of Object.entries(stored || {})) {
    if (key.startsWith(prefix) && typeof entry?.access_token === 'string' && entry.access_token && !isExpired(entry, now)) {
      tokens[key] = { access_token: entry.access_token }
    }
  }
  return tokens
}

// Body of POST /sources/<id>/sync. Only a SharePoint source carries tokens, only those of its own credential.
export async function syncPayload(source) {
  const title = source?.type === 'sharepoint' ? source.credential?.elitea_title : null
  if (!title) return {}
  try {
    const { items = [] } = await apiGet('/sources/credentials')
    const tokens = tokensForCredential(items.find(item => item.elitea_title === title)?.configuration_uuid)
    return Object.keys(tokens).length > 0 ? { mcp_tokens: tokens } : {}
  } catch {
    // Without the picker answer the sync still starts; the platform then asks the user to sign in.
    return {}
  }
}
