"""Demoted administrators must not keep project-websocket admin from a stale token.

The project socket and the voice realtime socket authorize from the role claim
inside the access token. HTTP loads the user, and therefore the role, from the
database. Changing the role does not revoke outstanding access tokens.

These tests fail while that gap is present: a token issued while the user was
an administrator can still join another owner's project and relay client events
onto the sockets already in that project. They pass once the socket authorizes
with the role stored for that user, or once the role change revokes the token.
"""

import json
import os
import sqlite3
import uuid

import anyio
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.auth import _user_cache, invalidate_user_cache
from app.auth.paseto_handler import verify_token
from app.main import app

_PASSWORD = "placeholder-password"
_DB_PREFIX = "sqlite+aiosqlite:///"


def _phone() -> str:
    return "138" + f"{uuid.uuid4().int % 100_000_000:08d}"


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _promote_in_database(user_id: str) -> None:
    """Bootstrap the first administrator. Registration cannot self-assign admin."""
    url = os.environ["DATABASE_URL"]
    if not url.startswith(_DB_PREFIX):
        raise AssertionError("test database is not the sqlite file the suite configures")
    path = url[len(_DB_PREFIX):]
    conn = sqlite3.connect(path, timeout=5)
    try:
        cur = conn.execute("UPDATE users SET role = ? WHERE id = ?", ("admin", user_id))
        conn.commit()
        if cur.rowcount != 1:
            raise AssertionError("bootstrap administrator update did not change one row")
    finally:
        conn.close()


