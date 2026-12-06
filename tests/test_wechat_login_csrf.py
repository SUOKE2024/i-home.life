"""微信扫码登录 CSRF：state 必须绑定发起浏览器，且一次性核销。

漏洞在时这些用例失败，修复后通过。修复契约：

- ``GET /api/auth/wechat/authorize-url`` 在签发 state 的同一个响应里设置
  HttpOnly、SameSite=Lax 或 Strict 的绑定 cookie（Secure 与否随请求是否 https）。
- ``POST /api/auth/wechat/login`` 只接受「cookie 所绑定的 state」与请求体 state 一致，
  且该 nonce 尚未核销。校验失败不得再去微信换 code（不得先建号再拒绝）。
- 同一浏览器并发提交同一 state 时，只有一次交换可以成功。
"""
import asyncio
from contextlib import asynccontextmanager

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.main import app
from app.models.user import User
from app.services import wechat_oauth_service

_AUTHORIZE = "/api/auth/wechat/authorize-url"
_LOGIN = "/api/auth/wechat/login"
_TOKEN_URL = "https://api.weixin.qq.com/sns/oauth2/access_token"
_USERINFO_URL = "https://api.weixin.qq.com/sns/userinfo"

_ADDRESS = "云南省昆明市测试路1号"
_PHONE = "13800001111"
_PLAN_NAME = "被害人户型"


def _enable_wechat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "wechat_oauth_enabled", True)
    monkeypatch.setattr(get_settings(), "wechat_app_id", "wxtestappid123456")
    monkeypatch.setattr(get_settings(), "wechat_app_secret", "test-secret-not-real")
    monkeypatch.setattr(get_settings(), "wechat_redirect_uri", "https://ihome.test/wechat-callback")


class _WeChatResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def json(self) -> dict:
        return dict(self._payload)


def _install_wechat_http(monkeypatch: pytest.MonkeyPatch, code_to_openid: dict[str, str]) -> list[dict]:
    """用 exchange_code / fetch_userinfo 真实会请求的 URL 与字段做替身。

    替身只复现这两个函数读到的 JSON（errcode / openid / access_token / nickname），
    并在 access_token 请求处让出事件循环，使并发核销窗口可被观察到。
    """
    observed: list[dict] = []

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, params=None):
            query = dict(params or {})
            if url == _TOKEN_URL:
                observed.append({
                    "url": url,
                    "code": query.get("code"),
                    "grant_type": query.get("grant_type"),
                    "appid": query.get("appid"),
                    "has_secret": bool(query.get("secret")),
                })
                await asyncio.sleep(0.05)
                openid = code_to_openid.get(query.get("code"))
                if not openid:
                    return _WeChatResponse({"errcode": 40029, "errmsg": "invalid code"})
                return _WeChatResponse({
                    "access_token": f"wx-at-{openid}",
                    "openid": openid,
                    "unionid": f"union-{openid}",
                })
            if url == _USERINFO_URL:
                return _WeChatResponse({
                    "nickname": "扫码用户",
                    "headimgurl": "https://wx.example/a.png",
                })
            raise AssertionError(url)

    monkeypatch.setattr(wechat_oauth_service.httpx, "AsyncClient", _Client)
    return observed


@asynccontextmanager
async def _browser():
    """独立 cookie 罐，代表另一台浏览器。基址用 https，以便 Secure cookie 能被保存。"""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="https://ihome.test") as browser:
        yield browser


def _assert_binding_cookie(response) -> None:
    cookies = response.headers.get_list("set-cookie")
    assert cookies, "authorize-url 必须在发起扫码时下发浏览器绑定 cookie"
    ok = False
    for header in cookies:
        lowered = header.lower()
        if "httponly" not in lowered:
            continue
        if "samesite=lax" in lowered or "samesite=strict" in lowered:
            ok = True
    assert ok, "绑定 cookie 必须是 HttpOnly，且 SameSite 为 Lax 或 Strict"


