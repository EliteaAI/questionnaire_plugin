// Runs the pure helpers of the UI and prints one JSON object. The pytest file test_ui_logic.py reads it.
import { tokensForCredential } from '../../static/ui/template/src/lib/oauthTokens.js'
import { clampPage, isSyncStillRunning, itemsNote } from '../../static/ui/template/src/lib/syncState.js'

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

console.log(JSON.stringify({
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
}))