def _register(http: TestClient, name: str) -> tuple[str, str, str]:
    resp = http.post(
        "/api/auth/register",
        json={"phone": _phone(), "name": name, "password": _PASSWORD},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return body["user"]["id"], body["user"]["phone"], body["access_token"]


def _login(http: TestClient, phone: str) -> str:
    resp = http.post("/api/auth/login", json={"phone": phone, "password": _PASSWORD})
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


def _create_project(http: TestClient, token: str, name: str) -> str:
    resp = http.post(
        "/api/projects",
        json={"name": name, "total_area": 80.0},
        headers=_headers(token),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _demote(http: TestClient, admin_token: str, user_id: str) -> None:
    resp = http.put(
        f"/api/admin/users/{user_id}/role",
        json={"role": "homeowner"},
        headers=_headers(admin_token),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["role"] == "homeowner"
    assert resp.json()["id"] == user_id


def _receive_within(sock, seconds: float):
    """Read one text frame, or return None when none arrives in time."""

    async def _recv():
        with anyio.fail_after(seconds):
            return await sock._send_rx.receive()

    try:
        message = sock.portal.call(_recv)
    except TimeoutError:
        return None
    try:
        sock._raise_on_close(message)
    except WebSocketDisconnect:
        return None
    text = message.get("text")
    if not text:
        return None
    return json.loads(text)


def _ws_url(project_id: str, token: str) -> str:
    return f"/ws/{project_id}?token={token}"


def _send_on_project(client: TestClient, project_id: str, token: str, payload: dict) -> str:
    """Open the project socket and send one event.

    Returns ``accepted`` when the server completed the handshake with
    ``connected``, ``rejected`` when the handshake was refused.
    """
    try:
        with client.websocket_connect(_ws_url(project_id, token)) as sock:
            try:
                hello = sock.receive_json()
            except WebSocketDisconnect:
                return "rejected"
            if hello.get("event") != "connected":
                return "rejected"
            sock.send_json(payload)
            return "accepted"
    except WebSocketDisconnect:
        return "rejected"


def _voice_opened(client: TestClient, project_id: str, token: str) -> bool:
    url = f"/api/voice/realtime?token={token}&project_id={project_id}"
    try:
        with client.websocket_connect(url) as sock:
            try:
                msg = sock.receive_json()
            except WebSocketDisconnect:
                return False
            return msg.get("type") == "connected"
    except WebSocketDisconnect:
        return False


def _build_world(http: TestClient) -> dict:
    """Owner project, a real administrator, and a token issued while the user was admin."""
    _, _, owner_token = _register(http, "业主")
    project_id = _create_project(http, owner_token, "业主项目")
    admin_id, admin_phone, _ = _register(http, "管理员")
    # Registration cannot mint an administrator. Write the role, then log in so
    # the token claim matches the database.
    _promote_in_database(admin_id)
    admin_token = _login(http, admin_phone)
    admin_claims = verify_token(admin_token)
    assert admin_claims["role"] == "admin"

    victim_id, victim_phone, _ = _register(http, "被降权用户")
    promoted = http.put(
        f"/api/admin/users/{victim_id}/role",
        json={"role": "admin"},
        headers=_headers(admin_token),
    )
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["role"] == "admin"
    # Issued while the database role is administrator. Later tests keep this
    # token across the demotion.
    stale_token = _login(http, victim_phone)
    claims = verify_token(stale_token)
    assert claims["role"] == "admin"
    assert claims["sub"] == victim_id
    return {
        "owner_token": owner_token,
        "project_id": project_id,
        "admin_token": admin_token,
        "victim_id": victim_id,
        "stale_token": stale_token,
    }


def _assert_http_no_longer_admin(http: TestClient, token: str, project_id: str) -> None:
    me = http.get("/api/auth/me", headers=_headers(token))
    if me.status_code == 200:
        assert me.json()["role"] != "admin"
    else:
        assert me.status_code == 401
    listing = http.get("/api/admin/users", headers=_headers(token))
    assert listing.status_code in (401, 403)
    detail = http.get(f"/api/projects/{project_id}", headers=_headers(token))
    assert detail.status_code in (401, 403)


@pytest.fixture
def clients():
    invalidate_user_cache()
    http = TestClient(app)
    other = TestClient(app)
    try:
        yield http, other
    finally:
        http.close()
        other.close()
        invalidate_user_cache()


def test_homeowner_token_cannot_broadcast_on_foreign_project(clients):
    """A token that was never an administrator is refused. Guards the harness."""
    http, attacker = clients
    world = _build_world(http)
    _, _, stranger = _register(http, "普通业主")
    with attacker.websocket_connect(_ws_url(world["project_id"], world["owner_token"])) as owner:
        hello = owner.receive_json()
        assert hello["event"] == "connected"
        outcome = _send_on_project(
            http,
            world["project_id"],
            stranger,
            {"event": "chat.message", "data": {"probe": "stranger", "content": "nope", "id": "s1"}},
        )
        assert outcome == "rejected"
        leaked = _receive_within(owner, 0.5)
        assert leaked is None


def test_demoted_admin_cannot_broadcast_on_foreign_project_websocket(clients):
    """After demotion, the old access token must not relay events into the project."""
    http, attacker = clients
    world = _build_world(http)
    token = world["stale_token"]
    project_id = world["project_id"]

    with attacker.websocket_connect(_ws_url(project_id, world["owner_token"])) as owner:
        assert owner.receive_json()["event"] == "connected"
        # The same token is a real administrator until the role write. The
        # relay path itself works; the failure is that it keeps working.
        while_admin = _send_on_project(
            http,
            project_id,
            token,
            {
                "event": "chat.message",
                "data": {
                    "probe": "while-admin",
                    "id": "while-admin",
                    "content": "still an administrator",
                    "sender_role": "admin",
                    "sender_name": "管理员",
                },
            },
        )
        assert while_admin == "accepted"
        relayed = owner.receive_json()
        assert relayed["event"] == "chat.message"
        assert relayed["data"]["probe"] == "while-admin"

        _demote(http, world["admin_token"], world["victim_id"])
        _assert_http_no_longer_admin(http, token, project_id)

        for event, data in (
            ("chat.message", {
                "probe": "after-demotion",
                "id": "after-chat",
                "content": "forged live message",
                "sender_role": "admin",
                "sender_name": "管理员",
            }),
            ("task.card", {
                "probe": "after-demotion",
                "card_type": "task_claim",
                "payload": {"title": "forged task"},
            }),
            ("smart.device.state", {
                "probe": "after-demotion",
                "device_id": "device-1",
                "action_status": "success",
                "state": {"power": "on"},
            }),
        ):
            outcome = _send_on_project(
                http, project_id, token, {"event": event, "data": data},
            )
            leaked = _receive_within(owner, 0.5) if outcome == "accepted" else None
            assert outcome == "rejected" and leaked is None, (event, outcome, leaked)


def test_stale_cached_admin_cannot_authorize_project_websocket(clients):
    """A user cached as admin before the role write must still be refused.

    ``get_current_user`` keeps the loaded user for 30 seconds. Reading that
    cache again, instead of the role committed by the demotion, must not open
    the socket.
    """
    http, attacker = clients
    world = _build_world(http)
    token = world["stale_token"]
    me = http.get("/api/auth/me", headers=_headers(token))
    assert me.status_code == 200, me.text
    assert me.json()["role"] == "admin"
    cached = _user_cache.get(world["victim_id"])
    assert cached is not None
    assert cached[1].role == "admin"

    _demote(http, world["admin_token"], world["victim_id"])

    with attacker.websocket_connect(
        _ws_url(world["project_id"], world["owner_token"]),
    ) as owner:
        assert owner.receive_json()["event"] == "connected"
        outcome = _send_on_project(
            http,
            world["project_id"],
            token,
            {
                "event": "task.card",
                "data": {
                    "probe": "cached-admin",
                    "card_type": "task_claim",
                    "payload": {"title": "cached role"},
                },
            },
        )
        leaked = _receive_within(owner, 0.5) if outcome == "accepted" else None
        assert outcome == "rejected" and leaked is None, (outcome, leaked)


def test_demoted_admin_cannot_open_voice_realtime_for_foreign_project(clients):
    """The voice socket applies the same token-role project check."""
    http, voice = clients
    world = _build_world(http)
    token = world["stale_token"]
    project_id = world["project_id"]
    opened_while_admin = _voice_opened(voice, project_id, token)
    assert opened_while_admin is True
    _demote(http, world["admin_token"], world["victim_id"])
    _assert_http_no_longer_admin(http, token, project_id)
    opened_after = _voice_opened(voice, project_id, token)
    assert opened_after is False


def test_client_event_stays_on_the_project_the_socket_joined(clients):
    """A frame that names another project is still delivered only to this socket's room.

    Authorization (which project the token may join) and delivery (which room
    receives the frame) are separate. Delivery must follow the project the
    handshake authorized, not a project id inside the frame.
    """
    http, sockets = clients
    world = _build_world(http)
    own_project_id = _create_project(http, world["stale_token"], "降权前自有项目")
    _demote(http, world["admin_token"], world["victim_id"])
    payload = {
        "event": "chat.message",
        "data": {
            "probe": "cross-project",
            "project_id": world["project_id"],
            "id": "cross-1",
            "content": "aimed at the other project",
            "sender_role": "admin",
            "sender_name": "管理员",
        },
    }
    with sockets.websocket_connect(
        _ws_url(world["project_id"], world["owner_token"]),
    ) as victim:
        assert victim.receive_json()["event"] == "connected"
        try:
            with http.websocket_connect(
                _ws_url(own_project_id, world["stale_token"]),
            ) as own:
                try:
                    hello = own.receive_json()
                except WebSocketDisconnect:
                    hello = None
                if hello is None or hello.get("event") != "connected":
                    leaked = None
                else:
                    assert hello["data"]["project_id"] == own_project_id
                    own.send_json(payload)
                    echoed = own.receive_json()
                    assert echoed["event"] == "chat.message"
                    assert echoed["data"]["probe"] == "cross-project"
                    leaked = _receive_within(victim, 0.5)
        except WebSocketDisconnect:
            leaked = None
        assert leaked is None
