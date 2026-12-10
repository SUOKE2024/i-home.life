"""户型方案 PUT 不得把 project_id 改到调用方不拥有的项目上。

漏洞在时这些断言失败：已登录的普通用户只拥有自己的户型，却能把仍为 active
的方案挪到从任务池读到的另一个客户的项目上，使该项目的施工图与正向算量
改用攻击者提交的几何。修复后（更新体不再接受 project_id，或写入前确认
调用方拥有目标项目且拒绝未授权目标）这些断言通过。

同一资源上未覆盖的读取方：GET /construction-drawing/{id}/section、
/{id}/{drawing_type}/export，以及 robot_ready_service 的最新户型查询。
它们与本文件已请求的平面图 / 全套施工图 / 算量 / 首页卡片使用同一行；
行未被挪走时这些读取方也读不到注入几何。硬装与软装 scheme 的原始 dict
更新会拷贝 project_id，但不是户型方案这条写入路径，本文件不测。
"""

import json
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text

from app.database import async_session
from app.models.floorplan import FloorPlan


OWNER_ROOM = "业主客厅"
INJECTED_ROOM = "注入户型"
OWNER_WALL = "OwnerWall"
INJECTED_WALL = "AttackerWall"
OWNER_AREA = 12.0
INJECTED_AREA = 77.7


def _geometry(room: str, area: float, wall: str, length_m: float) -> str:
    return json.dumps(
        {
            "walls": [{
                "name": wall,
                "length": length_m,
                "thickness": 240,
                "start": {"x": 0, "y": 0},
                "end": {"x": int(length_m * 1000), "y": 0},
            }],
            "rooms": [{
                "name": room,
                "area": area,
                "type": "living",
                "center": {"x": 1500, "y": 1500},
            }],
        },
        ensure_ascii=False,
    )


async def _register(client: AsyncClient, name: str) -> dict:
    phone = f"139{uuid.uuid4().int % 100000000:08d}"
    resp = await client.post(
        "/api/auth/register",
        json={"phone": phone, "name": name, "password": "test123456"},
    )
    assert resp.status_code == 201, resp.text
    token = resp.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    me = await client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    body = me.json()
    assert body["role"] == "homeowner"
    return headers


