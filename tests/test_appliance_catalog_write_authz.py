"""Global appliance catalog writes must be limited to admin and supplier.

Any other signed-in role can today insert, rewrite, and delete categories and
products that search and detail return to every signed-in user. These tests
expect that path to be refused with no catalog change. They fail until writes
are limited to administrator or supplier, while search and detail stay open
to signed-in users.

Left untested on purpose: project-scoped point, load-calc, embedding-plan, and
room-recommend routes (they call verify_project_access) and POST /cabinet-match
(a signed-in size check, not a catalog write).
"""
import uuid

import pytest
from httpx import AsyncClient

_PASSWORD = "test123456"
_ORIGINAL_CATEGORY = "可信品类"
_ORIGINAL_CODE = "trusted-cat"
_ORIGINAL_NAME = "可信空调"
_ORIGINAL_BRAND = "TrustedBrand"
_ORIGINAL_PRICE = 3299.0
_ORIGINAL_LABEL = "一级"


def _marker(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:10]}"


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client: AsyncClient, role: str) -> dict:
    phone = f"138{uuid.uuid4().int % 10**8:08d}"
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": phone,
            "name": f"catalog-{role}",
            "password": _PASSWORD,
            "role": role,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["user"]["role"] == role
    return {"headers": _headers(body["access_token"]), "user_id": body["user"]["id"]}


async def _admin_headers() -> dict:
    from app.auth.paseto_handler import create_token
    from app.database import async_session
    from app.models.user import User

    user_id = str(uuid.uuid4())
    async with async_session() as db:
        db.add(User(
            id=user_id,
            phone=f"137{uuid.uuid4().int % 10**8:08d}",
            name="catalog-admin",
            role="admin",
            hashed_password="x",
        ))
        await db.commit()
    return _headers(create_token(user_id, "admin"))


async def _seed_catalog(client: AsyncClient, admin: dict) -> tuple[str, str, str]:
    """Return (category with a product, product, empty category).

    The empty category is the delete target. Deleting a category that still
    has products is a separate cascade path; an empty row is one the current
    handlers already remove with 204.
    """
    cat = await client.post(
        "/api/appliances/categories",
        json={
            "name": _ORIGINAL_CATEGORY,
            "code": f"{_ORIGINAL_CODE}-{uuid.uuid4().hex[:8]}",
            "description": "seed",
        },
        headers=admin,
    )
    assert cat.status_code == 201, cat.text
    cat_id = cat.json()["id"]
    empty = await client.post(
        "/api/appliances/categories",
        json={
            "name": "待删品类",
            "code": f"empty-{uuid.uuid4().hex[:8]}",
            "description": "empty",
        },
        headers=admin,
    )
    assert empty.status_code == 201, empty.text
    appliance = await client.post(
        "/api/appliances",
        json={
            "category_id": cat_id,
            "name": _ORIGINAL_NAME,
            "brand": _ORIGINAL_BRAND,
            "subcategory": "air_conditioner",
            "energy_label": _ORIGINAL_LABEL,
            "price": _ORIGINAL_PRICE,
        },
        headers=admin,
    )
    assert appliance.status_code == 201, appliance.text
    return cat_id, appliance.json()["id"], empty.json()["id"]


async def _write(
    client: AsyncClient,
    headers: dict,
    op: str,
    cat_id: str,
    app_id: str,
    empty_cat_id: str,
    marker: str,
):
    """Send one catalog write. Extra role/user fields must not grant access."""
    spoof = {
        "role": "admin",
        "user_id": "00000000-0000-0000-0000-000000000001",
    }
    elevated = {**headers, "X-Role": "admin"}
    params = {"role": "admin"}
    if op == "create_category":
        return await client.post(
            "/api/appliances/categories",
            params=params,
            json={"name": marker, "code": marker, "description": marker, **spoof},
            headers=elevated,
        )
    if op == "create_appliance":
        return await client.post(
            "/api/appliances",
            params=params,
            json={
                "category_id": cat_id,
                "name": marker,
                "brand": marker,
                "subcategory": "air_conditioner",
                "energy_label": "三级",
                "price": 1.0,
                **spoof,
            },
            headers=elevated,
        )
    if op == "update_category":
        return await client.put(
            f"/api/appliances/categories/{cat_id}",
            params=params,
            json={"name": marker, "description": marker, **spoof},
            headers=elevated,
        )
    if op == "delete_category":
        return await client.delete(
            f"/api/appliances/categories/{empty_cat_id}",
            params=params,
            headers=elevated,
        )
    if op == "update_appliance":
        return await client.put(
            f"/api/appliances/{app_id}",
            params=params,
            json={
                "name": marker,
                "brand": marker,
                "energy_label": "三级",
                "price": 1.0,
                **spoof,
            },
            headers=elevated,
        )
    if op == "delete_appliance":
        return await client.delete(
            f"/api/appliances/{app_id}",
            params=params,
            headers=elevated,
        )
    raise AssertionError(f"unknown op {op}")


