import React from 'react'
import { createRequire } from 'node:module'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import LoginPage from './Login'
import {
  DEMO_ACCOUNTS,
  demoLogin,
  getOneClickAuthToken,
  login,
  oneClickH5Login,
  register,
} from '../lib/api'

/**
 * Post-login `redirect` must resolve to the same origin as the page.
 *
 * jsdom does not perform cross-document navigation (navigation.js logs
 * "Not implemented: navigation"). The Location href setter still parses the
 * assigned string with whatwg-url before that, which is the URL record the
 * browser would navigate to. These tests record that record from the setter
 * (Location-impl.js), not from a separate copy of the check.
 *
 * WeChatCallback.jsx applies the same prefix check to a fixed role→path map,
 * not to the redirect query, so it is outside this spec.
 */

const require = createRequire(import.meta.url)
const whatwgURL = require('whatwg-url')

vi.mock('../lib/store', () => ({
  useApp: () => ({ setAuth: vi.fn(), toast: vi.fn() }),
}))

vi.mock('../lib/api', async () => {
  const actual = await vi.importActual('../lib/api')
  return {
    ...actual,
    login: vi.fn(),
    register: vi.fn(),
    demoLogin: vi.fn(),
    getOneClickAuthToken: vi.fn(),
    oneClickH5Login: vi.fn(),
    wechatAuthorizeUrl: vi.fn(async () => ({ isSuccess: false })),
  }
})

const AUTH_OK = {
  isSuccess: true,
  data: { user: { phone: '13800138000', role: 'homeowner', name: '测试' } },
}

// Strings as searchParams.get('redirect') returns them. Each one passes the
// prefix check (starts with one slash, not two) and the URL parser turns it
// into another host. Confirmed against whatwg-url 14.2.0 (jsdom's parser)
// and Chrome's navigation for the backslash and tab forms.
const OFF_ORIGIN_REDIRECTS = [
  ['slash then backslash', '/\\evil.example'],
  ['two backslashes', '/\\\\evil.example'],
  ['backslash then path', '/\\evil.example/phish'],
  ['backslash then at-host', '/\\@evil.example'],
  ['backslash then userinfo host', '/\\evil.example/@127.0.0.1'],
  ['tab between slashes', '/\t/evil.example'],
  ['line feed between slashes', '/\n/evil.example'],
  ['carriage return between slashes', '/\r/evil.example'],
  ['backslash then tab', '/\\\t/evil.example'],
]

// Already rejected by the prefix check, or only off-origin after the URL
// parser trims leading characters the prefix check still sees. Assigning
// them anyway would leave the origin; the fallback must not.
const REJECTED_REDIRECTS = [
  ['scheme-relative', '//evil.example'],
  ['triple slash', '///evil.example'],
  ['absolute https', 'https://evil.example/phish'],
  ['absolute http', 'http://evil.example/phish'],
  ['javascript scheme', 'javascript:void(0)'],
  ['leading space then backslash', ' /\\evil.example'],
  ['leading tab then backslash', '\t/\\evil.example'],
]

const SAME_ORIGIN_PATHS = [
  '/projects',
  '/console/',
  '/console/procurement?tab=1',
  '/projects#budget',
]

const navigations = []
let originalParseURL

beforeAll(() => {
  originalParseURL = whatwgURL.parseURL
  whatwgURL.parseURL = function parseURL(input, options) {
    const result = originalParseURL.call(this, input, options)
    const stack = new Error().stack || ''
    // Location-impl set href / assign / replace. Nested parser calls from
    // the same assignment complete first; the last entry is the assigned string.
    if (typeof input === 'string' && stack.includes('Location-impl.js')) {
      navigations.push({
        input,
        serialized: result ? whatwgURL.serializeURL(result) : null,
      })
    }
    return result
  }
})

afterAll(() => {
  whatwgURL.parseURL = originalParseURL
})

beforeEach(() => {
  navigations.length = 0
  login.mockResolvedValue(AUTH_OK)
  register.mockResolvedValue(AUTH_OK)
  demoLogin.mockResolvedValue(AUTH_OK)
  getOneClickAuthToken.mockResolvedValue({
    isSuccess: true,
    data: { access_token: 'placeholder-access', jwt_token: 'placeholder-jwt' },
  })
  oneClickH5Login.mockResolvedValue(AUTH_OK)
  delete window.PhoneNumberServer
})

function authEntry(redirectValue) {
  if (redirectValue === undefined) return '/auth'
  return `/auth?redirect=${encodeURIComponent(redirectValue)}`
}

function renderLogin(entry) {
  render(
    <MemoryRouter initialEntries={[entry]}>
      <LoginPage />
    </MemoryRouter>,
  )
}

async function flush() {
  await act(async () => {
    await Promise.resolve()
  })
}

