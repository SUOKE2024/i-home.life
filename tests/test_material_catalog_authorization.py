"""共享建材目录写入授权。

漏洞存在时这些用例失败：任意已登录用户可把分类和物料写入全员可见的
建材目录，其他客户的搜索、BOM 添加和名称重叠时的自动匹配会读到该行。
修复后应通过：拒绝非供应商/管理员的共享写入，或把该用户的物料排除在
共享目录、其他项目的 BOM 和其他项目的自动匹配之外。拒绝之前落库也算失败。
"""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.material import Material, MaterialCategory
from app.models.user import User

# 与产品发布门控一致：仅供应商和管理员可写入共享目录。
# 注册接口对这三类角色开放，不能把它们当成目录维护者。
UNTRUSTED_ROLES = ("homeowner", "designer", "contractor")
ATTACKER_PRICE = 1.0
LEGIT_PRICE = 100.0
ATTACKER_BRAND = "UntrustedBrand"
ATTACKER_IMAGE = "https://example.invalid/untrusted-material.png"


def _phone() -> str:
    return "138" + f"{uuid.uuid4().int % 10**8:08d}"


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client: AsyncClient, role: str = "homeowner") -> dict:
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": _phone(),
            "name": f"catalog-{role}",
            "password": "test123456",
            "role": role,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return {"token": body["access_token"], "id": body["user"]["id"], "role": body["user"]["role"]}


async def _promote(db_session: AsyncSession, user_id: str, role: str) -> None:
    user = await db_session.get(User, user_id)
    assert user is not None
    user.role = role
    await db_session.commit()


def _rows_matching(rows: list[dict], *, sku: str | None = None, code: str | None = None) -> list[dict]:
    found = []
    for row in rows:
        if sku is not None and row.get("sku") == sku:
            found.append(row)
        elif code is not None and row.get("code") == code:
            found.append(row)
    return found


async def _catalog_rows(db_session: AsyncSession, sku: str) -> list[Material]:
    result = await db_session.execute(select(Material).where(Material.sku == sku))
    return list(result.scalars().all())


async def _category_rows(db_session: AsyncSession, code: str) -> list[MaterialCategory]:
    result = await db_session.execute(
        select(MaterialCategory).where(MaterialCategory.code == code)
    )
    return list(result.scalars().all())


async def test_anonymous_catalog_writes_do_not_land(client: AsyncClient, db_session: AsyncSession):
    """未登录的写入不得进入共享目录。"""
    code = f"anon-{uuid.uuid4().hex[:8]}"
    sku = f"ANON-{uuid.uuid4().hex[:8]}"
    cat = await client.post(
        "/api/materials/categories",
        json={"name": f"匿名分类{code}", "code": code},
    )
    mat = await client.post(
        "/api/materials",
        json={
            "category_id": "missing-category",
            "name": "匿名物料",
            "sku": sku,
            "unit_price": ATTACKER_PRICE,
        },
    )
    assert cat.status_code == 401
    assert mat.status_code == 401
    assert await _category_rows(db_session, code) == []
    assert await _catalog_rows(db_session, sku) == []


