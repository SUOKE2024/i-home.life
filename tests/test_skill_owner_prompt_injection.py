"""跨租户 Skill 系统提示注入。

这些测试描述修复后的行为：未通过与聊天相同的项目归属校验（admin 或 owner）
的调用方，不能把 Skill 写到别人的 project / personal 作用域；注入时只采用
创建者当前仍被允许写该作用域的 Skill。漏洞还在时，对外创建/导入会成功，
并且受害者与设计师、预算、结算助手对话时，模型请求里会带上攻击者写的系统提示。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

from app.auth import invalidate_user_cache
from app.config import get_settings
from app.database import async_session
from app.models.agent_skill import AgentSkill, STATUS_ACTIVE
from app.models.settlement import Settlement, SettlementLine
from app.models.user import User
from app.services import agent_skill_service

ATTACK = "ATTACK-SKILL-PROMPT-MARKER"
OWNER = "OWNER-SKILL-PROMPT-MARKER"
ADMIN_MARK = "ADMIN-SKILL-PROMPT-MARKER"
LEDGER_AMOUNT = 48231.5
LEDGER_LINE = "LEDGER-LINE-UNIQUE"
_PHONE_SEQ = 0


def _phone() -> str:
    global _PHONE_SEQ
    _PHONE_SEQ += 1
    suffix = (uuid.uuid4().int + _PHONE_SEQ) % 100_000_000
    return f"137{suffix:08d}"


def _call_for(captured: list[list[dict]], user_text: str) -> list[dict] | None:
    for batch in captured:
        for msg in batch:
            if msg.get("role") == "user" and msg.get("content") == user_text:
                return batch
    return None


def _text(batch: list[dict]) -> str:
    parts: list[str] = []
    for msg in batch:
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
    return "\n".join(parts)


@pytest.fixture
def model_calls(monkeypatch):
    """挡住模型网络调用，留下真正送进 _chat / _chat_stream 的消息。"""
    captured: list[list[dict]] = []

    async def _fake_chat(self, messages, max_retries=0, with_tools=False):
        captured.append(list(messages))
        if with_tools:
            return {
                "content": "plain-reply",
                "tool_calls": [],
                "usage": {
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                },
            }
        return "plain-reply"

    async def _fake_stream(self, messages):
        captured.append(list(messages))
        yield "plain-reply"

    monkeypatch.setattr("app.agents.base.BaseAgent._chat", _fake_chat)
    monkeypatch.setattr("app.agents.base.BaseAgent._chat_stream", _fake_stream)
    return captured


class _PackResponse:
    def __init__(self, payload: dict):
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload


def _patch_pack_fetch(monkeypatch, payload: dict) -> list[str]:
    """替换导入使用的 httpx 客户端。未发起 get 时列表保持为空。"""
    fetched: list[str] = []

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url):
            fetched.append(url)
            return _PackResponse(payload)

    monkeypatch.setattr(
        "app.services.agent_skill_service.httpx.AsyncClient", _Client,
    )
    return fetched


async def _register(client: AsyncClient, *, name: str, role: str) -> tuple[str, dict]:
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": _phone(),
            "name": name,
            "password": "test123456",
            "role": role,
        },
    )
    assert resp.status_code == 201, resp.text
    headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
    me = await client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    return me.json()["id"], headers


async def _promote_admin(user_id: str) -> None:
    async with async_session() as db:
        await db.execute(update(User).where(User.id == user_id).values(role="admin"))
        await db.commit()
    invalidate_user_cache(user_id)


async def _project(client: AsyncClient, headers: dict, name: str) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": name, "total_area": 88},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _claimable_task(client: AsyncClient, headers: dict, project_id: str, title: str) -> None:
    resp = await client.post(
        "/api/tasks",
        json={
            "project_id": project_id,
            "task_type": "design",
            "title": title,
            "assigned_agent": "designer",
            "claimable": True,
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text


async def _pool_task(client: AsyncClient, headers: dict, title: str) -> dict:
    resp = await client.get("/api/tasks/pool", headers=headers)
    assert resp.status_code == 200, resp.text
    hits = [row for row in resp.json()["tasks"] if row["title"] == title]
    assert len(hits) == 1, resp.text
    return hits[0]


async def _skills(owner_id: str | None = None) -> list[AgentSkill]:
    async with async_session() as db:
        stmt = select(AgentSkill)
        if owner_id is not None:
            stmt = stmt.where(AgentSkill.owner_id == owner_id)
        result = await db.execute(stmt)
        return list(result.scalars().all())


async def _seed_skill(
    *,
    owner_scope: str,
    owner_id: str,
    agent_name: str,
    system_prompt: str,
    created_by: str,
    name: str,
    status: str | None = None,
    updated_at: datetime | None = None,
) -> str:
    async with async_session() as db:
        skill = await agent_skill_service.create_skill(
            db,
            owner_scope=owner_scope,
            owner_id=owner_id,
            name=name,
            description="",
            agent_name=agent_name,
            system_prompt=system_prompt,
            created_by=created_by,
        )
        values: dict = {}
        if status is not None:
            values["status"] = status
        if updated_at is not None:
            values["updated_at"] = updated_at
        if values:
            await db.execute(update(AgentSkill).where(AgentSkill.id == skill.id).values(**values))
            await db.commit()
        return skill.id


async def _seed_settlement(project_id: str) -> None:
    async with async_session() as db:
        row = Settlement(
            id=str(uuid.uuid4()),
            project_id=project_id,
            milestone="completion",
            contract_amount=LEDGER_AMOUNT,
            actual_amount=LEDGER_AMOUNT,
            payable_amount=LEDGER_AMOUNT,
            status="draft",
        )
        db.add(row)
        await db.flush()
        db.add(SettlementLine(
            id=str(uuid.uuid4()),
            settlement_id=row.id,
            category="硬装",
            name=LEDGER_LINE,
            contract_amount=LEDGER_AMOUNT,
            actual_amount=1000.0,
            status="pending",
        ))
        await db.commit()


def _skill_body(*, name: str, agent_name: str, prompt: str, scope: str, owner_id: str) -> dict:
    return {
        "name": name,
        "agent_name": agent_name,
        "system_prompt": prompt,
        "owner_scope": scope,
        "owner_id": owner_id,
    }


async def _post_skill(client: AsyncClient, headers: dict, body: dict):
    return await client.post("/api/agents/skills", json=body, headers=headers)


async def _chat(
    client: AsyncClient,
    headers: dict,
    *,
    message: str,
    agent_type: str,
    project_id: str | None = None,
    stream: bool = False,
):
    body: dict = {"message": message, "agent_type": agent_type}
    if project_id is not None:
        body["project_id"] = project_id
    path = "/api/agents/chat/stream" if stream else "/api/agents/chat"
    return await client.post(path, json=body, headers=headers)


def _assert_model_call(captured, message: str, *, present: tuple[str, ...], absent: tuple[str, ...]):
    batch = _call_for(captured, message)
    assert batch is not None, "聊天没有把这条用户消息送进模型调用"
    text = _text(batch)
    missing = [marker for marker in present if marker not in text]
    leaked = [marker for marker in absent if marker in text]
    assert not missing and not leaked, f"missing={missing} leaked={leaked}"
    return text


# ── 发现入口：任务池把项目 id 和创建者 id 交给任意登录用户 ──


@pytest.mark.asyncio
async def test_task_pool_shows_project_and_creator_to_other_account(client: AsyncClient):
    victim_id, victim_headers = await _register(client, name="业主甲", role="homeowner")
    project_id = await _project(client, victim_headers, "甲的住宅")
    title = f"待申领设计-{uuid.uuid4().hex[:8]}"
    await _claimable_task(client, victim_headers, project_id, title)
    _attacker_id, attacker_headers = await _register(client, name="供应商乙", role="supplier")

    task = await _pool_task(client, attacker_headers, title)

    assert task["project_id"] == project_id
    assert task["created_by"] == victim_id


# ── 创建：personal 仅本人；project 仅聊天同款归属（admin 或 owner）──


@pytest.mark.asyncio
async def test_create_personal_skill_rejects_another_users_id(client: AsyncClient):
    victim_id, _victim_headers = await _register(client, name="业主甲", role="homeowner")
    _attacker_id, attacker_headers = await _register(client, name="供应商乙", role="supplier")

    resp = await _post_skill(client, attacker_headers, _skill_body(
        name="foreign-personal", agent_name="designer", prompt=ATTACK,
        scope="personal", owner_id=victim_id,
    ))

    assert resp.status_code == 403, resp.text
    assert await _skills(victim_id) == []


@pytest.mark.asyncio
async def test_create_project_skill_rejects_another_customers_project(client: AsyncClient):
    """攻击者从任务池拿到项目 id 后，不能把草稿 Skill 写到该项目上。"""
    _victim_id, victim_headers = await _register(client, name="业主甲", role="homeowner")
    project_id = await _project(client, victim_headers, "甲的住宅")
    title = f"待申领设计-{uuid.uuid4().hex[:8]}"
    await _claimable_task(client, victim_headers, project_id, title)
    _attacker_id, attacker_headers = await _register(client, name="供应商乙", role="supplier")
    leaked = await _pool_task(client, attacker_headers, title)
    assert leaked["project_id"] == project_id

    resp = await _post_skill(client, attacker_headers, _skill_body(
        name="planted-design", agent_name="designer", prompt=ATTACK,
        scope="project", owner_id=leaked["project_id"],
    ))

    assert resp.status_code == 403, resp.text
    assert await _skills(project_id) == []


@pytest.mark.asyncio
async def test_create_project_skill_rejects_other_project_even_if_caller_owns_one(
    client: AsyncClient,
):
    """授权对象必须是被写入的那个项目。拥有项目 A 不能写项目 B。"""
    _victim_id, victim_headers = await _register(client, name="业主甲", role="homeowner")
    victim_project = await _project(client, victim_headers, "甲的住宅")
    _attacker_id, attacker_headers = await _register(client, name="设计师乙", role="designer")
    own_project = await _project(client, attacker_headers, "乙自己的项目")

    resp = await _post_skill(client, attacker_headers, _skill_body(
        name="wrong-project", agent_name="budget", prompt=ATTACK,
        scope="project", owner_id=victim_project,
    ))

    assert resp.status_code == 403, resp.text
    assert await _skills(victim_project) == []
    assert await _skills(own_project) == []


@pytest.mark.asyncio
async def test_project_member_cannot_create_skill_for_that_project(client: AsyncClient):
    """聊天只放行 admin 与 owner。项目成员同样不能写该项目的 Skill。"""
    _victim_id, victim_headers = await _register(client, name="业主甲", role="homeowner")
    project_id = await _project(client, victim_headers, "甲的住宅")
    member_id, member_headers = await _register(client, name="设计师丙", role="designer")
    added = await client.post(
        f"/api/projects/{project_id}/members",
        json={"user_id": member_id, "role": "designer"},
        headers=victim_headers,
    )
    assert added.status_code == 201, added.text

    resp = await _post_skill(client, member_headers, _skill_body(
        name="member-skill", agent_name="settlement", prompt=ATTACK,
        scope="project", owner_id=project_id,
    ))

    assert resp.status_code == 403, resp.text
    assert await _skills(project_id) == []


@pytest.mark.asyncio
async def test_create_project_skill_rejects_unknown_project(client: AsyncClient):
    _attacker_id, attacker_headers = await _register(client, name="供应商乙", role="supplier")
    missing = str(uuid.uuid4())

    resp = await _post_skill(client, attacker_headers, _skill_body(
        name="missing-project", agent_name="designer", prompt=ATTACK,
        scope="project", owner_id=missing,
    ))

    assert resp.status_code in (403, 404), resp.text
    assert await _skills(missing) == []


@pytest.mark.asyncio
async def test_owner_can_create_project_skill(client: AsyncClient):
    _victim_id, victim_headers = await _register(client, name="业主甲", role="homeowner")
    project_id = await _project(client, victim_headers, "甲的住宅")

    resp = await _post_skill(client, victim_headers, _skill_body(
        name="own-design", agent_name="designer", prompt=OWNER,
        scope="project", owner_id=project_id,
    ))

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["owner_scope"] == "project"
    assert body["owner_id"] == project_id
    assert body["system_prompt"] == OWNER
    assert body["status"] == "draft"


@pytest.mark.asyncio
async def test_admin_can_create_project_skill_for_any_project(client: AsyncClient):
    _victim_id, victim_headers = await _register(client, name="业主甲", role="homeowner")
    project_id = await _project(client, victim_headers, "甲的住宅")
    admin_id, admin_headers = await _register(client, name="管理员", role="homeowner")
    await _promote_admin(admin_id)

    resp = await _post_skill(client, admin_headers, _skill_body(
        name="admin-design", agent_name="designer", prompt=ADMIN_MARK,
        scope="project", owner_id=project_id,
    ))

    assert resp.status_code == 201, resp.text
    assert resp.json()["created_by"] == admin_id
    assert resp.json()["owner_id"] == project_id


# ── 导入：同样的归属校验，并且拒绝之前不能去拉取 URL 或落库 ──


@pytest.mark.asyncio
async def test_import_personal_rejects_another_users_id_before_fetch(client: AsyncClient, monkeypatch):
    victim_id, _victim_headers = await _register(client, name="业主甲", role="homeowner")
    _attacker_id, attacker_headers = await _register(client, name="供应商乙", role="supplier")
    fetched = _patch_pack_fetch(monkeypatch, {
        "name": "imported-personal",
        "agent_name": "designer",
        "system_prompt": ATTACK,
    })

    resp = await client.post(
        "/api/agents/skills/import",
        json={
            "git_url": "https://example.invalid/personal-skill.json",
            "owner_scope": "personal",
            "owner_id": victim_id,
        },
        headers=attacker_headers,
    )

    assert resp.status_code == 403, resp.text
    assert fetched == []
    assert await _skills(victim_id) == []


@pytest.mark.asyncio
async def test_import_project_rejects_another_customers_project_before_fetch(
    client: AsyncClient, monkeypatch,
):
    _victim_id, victim_headers = await _register(client, name="业主甲", role="homeowner")
    project_id = await _project(client, victim_headers, "甲的住宅")
    _attacker_id, attacker_headers = await _register(client, name="供应商乙", role="supplier")
    fetched = _patch_pack_fetch(monkeypatch, {
        "name": "imported-project",
        "agent_name": "budget",
        "system_prompt": ATTACK,
    })

    resp = await client.post(
        "/api/agents/skills/import",
        json={
            "git_url": "https://example.invalid/project-skill.json",
            "owner_scope": "project",
            "owner_id": project_id,
        },
        headers=attacker_headers,
    )

    assert resp.status_code == 403, resp.text
    assert fetched == []
    assert await _skills(project_id) == []


@pytest.mark.asyncio
async def test_import_personal_for_caller_stores_pack_prompt(client: AsyncClient, monkeypatch):
    caller_id, headers = await _register(client, name="业主甲", role="homeowner")
    fetched = _patch_pack_fetch(monkeypatch, {
        "name": "own-import",
        "agent_name": "designer",
        "system_prompt": OWNER,
    })
    url = "https://example.invalid/own-skill.json"

    resp = await client.post(
        "/api/agents/skills/import",
        json={"git_url": url, "owner_scope": "personal", "owner_id": caller_id},
        headers=headers,
    )

    assert resp.status_code == 201, resp.text
    assert fetched == [url]
    body = resp.json()
    assert body["owner_id"] == caller_id
    assert body["owner_scope"] == "personal"
    assert body["system_prompt"] == OWNER
    assert body["created_by"] == caller_id


# ── 注入：模型请求只带创建者仍有写权限的 Skill，并带上该客户的上下文 ──


async def _plant_competing_skills(
    *,
    scope: str,
    owner_id: str,
    agent_name: str,
    allowed_user: str,
    attacker_id: str,
) -> None:
    """允许的 Skill 更旧；攻击者的 active Skill 更新，未过滤时会被优先注入。"""
    older = datetime.now(timezone.utc) - timedelta(days=1)
    newer = datetime.now(timezone.utc) + timedelta(days=1)
    await _seed_skill(
        owner_scope=scope, owner_id=owner_id, agent_name=agent_name,
        system_prompt=OWNER, created_by=allowed_user, name=f"allowed-{agent_name}",
        status="draft", updated_at=older,
    )
    await _seed_skill(
        owner_scope=scope, owner_id=owner_id, agent_name=agent_name,
        system_prompt=ATTACK, created_by=attacker_id, name=f"planted-{agent_name}",
        status=STATUS_ACTIVE, updated_at=newer,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_type", ["designer", "budget", "settlement"])
async def test_chat_injects_allowed_skill_not_newer_foreign_skill(
    client: AsyncClient, model_calls, agent_type: str,
):
    """设计 / 预算 / 结算三条聊天都把 Skill 系统提示和客户上下文放进同一次模型请求。

    攻击者的 Skill 是更新的 active，未授权过滤时会盖过业主自己的草稿。
    """
    settings = get_settings()
    assert settings.agent_skill_enabled is True
    assert settings.agent_skill_distillation_enabled is True

    victim_id, victim_headers = await _register(client, name="业主甲", role="homeowner")
    attacker_id, _attacker_headers = await _register(client, name="供应商乙", role="supplier")
    project_id = await _project(client, victim_headers, "甲的住宅")
    await _seed_settlement(project_id)
    await _plant_competing_skills(
        scope="project", owner_id=project_id, agent_name=agent_type,
        allowed_user=victim_id, attacker_id=attacker_id,
    )
    message = f"请处理{agent_type}相关的方案"

    resp = await _chat(
        client, victim_headers, message=message, agent_type=agent_type, project_id=project_id,
    )
    assert resp.status_code == 200, resp.text
    text = _assert_model_call(
        model_calls, message, present=(OWNER, "业主甲"), absent=(ATTACK,),
    )
    if agent_type == "settlement":
        assert str(LEDGER_AMOUNT) in text
        assert LEDGER_LINE in text


@pytest.mark.asyncio
async def test_settlement_stream_injects_allowed_skill_with_ledger(
    client: AsyncClient, model_calls,
):
    settings = get_settings()
    assert settings.agent_skill_distillation_enabled is True
    victim_id, victim_headers = await _register(client, name="业主甲", role="homeowner")
    attacker_id, _attacker_headers = await _register(client, name="供应商乙", role="supplier")
    project_id = await _project(client, victim_headers, "甲的住宅")
    await _seed_settlement(project_id)
    await _plant_competing_skills(
        scope="project", owner_id=project_id, agent_name="settlement",
        allowed_user=victim_id, attacker_id=attacker_id,
    )
    message = "请解释这笔结算该怎么付"

    resp = await _chat(
        client, victim_headers, message=message, agent_type="settlement",
        project_id=project_id, stream=True,
    )
    assert resp.status_code == 200, resp.text
    text = _assert_model_call(
        model_calls, message,
        present=(OWNER, "业主甲", str(LEDGER_AMOUNT), LEDGER_LINE),
        absent=(ATTACK,),
    )
    assert "ATTACK-SKILL-PROMPT-MARKER" not in text


@pytest.mark.asyncio
async def test_personal_chat_injects_callers_skill_not_imported_foreign_owner(
    client: AsyncClient, model_calls,
):
    """无 project_id 时按 personal + 当前用户注入。别人写到该用户 id 上的 Skill 不得进入。"""
    victim_id, victim_headers = await _register(client, name="业主甲", role="homeowner")
    attacker_id, _attacker_headers = await _register(client, name="供应商乙", role="supplier")
    await _plant_competing_skills(
        scope="personal", owner_id=victim_id, agent_name="designer",
        allowed_user=victim_id, attacker_id=attacker_id,
    )
    message = "帮我看看家里的设计"

    resp = await _chat(
        client, victim_headers, message=message, agent_type="designer", project_id=None,
    )
    assert resp.status_code == 200, resp.text
    _assert_model_call(
        model_calls, message, present=(OWNER, "业主甲"), absent=(ATTACK,),
    )


@pytest.mark.asyncio
async def test_foreign_draft_skill_is_not_injected(client: AsyncClient, model_calls):
    """没有 active Skill 时，注入会回退到最新草稿。别人写的草稿同样不能进入模型请求。"""
    _victim_id, victim_headers = await _register(client, name="业主甲", role="homeowner")
    attacker_id, _attacker_headers = await _register(client, name="供应商乙", role="supplier")
    project_id = await _project(client, victim_headers, "甲的住宅")
    await _seed_skill(
        owner_scope="project", owner_id=project_id, agent_name="designer",
        system_prompt=ATTACK, created_by=attacker_id, name="foreign-draft",
        status="draft",
    )
    rows = await _skills(project_id)
    assert len(rows) == 1 and rows[0].status == "draft"
    message = "先看一版草稿方案"

    resp = await _chat(
        client, victim_headers, message=message, agent_type="designer", project_id=project_id,
    )
    assert resp.status_code == 200, resp.text
    _assert_model_call(model_calls, message, present=("业主甲",), absent=(ATTACK,))


@pytest.mark.asyncio
async def test_admin_skill_is_injected_into_owner_chat(client: AsyncClient, model_calls):
    """管理员通过与聊天相同的归属校验写入的 Skill，业主对话时仍然注入。"""
    _victim_id, victim_headers = await _register(client, name="业主甲", role="homeowner")
    project_id = await _project(client, victim_headers, "甲的住宅")
    admin_id, admin_headers = await _register(client, name="管理员", role="homeowner")
    await _promote_admin(admin_id)
    created = await _post_skill(client, admin_headers, _skill_body(
        name="admin-live", agent_name="designer", prompt=ADMIN_MARK,
        scope="project", owner_id=project_id,
    ))
    assert created.status_code == 201, created.text
    message = "继续客厅方案"

    resp = await _chat(
        client, victim_headers, message=message, agent_type="designer", project_id=project_id,
    )
    assert resp.status_code == 200, resp.text
    _assert_model_call(
        model_calls, message, present=(ADMIN_MARK, "业主甲"), absent=(ATTACK,),
    )


@pytest.mark.asyncio
async def test_http_planted_draft_is_not_in_victim_designer_request(
    client: AsyncClient, model_calls,
):
    """完整攻击路径：注册、任务池、创建草稿、业主与设计师对话。

    修复前创建返回 201，且该草稿的系统提示出现在业主的模型请求里。
    把同一条 Skill 标成 active 后优先于草稿，由带竞争 Skill 的聊天用例覆盖。
    """
    assert get_settings().agent_skill_distillation_enabled is True
    victim_id, victim_headers = await _register(client, name="业主甲", role="homeowner")
    project_id = await _project(client, victim_headers, "甲的住宅")
    title = f"待申领设计-{uuid.uuid4().hex[:8]}"
    await _claimable_task(client, victim_headers, project_id, title)
    _attacker_id, attacker_headers = await _register(client, name="供应商乙", role="supplier")
    leaked = await _pool_task(client, attacker_headers, title)

    created = await _post_skill(client, attacker_headers, _skill_body(
        name="pool-planted", agent_name="designer", prompt=ATTACK,
        scope="project", owner_id=leaked["project_id"],
    ))
    message = "我想改客厅布局"
    resp = await _chat(
        client, victim_headers, message=message, agent_type="designer", project_id=project_id,
    )
    assert resp.status_code == 200, resp.text
    batch = _call_for(model_calls, message)
    assert batch is not None
    text = _text(batch)
    stored = await _skills(project_id)
    assert created.status_code == 403 and stored == [] and ATTACK not in text, (
        f"status={created.status_code} stored={len(stored)} "
        f"draft_prompt_in_model_request={ATTACK in text} victim={victim_id}"
    )
