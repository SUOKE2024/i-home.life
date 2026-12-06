"""登录限流必须按网关看到的真实客户端计数，不能按调用方伪造的地址。

生产 Nginx（scripts/nginx-ihome.conf）对 /api/ 使用：

    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;

$proxy_add_x_forwarded_for 会把调用方已经写上的 X-Forwarded-For 原样保留，
再在末尾追加 TCP 对端地址。调用方每换一个伪造的首位地址，若限流只取首位，
认证配额（以及刷新配额、普通 API 配额）就会重新计算。

本文件把「Nginx 转发给上游的那对头」直接打到应用：
X-Real-IP 是对端，X-Forwarded-For 是「伪造地址, 对端」。
修复后这些请求必须落在同一个真实客户端的桶里。调用方提供的地址不得单独成桶。

配额数字读 Settings。本文件把三档窗口都收成同一个较小整数，只为缩短用例；
生产默认仍是 auth=10、refresh=30、api=60，由 tests/test_rate_limit.py 锁定。
"""
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.config import get_settings
from app.database import async_session
from app.middleware.rate_limit import reset_rate_limit_store
from app.models.refresh_token import RefreshToken
from app.models.user import User

_WINDOW = 4
_PASSWORD = "placeholder-password"
_TARGET_PHONE = "13900001001"
_SETUP_PEER = "203.0.113.8"
_ATTACK_PEER = "203.0.113.10"
_OTHER_PEER = "203.0.113.11"


@pytest.fixture(autouse=True)
def enable_rate_limit(monkeypatch):
    """启用限流并清空进程内窗口。窗口长度见模块说明。"""
    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "rate_limit_per_minute", _WINDOW)
    monkeypatch.setattr(settings, "rate_limit_auth_per_minute", _WINDOW)
    monkeypatch.setattr(settings, "rate_limit_refresh_per_minute", _WINDOW)
    reset_rate_limit_store()
    yield
    reset_rate_limit_store()


def _gateway_headers(peer: str, spoof: str) -> dict[str, str]:
    """Nginx 在 proxy_set_header 之后转发给上游的地址头。

    X-Real-IP 被设为 $remote_addr。X-Forwarded-For 是调用方原值加 ", " 加对端。
    """
    return {
        "X-Real-IP": peer,
        "X-Forwarded-For": f"{spoof}, {peer}",
    }


def _assert_blocked(resp) -> None:
    """超限必须是 429，且响应里不能带访问令牌或刷新令牌。"""
    payload = resp.json()
    leaked = [name for name in ("access_token", "refresh_token") if name in payload]
    assert resp.status_code == 429 and not leaked, (
        f"status={resp.status_code} token_fields={leaked}"
    )


async def _refresh_rows(user_id: str) -> int:
    async with async_session() as session:
        result = await session.execute(
            select(func.count()).select_from(RefreshToken).where(RefreshToken.user_id == user_id)
        )
        return int(result.scalar_one())


async def _user_id(phone: str) -> str | None:
    async with async_session() as session:
        result = await session.execute(select(User.id).where(User.phone == phone))
        return result.scalar_one_or_none()


async def _register(client: AsyncClient, phone: str, peer: str) -> None:
    resp = await client.post(
        "/api/auth/register",
        json={"phone": phone, "name": "限流目标", "password": _PASSWORD, "role": "homeowner"},
        headers=_gateway_headers(peer, "198.51.100.1"),
    )
    assert resp.status_code == 201, f"status={resp.status_code}"


async def _post_login(client: AsyncClient, phone: str, password: str, peer: str, spoof: str):
    return await client.post(
        "/api/auth/login",
        json={"phone": phone, "password": password},
        headers=_gateway_headers(peer, spoof),
    )


