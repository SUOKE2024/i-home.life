"""MCP Tasks 跨账号授权：tasks 存在进程级字典且不记录创建者。

这些用例走 POST /api/mcp 的真实 JSON-RPC 路径（与 app/api/mcp.py 的
tasks/* 分发一致）。漏洞仍在时，另一普通账号可以读到任务名称、参数和结果，
并可以改写或取消该任务，因此断言失败。修复后：仅创建者与 admin 可以
get / list / update / cancel，且授权对象必须就是被操作的那条任务。
"""

import uuid

import pytest
from httpx import AsyncClient
from starlette.routing import Mount

from app.api import mcp as mcp_api
from app.main import app

# 与 tests/test_mcp_2026_07_28.py 相同：静态挂载挡住 /api/mcp 时补注册真实路由。
_mcp_registered = any(
    getattr(r, "path", "").startswith("/api/mcp") for r in app.routes
)
if not _mcp_registered:
    _static_mounts = [
        r for r in app.router.routes
        if isinstance(r, Mount) and r.path in ("/", "")
    ]
    app.router.routes = [
        r for r in app.router.routes
        if not (isinstance(r, Mount) and r.path in ("/", ""))
    ]
    app.include_router(mcp_api.router, prefix="/api")
    app.router.routes.extend(_static_mounts)


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client: AsyncClient, role: str = "homeowner") -> tuple[str, str]:
    """注册普通账号。返回 (access_token, user_id)。"""
    phone = "139" + uuid.uuid4().hex[:8]
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": phone,
            "name": "MCP任务授权测试",
            "password": "test123456",
            "role": role,
        },
    )
    assert resp.status_code in (200, 201), resp.text
    body = resp.json()
    return body["access_token"], body["user"]["id"]


async def _admin_headers() -> dict:
    """库内直接建 admin 并签发访问令牌（注册接口拒绝自助提升 admin）。"""
    from app.auth.paseto_handler import create_token
    from app.database import async_session
    from app.models.user import User

    user_id = str(uuid.uuid4())
    async with async_session() as db:
        db.add(User(
            id=user_id,
            phone="139" + uuid.uuid4().hex[:8],
            name="MCP任务管理员",
            role="admin",
            hashed_password="x",
        ))
        await db.commit()
    return _headers(create_token(user_id, "admin"))


async def _rpc(
    client: AsyncClient,
    token: str,
    method: str,
    params: dict | None = None,
    *,
    header_method: str | None = None,
    rpc_id: int = 1,
) -> object:
    headers = _headers(token)
    if header_method is not None:
        headers["Mcp-Method"] = header_method
    resp = await client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params or {}},
        headers=headers,
    )
    return resp


def _task_from(resp) -> dict:
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "error" not in body, body
    return body["result"]["task"]


def _assert_hidden(resp, *markers: str) -> None:
    """跨账号读/写不得带回任务名称、参数、结果或元数据。"""
    raw = resp.text
    for marker in markers:
        assert marker not in raw, raw
    if resp.status_code == 200:
        body = resp.json()
        assert "error" in body, body
        result = body.get("result")
        assert not isinstance(result, dict) or "task" not in result
        tasks = result.get("tasks") if isinstance(result, dict) else None
        assert not tasks
    else:
        assert resp.status_code in (401, 403, 404), resp.text


async def _create(client, token, name, arguments, metadata=None) -> dict:
    resp = await _rpc(
        client,
        token,
        "tasks/create",
        {"name": name, "arguments": arguments, "metadata": metadata or {}},
    )
    return _task_from(resp)


async def _owner_get(client, token, task_id) -> dict:
    return _task_from(await _rpc(client, token, "tasks/get", {"id": task_id}))


@pytest.mark.asyncio
async def test_other_account_cannot_get_mcp_task(client: AsyncClient):
    """用户 B 用 tasks/get 按 id 读取用户 A 的任务，不得看到名称、参数或结果。"""
    owner_token, _owner_id = await _register(client, "homeowner")
    attacker_token, _attacker_id = await _register(client, "designer")
    attacker_task = await _create(
        client, attacker_token, "attacker-own-task", {"note": "attacker-only"},
    )
    name = "owner-private-task-" + uuid.uuid4().hex
    argument = "owner-argument-" + uuid.uuid4().hex
    result_marker = "owner-result-" + uuid.uuid4().hex
    meta_marker = "owner-meta-" + uuid.uuid4().hex
    task = await _create(
        client,
        owner_token,
        name,
        {"project_id": argument, "note": argument},
        {"label": meta_marker},
    )
    updated = _task_from(await _rpc(
        client,
        owner_token,
        "tasks/update",
        {"id": task["id"], "state": "working", "result": {"summary": result_marker}},
    ))
    assert updated["result"]["summary"] == result_marker

    resp = await _rpc(
        client,
        attacker_token,
        "tasks/get",
        {"id": task["id"], "task_id": attacker_task["id"]},
    )
    _assert_hidden(resp, name, argument, result_marker, meta_marker)

    still = await _owner_get(client, owner_token, task["id"])
    assert still["name"] == name
    assert still["arguments"]["project_id"] == argument
    assert still["result"]["summary"] == result_marker
    assert still["metadata"]["label"] == meta_marker
    own = await _owner_get(client, attacker_token, attacker_task["id"])
    assert own["id"] == attacker_task["id"]
    assert own["arguments"]["note"] == "attacker-only"


