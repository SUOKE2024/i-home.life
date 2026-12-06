"""未发布产品目录不得被非所有者、非管理员读出。

漏洞在修复前，这些用例必须失败：任意已注册用户（业主或另一供应商）
可以 GET /api/products?status=draft|archived、GET /api/products?status=
以及 GET /api/products/{id}，读到其他供应商的草稿/归档名称、价格、规格和账号 id。

修复后：
- 非该产品所有者且非 admin 的调用方，列表只能拿到 published；
  请求其他 status 或空 status 时，要么被拒绝，要么响应里没有别人的未发布行。
- 单条读取只把 draft/archived 交给其所有者或 admin。
- 所有者仍可读自己的未发布产品；admin 仍可按 status 查看全部；
  已发布产品对已登录用户保持可见。
"""
import uuid

import pytest
from httpx import AsyncClient


def _phone() -> str:
    return f"138{uuid.uuid4().int % 100000000:08d}"


async def _register(client: AsyncClient, role: str) -> dict:
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": _phone(),
            "name": f"目录{role}",
            "password": "test123456",
            "role": role,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return {
        "Authorization": f"Bearer {body['access_token']}",
        "user_id": body["user"]["id"],
        "role": body["user"]["role"],
    }


async def _supplier_with_profile(client: AsyncClient, db_session) -> dict:
    from app.models.procurement import Supplier

    account = await _register(client, "supplier")
    me = await client.get("/api/auth/me", headers={"Authorization": account["Authorization"]})
    assert me.status_code == 200, me.text
    phone = me.json()["phone"]
    supplier = Supplier(name="目录供应商", phone=phone, category="flooring")
    db_session.add(supplier)
    await db_session.commit()
    await db_session.refresh(supplier)
    account["supplier_id"] = supplier.id
    return account


async def _admin_headers() -> dict:
    from app.database import async_session
    from app.models.user import User
    from app.auth.paseto_handler import create_token

    user_id = str(uuid.uuid4())
    async with async_session() as db:
        db.add(User(
            id=user_id,
            phone=_phone(),
            name="目录管理员",
            role="admin",
            hashed_password="x",
        ))
        await db.commit()
    return {"Authorization": f"Bearer {create_token(user_id, 'admin')}", "user_id": user_id}