@pytest.mark.asyncio
async def test_spoofed_forwarded_for_does_not_issue_login_tokens(client: AsyncClient):
    """同一真实客户端换伪造的 X-Forwarded-For 首位时，正确密码也不得再签发令牌。

    前 rate_limit_auth_per_minute 次用错误手机号（不命中账户），第 N+1 次用已注册账户的
    正确密码，并换成一个新的伪造首位。修复前这次会 200 并写下 refresh 会话行。
    """
    await _register(client, _TARGET_PHONE, _SETUP_PEER)
    user_id = await _user_id(_TARGET_PHONE)
    assert user_id is not None
    before = await _refresh_rows(user_id)

    limit = get_settings().rate_limit_auth_per_minute
    for i in range(limit):
        resp = await _post_login(
            client, "13900001999", "wrong-placeholder", _ATTACK_PEER, f"198.51.100.{i + 1}"
        )
        assert resp.status_code != 429, f"request {i + 1} limited before the cap"

    blocked = await _post_login(
        client, _TARGET_PHONE, _PASSWORD, _ATTACK_PEER, "198.51.100.250"
    )
    _assert_blocked(blocked)
    assert await _refresh_rows(user_id) == before


@pytest.mark.asyncio
async def test_distinct_gateway_peers_do_not_share_a_spoofed_bucket(client: AsyncClient):
    """两个真实客户端即使提交同一个伪造首位，也不能共用一个桶。

    用尽对端 A 的认证配额后，对端 B 带着同一个伪造首位仍应进入登录逻辑；
    对端 A 再换一个伪造首位则必须 429。只按 TCP 对端（测试传输里恒为 127.0.0.1）
    计数会把 A 和 B 算成同一个客户端，本用例会失败。
    """
    limit = get_settings().rate_limit_auth_per_minute
    spoof = "198.51.100.50"
    for i in range(limit):
        resp = await _post_login(
            client, f"13900002{i:03d}", "wrong-placeholder", _ATTACK_PEER, spoof
        )
        assert resp.status_code != 429, f"request {i + 1} limited before the cap"

    other = await _post_login(
        client, "13900002999", "wrong-placeholder", _OTHER_PEER, spoof
    )
    assert other.status_code != 429, f"status={other.status_code}"

    again = await _post_login(
        client, "13900002998", "wrong-placeholder", _ATTACK_PEER, "198.51.100.77"
    )
    _assert_blocked(again)


@pytest.mark.asyncio
async def test_register_and_ecosystem_login_share_the_real_client_auth_bucket(client: AsyncClient):
    """注册和生态登录与密码登录共用认证桶，并且同样忽略伪造的首位地址。"""
    limit = get_settings().rate_limit_auth_per_minute
    for i in range(limit):
        resp = await _post_login(
            client, "13900003999", "wrong-placeholder", _ATTACK_PEER, f"198.51.100.{i + 1}"
        )
        assert resp.status_code != 429

    new_phone = "13900003001"
    blocked_register = await client.post(
        "/api/auth/register",
        json={"phone": new_phone, "name": "不应创建", "password": _PASSWORD, "role": "homeowner"},
        headers=_gateway_headers(_ATTACK_PEER, "198.51.100.251"),
    )
    _assert_blocked(blocked_register)
    assert await _user_id(new_phone) is None

    blocked_ecosystem = await client.post(
        "/api/auth/ecosystem/login",
        json={"ecosystem_token": "placeholder-token"},
        headers=_gateway_headers(_ATTACK_PEER, "198.51.100.252"),
    )
    _assert_blocked(blocked_ecosystem)

    # 刷新配额独立。认证桶用尽后，同一真实客户端的一次刷新仍应到达令牌校验。
    refresh = await client.post(
        "/api/auth/refresh",
        json={"refresh_token": "placeholder-token"},
        headers=_gateway_headers(_ATTACK_PEER, "198.51.100.253"),
    )
    assert refresh.status_code != 429, f"status={refresh.status_code}"


@pytest.mark.asyncio
async def test_register_cap_itself_ignores_spoofed_forwarded_for(client: AsyncClient):
    """只打注册接口时，伪造的首位地址也不能把配额清零。超限的那次不得落账户。"""
    limit = get_settings().rate_limit_auth_per_minute
    for i in range(limit):
        resp = await client.post(
            "/api/auth/register",
            json={"phone": f"1391000{i:04d}", "password": _PASSWORD, "role": "homeowner"},
            headers=_gateway_headers(_ATTACK_PEER, f"198.51.100.{i + 1}"),
        )
        assert resp.status_code != 429, f"request {i + 1} status={resp.status_code}"

    new_phone = "13900003002"
    blocked = await client.post(
        "/api/auth/register",
        json={"phone": new_phone, "name": "不应创建", "password": _PASSWORD, "role": "homeowner"},
        headers=_gateway_headers(_ATTACK_PEER, "198.51.100.250"),
    )
    _assert_blocked(blocked)
    assert await _user_id(new_phone) is None


