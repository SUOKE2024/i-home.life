/**
 * Console sign-out must revoke the stored refresh family on the server
 * before it deletes the on-device copies.
 *
 * Run: node --experimental-strip-types console-src/tests/logout-revokes-refresh-family.test.mjs
 *
 * The values below are obvious placeholders, not credentials.
 */
import assert from 'node:assert/strict';
import { apiClient } from '../src/services/api-client.ts';

const ACCESS = 'access-token-placeholder';
const REFRESH = 'refresh-token-placeholder';
const ACCESS_KEY = 'paseto_token';
const REFRESH_KEY = 'paseto_refresh_token';

const store = new Map();
globalThis.localStorage = {
  getItem(key) {
    return store.has(key) ? store.get(key) : null;
  },
  setItem(key, value) {
    store.set(key, String(value));
  },
  removeItem(key) {
    store.delete(key);
  },
  clear() {
    store.clear();
  },
};

function installFetch(status) {
  const calls = [];
  globalThis.fetch = async (url, options = {}) => {
    const bodyText = typeof options.body === 'string' ? options.body : '';
    let json = null;
    try {
      json = bodyText ? JSON.parse(bodyText) : null;
    } catch {
      json = null;
    }
    calls.push({
      url: String(url),
      method: options.method ?? 'GET',
      headers: options.headers ?? {},
      json,
      accessAtCall: store.get(ACCESS_KEY) ?? null,
      refreshAtCall: store.get(REFRESH_KEY) ?? null,
    });
    return new Response(JSON.stringify({ detail: status === 200 ? '登出成功' : '登出失败' }), {
      status,
      headers: { 'Content-Type': 'application/json' },
    });
  };
  return calls;
}

function seedSession() {
  store.clear();
  apiClient.setTokens(ACCESS, REFRESH);
}

function logoutCall(calls) {
  return calls.find((call) => String(call.url).endsWith('/api/auth/logout'));
}

async function signOutRevokesBeforeClearing() {
  seedSession();
  const calls = installFetch(200);
  await apiClient.logout();

  const logout = logoutCall(calls);
  assert.ok(logout, 'sign-out must POST /api/auth/logout');
  assert.equal(logout.method, 'POST');
  const authorization = logout.headers.Authorization ?? logout.headers.authorization;
  assert.equal(authorization, `Bearer ${ACCESS}`);
  assert.equal(logout.json?.refresh_token, REFRESH);
  assert.equal(logout.accessAtCall, ACCESS);
  assert.equal(logout.refreshAtCall, REFRESH);
  assert.equal(store.get(ACCESS_KEY), undefined);
  assert.equal(store.get(REFRESH_KEY), undefined);
}

async function signOutKeepsTokensWhenRevokeFails() {
  seedSession();
  const calls = installFetch(500);
  await apiClient.logout();

  const logout = logoutCall(calls);
  assert.ok(logout, 'sign-out must still contact /api/auth/logout');
  assert.equal(logout.headers.Authorization ?? logout.headers.authorization, `Bearer ${ACCESS}`);
  assert.equal(logout.json?.refresh_token, REFRESH);
  assert.equal(store.get(ACCESS_KEY), ACCESS);
  assert.equal(store.get(REFRESH_KEY), REFRESH);
}

const tests = [
  ['confirmed sign-out revokes the stored refresh family before clearing it', signOutRevokesBeforeClearing],
  ['sign-out keeps local tokens when the server does not revoke them', signOutKeepsTokensWhenRevokeFails],
];

let failed = 0;
for (const [name, fn] of tests) {
  try {
    await fn();
    console.log(`ok - ${name}`);
  } catch (err) {
    failed += 1;
    console.error(`not ok - ${name}`);
    console.error(err);
  }
}
if (failed) {
  process.exit(1);
}
