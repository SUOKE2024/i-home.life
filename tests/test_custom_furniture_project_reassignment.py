"""定制家具设计更新不得把记录挪到他人项目。

PATCH /api/custom-furniture/designs/{id} 目前在确认调用者拥有设计当前项目之后，
把原始 JSON 里每一个同名属性写进同一行，包括 project_id、id 和时间戳。
这些测试约束修复后的行为：未获目标项目所有权时，设计、报价和材料不得出现在
该项目下；身份列与创建时间不得被请求体改写。漏洞仍在时，跨项目那条用例失败。
"""
import uuid

import pytest
from httpx import AsyncClient

PLANTED_NOTES = "planted-quote-not-created-by-project-owner"
PLANTED_PRICE = 88000.0
PLANTED_MATERIAL = "实木"


async def _register(client: AsyncClient, phone: str) -> dict:
    resp = await client.post(
        "/api/auth/register",
        json={"phone": phone, "name": "家具归属测试用户", "password": "test123456"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["user"]["role"] != "admin"
    return {"Authorization": f"Bearer {body['access_token']}"}


async def _create_project(client: AsyncClient, headers: dict, name: str) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": name, "total_area": 80.0},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_design(client: AsyncClient, headers: dict, project_id: str) -> dict:
    resp = await client.post(
        "/api/custom-furniture/designs",
        json={
            "project_id": project_id,
            "room_name": "主卧",
            "furniture_type": "wardrobe",
            "total_width": 1800.0,
            "total_height": 2400.0,
            "total_depth": 600.0,
            "panel_material": "颗粒板",
            "color": "白色",
            "notes": "owner-original",
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _phone() -> str:
    return f"139{str(uuid.uuid4().int)[:8]}"


@pytest.mark.asyncio
async def test_patch_cannot_plant_design_on_another_customers_project(client: AsyncClient):
    """拥有自己设计的普通用户不能把该设计的项目、价格和材料写进他人项目。

    授权发生在写入之前，且只覆盖设计当前所属项目。修复若只是在 setattr 之前
    再次读取同一设计并复核其当前项目，请求体里的 project_id 仍会落到别人的项目上，
    本测试仍然失败。无论接口返回什么状态码，提交后的归属以随后的读取为准。
    """
    attacker = await _register(client, _phone())
    victim = await _register(client, _phone())
    attacker_project = await _create_project(client, attacker, "攻击者自有项目")
    victim_project = await _create_project(client, victim, "受害客户项目")
    design = await _create_design(client, attacker, attacker_project)
    design_id = design["id"]
    assert design["project_id"] == attacker_project

    parametric = await client.post(
        f"/api/custom-furniture/designs/{design_id}/parametric",
        headers=attacker,
    )
    assert parametric.status_code == 200, parametric.text
    bom = await client.post(
        f"/api/custom-furniture/designs/{design_id}/bom",
        headers=attacker,
    )
    assert bom.status_code == 200, bom.text
    assert len(bom.json()) >= 1

    patch = await client.patch(
        f"/api/custom-furniture/designs/{design_id}",
        json={
            "project_id": victim_project,
            "panel_material": PLANTED_MATERIAL,
            "total_price": PLANTED_PRICE,
            "notes": PLANTED_NOTES,
            "room_name": "被植入的客厅",
            "color": "植入色",
        },
        headers=attacker,
    )
    victim_list = await client.get(
        f"/api/custom-furniture/designs/project/{victim_project}",
        headers=victim,
    )
    assert victim_list.status_code == 200, victim_list.text
    planted = [item for item in victim_list.json() if item["id"] == design_id]
    assert planted == [], [
        (item.get("panel_material"), item.get("total_price"), item.get("notes"), item.get("project_id"))
        for item in planted
    ]
    assert all(item.get("notes") != PLANTED_NOTES for item in victim_list.json())
    assert all(item.get("total_price") != PLANTED_PRICE for item in victim_list.json())
    if patch.status_code == 200:
        echoed = patch.json()
        assert echoed["id"] == design_id
        assert echoed["project_id"] == attacker_project

    for path in (
        f"/api/custom-furniture/designs/{design_id}",
        f"/api/custom-furniture/designs/{design_id}/price",
        f"/api/custom-furniture/designs/{design_id}/bom",
        f"/api/custom-furniture/designs/{design_id}/panels",
    ):
        victim_read = await client.get(path, headers=victim)
        assert victim_read.status_code in (403, 404), (path, victim_read.status_code, victim_read.text)

    owner_read = await client.get(
        f"/api/custom-furniture/designs/{design_id}",
        headers=attacker,
    )
    assert owner_read.status_code == 200, owner_read.text
    kept = owner_read.json()
    assert kept["id"] == design_id
    assert kept["project_id"] == attacker_project

    owner_list = await client.get(
        f"/api/custom-furniture/designs/project/{attacker_project}",
        headers=attacker,
    )
    assert owner_list.status_code == 200, owner_list.text
    assert any(item["id"] == design_id for item in owner_list.json())

    owner_bom = await client.get(
        f"/api/custom-furniture/designs/{design_id}/bom",
        headers=attacker,
    )
    assert owner_bom.status_code == 200, owner_bom.text
    assert len(owner_bom.json()) >= 1


@pytest.mark.asyncio
async def test_patch_cannot_rewrite_design_id_or_created_at(client: AsyncClient):
    """同一写入循环不得改设计主键。创建时间保持服务端原值。"""
    owner = await _register(client, _phone())
    project_id = await _create_project(client, owner, "身份列项目")
    design = await _create_design(client, owner, project_id)
    design_id = design["id"]
    created_at = design["created_at"]
    replacement_id = str(uuid.uuid4())

    patch = await client.patch(
        f"/api/custom-furniture/designs/{design_id}",
        json={"id": replacement_id, "room_name": "仍属于原设计"},
        headers=owner,
    )
    assert patch.status_code in (200, 400, 422), patch.text
    if patch.status_code == 200:
        assert patch.json()["id"] == design_id

    current = await client.get(
        f"/api/custom-furniture/designs/{design_id}",
        headers=owner,
    )
    assert current.status_code == 200, current.text
    body = current.json()
    assert body["id"] == design_id
    assert body["project_id"] == project_id
    assert body["created_at"] == created_at
    assert body["room_name"] in ("主卧", "仍属于原设计")

    replaced = await client.get(
        f"/api/custom-furniture/designs/{replacement_id}",
        headers=owner,
    )
    assert replaced.status_code == 404


@pytest.mark.asyncio
async def test_patch_cannot_apply_client_timestamps(client: AsyncClient):
    """请求体里的创建时间与更新时间不得写入设计，也不得让更新在落库时失败。"""
    owner = await _register(client, _phone())
    project_id = await _create_project(client, owner, "时间戳项目")
    design = await _create_design(client, owner, project_id)
    design_id = design["id"]
    created_at = design["created_at"]

    try:
        patch = await client.patch(
            f"/api/custom-furniture/designs/{design_id}",
            json={
                "created_at": "1999-01-01T00:00:00+00:00",
                "updated_at": "1999-01-01T00:00:00+00:00",
                "room_name": "时间不被客户端改写",
            },
            headers=owner,
        )
    except Exception as exc:
        pytest.fail(f"client timestamps were copied onto the design write: {type(exc).__name__}")

    assert patch.status_code in (200, 400, 422), patch.text
    current = await client.get(
        f"/api/custom-furniture/designs/{design_id}",
        headers=owner,
    )
    assert current.status_code == 200, current.text
    body = current.json()
    assert body["id"] == design_id
    assert body["project_id"] == project_id
    assert body["created_at"] == created_at
    assert not str(body["created_at"]).startswith("1999-01-01")
    assert not str(body["updated_at"]).startswith("1999-01-01")
    if patch.status_code == 200:
        assert not str(patch.json()["created_at"]).startswith("1999-01-01")
        assert not str(patch.json()["updated_at"]).startswith("1999-01-01")


@pytest.mark.asyncio
async def test_owner_can_still_edit_design_fields_on_own_project(client: AsyncClient):
    """拒绝越权改项目时，业主对自己项目上的可编辑字段仍然可以更新。"""
    owner = await _register(client, _phone())
    project_id = await _create_project(client, owner, "正常编辑项目")
    design = await _create_design(client, owner, project_id)
    design_id = design["id"]

    patch = await client.patch(
        f"/api/custom-furniture/designs/{design_id}",
        json={
            "room_name": "次卧",
            "panel_material": "多层板",
            "notes": "owner-edit",
            "total_price": 1200.0,
            "color": "橡木",
        },
        headers=owner,
    )
    assert patch.status_code == 200, patch.text
    body = patch.json()
    assert body["id"] == design_id
    assert body["project_id"] == project_id
    assert body["room_name"] == "次卧"
    assert body["panel_material"] == "多层板"
    assert body["notes"] == "owner-edit"
    assert body["total_price"] == 1200.0
    assert body["color"] == "橡木"

    listed = await client.get(
        f"/api/custom-furniture/designs/project/{project_id}",
        headers=owner,
    )
    assert listed.status_code == 200, listed.text
    match = next(item for item in listed.json() if item["id"] == design_id)
    assert match["room_name"] == "次卧"
    assert match["total_price"] == 1200.0
