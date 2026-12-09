"""Authorization for soft-furnishing item status changes.

The status handler must not persist a new status unless the caller is allowed
to change that same item. A refusal after the write, or a second lookup that
resolves a different row, still leaves the wrong procurement state stored.

These tests fail while that behavior is present.
"""
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from app.api import soft_furnishing as soft_api
from app.database import async_session
from app.models.soft_furnishing import SoftFurnishingItem


def _phone() -> str:
    return f"139{uuid.uuid4().int % 10**8:08d}"


async def _register(client: AsyncClient) -> dict:
    resp = await client.post(
        "/api/auth/register",
        json={"phone": _phone(), "name": "软装越权测试", "password": "test123456"},
    )
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _create_project(client: AsyncClient, headers: dict) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": "软装越权项目", "total_area": 80.0},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_item(client: AsyncClient, headers: dict) -> tuple[str, str]:
    project_id = await _create_project(client, headers)
    scheme_resp = await client.post(
        "/api/soft-furnishing/schemes",
        json={
            "project_id": project_id,
            "room_name": "客厅",
            "style": "现代",
            "budget_total": 20000.0,
        },
        headers=headers,
    )
    assert scheme_resp.status_code == 201, scheme_resp.text
    scheme_id = scheme_resp.json()["id"]
    item_resp = await client.post(
        f"/api/soft-furnishing/schemes/{scheme_id}/items",
        json={"item_type": "sofa", "name": "布艺沙发", "price": 4280.0, "quantity": 1},
        headers=headers,
    )
    assert item_resp.status_code == 201, item_resp.text
    assert item_resp.json()["status"] == "planned"
    return scheme_id, item_resp.json()["id"]


async def _stored_status(item_id: str) -> str | None:
    async with async_session() as session:
        result = await session.execute(
            select(SoftFurnishingItem.status).where(SoftFurnishingItem.id == item_id)
        )
        return result.scalar_one_or_none()


async def _item_exists(item_id: str) -> bool:
    async with async_session() as session:
        result = await session.execute(
            select(SoftFurnishingItem.id).where(SoftFurnishingItem.id == item_id)
        )
        return result.scalar_one_or_none() is not None


async def _point_at_missing_scheme(table: str, row_id: str) -> None:
    """Move a child row onto a scheme id that does not exist.

    The table name is a fixed allow-list, not request input.
    """
    if table not in {"soft_furnishing_items", "storage_systems"}:
        raise AssertionError(table)
    async with async_session() as session:
        await session.execute(text("PRAGMA foreign_keys=OFF"))
        await session.execute(
            text(f"UPDATE {table} SET scheme_id = :scheme_id WHERE id = :row_id"),
            {"scheme_id": str(uuid.uuid4()), "row_id": row_id},
        )
        await session.commit()


def _select_binds(statement, value: str) -> bool:
    if not isinstance(statement, Select):
        return False
    try:
        compiled = statement.compile()
    except Exception:
        return False
    if "soft_furnishing_items" not in str(compiled).lower():
        return False
    found: list[object] = []
    for param in compiled.params.values():
        if isinstance(param, (list, tuple, set)):
            found.extend(param)
        else:
            found.append(param)
    return value in found


