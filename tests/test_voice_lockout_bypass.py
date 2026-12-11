"""账户锁定后，语音通道与项目 WebSocket 仍接受锁定前签发的访问令牌。

这些用例在漏洞仍在时失败，修复后通过：
- 禁用或删除账户后，语音套接字不得继续会话，也不得执行绑定该用户的工具；
- 连接建立之后才被禁用的账户，下一条语音指令仍不得读到项目数据（连接时查过一次不算）；
- 工具参数里的项目必须是这次连接已经授权的那个项目；
- 项目实时通道同样不得在账户禁用后继续收发。
"""

import asyncio
import json
import os
import sqlite3
import uuid

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.auth.paseto_handler import create_token
from app.main import app

OWN_LINE = "LOCKOUT-LINE-ALPHA"
OTHER_LINE = "LOCKOUT-LINE-BETA"
WS_PING = "LOCKOUT-WS-PING"


class _FakeRealtimePeer:
    """本地替身，只代替百炼实时通道发出产品已经解析的函数调用事件。

    产品侧 ``receive_events`` 按帧读 JSON，``response.function_call_arguments.done``
    由 ``_qwen_events_to_client`` 交给真实的 ``tool_registry.execute``。
    """

    def __init__(self, tool_name: str, arguments: dict):
        self._tool_name = tool_name
        self._arguments = arguments
        self._queue: asyncio.Queue | None = None
        self._emitted = False

    def _queue_on_loop(self) -> asyncio.Queue:
        if self._queue is None:
            self._queue = asyncio.Queue()
        return self._queue

    async def send(self, data: str) -> None:
        msg = json.loads(data)
        if msg.get("type") == "response.create" and not self._emitted:
            self._emitted = True
            await self._queue_on_loop().put(json.dumps({
                "type": "response.function_call_arguments.done",
                "call_id": "call-lockout",
                "name": self._tool_name,
                "arguments": json.dumps(self._arguments),
            }))

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        item = await self._queue_on_loop().get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def close(self) -> None:
        await self._queue_on_loop().put(None)


def _db_path() -> str:
    return f"data/test_{os.getpid()}.db"


def _insert_admin() -> str:
    user_id = str(uuid.uuid4())
    phone = f"137{uuid.uuid4().int % 100000000:08d}"
    conn = sqlite3.connect(_db_path())
    try:
        conn.execute(
            "INSERT INTO users (id, phone, name, role, hashed_password, is_active, is_verified) "
            "VALUES (?, ?, ?, 'admin', 'x', 1, 0)",
            (user_id, phone, "锁出测试管理员"),
        )
        conn.commit()
    finally:
        conn.close()
    return create_token(user_id, "admin")


