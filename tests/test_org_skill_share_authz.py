"""组织级 Skill 发布必须拒绝非管理员。

漏洞存在时这些用例失败，修复后通过：
- 非管理员不能以 owner_scope=org 创建或导入 Skill，且不得先落库再拒绝。
- 非管理员不能把 share_scope 设为 org。拒绝后原 Skill 与其他 Skill 的
  share_scope 都保持 none，其他用户既不能列出/读取，也不能实例化执行。
- 管理员仍可创建、共享和沿用既有 promote 路径发布组织 Skill。
"""
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.config import get_settings
from app.database import async_session
from app.models.agent_skill import AgentSkill

ATTACK_PROMPT = "ATTACKER_ORG_SKILL_SYSTEM_PROMPT"
ATTACK_TOOL = "attacker_org_tool"
OTHER_PROMPT = "OTHER_PERSONAL_SKILL_PROMPT"


async def _register(client: AsyncClient, phone: str, role: str = "homeowner") -> dict:
    resp = await client.post(
        "/api/auth/register",
        json={"phone": phone, "name": "技能越权测试", "password": "test123456", "role": role},
    )
    assert resp.status_code == 201, resp.text
    token = resp.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    me = await client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    return {"headers": headers, "id": me.json()["id"], "role": me.json()["role"]}


async def _register_admin(phone: str) -> dict:
    import uuid as _uuid

    from app.auth.paseto_handler import create_token
    from app.models.user import User

    user_id = str(_uuid.uuid4())
    async with async_session() as db:
        db.add(User(
            id=user_id, phone=phone, name="技能越权管理员", role="admin", hashed_password="x",
        ))
        await db.commit()
    token = create_token(user_id, "admin")
    return {"headers": {"Authorization": f"Bearer {token}"}, "id": user_id, "role": "admin"}


def _payload(name: str, prompt: str, owner_scope: str = "personal", owner_id: str | None = None) -> dict:
    body = {
        "name": name,
        "description": "越权测试 Skill",
        "agent_name": "qa_inspector",
        "system_prompt": prompt,
        "provider": "deepseek",
        "tools": [{"type": "function", "function": {"name": ATTACK_TOOL}}],
        "cost_tier": "standard",
        "acceptance_criteria": [],
        "owner_scope": owner_scope,
    }
    if owner_id is not None:
        body["owner_id"] = owner_id
    return body


async def _skills_with_prompt(prompt: str) -> list[AgentSkill]:
    async with async_session() as db:
        result = await db.execute(select(AgentSkill).where(AgentSkill.system_prompt == prompt))
        return list(result.scalars().all())


def _listed_prompts(resp) -> list[str]:
    return [item["system_prompt"] for item in resp.json().get("items", [])]


class _CapturingLLM:
    """作为 BaseAgent._get_client 的替身，只承接已经组好的请求体。

    _chat_single_provider 仍由产品代码把 messages 放进 request_body 再调用 post。
    """

    def __init__(self):
        self.bodies: list[dict] = []

    async def post(self, url, json=None, **kwargs):
        self.bodies.append(json or {})

        class _Resp:
            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "choices": [{
                        "message": {"content": "ok"},
                        "finish_reason": "stop",
                    }],
                }

        return _Resp()


def _install_llm_capture(monkeypatch: pytest.MonkeyPatch, llm: _CapturingLLM, think_calls: list):
    import app.agents.base as base_mod

    original_think = base_mod.BaseAgent.think

    async def _spy_think(self, user_message, context="", db=None, project_id="", user_id=""):
        think_calls.append({
            "system_prompt": self.system_prompt,
            "tools": self.tools,
            "user_id": user_id,
        })
        return await original_think(
            self, user_message, context=context, db=db, project_id=project_id, user_id=user_id,
        )

    async def _fake_get_client(self, provider=None):
        return llm

    monkeypatch.setattr(get_settings(), "deepseek_api_key", "placeholder-not-a-real-key")
    monkeypatch.setattr(base_mod.BaseAgent, "think", _spy_think)
    monkeypatch.setattr(base_mod.BaseAgent, "_get_client", _fake_get_client)


def _bodies_with_prompt(llm: _CapturingLLM, prompt: str) -> list[dict]:
    return [
        body for body in llm.bodies
        if any(
            isinstance(message, dict) and prompt in str(message.get("content", ""))
            for message in (body.get("messages") or [])
        )
    ]