@pytest.mark.asyncio
async def test_refresh_cap_ignores_spoofed_forwarded_for(client: AsyncClient):
    """刷新接口有单独配额，但客户端身份的取法与登录相同。"""
    limit = get_settings().rate_limit_refresh_per_minute
    body = {"refresh_token": "placeholder-token"}
    for i in range(limit):
        resp = await client.post(
            "/api/auth/refresh",
            json=body,
            headers=_gateway_headers(_ATTACK_PEER, f"198.51.100.{i + 1}"),
        )
        assert resp.status_code != 429, f"request {i + 1} status={resp.status_code}"

    blocked = await client.post(
        "/api/auth/refresh",
        json=body,
        headers=_gateway_headers(_ATTACK_PEER, "198.51.100.250"),
    )
    _assert_blocked(blocked)


_API_CASES = [
    ("get", "/api/auth/me", None),
    ("post", "/api/auth/oneclick/login", {"access_token": "placeholder-token"}),
    ("post", "/api/auth/oneclick/h5/login", {"sp_token": "placeholder-token"}),
    ("post", "/api/auth/oneclick/h5/auth-token", None),
    ("post", "/api/auth/wechat/login", {"code": "placeholder-token", "state": "placeholder-token"}),
    ("post", "/api/auth/webauthn/login/begin", {"phone": "13900001001"}),
    ("post", "/api/auth/webauthn/login/complete", {"credential": {}}),
    ("post", "/api/auth/miniprogram/login", {"code": "placeholder-token"}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path,body", _API_CASES, ids=[item[1] for item in _API_CASES])
async def test_api_bucket_ignores_spoofed_forwarded_for(client: AsyncClient, method, path, body):
    """普通 API 桶（含一键登录、微信、Passkey、小程序登录）同样不得按伪造首位分桶。

    这些路由不在认证桶里，走 rate_limit_per_minute。未配置外部身份源时处理器会在
    本地拒绝，限流发生在那之前。
    """
    limit = get_settings().rate_limit_per_minute
    peer = "203.0.113.20"
    for i in range(limit):
        resp = await client.request(
            method,
            path,
            json=body,
            headers=_gateway_headers(peer, f"198.51.100.{i + 1}"),
        )
        assert resp.status_code != 429, f"{path} request {i + 1} status={resp.status_code}"

    blocked = await client.request(
        method,
        path,
        json=body,
        headers=_gateway_headers(peer, "198.51.100.250"),
    )
    _assert_blocked(blocked)


@pytest.mark.asyncio
async def test_password_failures_lock_the_account_without_using_source_address(client: AsyncClient):
    """同一手机号的失败次数用尽认证配额后，换真实地址也不能再猜中并拿到令牌。

    每一次失败都来自不同的 X-Real-IP 和不同的伪造首位，因此按地址分桶的限流
    不会拦住它们。锁定阈值与 rate_limit_auth_per_minute 相同。另一个手机号不受影响。
    """
    await _register(client, _TARGET_PHONE, _SETUP_PEER)
    user_id = await _user_id(_TARGET_PHONE)
    assert user_id is not None
    before = await _refresh_rows(user_id)
    limit = get_settings().rate_limit_auth_per_minute

    for i in range(limit):
        peer = f"203.0.113.{20 + i}"
        resp = await _post_login(
            client, _TARGET_PHONE, "wrong-placeholder", peer, f"198.51.100.{i + 1}"
        )
        assert resp.status_code == 401, f"failure {i + 1} status={resp.status_code}"

    blocked = await _post_login(
        client, _TARGET_PHONE, _PASSWORD, "203.0.113.40", "198.51.100.250"
    )
    _assert_blocked(blocked)
    assert await _refresh_rows(user_id) == before

    other_phone = "13900001002"
    await _register(client, other_phone, "203.0.113.41")
    other = await _post_login(
        client, other_phone, _PASSWORD, "203.0.113.42", "198.51.100.249"
    )
    assert other.status_code == 200
    other_keys = set(other.json())
    assert {"access_token", "refresh_token"} <= other_keys