async def _assert_catalog_unchanged(
    client: AsyncClient,
    victim: dict,
    cat_id: str,
    app_id: str,
    empty_cat_id: str,
    marker: str,
) -> None:
    listed = await client.get("/api/appliances/categories", headers=victim)
    assert listed.status_code == 200
    assert all(row["code"] != marker and row["name"] != marker for row in listed.json())

    category = await client.get(f"/api/appliances/categories/{cat_id}", headers=victim)
    assert category.status_code == 200
    assert category.json()["name"] == _ORIGINAL_CATEGORY

    empty = await client.get(
        f"/api/appliances/categories/{empty_cat_id}", headers=victim,
    )
    assert empty.status_code == 200
    assert empty.json()["name"] == "待删品类"

    detail = await client.get(f"/api/appliances/{app_id}", headers=victim)
    assert detail.status_code == 200
    body = detail.json()
    assert body["name"] == _ORIGINAL_NAME
    assert body["brand"] == _ORIGINAL_BRAND
    assert body["price"] == _ORIGINAL_PRICE
    assert body["energy_label"] == _ORIGINAL_LABEL

    by_name = await client.get(
        "/api/appliances/search", params={"keyword": marker}, headers=victim,
    )
    assert by_name.status_code == 200
    assert by_name.json() == []

    by_brand = await client.get(
        "/api/appliances/search", params={"brand": marker}, headers=victim,
    )
    assert by_brand.status_code == 200
    assert by_brand.json() == []

    visible = await client.get(
        "/api/appliances/search", params={"keyword": _ORIGINAL_NAME}, headers=victim,
    )
    assert visible.status_code == 200
    matched = [row for row in visible.json() if row["id"] == app_id]
    assert len(matched) == 1
    assert matched[0]["brand"] == _ORIGINAL_BRAND
    assert matched[0]["price"] == _ORIGINAL_PRICE
    assert matched[0]["energy_label"] == _ORIGINAL_LABEL