@pytest.mark.parametrize("role", UNTRUSTED_ROLES)
async def test_untrusted_user_cannot_poison_shared_catalog(
    client: AsyncClient, db_session: AsyncSession, role: str,
):
    """注册用户写入的名称、价格、品牌和图片不得出现在其他客户的目录里。"""
    attacker = await _register(client, role)
    victim = await _register(client, "homeowner")
    suffix = uuid.uuid4().hex[:8]
    code = f"poison-{role[:4]}-{suffix}"
    sku = f"POISON-{role[:4]}-{suffix}".upper()
    name = f"PoisonedOak{suffix}"

    cat_resp = await client.post(
        "/api/materials/categories",
        json={"name": f"投毒分类{suffix}", "code": code, "description": "untrusted"},
        headers=_headers(attacker["token"]),
    )
    category_id = cat_resp.json().get("id") if cat_resp.status_code == 201 else "missing-category"
    mat_resp = await client.post(
        "/api/materials",
        json={
            "category_id": category_id,
            "name": name,
            "sku": sku,
            "unit": "piece",
            "unit_price": ATTACKER_PRICE,
            "brand": ATTACKER_BRAND,
            "image_url": ATTACKER_IMAGE,
            "description": "untrusted catalog row",
        },
        headers=_headers(attacker["token"]),
    )

    listed = await client.get(
        "/api/materials",
        params={"limit": 200},
        headers=_headers(victim["token"]),
    )
    searched = await client.get(
        "/api/materials",
        params={"keyword": name, "limit": 50},
        headers=_headers(victim["token"]),
    )
    categories = await client.get(
        "/api/materials/categories",
        headers=_headers(victim["token"]),
    )
    assert listed.status_code == 200
    assert searched.status_code == 200
    assert categories.status_code == 200

    visible = _rows_matching(listed.json(), sku=sku) + _rows_matching(searched.json(), sku=sku)
    assert visible == [], f"{role} 写入的物料仍出现在其他客户的目录中: {visible}"
    assert _rows_matching(categories.json(), code=code) == []

    # 拒绝之后不得留有共享行。私有行必须带所有者且不能被其他客户按 id 取到。
    stored = await _catalog_rows(db_session, sku)
    material_id = mat_resp.json().get("id") if mat_resp.status_code == 201 else None
    if material_id:
        by_id = await client.get(
            f"/api/materials/{material_id}",
            headers=_headers(victim["token"]),
        )
        assert by_id.status_code in (403, 404)
    for row in stored:
        owner = getattr(row, "owner_id", None) or getattr(row, "user_id", None)
        assert owner == attacker["id"]
        assert row.is_active is False or owner == attacker["id"]

    stored_categories = await _category_rows(db_session, code)
    for row in stored_categories:
        owner = getattr(row, "owner_id", None) or getattr(row, "user_id", None)
        assert owner == attacker["id"]


@pytest.mark.parametrize("role", UNTRUSTED_ROLES)
async def test_untrusted_material_cannot_enter_another_customers_bom(
    client: AsyncClient, role: str,
):
    """其他客户不能把未授权目录行加入自己的物料清单。"""
    attacker = await _register(client, role)
    victim = await _register(client, "homeowner")
    suffix = uuid.uuid4().hex[:8]
    code = f"bom-{role[:4]}-{suffix}"
    sku = f"BOM-{role[:4]}-{suffix}".upper()

    cat_resp = await client.post(
        "/api/materials/categories",
        json={"name": f"清单分类{suffix}", "code": code},
        headers=_headers(attacker["token"]),
    )
    category_id = cat_resp.json().get("id") if cat_resp.status_code == 201 else "missing-category"
    mat_resp = await client.post(
        "/api/materials",
        json={
            "category_id": category_id,
            "name": f"清单投毒{suffix}",
            "sku": sku,
            "unit_price": ATTACKER_PRICE,
            "brand": ATTACKER_BRAND,
            "image_url": ATTACKER_IMAGE,
        },
        headers=_headers(attacker["token"]),
    )
    project = await client.post(
        "/api/projects",
        json={"name": f"受害项目{suffix}"},
        headers=_headers(victim["token"]),
    )
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]

    material_id = mat_resp.json().get("id") if mat_resp.status_code == 201 else "missing-material"
    added = await client.post(
        "/api/materials/bom",
        json={
            "project_id": project_id,
            "material_id": material_id,
            "quantity": 2,
            "unit_price": ATTACKER_PRICE,
        },
        headers=_headers(victim["token"]),
    )
    bom = await client.get(
        f"/api/materials/bom/{project_id}",
        headers=_headers(victim["token"]),
    )
    assert bom.status_code == 200, bom.text
    poisoned = [
        item for item in bom.json()
        if item.get("material_id") == material_id
        or (item.get("material") or {}).get("sku") == sku
        or (item.get("material") or {}).get("unit_price") == ATTACKER_PRICE
    ]
    assert added.status_code in (403, 404)
    assert poisoned == []


