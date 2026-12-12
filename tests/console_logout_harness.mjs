/**
 * Drive the real console ApiClient.logout against an in-process fetch stand-in.
 *
 * The stand-in records the request the client actually builds. It does not
 * decide revocation; the pytest replays a matching logout on the real API.
 * stdout is one JSON object of booleans only — token values stay off the output.
 */
import { readFileSync } from 'node:fs';

const input = JSON.parse(readFileSync(0, 'utf8'));
const access = input.access_token;
const refresh = input.refresh_token;
const mode = input.mode === 'reject' ? 'reject' : 'ok';

const mem = new Map();
globalThis.localStorage = {
  getItem(key) {
    return mem.has(key) ? mem.get(key) : null;
  },
  setItem(key, value) {
    mem.set(key, String(value));
  },
  removeItem(key) {
    mem.delete(key);
  },
  clear() {
    mem.clear();
  },
  key(index) {
    return [...mem.keys()][index] ?? null;
  },
  get length() {
    return mem.size;
  },
};
globalThis.window = { location: { href: '' } };

localStorage.setItem('paseto_token', access);
localStorage.setItem('paseto_refresh_token', refresh);

function headerValue(headers, name) {
  if (!headers) return '';
  if (typeof headers.get === 'function') {
    return headers.get(name) || headers.get(name.toLowerCase()) || '';
  }
  const found = Object.keys(headers).find((key) => key.toLowerCase() === name.toLowerCase());
  return found ? String(headers[found]) : '';
}

function parseBody(body) {
  if (body == null) return null;
  if (typeof body === 'string') {
    try {
      return JSON.parse(body);
    } catch {
      return null;
    }
  }
  if (typeof body === 'object') return body;
  return null;
}

const calls = [];
globalThis.fetch = async (url, options = {}) => {
  const path = String(url);
  const parsed = parseBody(options.body);
  const authorization = headerValue(options.headers, 'authorization');
  calls.push({
    url: path,
    method: String(options.method || 'GET').toUpperCase(),
    authorization,
    refreshToken: parsed && typeof parsed.refresh_token === 'string' ? parsed.refresh_token : '',
    storageAccess: localStorage.getItem('paseto_token'),
    storageRefresh: localStorage.getItem('paseto_refresh_token'),
  });
  if (mode === 'reject') {
    throw new Error('network down');
  }
  return {
    ok: true,
    status: 200,
    json: async () => ({ detail: 'ok' }),
    text: async () => '',
  };
};

const mod = await import('../console-src/src/services/api-client.ts');
const client = mod.ApiClient.instance;
let thrown = false;
try {
  await client.logout();
} catch {
  thrown = true;
}

const logoutCall = calls.find(
  (call) => call.method === 'POST' && call.url.includes('/api/auth/logout'),
);

const report = {
  thrown,
  call_count: calls.length,
  has_logout_post: Boolean(logoutCall),
  auth_matches_stored_access: Boolean(
    logoutCall && logoutCall.authorization === `Bearer ${access}`,
  ),
  body_refresh_matches_stored: Boolean(logoutCall && logoutCall.refreshToken === refresh),
  storage_intact_at_request: Boolean(
    logoutCall
    && logoutCall.storageAccess === access
    && logoutCall.storageRefresh === refresh,
  ),
  cleared_access: localStorage.getItem('paseto_token') == null,
  cleared_refresh: localStorage.getItem('paseto_refresh_token') == null,
};

process.stdout.write(`${JSON.stringify(report)}\n`);