async def _create_product(client: AsyncClient, headers: dict, **overrides) -> dict:
    payload = {
        "name": f"已发布瓷砖-{uuid.uuid4().hex[:8]}",
        "category": "flooring",
        "description": "公开在售",
        "price_min": 100.0,
        "price_max": 120.0,
        "unit": "m2",
        "specs": {"sku": "PUBLIC"},
    }
    payload.update(overrides)
    resp = await client.post("/api/products", json=payload, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _assert_record_withheld(resp, product: dict, *, include_owner_id: bool = False) -> None:
    """响应里不得出现这条未发布产品的 id、名称、规格和价格。

    include_owner_id 仅用于该账号没有已发布产品的情形：已发布列表本身就会带上
    供应商 user_id，不能把「公开行上的账号 id」误判成未发布数据泄漏。
    """
    body = resp.text
    assert product["id"] not in body
    assert product["name"] not in body
    assert product["specs"]["secret_sku"] not in body
    assert str(product["price_min"]) not in body
    if include_owner_id:
        assert product["user_id"] not in body
    if resp.status_code == 200:
        payload = resp.json()
        rows = payload if isinstance(payload, list) else [payload]
        assert all(row.get("id") != product["id"] for row in rows)


def _assert_stranger_list(resp, *products: dict, hidden_owner_ids: tuple[str, ...] = ()) -> None:
    """非所有者、非 admin 的列表：拒绝，或只含 published。"""
    assert resp.status_code in (200, 403, 422), resp.text
    for product in products:
        _assert_record_withheld(
            resp,
            product,
            include_owner_id=product["user_id"] in hidden_owner_ids,
        )
    if resp.status_code == 200:
        assert all(row["status"] == "published" for row in resp.json())


@pytest.fixture
async def catalog(client: AsyncClient, db_session):
    """两个供应商各有未发布产品，另有一条已发布产品供对照。"""
    owner = await _supplier_with_profile(client, db_session)
    other = await _supplier_with_profile(client, db_session)
    stranger = await _register(client, "homeowner")
    admin = await _admin_headers()

    draft = await _create_product(
        client,
        {"Authorization": owner["Authorization"]},
        name=f"草稿保密瓷砖-{uuid.uuid4().hex[:8]}",
        description="尚未上架的底价",
        price_min=88001.5,
        price_max=88002.5,
        specs={"secret_sku": f"SKU-DRAFT-{uuid.uuid4().hex}"},
    )
    assert draft["status"] == "draft"
    assert draft["user_id"] == owner["user_id"]

    other_draft = await _create_product(
        client,
        {"Authorization": other["Authorization"]},
        name=f"他人草稿-{uuid.uuid4().hex[:8]}",
        price_min=77001.5,
        price_max=77002.5,
        specs={"secret_sku": f"SKU-OTHER-{uuid.uuid4().hex}"},
    )

    archived_src = await _create_product(
        client,
        {"Authorization": owner["Authorization"]},
        name=f"归档保密瓷砖-{uuid.uuid4().hex[:8]}",
        price_min=66001.5,
        price_max=66002.5,
        specs={"secret_sku": f"SKU-ARCHIVED-{uuid.uuid4().hex}"},
    )
    archived_resp = await client.put(
        f"/api/products/{archived_src['id']}",
        json={"status": "archived"},
        headers={"Authorization": owner["Authorization"]},
    )
    assert archived_resp.status_code == 200, archived_resp.text
    archived = archived_resp.json()
    assert archived["status"] == "archived"

    published = await _create_product(
        client,
        {"Authorization": other["Authorization"]},
        name=f"在售瓷砖-{uuid.uuid4().hex[:8]}",
        price_min=100.0,
        price_max=130.0,
        specs={"secret_sku": "PUBLIC-OK", "sku": "PUBLIC"},
    )
    pub = await client.post(
        f"/api/products/{published['id']}/publish",
        headers={"Authorization": other["Authorization"]},
    )
    assert pub.status_code == 200, pub.text
    published = pub.json()
    assert published["status"] == "published"

    return {
        "owner": owner,
        "other": other,
        "stranger": stranger,
        "admin": admin,
        "draft": draft,
        "other_draft": other_draft,
        "archived": archived,
        "published": published,
    }


def _auth(account: dict) -> dict:
    return {"Authorization": account["Authorization"]}


@pytest.mark.asyncio
async def test_homeowner_cannot_list_drafts_by_status(client: AsyncClient, catalog):
    resp = await client.get(
        "/api/products",
        params={"status": "draft", "limit": 100},
        headers=_auth(catalog["stranger"]),
    )
    _assert_stranger_list(
        resp,
        catalog["draft"],
        catalog["other_draft"],
        hidden_owner_ids=(catalog["owner"]["user_id"],),
    )


@pytest.mark.asyncio
async def test_homeowner_cannot_list_archived_by_status(client: AsyncClient, catalog):
    resp = await client.get(
        "/api/products",
        params={"status": "archived", "limit": 100},
        headers=_auth(catalog["stranger"]),
    )
    _assert_stranger_list(
        resp,
        catalog["archived"],
        hidden_owner_ids=(catalog["owner"]["user_id"],),
    )


@pytest.mark.asyncio
async def test_homeowner_empty_status_does_not_drop_the_published_filter(client: AsyncClient, catalog):
    resp = await client.get(
        "/api/products",
        params={"status": "", "limit": 100},
        headers=_auth(catalog["stranger"]),
    )
    _assert_stranger_list(
        resp,
        catalog["draft"],
        catalog["archived"],
        catalog["other_draft"],
        hidden_owner_ids=(catalog["owner"]["user_id"],),
    )


@pytest.mark.asyncio
async def test_homeowner_status_filter_with_category_and_offset_stays_scoped(client: AsyncClient, catalog):
    """分类和分页不能把未发布行带回给非所有者。"""
    for params in (
        {"status": "draft", "category": "flooring", "limit": 1, "offset": 0},
        {"status": "draft", "category": "flooring", "limit": 1, "offset": 1},
        {"status": "archived", "category": "flooring", "limit": 20, "offset": 0},
    ):
        resp = await client.get("/api/products", params=params, headers=_auth(catalog["stranger"]))
        _assert_stranger_list(
            resp,
            catalog["draft"],
            catalog["archived"],
            catalog["other_draft"],
            hidden_owner_ids=(catalog["owner"]["user_id"],),
        )


@pytest.mark.asyncio
async def test_other_supplier_cannot_list_or_read_foreign_unpublished(client: AsyncClient, catalog):
    """另一名供应商不是这些产品的所有者，也不是 admin。"""
    listed = await client.get(
        "/api/products",
        params={"status": "draft", "limit": 100},
        headers=_auth(catalog["other"]),
    )
    assert listed.status_code in (200, 403, 422), listed.text
    _assert_record_withheld(listed, catalog["draft"], include_owner_id=True)
    _assert_record_withheld(listed, catalog["archived"], include_owner_id=True)
    if listed.status_code == 200:
        assert all(
            row["status"] == "published" or row["user_id"] == catalog["other"]["user_id"]
            for row in listed.json()
        )

    detail = await client.get(
        f"/api/products/{catalog['draft']['id']}",
        headers=_auth(catalog["other"]),
    )
    assert detail.status_code in (403, 404), detail.text
    _assert_record_withheld(detail, catalog["draft"], include_owner_id=True)


@pytest.mark.asyncio
async def test_homeowner_cannot_read_draft_or_archived_by_id(client: AsyncClient, catalog):
    for product in (catalog["draft"], catalog["archived"], catalog["other_draft"]):
        resp = await client.get(
            f"/api/products/{product['id']}",
            headers=_auth(catalog["stranger"]),
        )
        assert resp.status_code in (403, 404), resp.text
        _assert_record_withheld(resp, product, include_owner_id=True)


@pytest.mark.asyncio
async def test_owner_can_read_own_unpublished_product(client: AsyncClient, catalog):
    detail = await client.get(
        f"/api/products/{catalog['draft']['id']}",
        headers=_auth(catalog["owner"]),
    )
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["id"] == catalog["draft"]["id"]
    assert body["status"] == "draft"
    assert body["user_id"] == catalog["owner"]["user_id"]
    assert body["price_min"] == catalog["draft"]["price_min"]
    assert body["specs"]["secret_sku"] == catalog["draft"]["specs"]["secret_sku"]

    archived = await client.get(
        f"/api/products/{catalog['archived']['id']}",
        headers=_auth(catalog["owner"]),
    )
    assert archived.status_code == 200, archived.text
    assert archived.json()["status"] == "archived"

    listed = await client.get(
        "/api/products",
        params={"status": "draft", "limit": 100},
        headers=_auth(catalog["owner"]),
    )
    # 所有者查询草稿时只能看到自己的行；也可以拒绝非 published 的全局筛选，
    # 改由上面的单条读取和 /mine 提供自己的未发布产品。
    assert listed.status_code in (200, 403, 422), listed.text
    _assert_record_withheld(listed, catalog["other_draft"])
    if listed.status_code == 200:
        assert all(
            row["status"] == "published" or row["user_id"] == catalog["owner"]["user_id"]
            for row in listed.json()
        )

    mine = await client.get("/api/products/mine", params={"limit": 100}, headers=_auth(catalog["owner"]))
    assert mine.status_code == 200, mine.text
    mine_ids = {row["id"] for row in mine.json()}
    assert catalog["draft"]["id"] in mine_ids
    assert catalog["other_draft"]["id"] not in mine_ids


@pytest.mark.asyncio
async def test_admin_can_list_and_read_unpublished_products(client: AsyncClient, catalog):
    listed = await client.get(
        "/api/products",
        params={"status": "draft", "limit": 100},
        headers=_auth(catalog["admin"]),
    )
    assert listed.status_code == 200, listed.text
    ids = {row["id"] for row in listed.json()}
    assert catalog["draft"]["id"] in ids
    assert catalog["other_draft"]["id"] in ids

    detail = await client.get(
        f"/api/products/{catalog['archived']['id']}",
        headers=_auth(catalog["admin"]),
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["id"] == catalog["archived"]["id"]
    assert detail.json()["status"] == "archived"
    assert detail.json()["user_id"] == catalog["owner"]["user_id"]


@pytest.mark.asyncio
async def test_published_catalog_stays_visible_to_signed_in_user(client: AsyncClient, catalog):
    default = await client.get("/api/products", params={"limit": 100}, headers=_auth(catalog["stranger"]))
    assert default.status_code == 200, default.text
    ids = {row["id"] for row in default.json()}
    assert catalog["published"]["id"] in ids
    assert catalog["draft"]["id"] not in ids
    assert catalog["archived"]["id"] not in ids
    assert all(row["status"] == "published" for row in default.json())

    explicit = await client.get(
        "/api/products",
        params={"status": "published", "limit": 100},
        headers=_auth(catalog["stranger"]),
    )
    assert explicit.status_code == 200, explicit.text
    assert catalog["published"]["id"] in {row["id"] for row in explicit.json()}

    detail = await client.get(
        f"/api/products/{catalog['published']['id']}",
        headers=_auth(catalog["stranger"]),
    )
    assert detail.status_code == 200, detail.text
    assert detail.json()["status"] == "published"
    assert detail.json()["name"] == catalog["published"]["name"]


@pytest.mark.asyncio
async def test_anonymous_catalog_still_requires_login(client: AsyncClient, catalog):
    listed = await client.get("/api/products", params={"status": "draft"})
    assert listed.status_code in (401, 403)
    detail = await client.get(f"/api/products/{catalog['draft']['id']}")
    assert detail.status_code in (401, 403)
