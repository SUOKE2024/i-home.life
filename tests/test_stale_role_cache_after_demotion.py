"""降权后 30 秒用户缓存仍携带旧角色。

这些用例在漏洞仍在时必须失败，修复（角色变更后丢弃该用户缓存，
后续鉴权读到数据库里的新角色）后通过。

覆盖的鉴权入口都走 get_current_user 返回的缓存 User.role：
- PermissionChecker（admin 直通）
- RoleChecker
- verify_project_access 读与写
- verify_project_collaborator_access
- 列表/仪表盘/空间资产的 admin 旁路
- 采购报价的 admin 旁路
- 供应商发品、装企交付单的角色门

未覆盖：WebSocket 用令牌里的 role 字段，不读这份用户缓存，不是同一缺陷。
RoleChecker(allow_designer) 没有路由调用。
"""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.auth import invalidate_user_cache
from app.auth.paseto_handler import create_token
from app.database import async_session
from app.models.delivery_order import DeliveryOrder
from app.models.product import Product
from app.models.procurement import Supplier
from app.models.user import User
from app.services.design_proposal_service import ProposalSet, ProposalSpec


_PRIVATE_PROJECT = "客户私有项目-勿被降权账号读取"


@pytest.fixture(autouse=True)
def _isolate_user_cache():
    invalidate_user_cache()
    yield
    invalidate_user_cache()


async def _insert_user(role: str, name: str) -> tuple[str, str, dict]:
    user_id = str(uuid.uuid4())
    phone = f"137{uuid.uuid4().hex[:8]}"
    async with async_session() as db:
        db.add(User(
            id=user_id,
            phone=phone,
            name=name,
            role=role,
            hashed_password="x",
        ))
        await db.commit()
    headers = {"Authorization": f"Bearer {create_token(user_id, role)}"}
    return user_id, phone, headers


