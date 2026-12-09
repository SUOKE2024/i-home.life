"""DELETE /api/custom-furniture/modules/{module_id} must authorize the module it removes.

A caller who is signed in, but does not own the parent design's project, must be
refused with 403, and the module row must still be present afterward. Deleting
(and committing) before the ownership check, or refusing only after the row is
gone, is a failure. The row removed must be the module whose design was
authorized: a caller who owns a different module must not be able to remove
the victim's module, and removing one module must not remove a sibling.

Reviewed and not sharing this bug (ownership is checked before any write):
design create/list/get/update/delete, parametric design, module add/list,
BOM generate/list, price, panels, and validation in app/api/custom_furniture.py.
"""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.database import async_session
from app.models.custom_furniture import FurnitureModule


def _phone() -> str:
    return f"139{uuid.uuid4().int % 100_000_000:08d}"


async def _register(client: AsyncClient, role: str = "homeowner") -> tuple[dict, str]:
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": _phone(),
            "name": "家具模块越权测试",
            "password": "test123456",
            "role": role,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["user"]["role"] == role
    headers = {"Authorization": f"Bearer {body['access_token']}"}
    return headers, body["user"]["id"]


async def _create_project(client: AsyncClient, headers: dict) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": "定制家具越权项目", "total_area": 80.0},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_design(
    client: AsyncClient, headers: dict, project_id: str, furniture_type: str
) -> str:
    resp = await client.post(
        "/api/custom-furniture/designs",
        json={
            "project_id": project_id,
            "room_name": "主卧",
            "furniture_type": furniture_type,
            "total_width": 1800.0,
            "total_height": 2400.0,
            "total_depth": 600.0,
            "panel_material": "颗粒板",
            "style": "北欧",
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _add_module(
    client: AsyncClient,
    headers: dict,
    design_id: str,
    module_type: str,
    *,
    width: float,
    height: float,
    depth: float,
    position_index: int,
) -> dict:
    resp = await client.post(
        f"/api/custom-furniture/designs/{design_id}/modules",
        json={
            "module_type": module_type,
            "position_index": position_index,
            "width": width,
            "height": height,
            "depth": depth,
            "quantity": 1,
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["design_id"] == design_id
    assert body["module_type"] == module_type
    return body


async def _load_module(module_id: str) -> FurnitureModule | None:
    """Read the row from a new session so a commit inside the request is visible."""
    async with async_session() as session:
        result = await session.execute(
            select(FurnitureModule).where(FurnitureModule.id == module_id)
        )
        return result.scalar_one_or_none()


async def _price(client: AsyncClient, headers: dict, design_id: str) -> dict:
    resp = await client.get(
        f"/api/custom-furniture/designs/{design_id}/price",
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _bom(client: AsyncClient, headers: dict, design_id: str) -> list:
    resp = await client.get(
        f"/api/custom-furniture/designs/{design_id}/bom",
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("furniture_type", ["wardrobe", "cabinet"])
async def test_stranger_cannot_delete_another_customers_module(
    client: AsyncClient, furniture_type: str
):
    """A non-owner who knows the module id must not delete it.

    The victim's door and shelf, the attacker's own module, and the victim's
    price and BOM must all still match the pre-request design. Refusal after
    the delete has been committed fails this test.
    """
    owner_headers, owner_id = await _register(client)
    attacker_headers, attacker_id = await _register(client)
    assert owner_id != attacker_id

    project_id = await _create_project(client, owner_headers)
    design_id = await _create_design(client, owner_headers, project_id, furniture_type)
    door = await _add_module(
        client,
        owner_headers,
        design_id,
        "door",
        width=500.0,
        height=2000.0,
        depth=18.0,
        position_index=0,
    )
    shelf = await _add_module(
        client,
        owner_headers,
        design_id,
        "shelf",
        width=800.0,
        height=18.0,
        depth=500.0,
        position_index=1,
    )

    bom_resp = await client.post(
        f"/api/custom-furniture/designs/{design_id}/bom",
        headers=owner_headers,
    )
    assert bom_resp.status_code == 200, bom_resp.text
    price_before = await _price(client, owner_headers, design_id)
    bom_before = await _bom(client, owner_headers, design_id)
    assert price_before["total_price"] > 0
    assert bom_before

    attacker_project = await _create_project(client, attacker_headers)
    attacker_design = await _create_design(
        client, attacker_headers, attacker_project, furniture_type
    )
    attacker_module = await _add_module(
        client,
        attacker_headers,
        attacker_design,
        "door",
        width=400.0,
        height=1800.0,
        depth=18.0,
        position_index=0,
    )

    # The in-process client re-raises server errors. A delete that already
    # committed must still fail this test when that error surfaces.
    status_code = None
    server_error: Exception | None = None
    try:
        deleted = await client.delete(
            f"/api/custom-furniture/modules/{door['id']}",
            headers=attacker_headers,
        )
        status_code = deleted.status_code
    except Exception as exc:
        server_error = exc

    door_row = await _load_module(door["id"])
    shelf_row = await _load_module(shelf["id"])
    attacker_row = await _load_module(attacker_module["id"])
    assert door_row is not None, (
        f"{furniture_type} module {door['id']} was removed by user {attacker_id}; "
        f"status={status_code}; error={server_error!r}"
    )
    assert door_row.design_id == design_id
    assert door_row.module_type == "door"
    assert shelf_row is not None and shelf_row.design_id == design_id
    assert attacker_row is not None and attacker_row.design_id == attacker_design
    assert server_error is None
    assert status_code == 403

    listed = await client.get(
        f"/api/custom-furniture/designs/{design_id}/modules",
        headers=owner_headers,
    )
    assert listed.status_code == 200, listed.text
    listed_ids = {row["id"] for row in listed.json()}
    assert door["id"] in listed_ids
    assert shelf["id"] in listed_ids

    assert await _price(client, owner_headers, design_id) == price_before
    assert await _bom(client, owner_headers, design_id) == bom_before


@pytest.mark.asyncio
async def test_owner_delete_removes_only_the_named_module(client: AsyncClient):
    """The owner may delete the module id in the URL, and only that module."""
    headers, _owner_id = await _register(client)
    project_id = await _create_project(client, headers)
    design_id = await _create_design(client, headers, project_id, "wardrobe")
    door = await _add_module(
        client,
        headers,
        design_id,
        "door",
        width=500.0,
        height=2000.0,
        depth=18.0,
        position_index=0,
    )
    shelf = await _add_module(
        client,
        headers,
        design_id,
        "shelf",
        width=800.0,
        height=18.0,
        depth=500.0,
        position_index=1,
    )

    deleted = await client.delete(
        f"/api/custom-furniture/modules/{door['id']}",
        headers=headers,
    )
    assert deleted.status_code == 204
    assert await _load_module(door["id"]) is None
    shelf_row = await _load_module(shelf["id"])
    assert shelf_row is not None
    assert shelf_row.id == shelf["id"]
    assert shelf_row.design_id == design_id
    assert shelf_row.module_type == "shelf"


@pytest.mark.asyncio
async def test_unauthenticated_delete_does_not_remove_module(client: AsyncClient):
    headers, _owner_id = await _register(client)
    project_id = await _create_project(client, headers)
    design_id = await _create_design(client, headers, project_id, "cabinet")
    door = await _add_module(
        client,
        headers,
        design_id,
        "door",
        width=500.0,
        height=2000.0,
        depth=18.0,
        position_index=0,
    )

    deleted = await client.delete(f"/api/custom-furniture/modules/{door['id']}")
    assert deleted.status_code == 401
    row = await _load_module(door["id"])
    assert row is not None and row.design_id == design_id


@pytest.mark.asyncio
async def test_missing_module_delete_is_not_found(client: AsyncClient):
    headers, _owner_id = await _register(client)
    missing_id = str(uuid.uuid4())
    deleted = await client.delete(
        f"/api/custom-furniture/modules/{missing_id}",
        headers=headers,
    )
    assert deleted.status_code == 404
    assert await _load_module(missing_id) is None
