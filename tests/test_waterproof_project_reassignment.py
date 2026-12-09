"""Waterproof and door-window updates must not move a plan onto another customer's project.

The PATCH handlers authorize the plan's current project, then copy every JSON
attribute, including project_id. These tests fail while that copy is in place:
the caller's materials end up stored on, and listed under, a project they do not own.
A fix that writes the new project id and only then rejects the request still fails.
"""

import uuid

import pytest
from httpx import AsyncClient


def _phone() -> str:
    return f"138{uuid.uuid4().int % 10**8:08d}"


async def _register(client: AsyncClient) -> dict:
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": _phone(),
            "name": "防水归属测试用户",
            "password": "test123456",
            "role": "homeowner",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["user"]["role"] == "homeowner"
    return {"Authorization": f"Bearer {body['access_token']}"}


async def _create_project(client: AsyncClient, headers: dict, name: str) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": name, "total_area": 80.0},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _assert_still_on_source(
    client: AsyncClient,
    *,
    owner_headers: dict,
    victim_headers: dict,
    source_project_id: str,
    victim_project_id: str,
    resource_id: str,
    detail_path: str,
    list_path: str,
    marker: str,
) -> None:
    """The authorized object stays on the project that was checked.

    Reading after the write catches a handler that re-checks the row only
    after project_id has already been copied and committed.
    """
    owner_detail = await client.get(detail_path, headers=owner_headers)
    assert owner_detail.status_code == 200, owner_detail.text
    assert owner_detail.json()["id"] == resource_id
    assert owner_detail.json()["project_id"] == source_project_id

    victim_list = await client.get(list_path.format(project_id=victim_project_id), headers=victim_headers)
    assert victim_list.status_code == 200, victim_list.text
    listed = victim_list.json()
    assert all(item["id"] != resource_id for item in listed)
    assert all(marker not in (item.get("notes") or "") for item in listed)

    victim_detail = await client.get(detail_path, headers=victim_headers)
    assert victim_detail.status_code in (403, 404)


@pytest.mark.asyncio
async def test_waterproof_patch_cannot_move_plan_onto_another_owners_project(client: AsyncClient):
    """A homeowner who owns a waterproof plan cannot store it under someone else's project."""
    attacker = await _register(client)
    victim = await _register(client)
    source_project_id = await _create_project(client, attacker, "攻击者防水项目")
    victim_project_id = await _create_project(client, victim, "受害者防水项目")

    created = await client.post(
        "/api/door-window-waterproof/waterproof",
        json={
            "project_id": source_project_id,
            "room_name": "主卫",
            "room_type": "bathroom",
            "wall_height_mm": 1800,
            "floor_area": 4.0,
            "wall_area": 8.0,
            "waterproof_material": "polyurethane",
            "coating_layers": 2,
            "thickness_mm": 1.5,
            "closure_test_hours": 24,
            "notes": "owner-original-plan",
        },
        headers=attacker,
    )
    assert created.status_code == 201, created.text
    plan_id = created.json()["id"]
    assert created.json()["project_id"] == source_project_id

    marker = "attacker-supplied-waterproof-coverage"
    moved = await client.patch(
        f"/api/door-window-waterproof/waterproof/{plan_id}",
        json={
            "project_id": victim_project_id,
            "waterproof_material": "SBS",
            "floor_area": 41.5,
            "wall_area": 17.25,
            "material_quantity": 88.0,
            "notes": marker,
        },
        headers=attacker,
    )
    # Rejection is acceptable. A 2xx that still publishes the plan on the victim project is not.
    if moved.status_code < 400:
        body = moved.json()
        assert body["project_id"] == source_project_id
        assert body["project_id"] != victim_project_id

    await _assert_still_on_source(
        client,
        owner_headers=attacker,
        victim_headers=victim,
        source_project_id=source_project_id,
        victim_project_id=victim_project_id,
        resource_id=plan_id,
        detail_path=f"/api/door-window-waterproof/waterproof/{plan_id}",
        list_path="/api/door-window-waterproof/waterproof/project/{project_id}",
        marker=marker,
    )


@pytest.mark.asyncio
async def test_door_window_patch_cannot_move_spec_onto_another_owners_project(client: AsyncClient):
    """The same unchecked copy applies to door and window specs in this module."""
    attacker = await _register(client)
    victim = await _register(client)
    source_project_id = await _create_project(client, attacker, "攻击者门窗项目")
    victim_project_id = await _create_project(client, victim, "受害者门窗项目")

    created = await client.post(
        "/api/door-window-waterproof/door-windows",
        json={
            "project_id": source_project_id,
            "room_name": "客厅",
            "spec_type": "window",
            "material": "aluminum",
            "width": 1200.0,
            "height": 1500.0,
            "notes": "owner-original-window",
        },
        headers=attacker,
    )
    assert created.status_code == 201, created.text
    spec_id = created.json()["id"]
    assert created.json()["project_id"] == source_project_id

    marker = "attacker-supplied-window-spec"
    moved = await client.patch(
        f"/api/door-window-waterproof/door-windows/{spec_id}",
        json={
            "project_id": victim_project_id,
            "material": "steel",
            "width": 900.0,
            "notes": marker,
        },
        headers=attacker,
    )
    if moved.status_code < 400:
        body = moved.json()
        assert body["project_id"] == source_project_id
        assert body["project_id"] != victim_project_id

    await _assert_still_on_source(
        client,
        owner_headers=attacker,
        victim_headers=victim,
        source_project_id=source_project_id,
        victim_project_id=victim_project_id,
        resource_id=spec_id,
        detail_path=f"/api/door-window-waterproof/door-windows/{spec_id}",
        list_path="/api/door-window-waterproof/door-windows/project/{project_id}",
        marker=marker,
    )
