"""雇佣状态写入必须发生在项目归属校验之后，并且只改已授权的那一条记录。

漏洞在时：任意登录用户知道 match id 即可把他人项目的匹配标成 hired / shortlisted /
rejected（或任意字符串）。服务先 commit，路由再 verify_project_access，403 留不住已提交的状态。

这些用例在漏洞仍在时失败，修复后通过：
- 非业主 / 非管理员的写入不得落库（含 403 之后重读）
- 业主与管理员可以写入允许的状态，且只改本次授权的记录
- 允许集之外的状态不得落库
- 校验与写入之间若再次按调用方给的 id 加载，不得改到另一条记录
"""

import uuid
from contextlib import contextmanager

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql import visitors
from sqlalchemy.sql.elements import BindParameter

from app.auth.paseto_handler import create_token
from app.database import async_session
from app.models.construction_crew import CrewMatch
from app.models.service_worker import ServiceWorkerMatch
from app.models.soft_furnishing import SoftFurnishingItem
from app.models.user import User

WORKER_STATUSES = ("pending", "shortlisted", "hired", "rejected")
CREW_FROM_PENDING = ("shortlisted", "rejected")

CREW_MATERIALS = {
    "license_no": "91110108MA01ABC123",
    "license_type": "营业执照",
    "insurance_no": "INS20260801001",
}


def _phone() -> str:
    return "139" + f"{uuid.uuid4().int % 100000000:08d}"


