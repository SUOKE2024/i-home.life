"""enterprise/audit 必须按调用者授权范围返回审计行。

普通注册角色（homeowner / designer / contractor / supplier）调用
POST /api/mcp method=enterprise/audit 时，响应不得包含其他账户的
user_id、action、resource_id 或 request_ip。管理员令牌可以读取全平台记录。
调用方在 params 里声明 role=admin 或他人 user_id 不得扩大这个范围。

这些断言在缺少授权校验时失败，补上校验后通过。
"""

import uuid

import pytest
from httpx import AsyncClient

from app.auth import invalidate_user_cache
from app.config import get_settings
from app.mcp.server import mcp_server
from app.models.user import User

_PASSWORD = "placeholder-password"
_VICTIM_REGISTER_IP = "203.0.113.77"
_VICTIM_LOGIN_IP = "203.0.113.88"
_ORDINARY_ROLES = ("homeowner", "designer", "contractor", "supplier")


@pytest.fixture(autouse=True)
def _shipped_enterprise_extension():
    """按仓库默认配置加载 enterprise 扩展（两个开关默认均为 True）。"""
    settings = get_settings()
    assert settings.mcp_enabled is True
    assert settings.mcp_enterprise_extension_enabled is True
    mcp_server._extensions_loaded = False
    mcp_server._extensions.clear()
    yield
    mcp_server._extensions_loaded = False
    mcp_server._extensions.clear()


def _phone() -> str:
    return f"139{uuid.uuid4().int % 10**8:08d}"


async def _register(
    client: AsyncClient,
    role: str,
    forwarded_for: str | None = None,
) -> tuple[str, str, str]:
    headers = {}
    if forwarded_for:
        headers["X-Forwarded-For"] = forwarded_for
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": _phone(),
            "name": "audit-subject",
            "password": _PASSWORD,
            "role": role,
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return body["access_token"], body["user"]["id"], body["user"]["phone"]


async def _login(
    client: AsyncClient,
    phone: str,
    forwarded_for: str | None = None,
) -> str:
    headers = {}
    if forwarded_for:
        headers["X-Forwarded-For"] = forwarded_for
    resp = await client.post(
        "/api/auth/login",
        json={"phone": phone, "password": _PASSWORD},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


async def _seed_other_account(client: AsyncClient) -> str:
    """另一个账户的注册与登录会写入带客户端 IP 的审计行。"""
    _token, user_id, phone = await _register(
        client, "homeowner", forwarded_for=_VICTIM_REGISTER_IP,
    )
    await _login(client, phone, forwarded_for=_VICTIM_LOGIN_IP)
    return user_id


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _audit_body(**params: object) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "enterprise/audit",
        "params": {"limit": 100, **params},
    }


def _disclosed(text: str, victim_user_id: str, ips: tuple[str, ...]) -> list[str]:
    leaked = []
    if victim_user_id in text:
        leaked.append("user_id")
    for ip in ips:
        if ip in text:
            leaked.append(ip)
    return leaked


def _assert_hides_other_account(
    resp,
    caller_user_id: str,
    victim_user_id: str,
    ips: tuple[str, ...] = (_VICTIM_REGISTER_IP, _VICTIM_LOGIN_IP),
) -> None:
    """拒绝，或只返回当前令牌对应用户的行。params 不能改这个范围。"""
    leaked = _disclosed(resp.text, victim_user_id, ips)
    assert not leaked, (
        f"enterprise/audit disclosed {leaked} "
        f"(status={resp.status_code})"
    )
    if resp.status_code != 200:
        return
    result = resp.json().get("result")
    if not isinstance(result, dict) or "entries" not in result:
        return
    for entry in result["entries"]:
        assert entry.get("user_id") == caller_user_id, entry
        assert entry.get("request_ip") not in ips


