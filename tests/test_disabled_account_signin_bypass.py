"""Disabled accounts must not be issued a new access token.

Password, WeChat, mini program, carrier one-tap (app and H5), and ecosystem
sign-in all call ``_issue_and_persist`` without reading ``users.is_active``.
Refresh already refuses a disabled account. These tests fail while that
issuance still happens, and pass once the shared issuer rejects an inactive
account before any access or refresh token is stored.

Passkey login is not covered: completing it requires a real authenticator
assertion, and the existing ``is_active`` check runs before signature
verification. Registration of the same phone is not covered: the duplicate
phone check returns 409 before issuance.
"""
import asyncio
import base64
import contextlib
import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import paseto
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from httpx import AsyncClient
from paseto.keys.asymmetric_key import AsymmetricSecretKey
from paseto.protocols.v4 import ProtocolVersion4 as v4

from app.auth.paseto_handler import _secret64_from_seed, create_token, verify_token
from app.config import get_settings
from app.main import app
from app.services import phone_number_auth_service, wechat_miniprogram_service, wechat_oauth_service

_PASSWORD = "test123456"


def _db_path() -> str:
    url = os.environ["DATABASE_URL"]
    prefix = "sqlite+aiosqlite:///"
    if not url.startswith(prefix):
        raise RuntimeError("test database url is not the pid-isolated sqlite file")
    return url[len(prefix):]


def _query_one(sql: str, params: tuple):
    conn = sqlite3.connect(_db_path(), timeout=5)
    try:
        return conn.execute(sql, params).fetchone()
    finally:
        conn.close()


def _execute(sql: str, params: tuple) -> None:
    conn = sqlite3.connect(_db_path(), timeout=5)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _refresh_count(user_id: str) -> int:
    row = _query_one(
        "SELECT COUNT(*) FROM refresh_tokens WHERE user_id = ?",
        (user_id,),
    )
    return int(row[0])


def _user_still_disabled(user_id: str) -> bool:
    row = _query_one("SELECT is_active FROM users WHERE id = ?", (user_id,))
    return row is not None and row[0] in (0, False)


async def _register(client: AsyncClient, phone: str, name: str) -> dict:
    resp = await client.post(
        "/api/auth/register",
        json={"phone": phone, "name": name, "password": _PASSWORD, "role": "homeowner"},
    )
    assert resp.status_code == 201, resp.status_code
    body = resp.json()
    assert body["user"]["id"]
    return body


async def _admin_headers(client: AsyncClient) -> dict:
    """Register a homeowner, then mark that row admin so the status endpoint can run."""
    admin = await _register(client, "13900021000", "lockout-admin")
    _execute("UPDATE users SET role = ? WHERE id = ?", ("admin", admin["user"]["id"]))
    token = create_token(admin["user"]["id"], "admin")
    return {"Authorization": f"Bearer {token}"}


async def _disable(client: AsyncClient, admin_headers: dict, user_id: str) -> None:
    resp = await client.put(
        f"/api/admin/users/{user_id}/status",
        json={"is_active": False},
        headers=admin_headers,
    )
    assert resp.status_code == 200, resp.status_code
    assert resp.json()["is_active"] is False
    assert resp.json()["id"] == user_id
    assert _user_still_disabled(user_id)


async def _create_project(client: AsyncClient, access_token: str) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": "lockout-project", "total_area": 80.0},
        headers={"Authorization": f"Bearer {access_token}"},
    )
    assert resp.status_code == 201, resp.status_code
    return resp.json()["id"]