@pytest.mark.asyncio
async def test_other_account_cannot_get_mcp_task_via_mcp_method_header(client: AsyncClient):
    """Mcp-Method 头路由与 body.method 走同一分发，同样不得跨账号读取。"""
    owner_token, _owner_id = await _register(client)
    attacker_token, _attacker_id = await _register(client, "supplier")
    name = "header-private-task-" + uuid.uuid4().hex
    argument = "header-argument-" + uuid.uuid4().hex
    task = await _create(client, owner_token, name, {"project_id": argument})

    resp = await _rpc(
        client,
        attacker_token,
        "server/discover",
        {"id": task["id"]},
        header_method="tasks/get",
    )
    _assert_hidden(resp, name, argument)
    still = await _owner_get(client, owner_token, task["id"])
    assert still["arguments"]["project_id"] == argument


@pytest.mark.asyncio
async def test_other_account_cannot_list_mcp_tasks(client: AsyncClient):
    """tasks/list 只返回调用者自己的任务，客户端传入的 user_id 不能改过滤对象。"""
    owner_token, owner_id = await _register(client)
    attacker_token, _attacker_id = await _register(client, "contractor")
    own = await _create(
        client, attacker_token, "attacker-listed-task", {"note": "attacker-listed"},
    )
    name = "listed-private-task-" + uuid.uuid4().hex
    argument = "listed-argument-" + uuid.uuid4().hex
    result_marker = "listed-result-" + uuid.uuid4().hex
    task = await _create(client, owner_token, name, {"project_id": argument})
    _task_from(await _rpc(
        client,
        owner_token,
        "tasks/update",
        {"id": task["id"], "state": "working", "result": result_marker},
    ))

    listed = await _rpc(
        client,
        attacker_token,
        "tasks/list",
        {"user_id": owner_id, "owner_id": owner_id},
    )
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert "error" not in body, body
    tasks = body["result"]["tasks"]
    ids = [item["id"] for item in tasks]
    assert own["id"] in ids
    assert task["id"] not in ids
    assert name not in listed.text
    assert argument not in listed.text
    assert result_marker not in listed.text

    filtered = await _rpc(
        client,
        attacker_token,
        "tasks/list",
        {"state": "working", "user_id": owner_id},
    )
    assert filtered.status_code == 200, filtered.text
    filtered_body = filtered.json()
    assert "error" not in filtered_body, filtered_body
    filtered_ids = [item["id"] for item in filtered_body["result"]["tasks"]]
    assert task["id"] not in filtered_ids
    assert argument not in filtered.text
    assert result_marker not in filtered.text


@pytest.mark.asyncio
async def test_other_account_cannot_update_mcp_task(client: AsyncClient):
    """用户 B 的 tasks/update 不得改写用户 A 的状态、结果或元数据，也不得改到 B 自己的任务。"""
    owner_token, _owner_id = await _register(client)
    attacker_token, _attacker_id = await _register(client, "designer")
    own = await _create(client, attacker_token, "attacker-update-decoy", {"note": "decoy"})
    name = "update-private-task-" + uuid.uuid4().hex
    argument = "update-argument-" + uuid.uuid4().hex
    result_marker = "update-result-" + uuid.uuid4().hex
    meta_marker = "update-meta-" + uuid.uuid4().hex
    hijack = "hijack-result-" + uuid.uuid4().hex
    hijack_meta = "hijack-meta-" + uuid.uuid4().hex
    task = await _create(
        client,
        owner_token,
        name,
        {"project_id": argument},
        {"label": meta_marker},
    )
    _task_from(await _rpc(
        client,
        owner_token,
        "tasks/update",
        {"id": task["id"], "state": "working", "result": {"summary": result_marker}},
    ))

    resp = await _rpc(
        client,
        attacker_token,
        "tasks/update",
        {
            "id": task["id"],
            "task_id": own["id"],
            "state": "completed",
            "result": {"summary": hijack},
            "error": hijack,
            "metadata": {"label": hijack_meta},
        },
    )
    _assert_hidden(resp, name, argument, result_marker, meta_marker, hijack, hijack_meta)

    still = await _owner_get(client, owner_token, task["id"])
    assert still["state"] == "working"
    assert still["name"] == name
    assert still["arguments"]["project_id"] == argument
    assert still["result"]["summary"] == result_marker
    assert still["error"] is None
    assert still["metadata"]["label"] == meta_marker
    own_after = await _owner_get(client, attacker_token, own["id"])
    assert own_after["state"] == "submitted"
    assert own_after["result"] is None
    assert own_after["arguments"]["note"] == "decoy"