async def _user_by_openid(db_session: AsyncSession, openid: str) -> User | None:
    result = await db_session.execute(select(User).where(User.wechat_openid == openid))
    return result.scalar_one_or_none()


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _plant_victim_data(victim: AsyncClient, token: str) -> None:
    created = await victim.post(
        "/api/projects",
        json={
            "name": "被害人家",
            "address": _ADDRESS,
            "contact_name": "被害人",
            "contact_phone": _PHONE,
        },
        headers=_auth(token),
    )
    assert created.status_code == 201, created.status_code
    plan = await victim.post(
        "/api/floorplans",
        json={"project_id": created.json()["id"], "name": _PLAN_NAME},
        headers=_auth(token),
    )
    assert plan.status_code == 201, plan.status_code


async def _attacker_reads_back(attacker: AsyncClient) -> dict:
    """攻击者用同一微信身份再次登录，读取受害者在被登录会话里写入的资料。"""
    issued = await attacker.get(_AUTHORIZE)
    assert issued.status_code == 200, issued.status_code
    login = await attacker.post(
        _LOGIN,
        json={"code": "code-attacker-returns", "state": issued.json()["state"]},
    )
    assert login.status_code == 200, login.status_code
    headers = _auth(login.json()["access_token"])
    projects = await attacker.get("/api/projects", headers=headers)
    assert projects.status_code == 200, projects.status_code
    assert projects.json(), "attacker account had no project"
    project = projects.json()[0]
    plans = await attacker.get(f"/api/floorplans/project/{project['id']}", headers=headers)
    assert plans.status_code == 200, plans.status_code
    return {
        "address": project["address"],
        "contact_phone": project["contact_phone"],
        "owner_id": project["owner_id"],
        "reader_user_id": login.json()["user"]["id"],
        "floorplan": plans.json()[0]["name"] if plans.json() else None,
    }


@pytest.mark.asyncio
async def test_wechat_login_rejects_state_from_another_browser(db_session, monkeypatch):
    """攻击者拿到的 code+state 被受害者浏览器提交时，不得签发攻击者的会话。"""
    _enable_wechat(monkeypatch)
    _install_wechat_http(monkeypatch, {
        "code-from-attacker-qr": "attacker-openid",
        "code-attacker-returns": "attacker-openid",
    })

    async with _browser() as attacker, _browser() as victim:
        issued = await attacker.get(_AUTHORIZE)
        assert issued.status_code == 200, issued.status_code
        state = issued.json()["state"]
        assert wechat_oauth_service.verify_oauth_state(state) is True

        victim_login = await victim.post(
            _LOGIN,
            json={"code": "code-from-attacker-qr", "state": state},
        )
        readback = None
        if victim_login.status_code == 200:
            await _plant_victim_data(victim, victim_login.json()["access_token"])
            readback = await _attacker_reads_back(attacker)
            assert readback["address"] == _ADDRESS
            assert readback["contact_phone"] == _PHONE
            assert readback["floorplan"] == _PLAN_NAME
            assert readback["owner_id"] == readback["reader_user_id"]

    assert victim_login.status_code == 401 and readback is None, {
        "login_status": victim_login.status_code,
        "attacker_could_read": readback,
    }
    assert await _user_by_openid(db_session, "attacker-openid") is None


@pytest.mark.asyncio
async def test_wechat_login_rejects_state_not_bound_to_this_cookie(db_session, monkeypatch):
    """浏览器持有自己的绑定 cookie 时，仍不得换掉请求体里另一个已签名的 state。"""
    _enable_wechat(monkeypatch)
    _install_wechat_http(monkeypatch, {"code-from-attacker-qr": "attacker-openid"})

    async with _browser() as attacker, _browser() as victim:
        own = await victim.get(_AUTHORIZE)
        assert own.status_code == 200, own.status_code
        stolen = await attacker.get(_AUTHORIZE)
        assert stolen.status_code == 200, stolen.status_code

        mixed = await victim.post(
            _LOGIN,
            json={"code": "code-from-attacker-qr", "state": stolen.json()["state"]},
        )

    assert mixed.status_code == 401
    assert await _user_by_openid(db_session, "attacker-openid") is None


