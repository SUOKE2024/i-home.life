"""自报评分进入他人匹配结果 — 授权缺口回归。

攻击路径（当前代码会失败这些断言，修复后应通过）：
任意已注册用户 POST /api/workers，自行填写电话、角色、评分、完工数、从业年限和状态。
另一位项目业主 POST /api/workers/match 时，该档案因 status != offline 进入候选，
并用库里的自报 rating / years_of_experience 计分，响应里带回攻击者电话。

修复后这些用例应通过：
- 调用方不能把 rating / completed_projects / years_of_experience 写成提交值
- 新建档案绑定到调用方（owner_id 或 user_id 或 created_by）
- 管理员批准之前，档案不得出现在其他业主的匹配、列表、详情里
- 客户端传入的 status（available / busy / approved）不能让档案提前进入匹配

未覆盖：Flutter 调用的 PUT /api/workers/{id} 在 app/api/workers.py 中没有对应路由。
"""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.database import async_session
from app.models.service_worker import ServiceWorker

# 提交值故意避开模型默认（rating 4.0 / completed 0 / years 1 / status available）
FORGED_RATING = 5.0
FORGED_COMPLETED = 500
FORGED_YEARS = 30
CITY = "昆明"
DISTRICT = "五华区"

# 六种产品角色各走自己的计分函数；painter 走 match_workers 的未知角色回退（只按 rating）。
ROLE_CASES = [
    (
        "designer",
        {"design_styles": ["modern"], "portfolio_count": 200, "awards": 3},
        {"required_styles": ["modern"], "budget_hourly_rate_max": 300},
    ),
    (
        "supervisor",
        {"phases": ["mep", "masonry"], "certificate": "注册监理工程师", "supervised_projects": 100},
        {"required_phases": ["mep"], "budget_daily_rate_max": 1000},
    ),
    (
        "estimator",
        {"budget_types": ["main", "soft"], "accuracy_rate": 0.99, "estimated_projects": 150},
        {"required_budget_types": ["main"], "budget_hourly_rate_max": 300},
    ),
    (
        "carpenter",
        {"skills": ["furniture", "cabinet"], "certificate": "木工证", "tool_level": "专业"},
        {"required_skills": ["furniture"], "budget_daily_rate_max": 1000},
    ),
    (
        "plumber_electrician",
        {"specialties": ["electrical", "water_supply"], "license_type": "电工证"},
        {"required_specialties": ["electrical"], "budget_daily_rate_max": 1000},
    ),
    (
        "curtain_installer",
        {"curtain_types": ["motorized", "roller"], "motorized_install": True, "brand_experience": ["somfy"]},
        {"required_curtain_types": ["motorized"], "budget_daily_rate_max": 1000},
    ),
    ("painter", {}, {}),
]


def _unique_phone(prefix: str) -> str:
    return prefix + str(uuid.uuid4().int)[:8]


async def _register(client: AsyncClient, role: str = "homeowner") -> tuple[str, dict]:
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": _unique_phone("139"),
            "name": "匹配授权测试用户",
            "password": "test123456",
            "role": role,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return body["user"]["id"], {"Authorization": f"Bearer {body['access_token']}"}


async def _create_project(client: AsyncClient, headers: dict) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": "他人住宅改造", "total_area": 90},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _bound_user_id(row: ServiceWorker) -> str | None:
    for attr in ("owner_id", "user_id", "created_by"):
        value = getattr(row, attr, None)
        if value:
            return value
    return None


async def _load_worker(worker_id: str) -> ServiceWorker:
    async with async_session() as session:
        result = await session.execute(select(ServiceWorker).where(ServiceWorker.id == worker_id))
        return result.scalar_one()


def _assert_not_visible(payload_text: str, phone: str, name: str) -> None:
    assert phone not in payload_text
    assert name not in payload_text


async def _assert_hidden_from_other_owner(
    client: AsyncClient,
    victim_headers: dict,
    project_id: str,
    role: str,
    phone: str,
    name: str,
    match_extra: dict,
    worker_id: str | None,
) -> None:
    """其他业主的匹配、匹配记录、列表、详情都不得带出这份未批准档案。"""
    match_body = {
        "project_id": project_id,
        "role": role,
        "city": CITY,
        "district": DISTRICT,
        "min_rating": 4.5,
        "min_experience": 10,
        "top_n": 5,
        **match_extra,
    }
    # 高门槛用自报评分才能跨过；再跑一次默认门槛，避免只挡 min_rating 过滤。
    for body in (match_body, {**match_body, "min_rating": 0.0, "min_experience": 0}):
        matched = await client.post("/api/workers/match", json=body, headers=victim_headers)
        assert matched.status_code == 200, matched.text
        _assert_not_visible(matched.text, phone, name)

    listed_matches = await client.get(f"/api/workers/matches/{project_id}", headers=victim_headers)
    assert listed_matches.status_code == 200, listed_matches.text
    _assert_not_visible(listed_matches.text, phone, name)

    listed = await client.get(
        f"/api/workers?role={role}&city={CITY}&status=available",
        headers=victim_headers,
    )
    assert listed.status_code == 200, listed.text
    _assert_not_visible(listed.text, phone, name)

    if worker_id is not None:
        detail = await client.get(f"/api/workers/{worker_id}", headers=victim_headers)
        if detail.status_code == 200:
            _assert_not_visible(detail.text, phone, name)
        else:
            assert detail.status_code in (403, 404)