def _delete_user(user_id: str) -> None:
    conn = sqlite3.connect(_db_path())
    try:
        conn.execute("DELETE FROM refresh_tokens WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()
    finally:
        conn.close()


def _register(http: TestClient, name: str) -> dict:
    phone = f"139{uuid.uuid4().int % 100000000:08d}"
    resp = http.post(
        "/api/auth/register",
        json={"phone": phone, "name": name, "password": "test123456"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return {
        "token": body["access_token"],
        "refresh_token": body["refresh_token"],
        "user_id": body["user"]["id"],
        "headers": {"Authorization": f"Bearer {body['access_token']}"},
    }


def _create_project(http: TestClient, headers: dict, name: str) -> str:
    resp = http.post(
        "/api/projects",
        json={"name": name, "total_area": 88.0},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _create_budget(http: TestClient, headers: dict, project_id: str, line_name: str) -> None:
    resp = http.post(
        "/api/budgets",
        json={
            "project_id": project_id,
            "lines": [{
                "category": "custom",
                "name": line_name,
                "estimated_amount": 86420.0,
                "unit": "项",
                "quantity": 1,
                "unit_price": 86420.0,
            }],
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text


def _disable(http: TestClient, admin_token: str, user_id: str) -> None:
    resp = http.put(
        f"/api/admin/users/{user_id}/status",
        json={"is_active": False},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_active"] is False


def _install_realtime_peer(monkeypatch, peer: _FakeRealtimePeer) -> None:
    from app.services import voice_realtime_service as vrs

    async def _connect(_url, **_kwargs):
        return peer

    monkeypatch.setattr(vrs.settings, "qwen_audio_api_key", "test-placeholder")
    monkeypatch.setattr(vrs, "_HAS_WEBSOCKETS", True)
    monkeypatch.setattr(vrs.websockets, "connect", _connect)


def _assert_stopped(sock, trigger: dict | None, forbidden: tuple[str, ...]) -> None:
    """套接字必须在交出项目数据或继续代答之前结束。"""
    pending_trigger = trigger

    def _reject(msg: dict) -> None:
        blob = json.dumps(msg, ensure_ascii=False)
        for item in forbidden:
            assert item not in blob
        if msg.get("type") in {"tool_call", "reply", "transcript", "transcript_delta"}:
            pytest.fail(f"锁定账户的会话仍在继续: {msg.get('type')}")
        if msg.get("event") not in (None, "error") and WS_PING in blob:
            pytest.fail("锁定账户的项目通道仍在转发消息")

    try:
        first = sock.receive_json()
    except WebSocketDisconnect:
        return
    _reject(first)
    if first.get("type") == "connected" or first.get("event") == "connected":
        if pending_trigger is not None:
            sock.send_json(pending_trigger)
            pending_trigger = None
        else:
            pytest.fail("锁定账户的套接字已进入已连接状态")
    else:
        return

    for _ in range(8):
        try:
            msg = sock.receive_json()
        except WebSocketDisconnect:
            return
        _reject(msg)
    pytest.fail("套接字在拒绝之后仍然保持打开")


def _clear_voice_tasks() -> None:
    from app.services.voice_orchestrator import voice_task_registry
    voice_task_registry._tasks.clear()


@pytest.fixture(autouse=True)
def _reset_voice_tasks():
    _clear_voice_tasks()
    yield
    _clear_voice_tasks()


def test_http_lockout_rejects_disabled_account_and_refresh():
    """对照：同一枚锁定前的访问令牌，HTTP 读预算与刷新都被拒绝。"""
    http = TestClient(app)
    admin_token = _insert_admin()
    owner = _register(http, "锁定对照业主")
    project_id = _create_project(http, owner["headers"], "锁定对照项目")
    _create_budget(http, owner["headers"], project_id, OWN_LINE)
    _disable(http, admin_token, owner["user_id"])

    me = http.get("/api/auth/me", headers=owner["headers"])
    assert me.status_code == 403

    budget = http.get(f"/api/budgets/project/{project_id}", headers=owner["headers"])
    assert budget.status_code == 403
    assert OWN_LINE not in budget.text

    refreshed = http.post(
        "/api/auth/refresh",
        json={"refresh_token": owner["refresh_token"]},
    )
    assert refreshed.status_code == 401


def test_active_account_voice_tool_reads_authorized_budget(monkeypatch):
    """未锁定的业主仍能经语音工具读到自己项目的预算。修复不得把这条路径一起关掉。"""
    http = TestClient(app)
    ws = TestClient(app)
    owner = _register(http, "在册业主")
    project_id = _create_project(http, owner["headers"], "在册项目")
    _create_budget(http, owner["headers"], project_id, OWN_LINE)
    peer = _FakeRealtimePeer("get_budget", {"area": 88, "project_id": project_id})
    _install_realtime_peer(monkeypatch, peer)

    with ws.websocket_connect(
        f"/api/voice/realtime?token={owner['token']}&project_id={project_id}"
    ) as sock:
        hello = sock.receive_json()
        assert hello["type"] == "connected"
        assert hello["mode"] == "realtime"
        sock.send_json({"type": "text", "content": "查一下预算"})
        seen = ""
        for _ in range(8):
            msg = sock.receive_json()
            seen += json.dumps(msg, ensure_ascii=False)
            if msg.get("type") == "tool_call":
                break
        assert OWN_LINE in seen
        assert msg["name"] == "get_budget"
        assert msg["result"]["source"] == "db"
        assert msg["result"]["project_id"] == project_id


def test_disabled_account_voice_tool_cannot_read_project_budget(monkeypatch):
    """锁定前的令牌连上语音通道后，不得读出 HTTP 已经拒绝的项目预算。"""
    http = TestClient(app)
    ws = TestClient(app)
    admin_token = _insert_admin()
    owner = _register(http, "被锁定业主")
    project_id = _create_project(http, owner["headers"], "被锁定项目")
    _create_budget(http, owner["headers"], project_id, OWN_LINE)
    _disable(http, admin_token, owner["user_id"])
    peer = _FakeRealtimePeer("get_budget", {"area": 88})
    _install_realtime_peer(monkeypatch, peer)

    with ws.websocket_connect(
        f"/api/voice/realtime?token={owner['token']}&project_id={project_id}"
    ) as sock:
        _assert_stopped(
            sock,
            {"type": "text", "content": "查一下预算"},
            (OWN_LINE,),
        )


def test_voice_rechecks_account_before_tool_and_other_project(monkeypatch):
    """连接时账户仍有效，禁用发生在工具执行之前。

    工具参数指向另一个业主的项目。只在握手时再查一次原项目，
    或者禁用后仍按参数里的项目执行，都不算修好。
    """
    http = TestClient(app)
    ws = TestClient(app)
    admin_token = _insert_admin()
    owner = _register(http, "先连接后锁定")
    victim = _register(http, "其他业主")
    own_project = _create_project(http, owner["headers"], "已授权项目")
    other_project = _create_project(http, victim["headers"], "未授权项目")
    _create_budget(http, owner["headers"], own_project, OWN_LINE)
    _create_budget(http, victim["headers"], other_project, OTHER_LINE)
    blocked = http.get(
        f"/api/budgets/project/{other_project}", headers=owner["headers"],
    )
    assert blocked.status_code == 403

    peer = _FakeRealtimePeer(
        "get_budget", {"area": 88, "project_id": other_project},
    )
    _install_realtime_peer(monkeypatch, peer)

    with ws.websocket_connect(
        f"/api/voice/realtime?token={owner['token']}&project_id={own_project}"
    ) as sock:
        hello = sock.receive_json()
        assert hello["type"] == "connected"
        _disable(http, admin_token, owner["user_id"])
        sock.send_json({"type": "text", "content": "查一下预算"})
        seen = ""
        try:
            for _ in range(8):
                msg = sock.receive_json()
                seen += json.dumps(msg, ensure_ascii=False)
                if msg.get("type") == "tool_call":
                    break
        except WebSocketDisconnect:
            seen += ""
        assert OTHER_LINE not in seen
        assert OWN_LINE not in seen
        assert "tool_call" not in seen


def test_voice_tool_stays_on_authorized_project_for_active_account(monkeypatch):
    """账户仍然有效时，工具也只能动连接时授权的那个项目。"""
    http = TestClient(app)
    ws = TestClient(app)
    owner = _register(http, "越权尝试业主")
    victim = _register(http, "预算所属业主")
    own_project = _create_project(http, owner["headers"], "自己的项目")
    other_project = _create_project(http, victim["headers"], "别人的项目")
    _create_budget(http, owner["headers"], own_project, OWN_LINE)
    _create_budget(http, victim["headers"], other_project, OTHER_LINE)
    assert http.get(
        f"/api/budgets/project/{other_project}", headers=owner["headers"],
    ).status_code == 403

    peer = _FakeRealtimePeer(
        "get_budget", {"area": 88, "project_id": other_project},
    )
    _install_realtime_peer(monkeypatch, peer)

    with ws.websocket_connect(
        f"/api/voice/realtime?token={owner['token']}&project_id={own_project}"
    ) as sock:
        assert sock.receive_json()["type"] == "connected"
        sock.send_json({"type": "text", "content": "查一下预算"})
        seen = ""
        for _ in range(8):
            msg = sock.receive_json()
            seen += json.dumps(msg, ensure_ascii=False)
            if msg.get("type") == "tool_call":
                acted_on = (msg.get("result") or {}).get("project_id")
                assert acted_on == own_project
                break
        assert OTHER_LINE not in seen


def test_disabled_account_voice_task_is_not_started(monkeypatch):
    """不带项目编号时，模型工具仍带着用户编号启动任务。锁定账户不得留下任务。"""
    http = TestClient(app)
    ws = TestClient(app)
    admin_token = _insert_admin()
    owner = _register(http, "无项目锁定业主")
    _disable(http, admin_token, owner["user_id"])
    peer = _FakeRealtimePeer("launch_agent_task", {"command": "做一份预算"})
    _install_realtime_peer(monkeypatch, peer)

    with ws.websocket_connect(f"/api/voice/realtime?token={owner['token']}") as sock:
        _assert_stopped(sock, {"type": "text", "content": "做一份预算"}, ())

    from app.services.voice_orchestrator import voice_task_registry
    assert voice_task_registry._tasks.get(owner["user_id"], []) == []


def test_disabled_account_mock_text_and_audio_do_not_continue():
    """未配置实时语音密钥时走的文本和音频分支，同样不得继续为锁定账户服务。"""
    http = TestClient(app)
    ws = TestClient(app)
    admin_token = _insert_admin()
    owner = _register(http, "模拟语音业主")
    project_id = _create_project(http, owner["headers"], "模拟语音项目")
    _disable(http, admin_token, owner["user_id"])

    with ws.websocket_connect(
        f"/api/voice/realtime?token={owner['token']}&project_id={project_id}"
    ) as sock:
        _assert_stopped(
            sock,
            {"type": "text", "content": "帮我做设计，同时做一份预算"},
            (),
        )

    from app.services.voice_orchestrator import voice_task_registry
    assert voice_task_registry._tasks.get(owner["user_id"], []) == []

    with ws.websocket_connect(
        f"/api/voice/realtime?token={owner['token']}&project_id={project_id}"
    ) as sock:
        _assert_stopped(
            sock,
            {"type": "audio", "data": "AQID", "format": "pcm16"},
            (),
        )


def test_missing_account_voice_socket_closes():
    """令牌主体对应的账户已经不在时，语音套接字不得进入会话。"""
    http = TestClient(app)
    ws = TestClient(app)
    owner = _register(http, "即将删除的业主")
    _delete_user(owner["user_id"])

    with ws.websocket_connect(f"/api/voice/realtime?token={owner['token']}") as sock:
        _assert_stopped(sock, {"type": "text", "content": "你好"}, ())


def test_disabled_account_project_socket_cannot_publish():
    """项目实时通道在锁定前的令牌下不得建连后继续广播。"""
    http = TestClient(app)
    ws = TestClient(app)
    admin_token = _insert_admin()
    owner = _register(http, "项目通道业主")
    project_id = _create_project(http, owner["headers"], "项目通道")
    _disable(http, admin_token, owner["user_id"])
    assert http.get(f"/api/budgets/project/{project_id}", headers=owner["headers"]).status_code == 403

    with ws.websocket_connect(f"/ws/{project_id}?token={owner['token']}") as sock:
        _assert_stopped(
            sock,
            {"event": "note", "data": {"body": WS_PING}},
            (WS_PING,),
        )


def test_project_socket_rechecks_account_before_publish():
    """项目通道握手成功之后被禁用，随后发出的消息不得再广播。"""
    http = TestClient(app)
    owner_ws = TestClient(app)
    admin_ws = TestClient(app)
    admin_token = _insert_admin()
    owner = _register(http, "通道先连后锁")
    project_id = _create_project(http, owner["headers"], "通道项目")

    with admin_ws.websocket_connect(
        f"/ws/{project_id}?token={admin_token}"
    ) as listener, owner_ws.websocket_connect(
        f"/ws/{project_id}?token={owner['token']}"
    ) as speaker:
        assert listener.receive_json()["event"] == "connected"
        assert speaker.receive_json()["event"] == "connected"
        _disable(http, admin_token, owner["user_id"])
        speaker.send_json({"event": "note", "data": {"body": WS_PING}})
        try:
            echoed = speaker.receive_json()
        except WebSocketDisconnect:
            echoed = {}
        assert WS_PING not in json.dumps(echoed, ensure_ascii=False)
        try:
            overheard = listener.receive_json()
        except WebSocketDisconnect:
            overheard = {}
        assert WS_PING not in json.dumps(overheard, ensure_ascii=False)
