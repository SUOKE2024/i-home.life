"""积分账户按用户 id 查询的授权规格。

GET /api/points/account/{user_id} 在修复前把路径上的用户 id 直接交给
ensure_account，任何已登录用户都能读到该账户的余额、累计获得、累计消耗和等级，
并在账户不存在时创建一行。任务池响应带 created_by，调用方不需要私有标识。

这些用例在漏洞仍在时失败，授权收口后通过：
- 路径用户是调用者本人，或调用者是管理员 → 200，且返回的是该路径用户的账户
- 其他已登录用户 → 403 或 404，响应不含对方账本，且不创建、不改写对方账户
"""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.database import async_session
from app.models.points import PointsAccount


_VICTIM_BALANCE = 4321
_VICTIM_EARNED = 5000
_VICTIM_SPENT = 679
_STALE_YEAR = 1999
_STALE_YEAR_EARNED = 888
_STALE_YEAR_SPENT = 222


def _phone() -> str:
    return "139" + f"{uuid.uuid4().int % 10**8:08d}"


async def _register(client: AsyncClient, name: str, role: str = "homeowner") -> tuple[str, dict]:
    resp = await client.post(
        "/api/auth/register",
        json={"phone": _phone(), "name": name, "password": "test123456", "role": role},
    )
    assert resp.status_code == 201, resp.text
    headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
    me = await client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    return me.json()["id"], headers


async def _admin_headers() -> dict:
    from app.auth.paseto_handler import create_token
    from app.models.user import User

    user_id = str(uuid.uuid4())
    async with async_session() as db:
        db.add(User(
            id=user_id,
            phone=_phone(),
            name="积分管理员",
            role="admin",
            hashed_password="x",
        ))
        await db.commit()
    return {"Authorization": f"Bearer {create_token(user_id, 'admin')}"}


async def _seed_account(user_id: str, **fields) -> None:
    async with async_session() as db:
        db.add(PointsAccount(user_id=user_id, account_type="user", **fields))
        await db.commit()


