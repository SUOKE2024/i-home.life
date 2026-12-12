import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import useDeviceOverlay from './useDeviceOverlay'
import { getDeviceOverlay } from '../lib/api'

/**
 * 设备图层不得把客户端重放的实时事件当成设备真值，也不得在套接字
 * 连着的时候停掉 API 刷新。
 *
 * 服务端在重放客户端帧时写入 `_sender_id`（app/main.py 接收循环）。
 * 设备命令与场景执行的服务端广播不带这个字段
 * （app/api/smart_home.py、app/api/scene_automation.py）。
 * 带 `_sender_id` 的 smart.device.state / scene.triggered 必须忽略；
 * 不带该字段的服务端帧仍更新显示。套接字已连接时 30 秒轮询必须仍在。
 */

vi.mock('../lib/api', () => ({
  getToken: () => 'placeholder-token',
  getDeviceOverlay: vi.fn(),
  deviceCommand: vi.fn(),
  sceneExecute: vi.fn(),
}))

const STORED_STATE = { position: 'locked' }

class FakeSocket {
  static instances = []

  constructor(url) {
    this.url = url
    this.readyState = 0
    this.sent = []
    FakeSocket.instances.push(this)
    queueMicrotask(() => {
      this.readyState = 1
      this.onopen?.()
    })
  }

  send(data) {
    this.sent.push(data)
  }

  close() {
    this.readyState = 3
    this.onclose?.()
  }

  emit(message) {
    this.onmessage?.({ data: JSON.stringify(message) })
  }
}

function overlayPayload() {
  return {
    isSuccess: true,
    data: {
      devices: [
        {
          device_id: 'lock-1',
          name: '入户门锁',
          type: 'lock',
          room_name: '入口',
          status: 'online',
          yaw: 0,
          pitch: 0,
          state: STORED_STATE,
          scene_ids: [],
        },
      ],
      latest_sensor: null,
    },
  }
}

async function mountConnected() {
  getDeviceOverlay.mockResolvedValue(overlayPayload())
  const hook = renderHook(() => useDeviceOverlay('proj-1'))
  await waitFor(() => {
    expect(hook.result.current.wsConnected).toBe(true)
    expect(hook.result.current.devices).toHaveLength(1)
  })
  return hook
}

afterEach(() => {
  FakeSocket.instances = []
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('useDeviceOverlay live channel', () => {
  it('ignores client-stamped device state and still applies a server push', async () => {
    vi.stubGlobal('WebSocket', FakeSocket)
    const hook = await mountConnected()
    const sock = FakeSocket.instances[0]

    act(() => {
      sock.emit({
        event: 'smart.device.state',
        data: {
          device_id: 'lock-1',
          action_status: 'success',
          state: { position: 'unlocked' },
          _sender_id: 'owner-user',
          _sender_role: 'homeowner',
        },
      })
    })

    expect(hook.result.current.devices[0].state).toEqual(STORED_STATE)
    expect(hook.result.current.devices[0].activating).toBe(false)

    act(() => {
      sock.emit({
        event: 'smart.device.state',
        data: {
          device_id: 'lock-1',
          action_status: 'success',
          state: { position: 'unlocked' },
        },
      })
    })

    expect(hook.result.current.devices[0].state).toEqual({ position: 'unlocked' })
  })

  it('ignores a client-stamped scene result and still shows a server scene push', async () => {
    vi.stubGlobal('WebSocket', FakeSocket)
    const hook = await mountConnected()
    const sock = FakeSocket.instances[0]

    act(() => {
      sock.emit({
        event: 'scene.triggered',
        data: {
          scene_id: 'forged-scene',
          scene_name: 'forged-scene-name',
          result: { actions: [{ device_id: 'lock-1', action_status: 'success' }] },
          _sender_id: 'owner-user',
          _sender_role: 'homeowner',
        },
      })
    })

    expect(hook.result.current.sceneFlash).toBeNull()

    act(() => {
      sock.emit({
        event: 'scene.triggered',
        data: {
          scene_id: 'real-scene',
          scene_name: '离家',
          result: { actions: [{ device_id: 'lock-1', action_status: 'success' }] },
        },
      })
    })

    expect(hook.result.current.sceneFlash?.sceneId).toBe('real-scene')
    expect(hook.result.current.sceneFlash?.sceneName).toBe('离家')
  })

  it('keeps the 30s overlay refresh armed while the socket stays open', async () => {
    const armed = new Set()
    const realSet = window.setInterval.bind(window)
    const realClear = window.clearInterval.bind(window)
    vi.spyOn(window, 'setInterval').mockImplementation((fn, ms, ...rest) => {
      const id = realSet(fn, ms, ...rest)
      if (ms === 30000) armed.add(id)
      return id
    })
    vi.spyOn(window, 'clearInterval').mockImplementation((id) => {
      armed.delete(id)
      return realClear(id)
    })
    vi.stubGlobal('WebSocket', FakeSocket)

    const hook = await mountConnected()
    await act(async () => {
      await new Promise((resolve) => {
        setTimeout(resolve, 0)
      })
    })

    expect(hook.result.current.wsConnected).toBe(true)
    expect(armed.size).toBeGreaterThan(0)
  })
})