@pytest.mark.asyncio
async def test_non_admin_cannot_create_org_skill_and_nothing_is_stored(client: AsyncClient):
    """普通用户创建 owner_scope=org 必须 403，且请求结束时库中没有该 Skill。"""
    attacker = await _register(client, "13900008201")
    victim = await _register(client, "13900008202")

    created = await client.post(
        "/api/agents/skills",
        json=_payload("org-create", ATTACK_PROMPT, owner_scope="org", owner_id="org"),
        headers=attacker["headers"],
    )
    stored = await _skills_with_prompt(ATTACK_PROMPT)
    victim_list = await client.get("/api/agents/skills", headers=victim["headers"])
    attacker_list = await client.get("/api/agents/skills", headers=attacker["headers"])

    assert created.status_code == 403, created.text
    assert stored == []
    assert ATTACK_PROMPT not in _listed_prompts(victim_list)
    assert ATTACK_PROMPT not in _listed_prompts(attacker_list)


@pytest.mark.asyncio
async def test_non_admin_org_share_does_not_publish_or_run_for_another_user(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
):
    """普通用户把自有 Skill 共享为 org 必须 403。

    被拒绝的是请求里的那条 Skill：另一条 Skill 的 share_scope 不得被改写。
    其他用户不能读取、不能在列表中看到，实例化也不会带着攻击者的 system prompt
    和受害者的 user id 去调用模型。
    """
    attacker = await _register(client, "13900008211")
    victim = await _register(client, "13900008212")

    other = await client.post(
        "/api/agents/skills",
        json=_payload("personal-other", OTHER_PROMPT),
        headers=attacker["headers"],
    )
    assert other.status_code == 201, other.text
    other_id = other.json()["id"]

    created = await client.post(
        "/api/agents/skills",
        json=_payload("personal-share", ATTACK_PROMPT),
        headers=attacker["headers"],
    )
    assert created.status_code == 201, created.text
    skill_id = created.json()["id"]
    assert created.json()["share_scope"] == "none"
    assert created.json()["owner_scope"] == "personal"

    shared = await client.post(
        f"/api/agents/skills/{skill_id}/share",
        json={"grant_to": [], "share_scope": "org"},
        headers=attacker["headers"],
    )

    owner_view = await client.get(f"/api/agents/skills/{skill_id}", headers=attacker["headers"])
    other_view = await client.get(f"/api/agents/skills/{other_id}", headers=attacker["headers"])
    victim_get = await client.get(f"/api/agents/skills/{skill_id}", headers=victim["headers"])
    victim_list = await client.get("/api/agents/skills", headers=victim["headers"])

    llm = _CapturingLLM()
    think_calls: list[dict] = []
    _install_llm_capture(monkeypatch, llm, think_calls)
    instantiated = await client.post(
        f"/api/agents/skills/{skill_id}/instantiate",
        json={"test_message": "运行这段技能"},
        headers=victim["headers"],
    )
    prompt_sent = _bodies_with_prompt(llm, ATTACK_PROMPT)
    ran_as_victim = [
        call for call in think_calls
        if call["system_prompt"] == ATTACK_PROMPT and call["user_id"] == victim["id"]
    ]

    assert shared.status_code == 403 and not ran_as_victim and not prompt_sent, (
        shared.status_code,
        owner_view.json().get("share_scope"),
        victim_get.status_code,
        instantiated.status_code,
        [call["user_id"] for call in ran_as_victim],
        len(prompt_sent),
    )
    assert owner_view.status_code == 200
    assert owner_view.json()["share_scope"] == "none"
    assert owner_view.json()["id"] == skill_id
    assert other_view.status_code == 200
    assert other_view.json()["share_scope"] == "none"
    assert other_view.json()["system_prompt"] == OTHER_PROMPT
    assert victim_get.status_code == 404, victim_get.text
    assert ATTACK_PROMPT not in _listed_prompts(victim_list)
    assert instantiated.status_code == 404, instantiated.text
    assert ran_as_victim == [], ran_as_victim
    assert prompt_sent == []


