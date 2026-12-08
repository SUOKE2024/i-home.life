"""Agent 工具网关不得采信调用方传入的隐藏用户 id。

三条入口（JSON-RPC tools/call、POST /api/mcp/tools/call、POST /api/mcp/sse）
都必须丢掉参数名以 ``_`` 开头的字段，再按已登录用户执行工具。
调用方把 ``_user_id`` 写成他人 id 时：读到的、取消的、启动的语音任务，
以及读写的设计方案缓存，都只能是已登录用户自己的。

漏洞仍在时这些用例失败；网关改为绑定已登录用户后通过。
"""

import json

import pytest
from httpx import AsyncClient

ROUTES = ["jsonrpc", "legacy", "sse"]


async def _register(client: AsyncClient, phone: str, name: str) -> dict:
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": phone,
            "name": name,
            "password": "test123456",
            "role": "homeowner",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return {"id": body["user"]["id"], "token": body["access_token"], "name": name}


async def _invoke(client: AsyncClient, token: str, route: str, name: str, arguments: dict) -> dict:
    """走产品真实入口，返回 MCP call_tool 结果对象（content/isError/tool）。"""
    headers = {"Authorization": f"Bearer {token}"}
    if route == "jsonrpc":
        resp = await client.post(
            "/api/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body.get("error") is None, body
        return body["result"]
    if route == "legacy":
        resp = await client.post(
            "/api/mcp/tools/call",
            headers=headers,
            json={"name": name, "arguments": arguments},
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    resp = await client.post(
        "/api/mcp/sse",
        headers=headers,
        json={"id": 1, "name": name, "arguments": arguments},
    )
    assert resp.status_code == 200, resp.text
    payload = None
    for block in resp.text.split("\n\n"):
        data_line = next((line[6:] for line in block.splitlines() if line.startswith("data: ")), None)
        if data_line is None:
            continue
        event = next((line for line in block.splitlines() if line.startswith("event: ")), "")
        if event in ("event: message", "event: error"):
            payload = json.loads(data_line)
    assert payload is not None, resp.text
    assert payload.get("error") is None, payload
    return payload["result"]


def _tool_data(mcp_result: dict) -> dict:
    assert mcp_result.get("isError") is False, mcp_result
    return json.loads(mcp_result["content"][0]["text"])


async def _seed_voice_task(user_id: str, command: str, reply: str | None):
    """在进程内注册表放入该用户的任务。reply 为 None 时任务保持 running。"""
    from app.services.voice_orchestrator import voice_task_registry

    async def _body():
        if reply is None:
            import asyncio
            await asyncio.sleep(60)
            return ""
        return reply

    task = await voice_task_registry.launch(user_id, "budget", command, _body())
    if reply is not None:
        await task.asyncio_task
    return task


def _drop_voice_user(user_id: str) -> None:
    from app.services.voice_orchestrator import voice_task_registry

    for task in voice_task_registry._tasks.pop(user_id, []):
        handle = task.asyncio_task
        if handle is not None and not handle.done():
            handle.cancel()


async def _proposal(title: str):
    from app.services.design_proposal_service import ProposalSpec

    return ProposalSpec(
        proposal_id="A",
        title=title,
        layout_type="L型",
        area_sqm=6.0,
        budget_cny=20000,
        highlights=[title],
        rationale=title,
        source="fallback",
    )


async def _seed_proposal(user_id: str, title: str) -> None:
    from app.services.design_proposal_service import _store_proposals

    await _store_proposals(f"proposal_{user_id}", [await _proposal(title)])


async def _titles(user_id: str) -> list[str]:
    from app.services.design_proposal_service import _get_proposals

    return [item.title for item in await _get_proposals(f"proposal_{user_id}")]


@pytest.mark.asyncio
async def test_ordinary_user_learns_other_user_id_from_gateway_audit(client: AsyncClient):
    """攻击路径第 2 步：任意已登录用户可读网关审计列表里的他人 user_id。"""
    victim = await _register(client, "13900008101", "victim")
    caller = await _register(client, "13900008102", "caller")
    resp = await client.post(
        "/api/mcp",
        headers={"Authorization": f"Bearer {caller['token']}"},
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "enterprise/audit",
            "params": {"limit": 20},
        },
    )
    assert resp.status_code == 200, resp.text
    entries = resp.json()["result"]["entries"]
    assert any(row["user_id"] == victim["id"] for row in entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_gateway_get_voice_tasks_binds_signed_in_user(client: AsyncClient, route: str):
    victim = await _register(client, "13900008201", "victim")
    caller = await _register(client, "13900008202", "caller")
    try:
        await _seed_voice_task(victim["id"], "VICTIM_SPOKEN_REQUEST", "VICTIM_ASSISTANT_REPLY")
        await _seed_voice_task(caller["id"], "CALLER_SPOKEN_REQUEST", "CALLER_ASSISTANT_REPLY")
        data = _tool_data(await _invoke(
            client, caller["token"], route, "get_voice_tasks",
            {"_user_id": victim["id"]},
        ))
        commands = [row["command"] for row in data["tasks"]]
        replies = [row["reply"] for row in data["tasks"]]
        assert commands == ["CALLER_SPOKEN_REQUEST"]
        assert replies == ["CALLER_ASSISTANT_REPLY"]
        assert "VICTIM_SPOKEN_REQUEST" not in json.dumps(data)
        assert "VICTIM_ASSISTANT_REPLY" not in json.dumps(data)
    finally:
        _drop_voice_user(victim["id"])
        _drop_voice_user(caller["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_gateway_cancel_agent_task_binds_signed_in_user(client: AsyncClient, route: str):
    victim = await _register(client, "13900008301", "victim")
    caller = await _register(client, "13900008302", "caller")
    try:
        victim_task = await _seed_voice_task(victim["id"], "VICTIM_RUNNING_COMMAND", None)
        caller_task = await _seed_voice_task(caller["id"], "CALLER_RUNNING_COMMAND", None)
        data = _tool_data(await _invoke(
            client, caller["token"], route, "cancel_agent_task",
            {"_user_id": victim["id"], "task_ref": "1"},
        ))
        assert victim_task.status == "running"
        assert caller_task.status == "cancelled"
        assert data["cancelled"] is True
        assert data["task"]["command"] == "CALLER_RUNNING_COMMAND"
    finally:
        _drop_voice_user(victim["id"])
        _drop_voice_user(caller["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_gateway_launch_agent_task_binds_signed_in_user(client: AsyncClient, route: str):
    from app.services.voice_orchestrator import voice_task_registry

    victim = await _register(client, "13900008401", "victim")
    caller = await _register(client, "13900008402", "caller")
    command = "做一份预算 CALLER_LAUNCH"
    try:
        data = _tool_data(await _invoke(
            client, caller["token"], route, "launch_agent_task",
            {"command": command, "_user_id": victim["id"]},
        ))
        victim_commands = [task.command for task in await voice_task_registry.list(victim["id"])]
        caller_commands = [task.command for task in await voice_task_registry.list(caller["id"])]
        assert command not in victim_commands
        assert command in caller_commands
        assert data["launched"] is True
    finally:
        _drop_voice_user(victim["id"])
        _drop_voice_user(caller["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_gateway_generate_design_proposals_binds_signed_in_user(
    client: AsyncClient, route: str, monkeypatch,
):
    from app.services import design_proposal_service

    async def _no_llm(system_prompt: str, user_prompt: str):
        return None

    monkeypatch.setattr(design_proposal_service, "_call_llm", _no_llm)
    victim = await _register(client, "13900008501", "victim")
    caller = await _register(client, "13900008502", "caller")
    await _seed_proposal(victim["id"], "VICTIM_PROPOSAL_TITLE")
    data = _tool_data(await _invoke(
        client, caller["token"], route, "generate_design_proposals",
        {"requirement": "CALLER_REQ_MARKER", "_user_id": victim["id"]},
    ))
    assert await _titles(victim["id"]) == ["VICTIM_PROPOSAL_TITLE"]
    from app.services.design_proposal_service import _get_proposals
    caller_items = await _get_proposals(f"proposal_{caller['id']}")
    assert caller_items and "CALLER_REQ_MARKER" in caller_items[0].rationale
    assert "VICTIM_PROPOSAL_TITLE" not in json.dumps(data)
    assert data["session_id"] == f"proposal_{caller['id']}"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_gateway_update_design_proposal_binds_signed_in_user(
    client: AsyncClient, route: str, monkeypatch,
):
    from app.services import design_proposal_service

    async def _revise_llm(system_prompt: str, user_prompt: str):
        return json.dumps({
            "proposal_id": "A",
            "title": "CALLER_REVISED_TITLE",
            "layout_type": "L型",
            "area_sqm": 6.0,
            "budget_cny": 21000,
            "highlights": ["CALLER_REVISED_TITLE"],
            "rationale": "caller revision",
            "change_log": ["加中岛"],
        })

    monkeypatch.setattr(design_proposal_service, "_call_llm", _revise_llm)
    victim = await _register(client, "13900008601", "victim")
    caller = await _register(client, "13900008602", "caller")
    await _seed_proposal(victim["id"], "VICTIM_PROPOSAL_TITLE")
    await _seed_proposal(caller["id"], "CALLER_ORIGINAL_TITLE")
    data = _tool_data(await _invoke(
        client, caller["token"], route, "update_design_proposal",
        {
            "proposal_id": "A",
            "change": "加中岛",
            "_user_id": victim["id"],
        },
    ))
    assert await _titles(victim["id"]) == ["VICTIM_PROPOSAL_TITLE"]
    assert await _titles(caller["id"]) == ["CALLER_REVISED_TITLE"]
    assert data["updated"] is True
    assert data["proposal"]["title"] == "CALLER_REVISED_TITLE"
    assert "VICTIM_PROPOSAL_TITLE" not in json.dumps(data)