async def _ws_result(path: str) -> str:
    """Drive the ASGI websocket route on the test loop and report the first frame."""
    path_only, _, query = path.partition("?")
    incoming: asyncio.Queue = asyncio.Queue()
    outgoing: asyncio.Queue = asyncio.Queue()
    await incoming.put({"type": "websocket.connect"})

    async def receive():
        return await incoming.get()

    async def send(message):
        await outgoing.put(message)

    scope = {
        "type": "websocket",
        "asgi": {"spec_version": "2.4", "version": "3.0"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": path_only,
        "raw_path": path_only.encode(),
        "query_string": query.encode(),
        "headers": [(b"host", b"test")],
        "client": ("127.0.0.1", 123),
        "server": ("test", 80),
        "root_path": "",
        "subprotocols": [],
        "state": {},
    }
    task = asyncio.create_task(app(scope, receive, send))
    try:
        accepted = False
        while True:
            message = await asyncio.wait_for(outgoing.get(), timeout=5)
            kind = message.get("type")
            if kind == "websocket.accept":
                accepted = True
                continue
            if kind == "websocket.close":
                return f"closed:{message.get('code')}"
            if kind == "websocket.send":
                raw = message.get("text")
                if raw is None and message.get("bytes") is not None:
                    raw = message["bytes"].decode()
                payload = json.loads(raw or "{}")
                event = payload.get("event") or payload.get("type")
                if event == "connected" and accepted:
                    return "accepted"
                return f"unexpected:{event}"
    except Exception as exc:
        return f"error:{type(exc).__name__}"
    finally:
        await incoming.put({"type": "websocket.disconnect"})
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task


async def _channel_probe(client: AsyncClient, access_token: str, project_id: str) -> dict:
    """Exercise the two sessions that verify the token without loading the account."""
    claims = verify_token(access_token)
    query = urlencode({"token": access_token})
    voice_query = urlencode({"token": access_token, "project_id": project_id})
    me = await client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    return {
        "sub_matches_disabled_user": None,  # filled by caller that knows the id
        "role": claims.get("role"),
        "sub": claims.get("sub"),
        "me_status": me.status_code,
        "live_channel": await _ws_result(f"/ws/{project_id}?{query}"),
        "voice": await _ws_result(f"/api/voice/realtime?{voice_query}"),
    }


async def _assert_relogin_refused(
    client: AsyncClient,
    resp,
    user_id: str,
    refresh_before: int,
    project_id: str,
    expected_role: str,
) -> None:
    """A disabled account must not gain a token, a refresh row, or a live session.

    When issuance still happens, the failure text records /me, the project
    live channel, and the voice socket so the bypass is visible. The token
    itself is not included.
    """
    body = resp.json()
    issued = isinstance(body.get("access_token"), str) and body.get("access_token") != ""
    probe = None
    if issued:
        probe = await _channel_probe(client, body["access_token"], project_id)
        probe["sub_matches_disabled_user"] = probe.pop("sub") == user_id
        probe["role_matches_account"] = probe["role"] == expected_role
    assert resp.status_code in (401, 403), (
        f"status={resp.status_code} issued={issued} "
        f"refresh_delta={_refresh_count(user_id) - refresh_before} "
        f"still_disabled={_user_still_disabled(user_id)} probe={probe}"
    )
    assert not issued
    assert "refresh_token" not in body
    assert _refresh_count(user_id) == refresh_before
    assert _user_still_disabled(user_id)


def _life_signer():
    """Ephemeral ecosystem signer. Same claim shape as the product verifier."""
    sk = ed25519.Ed25519PrivateKey.generate()
    seed = sk.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    key = AsymmetricSecretKey(key_material=_secret64_from_seed(seed), protocol=v4)
    pk_raw = sk.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    paserk = "k4.public." + base64.urlsafe_b64encode(pk_raw).rstrip(b"=").decode()

    def sign(user_id: str) -> str:
        exp = datetime.now(timezone.utc) + timedelta(minutes=30)
        claims = {
            "user_id": user_id,
            "username": "生活用户",
            "roles": ["user"],
            "type": "access",
            "iss": "suoke-life-auth",
            "aud": "suoke-life-app",
            "jti": str(uuid.uuid4()),
            "exp": exp.isoformat(),
            "iat": datetime.now(timezone.utc).isoformat(),
        }
        return paseto.create(key=key, purpose="public", claims=claims)

    return paserk, sign


@pytest.mark.asyncio
async def test_active_password_login_still_issues(client: AsyncClient):
    """An active account must still receive a token. Guards a fix that rejects everyone."""
    await _register(client, "13900021001", "still-active")
    resp = await client.post(
        "/api/auth/login",
        json={"phone": "13900021001", "password": _PASSWORD},
    )
    assert resp.status_code == 200
    assert isinstance(resp.json().get("access_token"), str)
    assert resp.json()["user"]["role"] == "homeowner"


@pytest.mark.asyncio
async def test_refresh_still_refuses_disabled_account(client: AsyncClient):
    """The refresh path already loads the account. Keep that refusal."""
    registered = await _register(client, "13900021002", "refresh-lockout")
    user_id = registered["user"]["id"]
    before = _refresh_count(user_id)
    admin = await _admin_headers(client)
    await _disable(client, admin, user_id)
    resp = await client.post(
        "/api/auth/refresh",
        json={"refresh_token": registered["refresh_token"]},
    )
    assert resp.status_code == 401
    assert "access_token" not in resp.json()
    assert _refresh_count(user_id) == before
    assert _user_still_disabled(user_id)


@pytest.mark.asyncio
async def test_password_login_refuses_disabled_account(client: AsyncClient):
    registered = await _register(client, "13900021003", "password-lockout")
    user_id = registered["user"]["id"]
    project_id = await _create_project(client, registered["access_token"])
    admin = await _admin_headers(client)
    await _disable(client, admin, user_id)
    before = _refresh_count(user_id)
    resp = await client.post(
        "/api/auth/login",
        json={"phone": "13900021003", "password": _PASSWORD},
    )
    await _assert_relogin_refused(client, resp, user_id, before, project_id, "homeowner")


@pytest.mark.asyncio
async def test_wechat_login_refuses_disabled_account(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(get_settings(), "wechat_oauth_enabled", True)
    monkeypatch.setattr(get_settings(), "wechat_app_id", "wxtestappid123456")
    monkeypatch.setattr(get_settings(), "wechat_app_secret", "placeholder-not-a-secret")
    monkeypatch.setattr(get_settings(), "wechat_redirect_uri", "https://i-home.life/wechat-callback")

    async def fake_exchange(code: str) -> dict:
        assert code == "wx-code"
        return {
            "openid": "openid-lockout",
            "unionid": "union-lockout",
            "access_token": "provider-access",
        }

    async def fake_userinfo(access_token: str, openid: str) -> dict:
        return {"nickname": "微信业主", "headimgurl": "https://example.invalid/a.png"}

    monkeypatch.setattr(wechat_oauth_service, "exchange_code", fake_exchange)
    monkeypatch.setattr(wechat_oauth_service, "fetch_userinfo", fake_userinfo)

    state = wechat_oauth_service.create_oauth_state()
    first = await client.post("/api/auth/wechat/login", json={"code": "wx-code", "state": state})
    assert first.status_code == 200, first.status_code
    user_id = first.json()["user"]["id"]
    project_id = await _create_project(client, first.json()["access_token"])
    admin = await _admin_headers(client)
    await _disable(client, admin, user_id)
    before = _refresh_count(user_id)
    users_before = _query_one("SELECT COUNT(*) FROM users", ())[0]

    state = wechat_oauth_service.create_oauth_state()
    resp = await client.post("/api/auth/wechat/login", json={"code": "wx-code", "state": state})
    await _assert_relogin_refused(client, resp, user_id, before, project_id, "homeowner")
    assert _query_one("SELECT COUNT(*) FROM users", ())[0] == users_before


@pytest.mark.asyncio
async def test_miniprogram_login_refuses_disabled_account(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(get_settings(), "miniprogram_login_enabled", True)
    monkeypatch.setattr(get_settings(), "miniprogram_app_id", "wxtestmp00000001")
    monkeypatch.setattr(get_settings(), "miniprogram_app_secret", "placeholder-not-a-secret")

    async def fake_session(code: str) -> dict:
        assert code == "mp-code"
        return {"openid": "mp-openid-lockout", "unionid": "union-mp-lockout"}

    monkeypatch.setattr(wechat_miniprogram_service, "code_to_session", fake_session)

    first = await client.post(
        "/api/auth/miniprogram/login",
        json={"code": "mp-code", "nickname": "小程序业主"},
    )
    assert first.status_code == 200, first.status_code
    user_id = first.json()["user"]["id"]
    project_id = await _create_project(client, first.json()["access_token"])
    admin = await _admin_headers(client)
    await _disable(client, admin, user_id)
    before = _refresh_count(user_id)
    users_before = _query_one("SELECT COUNT(*) FROM users", ())[0]

    resp = await client.post("/api/auth/miniprogram/login", json={"code": "mp-code"})
    await _assert_relogin_refused(client, resp, user_id, before, project_id, "homeowner")
    assert _query_one("SELECT COUNT(*) FROM users", ())[0] == users_before
    stored = _query_one("SELECT wechat_openid FROM users WHERE id = ?", (user_id,))
    assert stored[0] == "mp:mp-openid-lockout"


@pytest.mark.asyncio
async def test_oneclick_app_login_refuses_disabled_account(client: AsyncClient, monkeypatch):
    phone = "13900021004"

    async def fake_get_mobile(access_token: str) -> str:
        assert access_token == "carrier-proof"
        return phone

    monkeypatch.setattr(phone_number_auth_service, "get_mobile", fake_get_mobile)

    first = await client.post("/api/auth/oneclick/login", json={"access_token": "carrier-proof"})
    assert first.status_code == 200, first.status_code
    user_id = first.json()["user"]["id"]
    assert first.json()["user"]["phone"] == phone
    project_id = await _create_project(client, first.json()["access_token"])
    admin = await _admin_headers(client)
    await _disable(client, admin, user_id)
    before = _refresh_count(user_id)

    resp = await client.post("/api/auth/oneclick/login", json={"access_token": "carrier-proof"})
    await _assert_relogin_refused(client, resp, user_id, before, project_id, "homeowner")


@pytest.mark.asyncio
async def test_oneclick_h5_login_refuses_disabled_account(client: AsyncClient, monkeypatch):
    phone = "13900021005"

    async def fake_get_mobile(access_token: str) -> str:
        return phone

    async def fake_h5(sp_token: str) -> str:
        assert sp_token == "h5-carrier-proof"
        return phone

    monkeypatch.setattr(phone_number_auth_service, "get_mobile", fake_get_mobile)
    monkeypatch.setattr(phone_number_auth_service, "get_phone_with_token", fake_h5)

    first = await client.post("/api/auth/oneclick/login", json={"access_token": "carrier-proof"})
    assert first.status_code == 200, first.status_code
    user_id = first.json()["user"]["id"]
    project_id = await _create_project(client, first.json()["access_token"])
    admin = await _admin_headers(client)
    await _disable(client, admin, user_id)
    before = _refresh_count(user_id)

    resp = await client.post("/api/auth/oneclick/h5/login", json={"sp_token": "h5-carrier-proof"})
    await _assert_relogin_refused(client, resp, user_id, before, project_id, "homeowner")


@pytest.mark.asyncio
async def test_ecosystem_login_refuses_disabled_account(client: AsyncClient, monkeypatch):
    paserk, sign = _life_signer()
    monkeypatch.setattr(get_settings(), "ecosystem_public_paserk", paserk)
    life_user = "life-user-lockout"

    first = await client.post(
        "/api/auth/ecosystem/login",
        json={"ecosystem_token": sign(life_user)},
    )
    assert first.status_code == 200, first.status_code
    user_id = first.json()["user"]["id"]
    assert first.json()["user"]["role"] == "homeowner"
    project_id = await _create_project(client, first.json()["access_token"])
    admin = await _admin_headers(client)
    await _disable(client, admin, user_id)
    before = _refresh_count(user_id)
    users_before = _query_one("SELECT COUNT(*) FROM users", ())[0]

    resp = await client.post(
        "/api/auth/ecosystem/login",
        json={"ecosystem_token": sign(life_user)},
    )
    await _assert_relogin_refused(client, resp, user_id, before, project_id, "homeowner")
    assert _query_one("SELECT COUNT(*) FROM users", ())[0] == users_before