@pytest.mark.parametrize("role", UNTRUSTED_ROLES)
async def test_untrusted_name_cannot_win_another_projects_auto_match(
    client: AsyncClient, role: str,
):
    """名称重叠时，其他项目的自动匹配不得返回未授权行的名称和价格。

    合法物料的 SKU 只含空格，精确匹配不会先命中它，于是走到名称包含关系。
    未授权行先写入，其名称是合法物料名称的子串。
    """
    attacker = await _register(client, role)
    supplier = await _register(client, "supplier")
    victim = await _register(client, "homeowner")
    suffix = uuid.uuid4().hex[:8]
    attacker_name = f"Overlap{suffix}"
    legit_name = f"Overlap{suffix}Extra"
    attacker_sku = f"ATK-{role[:4]}-{suffix}".upper()
    # 空格 SKU 能通过长度校验，strip 后不会进入精确匹配索引。
    legit_sku = " "

    atk_cat = await client.post(
        "/api/materials/categories",
        json={"name": f"重叠分类{suffix}", "code": f"ovl-{role[:4]}-{suffix}"},
        headers=_headers(attacker["token"]),
    )
    atk_category_id = atk_cat.json().get("id") if atk_cat.status_code == 201 else "missing-category"
    await client.post(
        "/api/materials",
        json={
            "category_id": atk_category_id,
            "name": attacker_name,
            "sku": attacker_sku,
            "unit_price": ATTACKER_PRICE,
            "brand": ATTACKER_BRAND,
            "image_url": ATTACKER_IMAGE,
        },
        headers=_headers(attacker["token"]),
    )

    sup_cat = await client.post(
        "/api/materials/categories",
        json={"name": f"合法分类{suffix}", "code": f"legit-{role[:4]}-{suffix}"},
        headers=_headers(supplier["token"]),
    )
    assert sup_cat.status_code == 201, sup_cat.text
    legit = await client.post(
        "/api/materials",
        json={
            "category_id": sup_cat.json()["id"],
            "name": legit_name,
            "sku": legit_sku,
            "unit_price": LEGIT_PRICE,
        },
        headers=_headers(supplier["token"]),
    )
    assert legit.status_code == 201, legit.text

    project = await client.post(
        "/api/projects",
        json={"name": f"匹配项目{suffix}"},
        headers=_headers(victim["token"]),
    )
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]
    added = await client.post(
        "/api/materials/bom",
        json={
            "project_id": project_id,
            "material_id": legit.json()["id"],
            "quantity": 1,
            "unit_price": LEGIT_PRICE,
        },
        headers=_headers(victim["token"]),
    )
    assert added.status_code == 201, added.text

    matched = await client.post(
        "/api/materials/bom/auto-match",
        params={"project_id": project_id},
        headers=_headers(victim["token"]),
    )
    assert matched.status_code == 200, matched.text
    body = matched.json()
    for item in body["results"]:
        suggestion = item.get("matched_material") or {}
        assert suggestion.get("name") != attacker_name
        assert suggestion.get("sku") != attacker_sku
        assert suggestion.get("unit_price") != ATTACKER_PRICE


@pytest.mark.parametrize("role", ("supplier", "admin"))
async def test_publisher_material_stays_in_shared_catalog(
    client: AsyncClient, db_session: AsyncSession, role: str,
):
    """供应商和管理员的目录写入仍应对其他客户可见，避免修复把共享目录一并关掉。"""
    publisher = await _register(client, "homeowner" if role == "admin" else role)
    if role == "admin":
        await _promote(db_session, publisher["id"], "admin")
        me = await client.get("/api/auth/me", headers=_headers(publisher["token"]))
        assert me.status_code == 200, me.text
        assert me.json()["role"] == "admin"
    reader = await _register(client, "homeowner")
    suffix = uuid.uuid4().hex[:8]
    code = f"pub-{role[:3]}-{suffix}"
    sku = f"PUB-{role[:3]}-{suffix}".upper()
    name = f"PublishedOak{suffix}"

    cat_resp = await client.post(
        "/api/materials/categories",
        json={"name": f"发布分类{suffix}", "code": code},
        headers=_headers(publisher["token"]),
    )
    assert cat_resp.status_code == 201, cat_resp.text
    mat_resp = await client.post(
        "/api/materials",
        json={
            "category_id": cat_resp.json()["id"],
            "name": name,
            "sku": sku,
            "unit_price": LEGIT_PRICE,
            "brand": "PublisherBrand",
        },
        headers=_headers(publisher["token"]),
    )
    assert mat_resp.status_code == 201, mat_resp.text

    searched = await client.get(
        "/api/materials",
        params={"keyword": sku, "limit": 50},
        headers=_headers(reader["token"]),
    )
    categories = await client.get(
        "/api/materials/categories",
        headers=_headers(reader["token"]),
    )
    assert searched.status_code == 200
    hits = _rows_matching(searched.json(), sku=sku)
    assert len(hits) == 1
    assert hits[0]["name"] == name
    assert hits[0]["unit_price"] == LEGIT_PRICE
    assert hits[0]["brand"] == "PublisherBrand"
    assert _rows_matching(categories.json(), code=code) != []
