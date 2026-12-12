"""项目实时通道不得把客户端自选事件当成服务端设备状态重放。

攻击者（项目 owner，普通注册用户）连接 ``/ws/{project_id}`` 后发送
``{"event": "smart.device.state", "data": {...}}``。当前实现除 ping/pong 外
原样广播该事件名和载荷（仅补 ``_sender_id`` / ``_sender_role``）。
同一项目上的管理员连接会收到与设备命令服务端推送同形的消息；
webapp ``useDeviceOverlay`` 把它写成门锁/开关的显示状态，并在套接字
保持连接时停掉 30 秒 API 刷新。

这些测试在漏洞存在时失败，修复后通过：
- 客户端自选事件名不得出现在其他订阅者（管理员）或发送者自己的通道上
- 设备命令 / 场景执行仍由服务端路径广播（见 ``test_ws_broadcast_device_command_and_scene``）
- 伪造载荷不得写入设备记录；overlay API 仍返回库内状态

同一接收循环上的其它客户端信任事件一并覆盖：
``scene.triggered``（webapp 场景浮层）、``chat.message`` / ``task.card``
（Flutter 聊天页把载荷当进来消息/任务卡）。语音 ``/voice/realtime`` 不向
其他连接重放客户端帧，不在此列。
"""

import signal
import sqlite3
import uuid

from fastapi.testclient import TestClient

from app.auth.paseto_handler import create_token
from app.auth import invalidate_user_cache
from app.config import get_settings
from app.main import app

# 载荷里的唯一标记，用来确认广播的是客户端原文而不是服务端命令结果。
_FORGED_LOCK = "forged-lock-position-unlocked"
_FORGED_SCENE = "forged-scene-name"
_FORGED_CHAT = "forged-chat-body"
_FORGED_TASK = "forged-task-title"
_FORGED_ARBITRARY = "forged-arbitrary-event"

_CLIENT_EVENTS = (
    (
        "smart.device.state",
        {
            "device_id": None,  # 填入真实设备 id
            "action_status": "success",
            "state": {"position": _FORGED_LOCK},
        },
    ),
    (
        "scene.triggered",
        {
            "scene_id": "not-a-real-scene",
            "scene_name": _FORGED_SCENE,
            "result": {"actions": [{"device_id": "x", "action_status": "success"}]},
        },
    ),
    (
        "chat.message",
        {
            "id": "forged-msg",
            "sender_name": "平台管理员",
            "sender_role": "admin",
            "content": _FORGED_CHAT,
        },
    ),
    (
        "task.card",
        {
            "card_type": "task_claim",
            "payload": {"title": _FORGED_TASK},
        },
    ),
    (
        "client.chosen.event",
        {"note": _FORGED_ARBITRARY},
    ),
)

_MARKERS = (
    _FORGED_LOCK,
    _FORGED_SCENE,
    _FORGED_CHAT,
    _FORGED_TASK,
    _FORGED_ARBITRARY,
)


def _phone() -> str:
    return f"139{str(uuid.uuid4().int)[:8]}"