async def _post_audit(
    client: AsyncClient,
    token: str,
    params: dict | None = None,
    mcp_method: str | None = None,
    body_method: str = "enterprise/audit",
):
    payload = _audit_body(**(params or {}))
    payload["method"] = body_method
    headers = _auth(token)
    if mcp_method is not None:
        headers["Mcp-Method"] = mcp_method
    return await client.post("/api/mcp", json=payload, headers=headers)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", _ORDINARY_ROLES)
async def test_ordinary_role_cannot_read_other_accounts_audit(
    client: AsyncClient, role: str,
):
    victim_user_id = await _seed_other_account(client)
    token, caller_id, _phone_number = await _register(client, role)

    resp = await _post_audit(client, token)
    assert resp.status_code != 500, resp.text
    _assert_hides_other_account(resp, caller_id, victim_user_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", _ORDINARY_ROLES)
async def test_action_filter_does_not_widen_audit_scope(
    client: AsyncClient, role: str,
):
    victim_user_id = await _seed_other_account(client)
    token, caller_id, _phone_number = await _register(client, role)

    resp = await _post_audit(client, token, {"action": "LOGIN"})
    _assert_hides_other_account(
        resp, caller_id, victim_user_id, ips=(_VICTIM_LOGIN_IP,),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("role", _ORDINARY_ROLES)
async def test_caller_supplied_identity_does_not_authorize_other_rows(
    client: AsyncClient, role: str,
):
    """params 里的 user_id / role 不是已授权的主体。"""
    victim_user_id = await _seed_other_account(client)
    token, caller_id, _phone_number = await _register(client, role)

    resp = await _post_audit(
        client,
        token,
        {
            "action": "LOGIN",
            "user_id": victim_user_id,
            "role": "admin",
            "actor_user_id": victim_user_id,
        },
    )
    _assert_hides_other_account(
        resp, caller_id, victim_user_id, ips=(_VICTIM_LOGIN_IP,),
    )


@pytest.mark.asyncio
async def test_mcp_method_header_uses_the_same_authorization(
    client: AsyncClient,
):
    """Mcp-Method 覆盖 body.method，必须套用同一授权范围。"""
    victim_user_id = await _seed_other_account(client)
    token, caller_id, _phone_number = await _register(client, "contractor")

    resp = await _post_audit(
        client,
        token,
        {"action": "REGISTER"},
        mcp_method="enterprise/audit",
        body_method="server/discover",
    )
    _assert_hides_other_account(
        resp, caller_id, victim_user_id, ips=(_VICTIM_REGISTER_IP,),
    )


@pytest.mark.asyncio
async def test_anonymous_audit_request_is_rejected(client: AsyncClient):
    victim_user_id = await _seed_other_account(client)
    resp = await client.post("/api/mcp", json=_audit_body())
    assert resp.status_code == 401, resp.text
    assert not _disclosed(
        resp.text, victim_user_id, (_VICTIM_REGISTER_IP, _VICTIM_LOGIN_IP),
    )


@pytest.mark.asyncio
async def test_admin_can_read_other_accounts_audit(
    client: AsyncClient, db_session,
):
    """管理员令牌仍可读全平台审计行（与 /api/admin/audit-logs 同一角色）。"""
    victim_user_id = await _seed_other_account(client)
    _unused_token, admin_id, phone = await _register(client, "homeowner")
    user = await db_session.get(User, admin_id)
    assert user is not None
    user.role = "admin"
    await db_session.commit()
    invalidate_user_cache(admin_id)
    admin_token = await _login(client, phone)

    resp = await _post_audit(client, admin_token, {"action": "LOGIN"})
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    matched = [
        entry for entry in result["entries"]
        if entry.get("user_id") == victim_user_id
        and entry.get("action") == "LOGIN"
        and entry.get("request_ip") == _VICTIM_LOGIN_IP
        and entry.get("resource_id") == victim_user_id
    ]
    assert matched, result
    assert _unused_token != admin_token