@pytest.mark.asyncio
async def test_other_account_cannot_cancel_mcp_task(client: AsyncClient):
    """用户 B 的 tasks/cancel 不得取消用户 A 的任务，也不得取消请求里另带的 B 自己的任务。"""
    owner_token, _owner_id = await _register(client)
    attacker_token, _attacker_id = await _register(client, "contractor")
    own = await _create(client, attacker_token, "attacker-cancel-decoy", {"note": "decoy"})
    name = "cancel-private-task-" + uuid.uuid4().hex
    argument = "cancel-argument-" + uuid.uuid4().hex
    task = await _create(client, owner_token, name, {"project_id": argument})
    _task_from(await _rpc(
        client, owner_token, "tasks/update", {"id": task["id"], "state": "working"},
    ))

    resp = await _rpc(
        client,
        attacker_token,
        "tasks/cancel",
        {"id": task["id"], "task_id": own["id"]},
    )
    _assert_hidden(resp, name, argument)

    still = await _owner_get(client, owner_token, task["id"])
    assert still["state"] == "working"
    assert still["name"] == name
    assert still["arguments"]["project_id"] == argument
    own_after = await _owner_get(client, attacker_token, own["id"])
    assert own_after["state"] == "submitted"


@pytest.mark.asyncio
async def test_owner_can_get_list_update_and_cancel_own_mcp_task(client: AsyncClient):
    """创建者对自己的任务仍可 get、list、update、cancel。"""
    token, _user_id = await _register(client)
    name = "owner-ok-task-" + uuid.uuid4().hex
    argument = "owner-ok-argument-" + uuid.uuid4().hex
    task = await _create(client, token, name, {"project_id": argument})

    fetched = await _owner_get(client, token, task["id"])
    assert fetched["arguments"]["project_id"] == argument

    listed = await _rpc(client, token, "tasks/list", {})
    assert listed.status_code == 200, listed.text
    assert task["id"] in [item["id"] for item in listed.json()["result"]["tasks"]]

    updated = _task_from(await _rpc(
        client, token, "tasks/update", {"id": task["id"], "state": "working", "result": "done"},
    ))
    assert updated["state"] == "working"
    assert updated["result"] == "done"

    canceled = _task_from(await _rpc(client, token, "tasks/cancel", {"id": task["id"]}))
    assert canceled["state"] == "canceled"


@pytest.mark.asyncio
async def test_admin_can_get_list_update_and_cancel_another_accounts_mcp_task(client: AsyncClient):
    """管理员可以读取、列出、更新和取消其他账号的任务。"""
    owner_token, _owner_id = await _register(client)
    admin = await _admin_headers()
    name = "admin-visible-task-" + uuid.uuid4().hex
    argument = "admin-visible-argument-" + uuid.uuid4().hex
    task = await _create(client, owner_token, name, {"project_id": argument})

    fetched = await client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"id": task["id"]}},
        headers=admin,
    )
    got = _task_from(fetched)
    assert got["id"] == task["id"]
    assert got["name"] == name
    assert got["arguments"]["project_id"] == argument

    listed = await client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "tasks/list", "params": {}},
        headers=admin,
    )
    assert listed.status_code == 200, listed.text
    assert task["id"] in [item["id"] for item in listed.json()["result"]["tasks"]]

    updated = await client.post(
        "/api/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tasks/update",
            "params": {"id": task["id"], "state": "working", "result": "admin-updated"},
        },
        headers=admin,
    )
    assert _task_from(updated)["state"] == "working"
    assert (await _owner_get(client, owner_token, task["id"]))["result"] == "admin-updated"

    canceled = await client.post(
        "/api/mcp",
        json={"jsonrpc": "2.0", "id": 4, "method": "tasks/cancel", "params": {"id": task["id"]}},
        headers=admin,
    )
    assert _task_from(canceled)["state"] == "canceled"
    assert (await _owner_get(client, owner_token, task["id"]))["state"] == "canceled"