@pytest.mark.asyncio
async def test_authorize_url_sets_httponly_binding_cookie(monkeypatch):
    _enable_wechat(monkeypatch)
    async with _browser() as browser:
        issued = await browser.get(_AUTHORIZE)
    assert issued.status_code == 200, issued.status_code
    _assert_binding_cookie(issued)


@pytest.mark.asyncio
async def test_wechat_oauth_state_is_single_use(db_session, monkeypatch):
    """同一 state 第一次交换成功后，再次提交（即使 cookie 仍在）必须在换 code 之前拒绝。"""
    _enable_wechat(monkeypatch)
    seen = _install_wechat_http(monkeypatch, {
        "first-code": "openid-first",
        "second-code": "openid-second",
    })

    async with _browser() as browser:
        issued = await browser.get(_AUTHORIZE)
        assert issued.status_code == 200, issued.status_code
        state = issued.json()["state"]
        first = await browser.post(_LOGIN, json={"code": "first-code", "state": state})
        assert first.status_code == 200, first.status_code
        before = len(seen)
        second = await browser.post(_LOGIN, json={"code": "second-code", "state": state})

    assert second.status_code == 401
    assert len(seen) == before
    assert await _user_by_openid(db_session, "openid-second") is None
    assert await _user_by_openid(db_session, "openid-first") is not None


@pytest.mark.asyncio
async def test_wechat_oauth_state_single_use_under_concurrent_exchange(db_session, monkeypatch):
    """核销必须盖住「检查通过」到「拿 code 去交换」之间的窗口。"""
    _enable_wechat(monkeypatch)
    seen = _install_wechat_http(monkeypatch, {
        "race-code-a": "race-openid-a",
        "race-code-b": "race-openid-b",
    })

    async with _browser() as browser:
        issued = await browser.get(_AUTHORIZE)
        assert issued.status_code == 200, issued.status_code
        state = issued.json()["state"]
        results = await asyncio.gather(
            browser.post(_LOGIN, json={"code": "race-code-a", "state": state}),
            browser.post(_LOGIN, json={"code": "race-code-b", "state": state}),
            return_exceptions=True,
        )

    exchanged = [row["code"] for row in seen]
    assert exchanged.count("race-code-a") + exchanged.count("race-code-b") == 1
    assert all(not isinstance(result, Exception) for result in results)
    statuses = sorted(result.status_code for result in results)
    assert statuses == [200, 401]
    created = []
    for openid in ("race-openid-a", "race-openid-b"):
        if await _user_by_openid(db_session, openid) is not None:
            created.append(openid)
    assert created == [exchanged[0].replace("race-code", "race-openid")]


@pytest.mark.asyncio
async def test_browser_that_started_wechat_flow_can_sign_in_once(db_session, monkeypatch):
    """发起扫码的那一个浏览器，用当次 state 与 code 仍可登录一次。"""
    _enable_wechat(monkeypatch)
    seen = _install_wechat_http(monkeypatch, {"own-code": "openid-own"})

    async with _browser() as browser:
        issued = await browser.get(_AUTHORIZE)
        assert issued.status_code == 200, issued.status_code
        _assert_binding_cookie(issued)
        state = issued.json()["state"]
        login = await browser.post(_LOGIN, json={"code": "own-code", "state": state})

    assert login.status_code == 200, login.status_code
    assert login.json()["user"]["role"] == "homeowner"
    assert seen and seen[0]["code"] == "own-code"
    assert seen[0]["grant_type"] == "authorization_code"
    assert seen[0]["appid"] == "wxtestappid123456"
    assert seen[0]["has_secret"] is True
    assert await _user_by_openid(db_session, "openid-own") is not None