_ORDINARY_ROLES = ("homeowner", "designer", "contractor")
_WRITE_OPS = (
    "create_category",
    "create_appliance",
    "update_category",
    "delete_category",
    "update_appliance",
    "delete_appliance",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", _ORDINARY_ROLES)
@pytest.mark.parametrize("op", _WRITE_OPS)
async def test_ordinary_signed_in_user_cannot_write_global_catalog(
    client: AsyncClient, role: str, op: str,
):
    """Register as a non-admin, non-supplier user and attempt one catalog write.

    The other signed-in user must still see the original category and product,
    and must not see the attacker's name, brand, price, or energy label.
    """
    victim = await _register(client, "homeowner")
    attacker = await _register(client, role)
    admin = await _admin_headers()
    cat_id, app_id, empty_cat_id = await _seed_catalog(client, admin)
    marker = _marker("atk")

    me = await client.get("/api/auth/me", headers=attacker["headers"])
    assert me.status_code == 200
    assert me.json()["role"] == role

    resp = await _write(
        client, attacker["headers"], op, cat_id, app_id, empty_cat_id, marker,
    )
    assert resp.status_code == 403, resp.text
    await _assert_catalog_unchanged(
        client, victim["headers"], cat_id, app_id, empty_cat_id, marker,
    )


@pytest.mark.asyncio
async def test_token_role_claim_does_not_authorize_a_homeowner(client: AsyncClient):
    """A token whose role claim says admin still acts as the stored homeowner.

    Authorization has to follow the user loaded for that token subject. A claim,
    body field, or header that names a different role must not be the user who
    is allowed to write.
    """
    from app.auth.paseto_handler import create_token

    victim = await _register(client, "homeowner")
    attacker = await _register(client, "homeowner")
    admin = await _admin_headers()
    cat_id, app_id, empty_cat_id = await _seed_catalog(client, admin)
    marker = _marker("claim")
    forged = _headers(create_token(attacker["user_id"], "admin"))

    for op in ("create_appliance", "update_appliance", "delete_appliance", "delete_category"):
        resp = await _write(
            client, forged, op, cat_id, app_id, empty_cat_id, marker,
        )
        assert resp.status_code == 403, resp.text
        await _assert_catalog_unchanged(
            client, victim["headers"], cat_id, app_id, empty_cat_id, marker,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ("admin", "supplier"))
async def test_admin_and_supplier_can_write_catalog_seen_by_others(
    client: AsyncClient, role: str,
):
    """The remediation allows administrator and supplier writes. Readers stay ordinary users."""
    reader = await _register(client, "homeowner")
    if role == "admin":
        writer = await _admin_headers()
    else:
        writer = (await _register(client, "supplier"))["headers"]
    marker = _marker("ok")

    cat = await client.post(
        "/api/appliances/categories",
        json={"name": marker, "code": marker, "description": "allowed"},
        headers=writer,
    )
    assert cat.status_code == 201, cat.text
    cat_id = cat.json()["id"]

    created = await client.post(
        "/api/appliances",
        json={
            "category_id": cat_id,
            "name": marker,
            "brand": marker,
            "subcategory": "refrigerator",
            "energy_label": "二级",
            "price": 8800.0,
        },
        headers=writer,
    )
    assert created.status_code == 201, created.text
    app_id = created.json()["id"]

    found = await client.get(
        "/api/appliances/search", params={"keyword": marker}, headers=reader["headers"],
    )
    assert found.status_code == 200
    rows = [row for row in found.json() if row["id"] == app_id]
    assert len(rows) == 1
    assert rows[0]["brand"] == marker
    assert rows[0]["price"] == 8800.0
    assert rows[0]["energy_label"] == "二级"

    updated = await client.put(
        f"/api/appliances/{app_id}",
        json={"brand": f"{marker}-b", "price": 99.0, "energy_label": "三级"},
        headers=writer,
    )
    assert updated.status_code == 200, updated.text
    detail = await client.get(f"/api/appliances/{app_id}", headers=reader["headers"])
    assert detail.status_code == 200
    assert detail.json()["brand"] == f"{marker}-b"
    assert detail.json()["price"] == 99.0
    assert detail.json()["energy_label"] == "三级"

    renamed = await client.put(
        f"/api/appliances/categories/{cat_id}",
        json={"name": f"{marker}-cat"},
        headers=writer,
    )
    assert renamed.status_code == 200, renamed.text

    deleted = await client.delete(f"/api/appliances/{app_id}", headers=writer)
    assert deleted.status_code == 204, deleted.text
    gone = await client.get(f"/api/appliances/{app_id}", headers=reader["headers"])
    assert gone.status_code == 404

    deleted_cat = await client.delete(
        f"/api/appliances/categories/{cat_id}", headers=writer,
    )
    assert deleted_cat.status_code == 204, deleted_cat.text
    gone_cat = await client.get(
        f"/api/appliances/categories/{cat_id}", headers=reader["headers"],
    )
    assert gone_cat.status_code == 404


@pytest.mark.asyncio
async def test_signed_in_user_can_still_search_and_read_catalog(client: AsyncClient):
    """Search, category list, and detail stay available to an ordinary signed-in user."""
    reader = await _register(client, "homeowner")
    admin = await _admin_headers()
    cat_id, app_id, _empty_cat_id = await _seed_catalog(client, admin)

    listed = await client.get(
        "/api/appliances/categories", headers=reader["headers"],
    )
    assert listed.status_code == 200
    assert any(row["id"] == cat_id for row in listed.json())

    category = await client.get(
        f"/api/appliances/categories/{cat_id}", headers=reader["headers"],
    )
    assert category.status_code == 200
    assert category.json()["name"] == _ORIGINAL_CATEGORY

    detail = await client.get(f"/api/appliances/{app_id}", headers=reader["headers"])
    assert detail.status_code == 200
    assert detail.json()["brand"] == _ORIGINAL_BRAND
    assert detail.json()["price"] == _ORIGINAL_PRICE
    assert detail.json()["energy_label"] == _ORIGINAL_LABEL

    found = await client.get(
        "/api/appliances/search",
        params={"brand": _ORIGINAL_BRAND, "energy_label": _ORIGINAL_LABEL},
        headers=reader["headers"],
    )
    assert found.status_code == 200
    assert any(row["id"] == app_id for row in found.json())


@pytest.mark.asyncio
async def test_anonymous_catalog_write_stays_unauthorized(client: AsyncClient):
    resp = await client.post(
        "/api/appliances/categories",
        json={"name": "anon", "code": _marker("anon")},
    )
    assert resp.status_code == 401
    resp = await client.post(
        "/api/appliances",
        json={
            "category_id": "missing",
            "name": "anon",
            "subcategory": "tv",
            "price": 1,
        },
    )
    assert resp.status_code == 401