async def _create_project(client: AsyncClient, headers: dict, name: str) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": name, "total_area": 90.0},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_plan(
    client: AsyncClient,
    headers: dict,
    project_id: str,
    name: str,
    data: str,
) -> str:
    resp = await client.post(
        "/api/floorplans",
        json={
            "project_id": project_id,
            "name": name,
            "data": data,
            "wall_height": 2.8,
            "total_area": 80.0,
            "room_count": 1,
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["project_id"] == project_id
    assert body["is_active"] is True
    return body["id"]


async def _plans_on_project(project_id: str) -> list[FloorPlan]:
    async with async_session() as db:
        result = await db.execute(
            select(FloorPlan).where(FloorPlan.project_id == project_id)
        )
        return list(result.scalars().all())


async def _load_plan(plan_id: str) -> FloorPlan:
    async with async_session() as db:
        plan = await db.get(FloorPlan, plan_id)
        assert plan is not None
        return plan


@pytest.mark.asyncio
async def test_put_floorplan_cannot_move_onto_another_customers_project(client: AsyncClient):
    """普通用户从任务池拿到他人 project_id 后，PUT 自己的户型不得改变其归属。

    授权对象是调用方当前拥有的方案。断言看的是写入之后的那一行，以及
    业主本人调用施工图、算量和首页卡片时选中的方案，因此「再次按原项目
    做一次归属检查、仍把 body 里的 project_id 写下去」无法让本测试通过。
    """
    victim_headers = await _register(client, "业主")
    attacker_headers = await _register(client, "其他用户")
    victim_project_id = await _create_project(client, victim_headers, "业主改造")
    attacker_project_id = await _create_project(client, attacker_headers, "攻击者自有项目")

    victim_plan_id = await _create_plan(
        client,
        victim_headers,
        victim_project_id,
        "业主原方案",
        _geometry(OWNER_ROOM, OWNER_AREA, OWNER_WALL, 4.0),
    )
    attacker_plan_id = await _create_plan(
        client,
        attacker_headers,
        attacker_project_id,
        "攻击者方案",
        _geometry("攻击者原房间", 10.0, "OldWall", 3.0),
    )

    # 业主方案的 updated_at 固定到更早的时刻，使「最新 active 方案」选择
    # 在攻击者 PUT 刷新 updated_at 之后仍然可判定。
    async with async_session() as db:
        await db.execute(
            text("UPDATE floor_plans SET updated_at = :ts WHERE id = :id"),
            {"ts": "2020-01-01 00:00:00", "id": victim_plan_id},
        )
        await db.commit()

    task = await client.post(
        "/api/tasks",
        json={
            "project_id": victim_project_id,
            "task_type": "design",
            "title": "可申领设计任务",
            "assigned_agent": "designer",
            "claimable": True,
        },
        headers=victim_headers,
    )
    assert task.status_code == 200, task.text
    assert task.json()["project_id"] == victim_project_id

    pool = await client.get("/api/tasks/pool", headers=attacker_headers)
    assert pool.status_code == 200, pool.text
    leaked_ids = [
        item["project_id"]
        for item in pool.json()["tasks"]
        if item["project_id"] == victim_project_id
    ]
    assert leaked_ids, pool.text
    stolen_project_id = leaked_ids[0]

    # 直接在他人项目上新建户型被拒绝。后续 PUT 不得绕过这条归属检查。
    direct = await client.post(
        "/api/floorplans",
        json={
            "project_id": stolen_project_id,
            "name": "直接写入",
            "data": _geometry(INJECTED_ROOM, INJECTED_AREA, INJECTED_WALL, 12.5),
            "wall_height": 2.8,
            "total_area": INJECTED_AREA,
            "room_count": 1,
        },
        headers=attacker_headers,
    )
    assert direct.status_code == 403, direct.text

    injected = _geometry(INJECTED_ROOM, INJECTED_AREA, INJECTED_WALL, 12.5)
    patched = await client.patch(
        f"/api/floorplans/{attacker_plan_id}",
        json={"project_id": stolen_project_id, "name": "补丁尝试"},
        headers=attacker_headers,
    )
    assert patched.status_code == 200, patched.text
    after_patch = await _load_plan(attacker_plan_id)
    assert after_patch.project_id == attacker_project_id
    assert after_patch.is_active is True

    moved = await client.put(
        f"/api/floorplans/{attacker_plan_id}",
        json={
            "project_id": stolen_project_id,
            "name": "注入方案",
            "data": injected,
            "wall_height": 3.2,
            "total_area": INJECTED_AREA,
            "room_count": 1,
        },
        headers=attacker_headers,
    )
    # 拒绝整次更新，或忽略 project_id 后仍 200，都可以。方案不得换项目。
    assert moved.status_code in (200, 400, 403, 409, 422), moved.text

    floor = await client.get(
        f"/api/construction-drawing/{stolen_project_id}/floor-plan",
        headers=victim_headers,
    )
    assert floor.status_code == 200, floor.text
    floor_body = floor.json()
    assert floor_body["floorplan_id"] == victim_plan_id
    assert OWNER_ROOM in floor_body["svg"]
    assert INJECTED_ROOM not in floor_body["svg"]

    takeoff = await client.get(
        f"/api/takeoff/project/{stolen_project_id}",
        headers=victim_headers,
    )
    assert takeoff.status_code == 200, takeoff.text
    takeoff_body = takeoff.json()
    assert takeoff_body["floorplan_id"] == victim_plan_id
    assert takeoff_body["summary"]["total_floor_area_m2"] == OWNER_AREA
    assert takeoff_body["summary"]["total_wall_length_m"] == 4.0
    assert INJECTED_ROOM not in takeoff.text
    assert INJECTED_WALL not in [wall["name"] for wall in takeoff_body["walls"]]

    victim_rows = await _plans_on_project(victim_project_id)
    assert attacker_plan_id not in [row.id for row in victim_rows]
    assert all(INJECTED_ROOM not in (row.data or "") for row in victim_rows)
    assert [row.id for row in victim_rows] == [victim_plan_id]

    attacker_row = await _load_plan(attacker_plan_id)
    assert attacker_row.project_id == attacker_project_id
    assert attacker_row.is_active is True

    listed = await client.get(
        f"/api/floorplans/project/{victim_project_id}",
        headers=victim_headers,
    )
    assert listed.status_code == 200, listed.text
    listed_ids = [item["id"] for item in listed.json()]
    assert listed_ids == [victim_plan_id]
    assert INJECTED_ROOM not in listed.text

    elevation = await client.get(
        f"/api/construction-drawing/{stolen_project_id}/elevation",
        headers=victim_headers,
    )
    assert elevation.status_code == 200, elevation.text
    elevation_body = elevation.json()
    assert elevation_body["floorplan_id"] == victim_plan_id
    assert elevation_body["wall_name"] == OWNER_WALL

    drawings = await client.get(
        f"/api/construction-drawing/{stolen_project_id}/all",
        headers=victim_headers,
    )
    assert drawings.status_code == 200, drawings.text
    drawings_body = drawings.json()
    assert drawings_body["floorplan_id"] == victim_plan_id
    assert INJECTED_ROOM not in drawings_body["floor_plan_svg"]
    assert INJECTED_ROOM not in drawings_body["section_svg"]
    assert OWNER_ROOM in drawings_body["floor_plan_svg"]

    feed = await client.get(
        f"/api/feed/{stolen_project_id}",
        headers=victim_headers,
    )
    assert feed.status_code == 200, feed.text
    assert OWNER_ROOM in feed.text
    assert INJECTED_ROOM not in feed.text

    # 调用方不是目标项目的成员，不能自己去读被注入后的施工图。
    outsider = await client.get(
        f"/api/construction-drawing/{stolen_project_id}/floor-plan",
        headers=attacker_headers,
    )
    assert outsider.status_code == 403, outsider.text