async def _warm_account_cache(client: AsyncClient, headers: dict, role: str) -> None:
    """走真实 get_current_user，把账户行（含角色）放进 30 秒缓存。"""
    resp = await client.get("/api/auth/me", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["role"] == role


async def _demote(
    client: AsyncClient,
    actor_headers: dict,
    user_id: str,
    role: str = "homeowner",
) -> None:
    resp = await client.put(
        f"/api/admin/users/{user_id}/role",
        json={"role": role},
        headers=actor_headers,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["role"] == role
    confirm = await client.get(f"/api/admin/users/{user_id}", headers=actor_headers)
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["role"] == role


async def _customer_project(client: AsyncClient) -> tuple[str, dict]:
    phone = f"136{uuid.uuid4().hex[:8]}"
    registered = await client.post(
        "/api/auth/register",
        json={"phone": phone, "name": "业主", "password": "test123456"},
    )
    assert registered.status_code == 201, registered.text
    headers = {"Authorization": f"Bearer {registered.json()['access_token']}"}
    created = await client.post(
        "/api/projects",
        json={"name": _PRIVATE_PROJECT, "total_area": 88},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    return created.json()["id"], headers


async def _prepare_demoted_admin(client: AsyncClient) -> tuple[dict, dict]:
    _admin_id, _phone, admin_headers = await _insert_user("admin", "将被降权的管理员")
    _actor_id, _actor_phone, actor_headers = await _insert_user("admin", "执行降权的管理员")
    await _warm_account_cache(client, admin_headers, "admin")
    await _demote(client, actor_headers, _admin_id, "homeowner")
    return admin_headers, actor_headers


@pytest.mark.asyncio
async def test_demoted_admin_cannot_list_users(client: AsyncClient):
    """PermissionChecker 的 admin 直通不得再用缓存里的旧角色。"""
    demoted_headers, _actor = await _prepare_demoted_admin(client)
    resp = await client.get("/api/admin/users", headers=demoted_headers)
    assert resp.status_code == 403, resp.text
    assert not isinstance(resp.json(), list)


@pytest.mark.asyncio
async def test_demoted_admin_cannot_read_platform_stats(client: AsyncClient):
    """require_platform_manage 同样不得放行已降权账号。"""
    demoted_headers, _actor = await _prepare_demoted_admin(client)
    resp = await client.get("/api/admin/stats", headers=demoted_headers)
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_demoted_admin_cannot_read_audit_logs(client: AsyncClient):
    """RoleChecker(allow_admin) 不得放行已降权账号。"""
    demoted_headers, _actor = await _prepare_demoted_admin(client)
    resp = await client.get("/api/admin/audit-logs", headers=demoted_headers)
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_demoted_admin_cannot_read_other_customer_project(client: AsyncClient):
    """verify_project_access 的 admin 旁路不得打开其他业主的项目。"""
    project_id, owner_headers = await _customer_project(client)
    demoted_headers, _actor = await _prepare_demoted_admin(client)

    resp = await client.get(f"/api/projects/{project_id}", headers=demoted_headers)
    assert resp.status_code == 403, resp.text
    assert _PRIVATE_PROJECT not in resp.text

    listing = await client.get("/api/projects", headers=demoted_headers)
    assert listing.status_code == 200, listing.text
    assert project_id not in {row["id"] for row in listing.json()}

    owner_view = await client.get(f"/api/projects/{project_id}", headers=owner_headers)
    assert owner_view.status_code == 200
    assert owner_view.json()["name"] == _PRIVATE_PROJECT


@pytest.mark.asyncio
async def test_demoted_admin_cannot_change_other_customer_project(client: AsyncClient):
    """同一项目上的写操作必须拒绝，且不得先改掉项目名称。"""
    project_id, owner_headers = await _customer_project(client)
    demoted_headers, _actor = await _prepare_demoted_admin(client)

    resp = await client.patch(
        f"/api/projects/{project_id}",
        json={"name": "降权后被改写"},
        headers=demoted_headers,
    )
    assert resp.status_code == 403, resp.text

    owner_view = await client.get(f"/api/projects/{project_id}", headers=owner_headers)
    assert owner_view.status_code == 200
    assert owner_view.json()["name"] == _PRIVATE_PROJECT


@pytest.mark.asyncio
async def test_demoted_admin_cannot_open_project_feed(client: AsyncClient):
    """verify_project_collaborator_access 的 admin 旁路同样失效。"""
    project_id, _owner = await _customer_project(client)
    demoted_headers, _actor = await _prepare_demoted_admin(client)
    resp = await client.get(f"/api/feed/{project_id}", headers=demoted_headers)
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_demoted_admin_cannot_read_other_customer_quotations(client: AsyncClient):
    """采购模块自己的 admin 旁路不得读到其他项目的报价。"""
    project_id, _owner = await _customer_project(client)
    demoted_headers, _actor = await _prepare_demoted_admin(client)
    resp = await client.get(
        f"/api/procurement/quotations/{project_id}",
        headers=demoted_headers,
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_demoted_admin_dashboard_excludes_other_projects(client: AsyncClient):
    """仪表盘全平台汇总只属于当前仍是管理员的账号。"""
    _project_id, _owner = await _customer_project(client)
    demoted_headers, _actor = await _prepare_demoted_admin(client)
    resp = await client.get("/api/dashboard/overview", headers=demoted_headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["projects"]["total"] == 0


@pytest.mark.asyncio
async def test_demoted_admin_cannot_summarize_all_space_assets(client: AsyncClient):
    demoted_headers, _actor = await _prepare_demoted_admin(client)
    resp = await client.get(
        "/api/space-assets/summary",
        params={"all_owners": "true"},
        headers=demoted_headers,
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_demoted_supplier_cannot_publish_product(client: AsyncClient):
    """供应商降为业主后，发品门必须拒绝，且不得先写入产品。"""
    user_id, phone, headers = await _insert_user("supplier", "将被降权的供应商")
    _actor_id, _actor_phone, actor_headers = await _insert_user("admin", "执行降权的管理员")
    async with async_session() as db:
        db.add(Supplier(name="供应商档案", phone=phone, category="tile"))
        await db.commit()
    await _warm_account_cache(client, headers, "supplier")
    await _demote(client, actor_headers, user_id, "homeowner")

    resp = await client.post(
        "/api/products",
        json={"name": "降权后不应发布", "category": "tile", "ai_assisted": False},
        headers=headers,
    )
    assert resp.status_code == 403, resp.text

    async with async_session() as db:
        rows = (await db.execute(select(Product).where(Product.user_id == user_id))).scalars().all()
    assert rows == []


@pytest.mark.asyncio
async def test_demoted_contractor_cannot_create_delivery(client: AsyncClient, monkeypatch):
    """装企降为业主后不得创建交付单，且不得先落库。

    方案生成被换成固定结果，只为在角色门被绕过时让请求走完真实落库路径，
    不代替角色判断。修复后请求在角色门返回，不会调用它。
    """

    async def _fixed_proposals(requirement: str, session_id: str) -> ProposalSet:
        return ProposalSet(
            proposals=[ProposalSpec(
                proposal_id="A",
                title="固定方案",
                layout_type="L型",
                area_sqm=10,
                budget_cny=1000,
                source="fallback",
            )],
            session_id=session_id,
        )

    monkeypatch.setattr(
        "app.services.design_proposal_service.generate_proposals",
        _fixed_proposals,
    )
    user_id, _phone, headers = await _insert_user("contractor", "将被降权的装企")
    _actor_id, _actor_phone, actor_headers = await _insert_user("admin", "执行降权的管理员")
    await _warm_account_cache(client, headers, "contractor")
    await _demote(client, actor_headers, user_id, "homeowner")

    resp = await client.post(
        "/api/b2b/delivery",
        json={"name": "降权后不应创建", "area": 80, "style": "modern"},
        headers=headers,
    )
    assert resp.status_code == 403, resp.text

    async with async_session() as db:
        rows = (
            await db.execute(select(DeliveryOrder).where(DeliveryOrder.user_id == user_id))
        ).scalars().all()
    assert rows == []
