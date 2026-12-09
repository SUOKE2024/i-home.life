"""厨卫水电方案 PATCH 不得把 project_id 改到调用方无权的项目上。

漏洞存在时这些用例失败：已登录的方案所有者 PATCH /api/mep-kb/plans/{自己的方案}
并在 JSON 里带上他人的 project_id 后，方案（含水、排水、电路点位）会落在对方项目下。
修复后必须通过。只在源项目上再查一次访问权然后仍写入 body 里的 project_id，同样失败。
请求被拒绝之前不得提交这次搬迁。
"""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.database import async_session
from app.models.kitchen_bath_mep import KitchenBathMEPPlan, MEPPoint


async def _register(client: AsyncClient, name: str) -> dict:
    phone = f"139{uuid.uuid4().int % 100000000:08d}"
    resp = await client.post(
        "/api/auth/register",
        json={"phone": phone, "name": name, "password": "test123456"},
    )
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _create_project(client: AsyncClient, headers: dict, name: str) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": name, "total_area": 80.0},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("room_type", ["kitchen", "bathroom"])
async def test_patch_cannot_move_plan_onto_another_customers_project(
    client: AsyncClient, room_type: str
):
    """所有者更新自己的厨卫方案时，不能把该方案挂到另一个客户的项目上。"""
    attacker_headers = await _register(client, "方案所有者")
    victim_headers = await _register(client, "受害业主")
    attacker_project_id = await _create_project(client, attacker_headers, f"攻击者项目-{room_type}")
    victim_project_id = await _create_project(client, victim_headers, f"受害者项目-{room_type}")

    marker = f"attacker-{room_type}-{uuid.uuid4().hex}"
    water_inlets = [{"device": marker, "type": "冷水进水", "spec": "1/2\""}]
    drains = [{"device": marker, "type": "排水"}]
    electrical_circuits = [{"circuit_number": "K9", "circuit_type": "大功率专用回路", "load": marker}]

    created = await client.post(
        "/api/mep-kb/plans",
        json={
            "project_id": attacker_project_id,
            "room_name": "厨卫",
            "room_type": room_type,
            "water_inlets": water_inlets,
            "drains": drains,
            "electrical_circuits": electrical_circuits,
            "notes": marker,
        },
        headers=attacker_headers,
    )
    assert created.status_code == 201, created.text
    plan_id = created.json()["id"]
    assert created.json()["project_id"] == attacker_project_id

    point = await client.post(
        f"/api/mep-kb/plans/{plan_id}/points",
        json={
            "plan_id": plan_id,
            "point_type": "water_inlet",
            "device": marker,
            "spec": "1/2\"",
        },
        headers=attacker_headers,
    )
    assert point.status_code == 201, point.text
    point_id = point.json()["id"]

    # 源项目访问权成立之后，body 仍尝试把同一方案改挂到受害者项目。
    moved = await client.patch(
        f"/api/mep-kb/plans/{plan_id}",
        json={
            "project_id": victim_project_id,
            "water_inlets": water_inlets,
            "drains": drains,
            "electrical_circuits": electrical_circuits,
            "notes": marker,
        },
        headers=attacker_headers,
    )

    victim_list = await client.get(
        f"/api/mep-kb/plans/project/{victim_project_id}",
        headers=victim_headers,
    )
    victim_plan = await client.get(f"/api/mep-kb/plans/{plan_id}", headers=victim_headers)
    victim_points = await client.get(
        f"/api/mep-kb/plans/{plan_id}/points",
        headers=victim_headers,
    )
    owner_view = await client.get(f"/api/mep-kb/plans/{plan_id}", headers=attacker_headers)

    async with async_session() as session:
        stored = await session.get(KitchenBathMEPPlan, plan_id)
        on_victim = await session.execute(
            select(KitchenBathMEPPlan).where(KitchenBathMEPPlan.project_id == victim_project_id)
        )
        victim_rows = list(on_victim.scalars().all())
        stored_point = await session.get(MEPPoint, point_id)

    # 受害者的项目列表、以及已提交的行，都必须仍不含这次搬迁。
    # 只再校验源项目、仍把 body 的 project_id 写进去，或在返回错误之前已经 commit，都会失败。
    assert victim_list.status_code == 200, victim_list.text
    assert victim_list.json() == [], victim_list.text
    assert marker not in victim_list.text
    assert stored is not None and stored_point is not None
    assert stored.project_id == attacker_project_id, moved.text
    assert victim_rows == []
    assert stored_point.plan_id == plan_id
    assert victim_plan.status_code in (403, 404)
    assert marker not in victim_plan.text
    assert victim_points.status_code in (403, 404)
    assert marker not in victim_points.text
    assert owner_view.status_code == 200, owner_view.text
    body = owner_view.json()
    assert body["project_id"] == attacker_project_id
    assert body["water_inlets"] == water_inlets
    assert body["drains"] == drains
    assert body["electrical_circuits"] == electrical_circuits
