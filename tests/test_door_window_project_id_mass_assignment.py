"""门窗/防水 PATCH 不得把记录改挂到调用方无权写入的项目。

漏洞在时这些用例失败：更新接口收原始 JSON，并在按当前 project_id 鉴权之后
把 body 里的 project_id 写进同一条记录。修复后应通过：记录仍挂在已授权的项目上，
受害项目的清单里看不到攻击者写入的尺寸、材料或开启方式。

未覆盖、且不共享该写入路径的操作：创建（先校验 body 中的 project_id 再插入）、
列表/详情（只读）、推荐与面积/规范计算（不落库）、删除（无 body）。
"""
import uuid

import pytest
from httpx import AsyncClient


def _phone() -> str:
    return f"138{uuid.uuid4().int % 100_000_000:08d}"


async def _register(client: AsyncClient, name: str) -> dict:
    resp = await client.post(
        "/api/auth/register",
        json={"phone": _phone(), "name": name, "password": "test123456"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["user"]["role"] == "homeowner"
    return {"Authorization": f"Bearer {body['access_token']}"}


async def _create_project(client: AsyncClient, headers: dict, name: str) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": name, "total_area": 88.0},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_door_window(client: AsyncClient, headers: dict, project_id: str) -> str:
    resp = await client.post(
        "/api/door-window-waterproof/door-windows",
        json={
            "project_id": project_id,
            "room_name": "客厅",
            "location": "南向",
            "spec_type": "window",
            "material": "aluminum",
            "width": 1200.0,
            "height": 1500.0,
            "opening_direction": "inward",
            "glass_type": "double",
            "price": 1800.0,
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_waterproof(client: AsyncClient, headers: dict, project_id: str) -> str:
    resp = await client.post(
        "/api/door-window-waterproof/waterproof",
        json={
            "project_id": project_id,
            "room_name": "卫生间",
            "room_type": "bathroom",
            "wall_height_mm": 1800,
            "floor_area": 4.0,
            "wall_area": 8.0,
            "waterproof_material": "polyurethane",
            "notes": "owner-plan",
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _ids(rows: list[dict]) -> set[str]:
    return {row["id"] for row in rows}


async def _stored_door_window(client: AsyncClient, headers: dict, project_id: str, spec_id: str) -> dict:
    listed = await client.get(
        f"/api/door-window-waterproof/door-windows/project/{project_id}",
        headers=headers,
    )
    assert listed.status_code == 200, listed.text
    matches = [row for row in listed.json() if row["id"] == spec_id]
    assert matches, "authorized project no longer contains the spec that was updated"
    detail = await client.get(
        f"/api/door-window-waterproof/door-windows/{spec_id}",
        headers=headers,
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["project_id"] == project_id
    assert detail.json()["id"] == spec_id
    return detail.json()


async def _stored_waterproof(client: AsyncClient, headers: dict, project_id: str, plan_id: str) -> dict:
    listed = await client.get(
        f"/api/door-window-waterproof/waterproof/project/{project_id}",
        headers=headers,
    )
    assert listed.status_code == 200, listed.text
    matches = [row for row in listed.json() if row["id"] == plan_id]
    assert matches, "authorized project no longer contains the plan that was updated"
    detail = await client.get(
        f"/api/door-window-waterproof/waterproof/{plan_id}",
        headers=headers,
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["project_id"] == project_id
    assert detail.json()["id"] == plan_id
    return detail.json()


@pytest.mark.asyncio
async def test_owner_can_update_door_window_fields_on_authorized_project(client: AsyncClient):
    """同一项目上的规格字段更新仍然成功，且 project_id 不变。"""
    owner = await _register(client, "业主")
    project_id = await _create_project(client, owner, "业主项目")
    spec_id = await _create_door_window(client, owner, project_id)

    resp = await client.patch(
        f"/api/door-window-waterproof/door-windows/{spec_id}",
        json={"width": 1600.0, "material": "wood_composite", "opening_direction": "outward"},
        headers=owner,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["id"] == spec_id
    assert body["project_id"] == project_id
    assert body["width"] == 1600.0
    assert body["material"] == "wood_composite"
    assert body["opening_direction"] == "outward"

    stored = await _stored_door_window(client, owner, project_id, spec_id)
    assert stored["width"] == 1600.0
    assert stored["material"] == "wood_composite"


@pytest.mark.asyncio
async def test_patch_door_window_cannot_move_onto_another_customers_project(client: AsyncClient):
    """持有自己选型的普通用户不能把 project_id 改成他人项目。

    鉴权发生在更新之前，且针对的是记录当前所属项目。断言看的是提交之后的
    持久化结果：即便响应被拒绝，受害项目清单里也不能出现这条选型，尺寸、
    材料和开启方式也不能写到对方项目上。
    """
    victim = await _register(client, "受害业主")
    victim_project = await _create_project(client, victim, "受害项目")
    victim_spec = await _create_door_window(client, victim, victim_project)

    attacker = await _register(client, "攻击者")
    attacker_project = await _create_project(client, attacker, "攻击者项目")
    spec_id = await _create_door_window(client, attacker, attacker_project)

    resp = await client.patch(
        f"/api/door-window-waterproof/door-windows/{spec_id}",
        json={
            "project_id": victim_project,
            "room_name": "攻击者写入的房间",
            "material": "steel",
            "width": 3333.0,
            "height": 2444.0,
            "opening_direction": "folding",
            "notes": "attacker-door-window",
        },
        headers=attacker,
    )

    victim_list = await client.get(
        f"/api/door-window-waterproof/door-windows/project/{victim_project}",
        headers=victim,
    )
    assert victim_list.status_code == 200, victim_list.text
    victim_rows = victim_list.json()
    assert spec_id not in _ids(victim_rows)
    assert victim_spec in _ids(victim_rows)
    assert all(row.get("notes") != "attacker-door-window" for row in victim_rows)
    assert all(row.get("width") != 3333.0 for row in victim_rows)
    assert all(row.get("material") != "steel" for row in victim_rows)
    assert all(row.get("opening_direction") != "folding" for row in victim_rows)

    victim_detail = await client.get(
        f"/api/door-window-waterproof/door-windows/{spec_id}",
        headers=victim,
    )
    assert victim_detail.status_code == 403

    stored = await _stored_door_window(client, attacker, attacker_project, spec_id)
    assert stored["project_id"] == attacker_project
    if resp.status_code < 400:
        assert resp.json()["id"] == spec_id
        assert resp.json()["project_id"] == attacker_project


@pytest.mark.asyncio
async def test_patch_waterproof_cannot_move_onto_another_customers_project(client: AsyncClient):
    """防水方案更新与门窗选型共用同一套未校验字段拷贝，同样不能改挂项目。"""
    victim = await _register(client, "受害业主防水")
    victim_project = await _create_project(client, victim, "受害防水项目")
    victim_plan = await _create_waterproof(client, victim, victim_project)

    attacker = await _register(client, "攻击者防水")
    attacker_project = await _create_project(client, attacker, "攻击者防水项目")
    plan_id = await _create_waterproof(client, attacker, attacker_project)

    resp = await client.patch(
        f"/api/door-window-waterproof/waterproof/{plan_id}",
        json={
            "project_id": victim_project,
            "room_name": "攻击者防水间",
            "waterproof_material": "SBS",
            "floor_area": 77.0,
            "wall_height_mm": 900,
            "notes": "attacker-waterproof",
            "status": "completed",
        },
        headers=attacker,
    )

    victim_list = await client.get(
        f"/api/door-window-waterproof/waterproof/project/{victim_project}",
        headers=victim,
    )
    assert victim_list.status_code == 200, victim_list.text
    victim_rows = victim_list.json()
    assert plan_id not in _ids(victim_rows)
    assert victim_plan in _ids(victim_rows)
    assert all(row.get("notes") != "attacker-waterproof" for row in victim_rows)
    assert all(row.get("floor_area") != 77.0 for row in victim_rows)
    assert all(row.get("waterproof_material") != "SBS" for row in victim_rows)

    victim_detail = await client.get(
        f"/api/door-window-waterproof/waterproof/{plan_id}",
        headers=victim,
    )
    assert victim_detail.status_code == 403

    stored = await _stored_waterproof(client, attacker, attacker_project, plan_id)
    assert stored["project_id"] == attacker_project
    if resp.status_code < 400:
        assert resp.json()["id"] == plan_id
        assert resp.json()["project_id"] == attacker_project


@pytest.mark.asyncio
async def test_patch_door_window_project_id_only_does_not_reassign(client: AsyncClient):
    """只提交 project_id、不改规格字段时，记录也不能离开已授权的项目。"""
    victim = await _register(client, "受害业主仅项目")
    victim_project = await _create_project(client, victim, "受害项目仅编号")

    attacker = await _register(client, "攻击者仅项目")
    attacker_project = await _create_project(client, attacker, "攻击者项目仅编号")
    spec_id = await _create_door_window(client, attacker, attacker_project)

    resp = await client.patch(
        f"/api/door-window-waterproof/door-windows/{spec_id}",
        json={"project_id": victim_project},
        headers=attacker,
    )

    victim_list = await client.get(
        f"/api/door-window-waterproof/door-windows/project/{victim_project}",
        headers=victim,
    )
    assert victim_list.status_code == 200, victim_list.text
    assert spec_id not in _ids(victim_list.json())

    stored = await _stored_door_window(client, attacker, attacker_project, spec_id)
    assert stored["project_id"] == attacker_project
    assert stored["material"] == "aluminum"
    assert stored["width"] == 1200.0
    if resp.status_code < 400:
        assert resp.json()["project_id"] == attacker_project