async def _register(
    client: AsyncClient, role: str = "homeowner", name: str = "用户"
) -> tuple[dict, str]:
    resp = await client.post(
        "/api/auth/register",
        json={"phone": _phone(), "name": name, "password": "test123456", "role": role},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    headers = {"Authorization": f"Bearer {body['access_token']}"}
    return headers, body["user"]["id"]


async def _register_admin() -> dict:
    user_id = str(uuid.uuid4())
    async with async_session() as db:
        db.add(User(
            id=user_id,
            phone=_phone(),
            name="平台管理员",
            role="admin",
            hashed_password="x",
        ))
        await db.commit()
    return {"Authorization": f"Bearer {create_token(user_id, 'admin')}"}


async def _create_project(client: AsyncClient, headers: dict, name: str) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": name, "total_area": 80.0},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _column_status(model, row_id: str) -> str | None:
    """新会话重读，确认请求里的 commit 已经离开当时的事务。"""
    async with async_session() as db:
        row = await db.get(model, row_id)
        return None if row is None else row.status


async def _worker_match(client: AsyncClient, headers: dict, name: str) -> tuple[str, str]:
    project_id = await _create_project(client, headers, name)
    created = await client.post(
        "/api/workers",
        json={"name": name, "role": "designer", "city": "昆明"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    matched = await client.post(
        "/api/workers/match",
        json={"project_id": project_id, "role": "designer", "city": "昆明", "top_n": 3},
        headers=headers,
    )
    assert matched.status_code == 200, matched.text
    rows = matched.json()
    assert rows, "业主匹配应产生至少一条服务者记录"
    return project_id, rows[0]["id"]


async def _crew_match(client: AsyncClient, headers: dict, name: str) -> tuple[str, str]:
    project_id = await _create_project(client, headers, name)
    created = await client.post(
        "/api/crews",
        json={"name": name, "leader": "刘工", "city": "昆明", "specialties": ["mep"]},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    crew_id = created.json()["id"]
    submitted = await client.post(
        f"/api/crews/{crew_id}/submit", json=CREW_MATERIALS, headers=headers,
    )
    assert submitted.status_code == 200, submitted.text
    admin_headers = await _register_admin()
    reviewed = await client.post(
        f"/api/crews/{crew_id}/review",
        json={"action": "approve", "note": "通过"},
        headers=admin_headers,
    )
    assert reviewed.status_code == 200, reviewed.text
    matched = await client.post(
        "/api/crews/match",
        json={"project_id": project_id, "city": "昆明", "top_n": 3},
        headers=headers,
    )
    assert matched.status_code == 200, matched.text
    rows = matched.json()
    assert rows, "审核通过的工程队应进入匹配"
    return project_id, rows[0]["id"]


async def _furnishing_item(client: AsyncClient, headers: dict, name: str) -> str:
    project_id = await _create_project(client, headers, name)
    scheme = await client.post(
        "/api/soft-furnishing/schemes",
        json={"project_id": project_id, "room_name": "客厅", "style": "modern"},
        headers=headers,
    )
    assert scheme.status_code == 201, scheme.text
    item = await client.post(
        f"/api/soft-furnishing/schemes/{scheme.json()['id']}/items",
        json={"item_type": "sofa", "name": name},
        headers=headers,
    )
    assert item.status_code == 201, item.text
    return item.json()["id"]


def _bound_strings(statement, params) -> set[str]:
    found: set[str] = set()
    if isinstance(params, dict):
        found.update(v for v in params.values() if isinstance(v, str))
    try:
        for elem in visitors.iterate(statement):
            if isinstance(elem, BindParameter) and isinstance(elem.value, str):
                found.add(elem.value)
    except Exception:
        return found
    return found


def _identity_status(sync_session: Session, model, row_id: str):
    """读身份映射里已经装入的状态，不触发懒加载。"""
    for obj in list(sync_session.identity_map.values()):
        if isinstance(obj, model) and getattr(obj, "id", None) == row_id:
            return obj.__dict__.get("status")
    return None


class _SecondLookupSwap:
    """授权加载之后、该实例被修改之前，再次按调用方 id 加载则改返回另一行。

    同一会话的身份映射会让第二次主键查询仍拿到第一次的对象。这里在第二次查询
    发出之前把目标改成 decoy，这样「先校验再按 id 重查并写入」会改到未授权的行。
    已经改过状态的实例上的 refresh / 响应重载不再调包。
    """

    def __init__(self, model, requested_id: str, decoy_id: str, original_status: str):
        self.model = model
        self.requested_id = requested_id
        self.decoy_id = decoy_id
        self.original_status = original_status
        self.requested_loads = 0

    def _targets(self, statement, params) -> bool:
        desc = getattr(statement, "column_descriptions", None)
        if not desc or not any(d.get("entity") is self.model for d in desc):
            return False
        return self.requested_id in _bound_strings(statement, params)

    def _already_mutated(self, session: AsyncSession) -> bool:
        current = _identity_status(session.sync_session, self.model, self.requested_id)
        return current is not None and current != self.original_status

    def rewrite_statement(self, session, statement, params):
        if not self._targets(statement, params):
            return statement
        self.requested_loads += 1
        if self.requested_loads == 1 or self._already_mutated(session):
            return statement
        return select(self.model).where(self.model.id == self.decoy_id)

    def rewrite_ident(self, session, entity, ident):
        raw = ident[0] if isinstance(ident, tuple) else ident
        if entity is not self.model or raw != self.requested_id:
            return ident
        self.requested_loads += 1
        if self.requested_loads == 1 or self._already_mutated(session):
            return ident
        return self.decoy_id


@contextmanager
def _second_lookup_swap(model, requested_id: str, decoy_id: str, original_status: str):
    swap = _SecondLookupSwap(model, requested_id, decoy_id, original_status)
    original_execute = AsyncSession.execute
    original_get = AsyncSession.get

    async def execute(self, statement, params=None, **kwargs):
        statement = swap.rewrite_statement(self, statement, params)
        return await original_execute(self, statement, params, **kwargs)

    async def get(self, entity, ident, **kwargs):
        ident = swap.rewrite_ident(self, entity, ident)
        return await original_get(self, entity, ident, **kwargs)

    AsyncSession.execute = execute
    AsyncSession.get = get
    try:
        yield swap
    finally:
        AsyncSession.execute = original_execute
        AsyncSession.get = original_get


async def _listed_worker_status(client: AsyncClient, headers: dict, project_id: str, match_id: str) -> str:
    resp = await client.get(f"/api/workers/matches/{project_id}", headers=headers)
    assert resp.status_code == 200, resp.text
    row = next(item for item in resp.json() if item["id"] == match_id)
    return row["status"]


@pytest.mark.asyncio
async def test_worker_match_status_requires_auth(client: AsyncClient):
    owner_h, _ = await _register(client, name="业主")
    _project_id, match_id = await _worker_match(client, owner_h, "未登录")
    resp = await client.patch(
        f"/api/workers/matches/{match_id}/status",
        params={"new_status": "hired"},
    )
    assert resp.status_code in (401, 403), resp.text
    assert await _column_status(ServiceWorkerMatch, match_id) == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("new_status", ["hired", "shortlisted", "rejected", "pwned"])
async def test_stranger_worker_match_status_does_not_persist(client: AsyncClient, new_status: str):
    """其他已登录用户把匹配改成雇佣/入围/拒绝/任意字符串时，403 之后库里仍是 pending。"""
    owner_h, _ = await _register(client, name="业主")
    stranger_h, _ = await _register(client, name="他人")
    project_id, match_id = await _worker_match(client, owner_h, "服务者")
    resp = await client.patch(
        f"/api/workers/matches/{match_id}/status",
        params={"new_status": new_status},
        headers=stranger_h,
    )
    assert resp.status_code == 403, resp.text
    assert await _column_status(ServiceWorkerMatch, match_id) == "pending"
    assert await _listed_worker_status(client, owner_h, project_id, match_id) == "pending"


@pytest.mark.asyncio
async def test_other_project_owner_cannot_hire_worker(client: AsyncClient):
    """调用方自己名下另有项目，也不能改别人的匹配。"""
    owner_h, _ = await _register(client, name="业主")
    other_h, _ = await _register(client, name="另一业主")
    await _create_project(client, other_h, "另一项目")
    _project_id, match_id = await _worker_match(client, owner_h, "跨项目")
    resp = await client.patch(
        f"/api/workers/matches/{match_id}/status",
        params={"new_status": "hired"},
        headers=other_h,
    )
    assert resp.status_code == 403, resp.text
    assert await _column_status(ServiceWorkerMatch, match_id) == "pending"


@pytest.mark.asyncio
async def test_project_member_cannot_hire_worker(client: AsyncClient):
    """协作成员不是 verify_project_access 的放行对象，不能改雇佣状态。"""
    owner_h, _ = await _register(client, name="业主")
    member_h, member_id = await _register(client, role="designer", name="设计师")
    project_id, match_id = await _worker_match(client, owner_h, "成员")
    added = await client.post(
        f"/api/projects/{project_id}/members",
        json={"user_id": member_id, "role": "designer"},
        headers=owner_h,
    )
    assert added.status_code == 201, added.text
    resp = await client.patch(
        f"/api/workers/matches/{match_id}/status",
        params={"new_status": "hired"},
        headers=member_h,
    )
    assert resp.status_code == 403, resp.text
    assert await _column_status(ServiceWorkerMatch, match_id) == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("new_status", list(WORKER_STATUSES[1:]))
async def test_owner_can_set_worker_match_status(client: AsyncClient, new_status: str):
    owner_h, _ = await _register(client, name="业主")
    _project_id, match_id = await _worker_match(client, owner_h, f"业主{new_status}")
    resp = await client.patch(
        f"/api/workers/matches/{match_id}/status",
        params={"new_status": new_status},
        headers=owner_h,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == new_status
    assert resp.json()["id"] == match_id
    assert await _column_status(ServiceWorkerMatch, match_id) == new_status


@pytest.mark.asyncio
async def test_admin_can_shortlist_worker_match(client: AsyncClient):
    owner_h, _ = await _register(client, name="业主")
    _project_id, match_id = await _worker_match(client, owner_h, "管理员")
    admin_h = await _register_admin()
    resp = await client.patch(
        f"/api/workers/matches/{match_id}/status",
        params={"new_status": "shortlisted"},
        headers=admin_h,
    )
    assert resp.status_code == 200, resp.text
    assert await _column_status(ServiceWorkerMatch, match_id) == "shortlisted"


@pytest.mark.asyncio
@pytest.mark.parametrize("new_status", ["pwned", "Hired", "hired ", "pendingish"])
async def test_owner_cannot_store_disallowed_worker_status(client: AsyncClient, new_status: str):
    owner_h, _ = await _register(client, name="业主")
    _project_id, match_id = await _worker_match(client, owner_h, "非法状态")
    resp = await client.patch(
        f"/api/workers/matches/{match_id}/status",
        params={"new_status": new_status},
        headers=owner_h,
    )
    assert resp.status_code in (400, 422), resp.text
    assert await _column_status(ServiceWorkerMatch, match_id) == "pending"


@pytest.mark.asyncio
async def test_worker_status_write_follows_authorized_row(client: AsyncClient):
    """业主更新自己的匹配。若实现在校验之后又按 id 查一次再写入，不得写到另一条匹配。"""
    owner_h, _ = await _register(client, name="业主")
    victim_h, _ = await _register(client, name="他人")
    _own_project, own_id = await _worker_match(client, owner_h, "自己的匹配")
    _victim_project, victim_id = await _worker_match(client, victim_h, "别人的匹配")
    with _second_lookup_swap(ServiceWorkerMatch, own_id, victim_id, "pending") as swap:
        resp = await client.patch(
            f"/api/workers/matches/{own_id}/status",
            params={"new_status": "hired"},
            headers=owner_h,
        )
    assert swap.requested_loads >= 1, "状态路由没有按 match id 加载记录"
    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == own_id
    assert await _column_status(ServiceWorkerMatch, own_id) == "hired"
    assert await _column_status(ServiceWorkerMatch, victim_id) == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("new_status", list(CREW_FROM_PENDING))
async def test_stranger_crew_match_status_does_not_persist(client: AsyncClient, new_status: str):
    """工程队匹配与服务者匹配同一缺陷：允许的状态在归属校验前就 commit。"""
    owner_h, _ = await _register(client, name="业主")
    stranger_h, _ = await _register(client, name="他人")
    _project_id, match_id = await _crew_match(client, owner_h, f"工程队{new_status}")
    resp = await client.post(
        f"/api/crews/matches/{match_id}/status",
        params={"new_status": new_status},
        headers=stranger_h,
    )
    assert resp.status_code == 403, resp.text
    assert await _column_status(CrewMatch, match_id) == "pending"


@pytest.mark.asyncio
async def test_stranger_cannot_hire_crew_across_transitions(client: AsyncClient):
    """pending 不能直接 hired；陌生人连续 shortlisted 再 hired，最终仍必须是 pending。"""
    owner_h, _ = await _register(client, name="业主")
    stranger_h, _ = await _register(client, name="他人")
    _project_id, match_id = await _crew_match(client, owner_h, "两步雇佣")
    for new_status in ("shortlisted", "hired"):
        resp = await client.post(
            f"/api/crews/matches/{match_id}/status",
            params={"new_status": new_status},
            headers=stranger_h,
        )
        assert resp.status_code == 403, resp.text
        assert await _column_status(CrewMatch, match_id) == "pending"


@pytest.mark.asyncio
async def test_owner_can_hire_crew_through_state_machine(client: AsyncClient):
    owner_h, _ = await _register(client, name="业主")
    _project_id, match_id = await _crew_match(client, owner_h, "业主雇佣")
    for new_status in ("shortlisted", "hired"):
        resp = await client.post(
            f"/api/crews/matches/{match_id}/status",
            params={"new_status": new_status},
            headers=owner_h,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["id"] == match_id
        assert await _column_status(CrewMatch, match_id) == new_status


@pytest.mark.asyncio
async def test_crew_status_write_follows_authorized_row(client: AsyncClient):
    owner_h, _ = await _register(client, name="业主")
    victim_h, _ = await _register(client, name="他人")
    _own_project, own_id = await _crew_match(client, owner_h, "自己的工程队")
    _victim_project, victim_id = await _crew_match(client, victim_h, "别人的工程队")
    with _second_lookup_swap(CrewMatch, own_id, victim_id, "pending") as swap:
        resp = await client.post(
            f"/api/crews/matches/{own_id}/status",
            params={"new_status": "shortlisted"},
            headers=owner_h,
        )
    assert swap.requested_loads >= 1, "状态路由没有按 match id 加载记录"
    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == own_id
    assert await _column_status(CrewMatch, own_id) == "shortlisted"
    assert await _column_status(CrewMatch, victim_id) == "pending"


@pytest.mark.asyncio
async def test_stranger_furnishing_item_status_does_not_persist(client: AsyncClient):
    """软装单品状态同样先 commit 再校验项目归属。"""
    owner_h, _ = await _register(client, name="业主")
    stranger_h, _ = await _register(client, name="他人")
    item_id = await _furnishing_item(client, owner_h, "沙发")
    resp = await client.patch(
        f"/api/soft-furnishing/items/{item_id}/status",
        json={"status": "purchased"},
        headers=stranger_h,
    )
    assert resp.status_code == 403, resp.text
    assert await _column_status(SoftFurnishingItem, item_id) == "planned"


@pytest.mark.asyncio
async def test_owner_can_mark_furnishing_item_purchased(client: AsyncClient):
    owner_h, _ = await _register(client, name="业主")
    item_id = await _furnishing_item(client, owner_h, "业主沙发")
    resp = await client.patch(
        f"/api/soft-furnishing/items/{item_id}/status",
        json={"status": "purchased"},
        headers=owner_h,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == item_id
    assert await _column_status(SoftFurnishingItem, item_id) == "purchased"


@pytest.mark.asyncio
@pytest.mark.parametrize("new_status", ["pwned", "Purchased"])
async def test_owner_cannot_store_disallowed_furnishing_status(
    client: AsyncClient, new_status: str
):
    owner_h, _ = await _register(client, name="业主")
    item_id = await _furnishing_item(client, owner_h, "非法单品")
    resp = await client.patch(
        f"/api/soft-furnishing/items/{item_id}/status",
        json={"status": new_status},
        headers=owner_h,
    )
    assert resp.status_code in (400, 422), resp.text
    assert await _column_status(SoftFurnishingItem, item_id) == "planned"


@pytest.mark.asyncio
async def test_furnishing_status_write_follows_authorized_row(client: AsyncClient):
    owner_h, _ = await _register(client, name="业主")
    victim_h, _ = await _register(client, name="他人")
    own_id = await _furnishing_item(client, owner_h, "自己的沙发")
    victim_id = await _furnishing_item(client, victim_h, "别人的沙发")
    with _second_lookup_swap(SoftFurnishingItem, own_id, victim_id, "planned") as swap:
        resp = await client.patch(
            f"/api/soft-furnishing/items/{own_id}/status",
            json={"status": "purchased"},
            headers=owner_h,
        )
    assert swap.requested_loads >= 1, "状态路由没有按单品 id 加载记录"
    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == own_id
    assert await _column_status(SoftFurnishingItem, own_id) == "purchased"
    assert await _column_status(SoftFurnishingItem, victim_id) == "planned"