async def _patch_status(client: AsyncClient, item_id: str, status: str, headers: dict):
    return await client.patch(
        f"/api/soft-furnishing/items/{item_id}/status",
        json={"status": status},
        headers=headers,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("new_status", ["purchased", "delivered", "installed"])
async def test_stranger_cannot_persist_item_status(
    client: AsyncClient, auth_headers: dict, new_status: str
):
    """A signed-in non-owner who knows the item id must not change its status.

    The refusal has to win even when the handler has already written the row:
    after the response, a new session must still see the original status.
    """
    _scheme_id, item_id = await _create_item(client, auth_headers)
    stranger = await _register(client)

    resp = await _patch_status(client, item_id, new_status, stranger)

    assert resp.status_code in (403, 404), resp.text
    assert await _stored_status(item_id) == "planned"


@pytest.mark.asyncio
async def test_missing_scheme_status_patch_does_not_persist(
    client: AsyncClient, auth_headers: dict
):
    """A missing parent scheme is not a reason to skip ownership and keep the write."""
    _scheme_id, item_id = await _create_item(client, auth_headers)
    await _point_at_missing_scheme("soft_furnishing_items", item_id)
    stranger = await _register(client)

    resp = await _patch_status(client, item_id, "installed", stranger)

    assert resp.status_code in (403, 404), resp.text
    assert await _stored_status(item_id) == "planned"


@pytest.mark.asyncio
async def test_status_write_is_the_authorized_item(
    client: AsyncClient, auth_headers: dict, monkeypatch: pytest.MonkeyPatch
):
    """The row that is updated must be the row whose project was authorized.

    A second lookup of the same item id, between the check and the write, must
    not be able to aim the status change at another customer's item. The check
    also has to happen before the status commit.
    """
    _scheme_a, item_a = await _create_item(client, auth_headers)
    victim = await _register(client)
    _scheme_b, item_b = await _create_item(client, victim)

    events: list[str] = []
    lookups = {"by_id": 0}
    real_execute = AsyncSession.execute
    real_commit = AsyncSession.commit
    real_verify = soft_api.verify_project_access

    async def execute(self, statement, *args, **kwargs):
        if _select_binds(statement, item_a):
            lookups["by_id"] += 1
            if lookups["by_id"] >= 2:
                statement = select(SoftFurnishingItem).where(SoftFurnishingItem.id == item_b)
        return await real_execute(self, statement, *args, **kwargs)

    async def commit(self, *args, **kwargs):
        events.append("commit")
        return await real_commit(self, *args, **kwargs)

    async def verify_project_access(*args, **kwargs):
        events.append("verify")
        return await real_verify(*args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", execute)
    monkeypatch.setattr(AsyncSession, "commit", commit)
    monkeypatch.setattr(soft_api, "verify_project_access", verify_project_access)

    resp = await _patch_status(client, item_a, "installed", auth_headers)

    assert resp.status_code == 200, resp.text
    assert "verify" in events and "commit" in events, events
    assert events.index("verify") < events.index("commit"), events
    assert await _stored_status(item_a) == "installed"
    assert await _stored_status(item_b) == "planned"


@pytest.mark.asyncio
async def test_owner_status_patch_persists(client: AsyncClient, auth_headers: dict):
    """The project owner can still move their own item along the procurement states."""
    scheme_id, item_id = await _create_item(client, auth_headers)

    resp = await _patch_status(client, item_id, "purchased", auth_headers)

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "purchased"
    assert await _stored_status(item_id) == "purchased"
    listed = await client.get(
        f"/api/soft-furnishing/schemes/{scheme_id}/items",
        headers=auth_headers,
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()[0]["status"] == "purchased"


@pytest.mark.asyncio
async def test_stranger_cannot_delete_item_when_scheme_missing(
    client: AsyncClient, auth_headers: dict
):
    """delete_item skips the ownership check when the scheme row is gone, then deletes."""
    _scheme_id, item_id = await _create_item(client, auth_headers)
    await _point_at_missing_scheme("soft_furnishing_items", item_id)
    stranger = await _register(client)

    resp = await client.delete(
        f"/api/soft-furnishing/items/{item_id}",
        headers=stranger,
    )

    assert resp.status_code in (403, 404), resp.text
    assert await _item_exists(item_id)


@pytest.mark.asyncio
async def test_stranger_cannot_read_storage_when_scheme_missing(
    client: AsyncClient, auth_headers: dict
):
    """storage capacity uses the same missing-scheme skip as the status handler."""
    project_id = await _create_project(client, auth_headers)
    scheme_resp = await client.post(
        "/api/soft-furnishing/schemes",
        json={
            "project_id": project_id,
            "room_name": "卧室",
            "style": "日式",
            "budget_total": 10000.0,
        },
        headers=auth_headers,
    )
    assert scheme_resp.status_code == 201, scheme_resp.text
    scheme_id = scheme_resp.json()["id"]
    storage_resp = await client.post(
        f"/api/soft-furnishing/schemes/{scheme_id}/storage",
        json={
            "room_name": "卧室",
            "storage_type": "衣柜",
            "total_capacity_l": 320.0,
            "compartment_count": 4,
        },
        headers=auth_headers,
    )
    assert storage_resp.status_code == 201, storage_resp.text
    storage_id = storage_resp.json()["id"]
    await _point_at_missing_scheme("storage_systems", storage_id)
    stranger = await _register(client)

    resp = await client.get(
        f"/api/soft-furnishing/storage/{storage_id}/capacity",
        headers=stranger,
    )

    assert resp.status_code in (403, 404), resp.text