function lastNavigation() {
  return navigations[navigations.length - 1] || null
}

function expectStayedOnOrigin() {
  const nav = lastNavigation()
  if (!nav) return
  expect(nav.serialized, `assigned ${JSON.stringify(nav.input)}`).toBeTruthy()
  const resolved = new URL(nav.serialized)
  const detail = `assigned ${JSON.stringify(nav.input)} -> ${nav.serialized}`
  expect(resolved.origin, detail).toBe(window.location.origin)
}

function expectNavigatedTo(pathWithQueryAndHash) {
  const nav = lastNavigation()
  expect(nav, 'login did not assign a location').toBeTruthy()
  const resolved = new URL(nav.serialized)
  expect(resolved.origin, nav.serialized).toBe(window.location.origin)
  expect(`${resolved.pathname}${resolved.search}${resolved.hash}`).toBe(pathWithQueryAndHash)
}

async function passwordLogin() {
  navigations.length = 0
  fireEvent.change(screen.getByPlaceholderText('11 位手机号'), { target: { value: '13800138000' } })
  fireEvent.change(screen.getByPlaceholderText('密码'), { target: { value: 'placeholder-password' } })
  fireEvent.click(screen.getByRole('button', { name: '登 录' }))
  await waitFor(() => expect(login).toHaveBeenCalled())
  await flush()
}

async function registerAndLogin() {
  navigations.length = 0
  fireEvent.click(screen.getByRole('button', { name: '注册' }))
  fireEvent.change(screen.getByPlaceholderText('您的称呼'), { target: { value: '测试' } })
  fireEvent.change(screen.getByPlaceholderText('11 位手机号'), { target: { value: '13800138000' } })
  fireEvent.change(screen.getByPlaceholderText('密码'), { target: { value: 'placeholder-password' } })
  fireEvent.click(screen.getByRole('button', { name: '注册并登录' }))
  await waitFor(() => expect(register).toHaveBeenCalled())
  await flush()
}

async function demoLoginAs(account) {
  navigations.length = 0
  fireEvent.click(screen.getByRole('button', { name: new RegExp(account.label.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')) }))
  await waitFor(() => expect(demoLogin).toHaveBeenCalled())
  await flush()
}

async function oneClickLogin() {
  navigations.length = 0
  window.PhoneNumberServer = function PhoneNumberServer() {
    this.checkLoginAvailable = ({ success }) => success()
    this.getLoginToken = ({ success }) => success({ spToken: 'placeholder-sp-token' })
  }
  fireEvent.click(screen.getByRole('button', { name: '本机号码一键登录' }))
  await waitFor(() => expect(oneClickH5Login).toHaveBeenCalled())
  await flush()
}

describe('post-login redirect stays on this origin', () => {
  it.each(OFF_ORIGIN_REDIRECTS)('password login ignores %s', async (_name, redirectValue) => {
    renderLogin(authEntry(redirectValue))
    await passwordLogin()
    expectStayedOnOrigin()
  })

  it.each([
    ['raw backslash in the query', '/auth?redirect=/\\evil.example'],
    ['percent-encoded backslash in the query', '/auth?redirect=/%5Cevil.example'],
    ['fully encoded slash and backslash', '/auth?redirect=%2F%5Cevil.example'],
  ])('password login ignores %s', async (_name, entry) => {
    renderLogin(entry)
    await passwordLogin()
    expectStayedOnOrigin()
  })

  it.each(REJECTED_REDIRECTS)('password login ignores %s', async (_name, redirectValue) => {
    renderLogin(authEntry(redirectValue))
    await passwordLogin()
    expectStayedOnOrigin()
  })

  it.each(SAME_ORIGIN_PATHS)('password login follows same-origin %s', async (path) => {
    renderLogin(authEntry(path))
    await passwordLogin()
    expectNavigatedTo(path)
  })

  it('password login without a redirect lands on /', async () => {
    renderLogin(authEntry())
    await passwordLogin()
    expectNavigatedTo('/')
  })

  it('register follows the same redirect check', async () => {
    renderLogin(authEntry('/\\evil.example'))
    await registerAndLogin()
    expectStayedOnOrigin()
  })

  it('demo login follows the same redirect check', async () => {
    renderLogin(authEntry('/\\evil.example'))
    await demoLoginAs(DEMO_ACCOUNTS[0])
    expectStayedOnOrigin()
  })

  it('demo login without a redirect uses that account landing', async () => {
    const designer = DEMO_ACCOUNTS.find((account) => account.role === 'designer')
    renderLogin(authEntry())
    await demoLoginAs(designer)
    expectNavigatedTo(designer.landing)
  })

  it('one-click login follows the same redirect check', async () => {
    renderLogin(authEntry('/\\evil.example'))
    await oneClickLogin()
    expectStayedOnOrigin()
  })
})
