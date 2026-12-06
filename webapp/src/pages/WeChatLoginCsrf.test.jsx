import React from 'react'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import LoginPage from './Login'
import WeChatCallback from './WeChatCallback'

/**
 * 微信回调页不得用地址栏里的 code 换会话，除非本浏览器发起过这次扫码。
 * 发起页必须在离开去微信之前，把当次 authorize-url 返回的 state 写入
 * sessionStorage['wechat_oauth_state']。回调只在该值与查询参数 state 一致时
 * 才调用 POST /api/auth/wechat/login（并由此写入 localStorage 令牌）。
 */
const FLOW_STATE_KEY = 'wechat_oauth_state'

vi.mock('../lib/store', () => ({
  useApp: () => ({ setAuth: vi.fn(), toast: vi.fn() }),
}))

function jsonResponse(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => body,
  }
}

let hrefLog = []
let currentUrl = new URL('http://localhost/auth')

function installLocation() {
  hrefLog = []
  currentUrl = new URL('http://localhost/auth')
  const location = {
    assign(url) {
      currentUrl = new URL(url, currentUrl)
    },
    replace(url) {
      currentUrl = new URL(url, currentUrl)
    },
    get href() {
      return currentUrl.href
    },
    set href(value) {
      hrefLog.push({
        href: String(value),
        storedState: sessionStorage.getItem(FLOW_STATE_KEY),
      })
      currentUrl = new URL(value, currentUrl)
    },
    get search() {
      return currentUrl.search
    },
    set search(value) {
      currentUrl.search = value
    },
    get pathname() {
      return currentUrl.pathname
    },
    get origin() {
      return currentUrl.origin
    },
    get hostname() {
      return currentUrl.hostname
    },
    toString() {
      return currentUrl.href
    },
  }
  Object.defineProperty(window, 'location', {
    configurable: true,
    writable: true,
    value: location,
  })
}

function setCallbackQuery(code, state) {
  currentUrl = new URL(`http://localhost/wechat-callback?code=${code}&state=${state}`)
}

beforeEach(() => {
  sessionStorage.clear()
  localStorage.clear()
  installLocation()
  vi.stubGlobal('fetch', vi.fn(async (url, options = {}) => {
    const path = String(url)
    if (path.includes('/api/auth/wechat/authorize-url')) {
      const issued = (vi.mocked(fetch).mock.calls.filter((call) => (
        String(call[0]).includes('/api/auth/wechat/authorize-url')
      )).length)
      const state = `issued-state-${issued}`
      return jsonResponse({
        url: `https://open.weixin.qq.com/connect/qrconnect?state=${state}`,
        state,
      })
    }
    if (path.includes('/api/auth/wechat/login')) {
      return jsonResponse({
        access_token: 'access-placeholder',
        refresh_token: 'refresh-placeholder',
        user: { id: 'user-1', role: 'homeowner', name: '扫码用户' },
      })
    }
    return jsonResponse({ detail: 'not found' }, 404)
  }))
})

function loginBodies() {
  return vi.mocked(fetch).mock.calls
    .filter((call) => String(call[0]).includes('/api/auth/wechat/login'))
    .map((call) => JSON.parse(call[1].body))
}

describe('WeChat login CSRF', () => {
  it('stores the authorize state before navigating to WeChat', async () => {
    render(
      <MemoryRouter>
        <LoginPage />
      </MemoryRouter>,
    )
    const button = await screen.findByRole('button', { name: '微信扫码登录' })
    fireEvent.click(button)
    await waitFor(() => expect(hrefLog.length).toBeGreaterThan(0))

    const left = hrefLog[hrefLog.length - 1]
    const navigatedState = new URL(left.href).searchParams.get('state')
    expect(left.storedState).toBe(navigatedState)
    expect(navigatedState).toBe('issued-state-2')
  })

  it('does not exchange a callback code this browser did not start', async () => {
    setCallbackQuery('attacker-code', 'attacker-state')
    render(
      <MemoryRouter initialEntries={['/wechat-callback?code=attacker-code&state=attacker-state']}>
        <WeChatCallback />
      </MemoryRouter>,
    )
    await waitFor(() => expect(screen.getByText(/微信登录/)).toBeTruthy())
    expect(loginBodies()).toEqual([])
    expect(localStorage.getItem('paseto_token')).toBeNull()
    expect(localStorage.getItem('paseto_refresh_token')).toBeNull()
  })

  it('does not exchange a code whose state differs from the one this browser started', async () => {
    sessionStorage.setItem(FLOW_STATE_KEY, 'state-this-browser')
    setCallbackQuery('attacker-code', 'attacker-state')
    render(
      <MemoryRouter initialEntries={['/wechat-callback?code=attacker-code&state=attacker-state']}>
        <WeChatCallback />
      </MemoryRouter>,
    )
    await waitFor(() => expect(screen.getByText(/微信登录/)).toBeTruthy())
    expect(loginBodies()).toEqual([])
    expect(localStorage.getItem('paseto_token')).toBeNull()
  })

  it('exchanges the code when the callback state is the one this browser stored', async () => {
    sessionStorage.setItem(FLOW_STATE_KEY, 'state-this-browser')
    setCallbackQuery('browser-code', 'state-this-browser')
    render(
      <MemoryRouter initialEntries={['/wechat-callback?code=browser-code&state=state-this-browser']}>
        <WeChatCallback />
      </MemoryRouter>,
    )
    await waitFor(() => expect(loginBodies().length).toBe(1))
    expect(loginBodies()[0]).toEqual({ code: 'browser-code', state: 'state-this-browser' })
    await waitFor(() => expect(localStorage.getItem('paseto_token')).toBe('access-placeholder'))
    expect(localStorage.getItem('paseto_refresh_token')).toBe('refresh-placeholder')
    const storedUser = JSON.parse(localStorage.getItem('user_info') || '{}')
    expect(storedUser.id).toBe('user-1')
  })
})
