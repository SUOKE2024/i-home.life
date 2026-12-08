"""Adopt an energy-saving tip only when the caller may access that tip's project.

PATCH /api/energy/tips/{tip_id}/apply must leave the row unchanged when the
caller is not the project owner (or an admin). The status write and the
ownership decision have to be about the same tip: a later load of some other
tip must not be what gets marked applied.

delete_tip is not covered here. It loads the tip, checks the scheme's project,
and only then calls the service that deletes the row.
"""
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.database import async_session
from app.models.energy_monitor import EnergySavingTip


def _phone() -> str:
    return "13" + str(uuid.uuid4().int)[:9]


async def _auth_headers(client: AsyncClient, name: str) -> dict:
    resp = await client.post(
        "/api/auth/register",
        json={"phone": _phone(), "name": name, "password": "test123456", "role": "homeowner"},
    )
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _create_project(client: AsyncClient, headers: dict) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": "能耗归属项目", "total_area": 100.0},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_scheme(client: AsyncClient, headers: dict, project_id: str) -> str:
    resp = await client.post(
        "/api/smart-home/schemes",
        json={"project_id": project_id, "room_name": "全屋", "room_type": "living_room"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_tip(client: AsyncClient, headers: dict, scheme_id: str, suggestion: str) -> dict:
    resp = await client.post(
        "/api/energy/tips",
        json={
            "scheme_id": scheme_id,
            "tip_type": "device_replacement",
            "device_type": "light",
            "device_name": "客厅灯",
            "suggestion": suggestion,
            "priority": "medium",
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "active"
    return body


async def _stored_status(tip_id: str) -> str:
    """Read the tip from a new session so a committed write is visible."""
    async with async_session() as session:
        result = await session.execute(select(EnergySavingTip).where(EnergySavingTip.id == tip_id))
        tip = result.scalar_one()
        return tip.status


def _retarget_later_tip_loads(victim_tip_id: str):
    """Point every full tip SELECT after the first one at ``victim_tip_id``.

    The first SELECT is the row the handler can authorize. A refresh of that
    same instance (``is_column_load``) is left alone. A later full SELECT is
    the second lookup: if the handler then marks that result applied, it
    writes the other household's tip.
    """
    state = {"full_selects": 0}

    def _on_execute(orm_execute_state):
        if not orm_execute_state.is_select:
            return
        if orm_execute_state.is_column_load or orm_execute_state.is_relationship_load:
            return
        statement = orm_execute_state.statement
        descriptions = getattr(statement, "column_descriptions", None)
        if not descriptions:
            return
        if not any(item.get("entity") is EnergySavingTip for item in descriptions):
            return
        state["full_selects"] += 1
        if state["full_selects"] < 2:
            return
        orm_execute_state.statement = select(EnergySavingTip).where(EnergySavingTip.id == victim_tip_id)

    def _listener(orm_execute_state):
        _on_execute(orm_execute_state)
        _listener.full_selects = state["full_selects"]

    _listener.full_selects = 0
    event.listen(Session, "do_orm_execute", _listener)
    return _listener


@pytest.mark.asyncio
async def test_non_owner_apply_does_not_persist_adopted_status(client: AsyncClient):
    """A stranger's adopt call is forbidden and the owner's tip stays active."""
    owner = await _auth_headers(client, "业主")
    stranger = await _auth_headers(client, "其他住户")
    project_id = await _create_project(client, owner)
    scheme_id = await _create_scheme(client, owner, project_id)
    tip = await _create_tip(client, owner, scheme_id, "业主的节能建议")

    stranger_project = await _create_project(client, stranger)
    stranger_scheme = await _create_scheme(client, stranger, stranger_project)
    stranger_tip = await _create_tip(client, stranger, stranger_scheme, "其他住户自己的建议")

    resp = await client.patch(f"/api/energy/tips/{tip['id']}/apply", headers=stranger)
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "无权访问此项目"

    assert await _stored_status(tip["id"]) == "active"
    assert await _stored_status(stranger_tip["id"]) == "active"

    listed = await client.get(f"/api/energy/tips/{scheme_id}", headers=owner)
    assert listed.status_code == 200, listed.text
    saved = next(item for item in listed.json() if item["id"] == tip["id"])
    assert saved["status"] == "active"


@pytest.mark.asyncio
async def test_owner_apply_persists_only_that_tip(client: AsyncClient):
    """The owner adopting one tip must not mark another household's tip applied."""
    owner = await _auth_headers(client, "业主")
    other = await _auth_headers(client, "另一业主")
    scheme_id = await _create_scheme(client, owner, await _create_project(client, owner))
    other_scheme = await _create_scheme(client, other, await _create_project(client, other))
    tip = await _create_tip(client, owner, scheme_id, "业主要采纳的建议")
    other_tip = await _create_tip(client, other, other_scheme, "另一户的建议")

    resp = await client.patch(f"/api/energy/tips/{tip['id']}/apply", headers=owner)
    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == tip["id"]
    assert resp.json()["status"] == "applied"
    assert await _stored_status(tip["id"]) == "applied"
    assert await _stored_status(other_tip["id"]) == "active"


@pytest.mark.asyncio
async def test_second_lookup_cannot_apply_a_different_tip(client: AsyncClient):
    """Authorizing tip A and then loading a tip again must not apply tip B.

    The listener retargets only a full SELECT of EnergySavingTip after the
    first one. Updating the instance loaded for the ownership check leaves
    the other household's row active. Loading again and updating that result
    marks the other household's tip applied, and this test fails.
    """
    owner = await _auth_headers(client, "业主")
    victim = await _auth_headers(client, "受害住户")
    scheme_id = await _create_scheme(client, owner, await _create_project(client, owner))
    victim_scheme = await _create_scheme(client, victim, await _create_project(client, victim))
    tip = await _create_tip(client, owner, scheme_id, "已授权的建议")
    victim_tip = await _create_tip(client, victim, victim_scheme, "另一户的建议")

    listener = _retarget_later_tip_loads(victim_tip["id"])
    try:
        resp = await client.patch(f"/api/energy/tips/{tip['id']}/apply", headers=owner)
    finally:
        event.remove(Session, "do_orm_execute", listener)
    assert getattr(listener, "full_selects", None) == 1

    assert resp.status_code == 200, resp.text
    assert resp.json()["id"] == tip["id"]
    assert resp.json()["status"] == "applied"
    assert await _stored_status(tip["id"]) == "applied"
    assert await _stored_status(victim_tip["id"]) == "active"