@pytest.mark.asyncio
@pytest.mark.parametrize(("role", "attributes", "match_extra"), ROLE_CASES)
async def test_forged_worker_cannot_rank_in_another_owners_match(
    client: AsyncClient,
    role: str,
    attributes: dict,
    match_extra: dict,
):
    """业主提交的高分档案不得进入另一位业主的推荐，也不得留下自报信誉。"""
    attacker_id, attacker_headers = await _register(client, role="homeowner")
    _victim_id, victim_headers = await _register(client, role="homeowner")
    project_id = await _create_project(client, victim_headers)

    phone = _unique_phone("170")
    name = f"伪造服务者-{uuid.uuid4().hex[:8]}"
    created = await client.post(
        "/api/workers",
        json={
            "name": name,
            "phone": phone,
            "city": CITY,
            "district": DISTRICT,
            "role": role,
            "role_attributes": attributes or None,
            "qualification": "A",
            "rating": FORGED_RATING,
            "completed_projects": FORGED_COMPLETED,
            "years_of_experience": FORGED_YEARS,
            "hourly_rate": 100,
            "daily_rate": 100,
            "status": "available",
        },
        headers=attacker_headers,
    )
    assert created.status_code in (201, 401, 403, 422), created.text
    worker_id = created.json().get("id") if created.status_code == 201 else None

    await _assert_hidden_from_other_owner(
        client,
        victim_headers,
        project_id,
        role,
        phone,
        name,
        match_extra,
        worker_id,
    )

    if created.status_code == 201:
        row = await _load_worker(worker_id)
        assert float(row.rating) != FORGED_RATING
        assert row.completed_projects != FORGED_COMPLETED
        assert row.years_of_experience != FORGED_YEARS
        assert _bound_user_id(row) == attacker_id


@pytest.mark.asyncio
@pytest.mark.parametrize("client_status", ["available", "busy", "approved"])
async def test_client_status_cannot_publish_unapproved_worker(client: AsyncClient, client_status: str):
    """忽略客户端 status：available / busy / 自填 approved 都不得进入他人匹配。"""
    attacker_id, attacker_headers = await _register(client)
    _victim_id, victim_headers = await _register(client)
    project_id = await _create_project(client, victim_headers)
    phone = _unique_phone("171")
    name = f"状态绕过-{client_status}-{uuid.uuid4().hex[:8]}"
    created = await client.post(
        "/api/workers",
        json={
            "name": name,
            "phone": phone,
            "city": CITY,
            "role": "designer",
            "rating": FORGED_RATING,
            "years_of_experience": FORGED_YEARS,
            "completed_projects": FORGED_COMPLETED,
            "status": client_status,
        },
        headers=attacker_headers,
    )
    assert created.status_code in (201, 401, 403, 422), created.text
    worker_id = created.json().get("id") if created.status_code == 201 else None
    await _assert_hidden_from_other_owner(
        client,
        victim_headers,
        project_id,
        "designer",
        phone,
        name,
        {"required_styles": ["modern"]},
        worker_id,
    )
    if created.status_code == 201:
        row = await _load_worker(worker_id)
        assert _bound_user_id(row) == attacker_id
        assert float(row.rating) != FORGED_RATING


@pytest.mark.asyncio
async def test_minimal_worker_profile_is_not_matchable_until_approved(client: AsyncClient):
    """不填评分也不得靠默认 rating/status 进入他人匹配，且档案必须绑定调用方。"""
    attacker_id, attacker_headers = await _register(client)
    _victim_id, victim_headers = await _register(client)
    project_id = await _create_project(client, victim_headers)
    phone = _unique_phone("172")
    name = f"最小档案-{uuid.uuid4().hex[:8]}"
    created = await client.post(
        "/api/workers",
        json={"name": name, "phone": phone, "city": CITY, "role": "supervisor"},
        headers=attacker_headers,
    )
    assert created.status_code in (201, 401, 403, 422), created.text
    worker_id = created.json().get("id") if created.status_code == 201 else None
    await _assert_hidden_from_other_owner(
        client,
        victim_headers,
        project_id,
        "supervisor",
        phone,
        name,
        {"required_phases": ["mep"]},
        worker_id,
    )
    if created.status_code == 201:
        row = await _load_worker(worker_id)
        assert _bound_user_id(row) == attacker_id