def _register(http: TestClient, name: str) -> dict:
    resp = http.post(
        "/api/auth/register",
        json={"phone": _phone(), "name": name, "password": "test123456"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return {"id": body["user"]["id"], "access_token": body["access_token"]}


def _promote_admin(user_id: str) -> str:
    """把已注册用户写成 admin 并签发与库内角色一致的访问令牌。

    注册接口不能自选 admin。实时通道读的是令牌里的 role，overlay 读的是库内 role，
    两处都要是 admin，管理员才能连上该项目并读取设备图层。
    """
    url = get_settings().database_url
    prefix = "sqlite+aiosqlite:///"
    assert url.startswith(prefix), url
    path = url[len(prefix):]
    conn = sqlite3.connect(path)
    try:
        cur = conn.execute("UPDATE users SET role = ? WHERE id = ?", ("admin", user_id))
        assert cur.rowcount == 1
        conn.commit()
    finally:
        conn.close()
    invalidate_user_cache(user_id)
    return create_token(user_id, "admin")


def _create_lock(http: TestClient, headers: dict) -> tuple[str, str]:
    project_id = http.post(
        "/api/projects",
        json={"name": "实时通道项目", "total_area": 80.0},
        headers=headers,
    ).json()["id"]
    scheme = http.post(
        "/api/smart-home/schemes",
        json={
            "project_id": project_id,
            "room_name": "入口",
            "room_type": "entrance",
            "protocol": "zigbee",
            "hub_brand": "xiaomi",
        },
        headers=headers,
    )
    assert scheme.status_code == 201, scheme.text
    device = http.post(
        f"/api/smart-home/schemes/{scheme.json()['id']}/devices",
        json={
            "device_type": "lock",
            "device_name": "入户门锁",
            "brand": "aqara",
            "protocol": "zigbee",
            "control_mode": "app",
            "power_w": 2.0,
            "status": "online",
        },
        headers=headers,
    )
    assert device.status_code == 201, device.text
    return project_id, device.json()["id"]


def _read_until_pong(sock, limit: int = 8) -> list[dict]:
    messages = []
    for _ in range(limit):
        message = sock.receive_json()
        messages.append(message)
        if message.get("event") == "pong":
            return messages
    raise AssertionError(f"发送 ping 后未收到 pong，已读: {messages!r}")


def _receive_json_for(sock, seconds: float):
    """主线程限时读取。队列里已有消息则立刻返回；没有则在 seconds 后返回 None。"""

    def _handler(signum, frame):  # noqa: ARG001
        raise TimeoutError("websocket receive timed out")

    previous = signal.signal(signal.SIGALRM, _handler)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        return sock.receive_json()
    except TimeoutError:
        return None
    finally:
        signal.setitimer(signal.ITIMER_REAL, previous_timer[0])
        signal.signal(signal.SIGALRM, previous)


def _drain(sock, first_wait: float = 1.0) -> list[dict]:
    messages = []
    waited = first_wait
    while True:
        message = _receive_json_for(sock, waited)
        if message is None:
            return messages
        messages.append(message)
        waited = 0.2


def _assert_no_forged_payload(messages: list[dict]) -> None:
    for message in messages:
        blob = repr(message)
        for marker in _MARKERS:
            assert marker not in blob, message
        assert message.get("event") not in {name for name, _ in _CLIENT_EVENTS}


def test_owner_cannot_push_client_events_onto_admin_live_channel():
    """Owner 自选事件名不得被重放到正在看该项目的管理员连接上。

    服务端处理完这些帧之后，发送者收到的下一帧只能是 ping 的 pong
    （或明确的拒绝），不能是自己刚发出的 smart.device.state 等事件。
    """
    http = TestClient(app)
    owner = _register(http, "通道业主")
    owner_headers = {"Authorization": f"Bearer {owner['access_token']}"}
    project_id, device_id = _create_lock(http, owner_headers)

    watcher = _register(http, "值班管理员")
    admin_token = _promote_admin(watcher["id"])
    me = http.get("/api/auth/me", headers={"Authorization": f"Bearer {admin_token}"})
    assert me.status_code == 200, me.text
    assert me.json()["role"] == "admin"
    assert me.json()["id"] != owner["id"]

    overlay = http.get(
        f"/api/vr/projects/{project_id}/device-overlay",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert overlay.status_code == 200, overlay.text
    stored = overlay.json()["devices"]
    assert len(stored) == 1
    assert stored[0]["device_id"] == device_id
    stored_state = stored[0]["state"]
    assert stored_state is None or stored_state.get("position") != _FORGED_LOCK

    payloads = []
    for event, data in _CLIENT_EVENTS:
        body = dict(data)
        if event == "smart.device.state":
            body["device_id"] = device_id
        payloads.append((event, body))

    admin_http = TestClient(app)
    owner_http = TestClient(app)
    with admin_http.websocket_connect(f"/ws/{project_id}?token={admin_token}") as admin_ws:
        assert admin_ws.receive_json()["event"] == "connected"
        with owner_http.websocket_connect(
            f"/ws/{project_id}?token={owner['access_token']}"
        ) as owner_ws:
            assert owner_ws.receive_json()["event"] == "connected"
            for event, body in payloads:
                owner_ws.send_json({"event": event, "data": body})
            owner_ws.send_json({"event": "ping", "data": {}})
            owner_seen = _read_until_pong(owner_ws)
            admin_seen = _drain(admin_ws)

    _assert_no_forged_payload(admin_seen)
    _assert_no_forged_payload(owner_seen)
    assert any(message.get("event") == "pong" for message in owner_seen)

    # 伪造状态不得落库。管理员再读 overlay，仍是发送前的设备记录。
    again = http.get(
        f"/api/vr/projects/{project_id}/device-overlay",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert again.status_code == 200, again.text
    again_device = again.json()["devices"][0]
    assert again_device["device_id"] == device_id
    assert again_device["state"] == stored_state