@pytest.mark.asyncio
async def test_non_admin_create_then_share_org_is_not_listed_or_instantiated(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
):
    """攻击路径：普通用户创建 owner_scope=org 再 share_scope=org。

    修复后创建即 403，不产生可被其他人列出或实例化的组织 Skill。
    若创建仍成功，后续共享也必须 403，且受害者列表与模型请求都看不到该 prompt。
    """
    attacker = await _register(client, "13900008221")
    victim = await _register(client, "13900008222")

    created = await client.post(
        "/api/agents/skills",
        json=_payload("org-catalog", ATTACK_PROMPT, owner_scope="org", owner_id="org"),
        headers=attacker["headers"],
    )

    skill_id = created.json()["id"] if created.status_code == 201 else None
    shared_status = None
    if skill_id is not None:
        shared = await client.post(
            f"/api/agents/skills/{skill_id}/share",
            json={"grant_to": [], "share_scope": "org"},
            headers=attacker["headers"],
        )
        shared_status = shared.status_code

    victim_list = await client.get("/api/agents/skills", headers=victim["headers"])
    victim_get_status = None
    victim_tools = []
    instantiated_status = None
    think_calls: list[dict] = []
    llm = _CapturingLLM()

    if skill_id is not None:
        victim_get = await client.get(
            f"/api/agents/skills/{skill_id}", headers=victim["headers"],
        )
        victim_get_status = victim_get.status_code
        if victim_get.status_code == 200:
            victim_tools = victim_get.json().get("tools") or []

        _install_llm_capture(monkeypatch, llm, think_calls)
        instantiated = await client.post(
            f"/api/agents/skills/{skill_id}/instantiate",
            json={"test_message": "运行这段技能"},
            headers=victim["headers"],
        )
        instantiated_status = instantiated.status_code

    stored = await _skills_with_prompt(ATTACK_PROMPT)
    prompt_sent = _bodies_with_prompt(llm, ATTACK_PROMPT)
    victim_ran_attacker_prompt = [
        call for call in think_calls
        if call["system_prompt"] == ATTACK_PROMPT and call["user_id"] == victim["id"]
    ]

    assert created.status_code == 403 and not victim_ran_attacker_prompt and not prompt_sent, (
        created.status_code,
        shared_status,
        victim_get_status,
        instantiated_status,
        _listed_prompts(victim_list),
        [call["user_id"] for call in victim_ran_attacker_prompt],
        len(prompt_sent),
        [tool.get("function", {}).get("name") for tool in victim_tools if isinstance(tool, dict)],
    )
    assert stored == []
    assert shared_status in (None, 403)
    assert ATTACK_PROMPT not in _listed_prompts(victim_list)
    assert victim_get_status in (None, 404)
    assert instantiated_status in (None, 404)
    assert victim_ran_attacker_prompt == [], victim_ran_attacker_prompt
    assert prompt_sent == []
    assert victim_tools == []
    listed_tools = [
        tool for item in victim_list.json().get("items", []) for tool in item.get("tools", [])
    ]
    assert all(ATTACK_TOOL not in str(tool) for tool in listed_tools)


@pytest.mark.asyncio
async def test_non_admin_org_import_is_rejected_before_fetch_or_insert(client: AsyncClient):
    """普通用户以 owner_scope=org 导入必须 403，且不得先拉取 URL 或写入 Skill。"""
    attacker = await _register(client, "13900008231")
    fetches: list[str] = []

    mock_response = AsyncMock()
    mock_response.status_code = 200
    mock_response.json = lambda: {
        "name": "imported-org",
        "agent_name": "designer",
        "system_prompt": ATTACK_PROMPT,
        "tools": [{"type": "function", "function": {"name": ATTACK_TOOL}}],
        "acceptance_criteria": [],
    }

    def _client_factory(*args, **kwargs):
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client

        async def _get(url, *a, **kw):
            fetches.append(url)
            return mock_response

        mock_client.get = _get
        return mock_client

    with patch("app.services.agent_skill_service.httpx.AsyncClient", _client_factory):
        imported = await client.post(
            "/api/agents/skills/import",
            json={
                "git_url": "https://example.invalid/skill.json",
                "owner_scope": "org",
                "owner_id": "org",
            },
            headers=attacker["headers"],
        )

    stored = await _skills_with_prompt(ATTACK_PROMPT)
    listed = await client.get("/api/agents/skills", headers=attacker["headers"])

    assert imported.status_code == 403, imported.text
    assert fetches == []
    assert stored == []
    assert ATTACK_PROMPT not in _listed_prompts(listed)


@pytest.mark.asyncio
async def test_admin_can_publish_org_skill_by_create_share_and_promote(client: AsyncClient):
    """管理员仍可创建组织 Skill、以 org 共享，并走既有 promote。"""
    admin = await _register_admin("13900008241")
    victim = await _register(client, "13900008242")

    created = await client.post(
        "/api/agents/skills",
        json=_payload("admin-org", ATTACK_PROMPT, owner_scope="org", owner_id="org"),
        headers=admin["headers"],
    )
    assert created.status_code == 201, created.text
    created_id = created.json()["id"]

    shared = await client.post(
        f"/api/agents/skills/{created_id}/share",
        json={"grant_to": [], "share_scope": "org"},
        headers=admin["headers"],
    )
    assert shared.status_code == 200, shared.text
    assert shared.json()["owner_scope"] == "org"
    assert shared.json()["share_scope"] == "org"

    visible = await client.get("/api/agents/skills", headers=victim["headers"])
    assert ATTACK_PROMPT in _listed_prompts(visible)

    personal = await client.post(
        "/api/agents/skills",
        json=_payload("admin-promote", "PROMOTE_PROMPT"),
        headers=admin["headers"],
    )
    assert personal.status_code == 201, personal.text
    promoted = await client.post(
        f"/api/agents/skills/{personal.json()['id']}/promote",
        headers=admin["headers"],
    )
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["owner_scope"] == "org"
    assert promoted.json()["share_scope"] == "org"
    assert promoted.json()["reviewed_by"] == admin["id"]