async def _account_snapshot(user_id: str) -> dict | None:
    async with async_session() as db:
        result = await db.execute(
            select(PointsAccount).where(PointsAccount.user_id == user_id)
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        return {
            "user_id": row.user_id,
            "balance": row.balance,
            "total_earned": row.total_earned,
            "total_spent": row.total_spent,
            "level": row.level,
            "year_earned": row.year_earned,
            "year_spent": row.year_spent,
            "year_updated": row.year_updated,
        }


async def _create_project(client: AsyncClient, headers: dict) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": "积分越权项目", "total_area": 80.0},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_pool_task(client: AsyncClient, headers: dict, project_id: str) -> dict:
    resp = await client.post(
        "/api/tasks",
        json={
            "project_id": project_id,
            "task_type": "design",
            "title": "可申领设计任务",
            "assigned_agent": "designer",
            "claimable": True,
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _assert_denied(resp) -> None:
    assert resp.status_code in (403, 404), resp.text
    body = resp.text
    assert str(_VICTIM_BALANCE) not in body
    assert str(_VICTIM_EARNED) not in body
    assert str(_VICTIM_SPENT) not in body
    assert str(_STALE_YEAR_EARNED) not in body


@pytest.mark.asyncio
async def test_task_pool_user_cannot_read_another_points_account(client: AsyncClient):
    """已登录的非业主从任务池 created_by 拿到用户 id 后，不能读取其积分账户。"""
    victim_id, victim_headers = await _register(client, "业主甲")
    attacker_id, attacker_headers = await _register(client, "路人乙", role="designer")
    project_id = await _create_project(client, victim_headers)
    task = await _create_pool_task(client, victim_headers, project_id)

    pool = await client.get("/api/tasks/pool", headers=attacker_headers)
    assert pool.status_code == 200, pool.text
    leaked = next(item for item in pool.json()["tasks"] if item["id"] == task["id"])
    target_id = leaked["created_by"]
    assert target_id == victim_id
    assert target_id != attacker_id

    await _seed_account(
        target_id,
        balance=_VICTIM_BALANCE,
        total_earned=_VICTIM_EARNED,
        total_spent=_VICTIM_SPENT,
        level="gold",
        year_earned=_VICTIM_EARNED,
        year_spent=_VICTIM_SPENT,
    )

    resp = await client.get(f"/api/points/account/{target_id}", headers=attacker_headers)
    _assert_denied(resp)
    data = resp.json()
    assert data.get("user_id") != target_id
    assert data.get("balance") != _VICTIM_BALANCE

    snap = await _account_snapshot(target_id)
    assert snap is not None
    assert snap["balance"] == _VICTIM_BALANCE
    assert snap["total_earned"] == _VICTIM_EARNED
    assert snap["total_spent"] == _VICTIM_SPENT
    assert snap["level"] == "gold"


@pytest.mark.asyncio
async def test_unauthorized_lookup_does_not_create_account(client: AsyncClient):
    """调用者不是该用户、也不是管理员时，查询不得为该用户创建积分账户。"""
    owner_id, _owner_headers = await _register(client, "未开户用户")
    _attacker_id, attacker_headers = await _register(client, "旁观者")
    assert await _account_snapshot(owner_id) is None

    resp = await client.get(f"/api/points/account/{owner_id}", headers=attacker_headers)
    created = await _account_snapshot(owner_id)
    assert resp.status_code in (403, 404) and created is None, (resp.status_code, resp.text, created)


@pytest.mark.asyncio
async def test_unauthorized_lookup_does_not_reset_year_totals(client: AsyncClient):
    """拒绝之前不得改写对方账户。跨年清零若在鉴权前执行并提交，本用例失败。"""
    victim_id, _victim_headers = await _register(client, "陈年积分用户")
    _attacker_id, attacker_headers = await _register(client, "另一位用户")
    await _seed_account(
        victim_id,
        balance=_VICTIM_BALANCE,
        total_earned=_VICTIM_EARNED,
        total_spent=_VICTIM_SPENT,
        level="gold",
        year_earned=_STALE_YEAR_EARNED,
        year_spent=_STALE_YEAR_SPENT,
        year_updated=_STALE_YEAR,
    )

    try:
        resp = await client.get(f"/api/points/account/{victim_id}", headers=attacker_headers)
    except Exception as exc:
        snap = await _account_snapshot(victim_id)
        pytest.fail(
            "lookup of another user's points account must be denied before the "
            f"account is loaded or updated, but the handler raised {type(exc).__name__}: {exc}; "
            f"account_after={snap}"
        )
    _assert_denied(resp)

    snap = await _account_snapshot(victim_id)
    assert snap is not None
    assert snap["balance"] == _VICTIM_BALANCE
    assert snap["total_earned"] == _VICTIM_EARNED
    assert snap["total_spent"] == _VICTIM_SPENT
    assert snap["year_earned"] == _STALE_YEAR_EARNED
    assert snap["year_spent"] == _STALE_YEAR_SPENT
    assert snap["year_updated"] == _STALE_YEAR


@pytest.mark.asyncio
async def test_owner_reads_own_points_account_by_path_id(client: AsyncClient):
    """路径用户 id 就是调用者时，返回该调用者自己的账户，而不是别人的。"""
    owner_id, owner_headers = await _register(client, "本人")
    other_id, _other_headers = await _register(client, "其他人")
    await _seed_account(
        owner_id,
        balance=_VICTIM_BALANCE,
        total_earned=_VICTIM_EARNED,
        total_spent=_VICTIM_SPENT,
        level="gold",
        year_earned=_VICTIM_EARNED,
        year_spent=_VICTIM_SPENT,
    )
    await _seed_account(
        other_id,
        balance=11,
        total_earned=11,
        total_spent=0,
        level="bronze",
        year_earned=11,
        year_spent=0,
    )

    by_id = await client.get(f"/api/points/account/{owner_id}", headers=owner_headers)
    assert by_id.status_code == 200, by_id.text
    body = by_id.json()
    assert body["user_id"] == owner_id
    assert body["balance"] == _VICTIM_BALANCE
    assert body["total_earned"] == _VICTIM_EARNED
    assert body["total_spent"] == _VICTIM_SPENT
    assert body["level"] == "gold"

    mine = await client.get("/api/points/account", headers=owner_headers)
    assert mine.status_code == 200, mine.text
    assert mine.json()["user_id"] == owner_id
    assert mine.json()["balance"] == _VICTIM_BALANCE


@pytest.mark.asyncio
async def test_admin_reads_the_path_users_account(client: AsyncClient):
    """管理员可以读取路径上那个用户的账户，且不能串成另一个用户的账本。"""
    victim_id, _victim_headers = await _register(client, "被查询用户")
    other_id, _other_headers = await _register(client, "另一账户")
    await _seed_account(
        victim_id,
        balance=_VICTIM_BALANCE,
        total_earned=_VICTIM_EARNED,
        total_spent=_VICTIM_SPENT,
        level="gold",
        year_earned=_VICTIM_EARNED,
        year_spent=_VICTIM_SPENT,
    )
    await _seed_account(
        other_id,
        balance=11,
        total_earned=11,
        total_spent=0,
        level="bronze",
        year_earned=11,
        year_spent=0,
    )
    admin_headers = await _admin_headers()

    resp = await client.get(f"/api/points/account/{victim_id}", headers=admin_headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["user_id"] == victim_id
    assert body["balance"] == _VICTIM_BALANCE
    assert body["total_earned"] == _VICTIM_EARNED
    assert body["total_spent"] == _VICTIM_SPENT
    assert body["level"] == "gold"
    assert body["balance"] != 11


@pytest.mark.asyncio
async def test_anonymous_points_account_lookup_is_rejected(client: AsyncClient):
    """未登录不能读取积分账户，也不能因此改写已有账户。"""
    victim_id, _headers = await _register(client, "匿名目标")
    await _seed_account(
        victim_id,
        balance=_VICTIM_BALANCE,
        total_earned=_VICTIM_EARNED,
        total_spent=_VICTIM_SPENT,
        level="gold",
        year_earned=_STALE_YEAR_EARNED,
        year_spent=_STALE_YEAR_SPENT,
        year_updated=_STALE_YEAR,
    )

    resp = await client.get(f"/api/points/account/{victim_id}")
    assert resp.status_code == 401, resp.text
    assert str(_VICTIM_BALANCE) not in resp.text

    snap = await _account_snapshot(victim_id)
    assert snap is not None
    assert snap["balance"] == _VICTIM_BALANCE
    assert snap["year_earned"] == _STALE_YEAR_EARNED
    assert snap["year_updated"] == _STALE_YEAR
