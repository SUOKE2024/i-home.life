"""语音套接字音频帧预算（安全规格）。

这些用例在漏洞仍在时必须失败，修复后必须通过。修复要同时满足：

- 单帧解码后的 PCM 不得超过 ``MAX_AUDIO_FRAME_BYTES``（1 MiB）。该上界与
  ``VoiceRealtimeSession.connect`` 里上游语音套接字的 ``max_size=2**20`` 相同。
  超限帧必须在 ``_decode_audio_data`` 和 ``input_audio_buffer.append`` 之前拒绝。
- 会话累计解码 PCM 不得超过 ``voice_max_recording_seconds * PCM_BYTES_PER_SECOND``。
  采样率契约是 16 kHz、16 bit、单声道（见 ``app/config.py`` 语音输入注释）。
  越过预算的那一帧不得解码、不得转发，并且上游语音套接字必须被关闭。
  关闭之后的 ``audio_end`` 不得再向该上游发送 ``input_audio_buffer.commit``。
- 同一用户同时处于已连接状态的语音套接字不得超过 ``MAX_VOICE_SOCKETS_PER_USER``。
  超出的连接不得再打开上游会话，也不得转发音频。

未覆盖：同一套接字上的 ``text`` 帧（不承载音频，不适用录音时长设置）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
import uuid
from urllib.parse import quote

import pytest
from httpx import AsyncClient
from starlette.websockets import WebSocketDisconnect

from app.api import voice_realtime as voice_api
from app.config import get_settings
from app.main import app
from app.services import voice_realtime_service as voice_svc

# 16 kHz * 16-bit * mono
PCM_BYTES_PER_SECOND = 16_000 * 2
MAX_AUDIO_FRAME_BYTES = 1 << 20
MAX_VOICE_SOCKETS_PER_USER = 2
_PLACEHOLDER_SPEECH_KEY = "placeholder-not-a-real-key"


def _pcm_b64(num_bytes: int, fill: int = 0) -> str:
    return base64.b64encode(bytes([fill & 0xFF]) * num_bytes).decode("ascii")


def _audio_id(payload: str) -> str:
    """短摘要，断言失败时不把音频正文打进报告。"""
    return hashlib.sha256(payload.encode("ascii")).hexdigest()[:16]


async def _register_homeowner(client: AsyncClient) -> str:
    """开放注册的普通业主。令牌值不写入断言信息。"""
    phone = f"139{uuid.uuid4().int % 100_000_000:08d}"
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": phone,
            "name": "普通业主",
            "password": "test123456",
            "role": "homeowner",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["user"]["role"] == "homeowner"
    return body["access_token"]


class _ProviderSocket:
    """记录产品代码实际 send() 出去的文本帧。"""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.closed = False
        self._done = asyncio.Event()

    async def send(self, data: str) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True
        self._done.set()

    def __aiter__(self) -> "_ProviderSocket":
        return self

    async def __anext__(self) -> str:
        await self._done.wait()
        raise StopAsyncIteration


class _ProviderHub:
    def __init__(self) -> None:
        self.sockets: list[_ProviderSocket] = []

    async def connect(self, *args: object, **kwargs: object) -> _ProviderSocket:
        sock = _ProviderSocket()
        self.sockets.append(sock)
        return sock

    def append_ids(self) -> list[str]:
        ids: list[str] = []
        for sock in self.sockets:
            for raw in list(sock.sent):
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if msg.get("type") == "input_audio_buffer.append":
                    ids.append(_audio_id(msg.get("audio") or ""))
        return ids

    def sent_types(self) -> list[str]:
        kinds: list[str] = []
        for sock in self.sockets:
            for raw in list(sock.sent):
                try:
                    kind = json.loads(raw).get("type")
                except json.JSONDecodeError:
                    continue
                if isinstance(kind, str):
                    kinds.append(kind)
        return kinds


async def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


class _VoiceLink:
    """在当前事件循环上驱动真实 ASGI 语音套接字。"""

    def __init__(self, token: str) -> None:
        self.inbound: asyncio.Queue = asyncio.Queue()
        self.outbound: asyncio.Queue = asyncio.Queue()
        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": "/api/voice/realtime",
            "raw_path": b"/api/voice/realtime",
            "query_string": f"token={quote(token)}".encode(),
            "headers": [],
            "client": ("203.0.113.8", 43111),
            "server": ("testserver", 80),
            "subprotocols": [],
            "root_path": "",
        }
        self.task = asyncio.create_task(app(scope, self.inbound.get, self.outbound.put))

    async def start(self) -> dict:
        await self.inbound.put({"type": "websocket.connect"})
        accept = await asyncio.wait_for(self.outbound.get(), timeout=5)
        assert accept["type"] == "websocket.accept"
        return await self.recv_json()

    async def send_json(self, payload: dict) -> None:
        await self.inbound.put(
            {"type": "websocket.receive", "text": json.dumps(payload, separators=(",", ":"))}
        )

    async def recv_json(self) -> dict:
        msg = await asyncio.wait_for(self.outbound.get(), timeout=5)
        if msg["type"] == "websocket.close":
            raise WebSocketDisconnect(code=msg.get("code", 1000), reason=msg.get("reason", ""))
        assert msg["type"] == "websocket.send"
        return json.loads(msg["text"])

    async def close(self) -> None:
        if not self.task.done():
            await self.inbound.put({"type": "websocket.disconnect", "code": 1000})
            try:
                await asyncio.wait_for(self.task, timeout=2)
            except (asyncio.TimeoutError, WebSocketDisconnect):
                self.task.cancel()
        if not self.task.done():
            self.task.cancel()
        try:
            await self.task
        except (asyncio.CancelledError, Exception):
            pass


async def _drain_until_terminal(link: _VoiceLink) -> list[str]:
    kinds: list[str] = []
    for _ in range(6):
        msg = await link.recv_json()
        kind = msg.get("type")
        kinds.append(kind)
        if kind in {"reply", "error"}:
            break
    return kinds


@pytest.fixture
def _quiet_voice(monkeypatch: pytest.MonkeyPatch):
    voice_svc.voice_session_manager._sessions.clear()
    voice_api._active_voice_ws.clear()
    monkeypatch.setattr(get_settings(), "voice_emotion_detection", False)
    monkeypatch.setattr(get_settings(), "voice_agent_orchestration_enabled", False)
    yield
    voice_svc.voice_session_manager._sessions.clear()
    voice_api._active_voice_ws.clear()


def _enable_realtime(monkeypatch: pytest.MonkeyPatch) -> _ProviderHub:
    hub = _ProviderHub()
    monkeypatch.setattr(get_settings(), "qwen_audio_api_key", _PLACEHOLDER_SPEECH_KEY)
    monkeypatch.setattr(voice_svc, "_HAS_WEBSOCKETS", True)
    monkeypatch.setattr(voice_svc.websockets, "connect", hub.connect)
    return hub


def _spy_decode(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    seen: list[int] = []
    original = voice_api._decode_audio_data

    def spy(audio_b64: str) -> bytes:
        data = original(audio_b64)
        seen.append(len(data))
        return data

    monkeypatch.setattr(voice_api, "_decode_audio_data", spy)
    return seen


@pytest.mark.websocket
@pytest.mark.asyncio
async def test_mock_rejects_oversized_frame_before_decode(
    client: AsyncClient, monkeypatch, _quiet_voice
):
    """超过 1 MiB 的单帧不得被 base64 解码，也不得当作转写处理。"""
    monkeypatch.setattr(get_settings(), "voice_max_recording_seconds", 10_000)
    decoded = _spy_decode(monkeypatch)
    token = await _register_homeowner(client)
    legal = _pcm_b64(MAX_AUDIO_FRAME_BYTES, fill=1)
    illegal = _pcm_b64(MAX_AUDIO_FRAME_BYTES + 1, fill=2)
    link = _VoiceLink(token)
    try:
        hello = await link.start()
        assert hello["type"] == "connected"
        assert hello["mode"] == "mock"

        await link.send_json({"type": "audio", "data": legal, "format": "pcm16"})
        assert "reply" in await _drain_until_terminal(link)
        assert decoded == [MAX_AUDIO_FRAME_BYTES]

        await link.send_json({"type": "audio", "data": illegal, "format": "pcm16"})
        try:
            kinds = await _drain_until_terminal(link)
        except WebSocketDisconnect:
            kinds = ["closed"]
    finally:
        await link.close()

    assert kinds[0] in {"error", "closed"}
    assert MAX_AUDIO_FRAME_BYTES + 1 not in decoded


@pytest.mark.websocket
@pytest.mark.asyncio
async def test_mock_recording_seconds_stops_decode(
    client: AsyncClient, monkeypatch, _quiet_voice
):
    """累计 PCM 超过 voice_max_recording_seconds 后不得再解码。"""
    monkeypatch.setattr(get_settings(), "voice_max_recording_seconds", 1)
    decoded = _spy_decode(monkeypatch)
    token = await _register_homeowner(client)
    one_second = _pcm_b64(PCM_BYTES_PER_SECOND, fill=3)
    link = _VoiceLink(token)
    try:
        hello = await link.start()
        assert hello["type"] == "connected"
        assert hello["mode"] == "mock"

        await link.send_json({"type": "audio", "data": one_second, "format": "pcm16"})
        assert "reply" in await _drain_until_terminal(link)

        await link.send_json({"type": "audio", "data": one_second, "format": "pcm16"})
        try:
            kinds = await _drain_until_terminal(link)
        except WebSocketDisconnect:
            kinds = ["closed"]
    finally:
        await link.close()

    assert decoded == [PCM_BYTES_PER_SECOND]
    assert kinds[0] in {"error", "closed"}


@pytest.mark.websocket
@pytest.mark.asyncio
async def test_realtime_rejects_oversized_frame_before_upstream(
    client: AsyncClient, monkeypatch, _quiet_voice
):
    """配置了语音密钥时，超限帧不得 append 到上游会话。"""
    monkeypatch.setattr(get_settings(), "voice_max_recording_seconds", 10_000)
    hub = _enable_realtime(monkeypatch)
    decoded = _spy_decode(monkeypatch)
    token = await _register_homeowner(client)
    legal = _pcm_b64(MAX_AUDIO_FRAME_BYTES, fill=4)
    illegal = _pcm_b64(MAX_AUDIO_FRAME_BYTES + 1, fill=5)
    legal_id = _audio_id(legal)
    illegal_id = _audio_id(illegal)
    link = _VoiceLink(token)
    try:
        hello = await link.start()
        assert hello["type"] == "connected"
        assert hello["mode"] == "realtime"
        assert hub.sockets

        await link.send_json({"type": "audio", "data": legal, "format": "pcm16"})
        assert await _wait_until(lambda: legal_id in hub.append_ids())

        await link.send_json({"type": "audio", "data": illegal, "format": "pcm16"})
        await _wait_until(lambda: illegal_id in hub.append_ids() or hub.sockets[-1].closed)
    finally:
        await link.close()

    assert illegal_id not in hub.append_ids()
    assert not decoded


@pytest.mark.websocket
@pytest.mark.asyncio
async def test_realtime_recording_budget_closes_upstream(
    client: AsyncClient, monkeypatch, _quiet_voice
):
    """越过录音时长预算后关闭上游，并且不再 append / commit 越界音频。"""
    monkeypatch.setattr(get_settings(), "voice_max_recording_seconds", 1)
    hub = _enable_realtime(monkeypatch)
    token = await _register_homeowner(client)
    one_second = _pcm_b64(PCM_BYTES_PER_SECOND, fill=6)
    frame_id = _audio_id(one_second)
    link = _VoiceLink(token)
    try:
        hello = await link.start()
        assert hello["type"] == "connected"
        assert hello["mode"] == "realtime"

        await link.send_json({"type": "audio", "data": one_second, "format": "pcm16"})
        assert await _wait_until(lambda: hub.append_ids().count(frame_id) >= 1)

        await link.send_json({"type": "audio", "data": one_second, "format": "pcm16"})
        await link.send_json({"type": "audio_end"})
        await _wait_until(lambda: bool(hub.sockets) and hub.sockets[-1].closed)
    finally:
        await link.close()

    forwarded = hub.append_ids().count(frame_id)
    assert forwarded == 1
    assert hub.sockets[-1].closed
    assert "input_audio_buffer.commit" not in hub.sent_types()


@pytest.mark.websocket
@pytest.mark.asyncio
async def test_realtime_caps_concurrent_voice_sockets_per_user(
    client: AsyncClient, monkeypatch, _quiet_voice
):
    """同一普通用户不能同时握着超过上限的语音套接字去打上游。"""
    hub = _enable_realtime(monkeypatch)
    token = await _register_homeowner(client)
    third = _pcm_b64(PCM_BYTES_PER_SECOND, fill=7)
    third_id = _audio_id(third)
    links: list[_VoiceLink] = []
    connected = 0
    try:
        for _ in range(MAX_VOICE_SOCKETS_PER_USER + 1):
            link = _VoiceLink(token)
            links.append(link)
            try:
                hello = await link.start()
            except (WebSocketDisconnect, AssertionError):
                break
            if hello.get("type") != "connected":
                break
            connected += 1
        if connected > MAX_VOICE_SOCKETS_PER_USER:
            await links[-1].send_json({"type": "audio", "data": third, "format": "pcm16"})
            await _wait_until(
                lambda: third_id in hub.append_ids() or len(hub.sockets) > MAX_VOICE_SOCKETS_PER_USER
            )
    finally:
        for link in reversed(links):
            await link.close()

    assert connected <= MAX_VOICE_SOCKETS_PER_USER
    assert len(hub.sockets) <= MAX_VOICE_SOCKETS_PER_USER
    assert third_id not in hub.append_ids()
