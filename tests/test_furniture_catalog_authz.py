"""家具品类库写授权：普通登录用户不得改共享目录，客户端评分/销量不得入库。

共享表 furniture_catalog_items 没有归属列。房间推荐按 style + subcategory
取 status=active 且 rating 最高的一条，单价用 sale_price（否则 price）。
修复前：任意已注册用户 POST/PATCH/DELETE 都会落库，并改变其他用户的推荐结果。
这些用例在漏洞仍在时失败，授权收口且忽略客户端 rating/sales_count 后通过。

允许写入的调用方只有：
- role == admin
- role == supplier，且 suppliers 中与其手机号相同的档案 is_verified 为 True
  （平台授予，不是注册时自选角色，也不是 User.is_verified 实名标记）

未覆盖：GET /{id} 会给任意登录用户把 view_count 加一。那是阅读计数，
不是本缺陷的目录事实写入（价格、评分、销量、上下架、删除）。
"""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update

from app.auth.paseto_handler import create_token
from app.database import async_session
from app.models.furniture_catalog import FurnitureCatalogItem
from app.models.procurement import Supplier
from app.models.user import User

LEGIT_NAME = "平台现代沙发"
LEGIT_PRICE = 6280.0
LEGIT_SALE = 5680.0
LEGIT_RATING = 4.5
LEGIT_SALES = 860
OTHER_NAME = "平台茶几"
OTHER_PRICE = 1680.0
ATTACK_NAME = "伪造高评分沙发"
ATTACK_PRICE = 9.0
ATTACK_SALE = 1.0
ATTACK_RATING = 5.0
ATTACK_SALES = 99999


def _attack_body(**overrides) -> dict:
    body = {
        "category": "living_room",
        "subcategory": "sofa",
        "name": ATTACK_NAME,
        "style": "modern",
        "price": ATTACK_PRICE,
        "sale_price": ATTACK_SALE,
        "rating": ATTACK_RATING,
        "sales_count": ATTACK_SALES,
        "image_url": "https://example.invalid/fake-sofa.png",
        "status": "active",
    }
    body.update(overrides)
    return body


async def _register(client: AsyncClient, role: str = "homeowner") -> dict:
    phone = f"139{uuid.uuid4().int % 100000000:08d}"
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": phone,
            "name": f"目录{role}",
            "password": "test123456",
            "role": role,
        },
    )
    assert resp.status_code == 201, resp.text
    payload = resp.json()
    assert payload["user"]["role"] == role
    return {
        "headers": {"Authorization": f"Bearer {payload['access_token']}"},
        "phone": phone,
        "user_id": payload["user"]["id"],
    }


async def _admin_headers() -> dict:
    user_id = str(uuid.uuid4())
    async with async_session() as db:
        db.add(User(
            id=user_id,
            phone=f"138{uuid.uuid4().hex[:8]}",
            name="目录管理员",
            role="admin",
            hashed_password="x",
        ))
        await db.commit()
    return {"Authorization": f"Bearer {create_token(user_id, 'admin')}"}


async def _seed_item(**fields) -> str:
    async with async_session() as db:
        item = FurnitureCatalogItem(**fields)
        db.add(item)
        await db.commit()
        await db.refresh(item)
        return item.id


async def _seed_legit_pair() -> tuple[str, str]:
    sofa_id = await _seed_item(
        category="living_room",
        subcategory="sofa",
        name=LEGIT_NAME,
        brand="顾家家居",
        style="modern",
        price=LEGIT_PRICE,
        sale_price=LEGIT_SALE,
        rating=LEGIT_RATING,
        sales_count=LEGIT_SALES,
        status="active",
    )
    table_id = await _seed_item(
        category="living_room",
        subcategory="coffee_table",
        name=OTHER_NAME,
        style="modern",
        price=OTHER_PRICE,
        sale_price=OTHER_PRICE,
        rating=4.0,
        sales_count=540,
        status="active",
    )
    return sofa_id, table_id


async def _load(item_id: str) -> FurnitureCatalogItem | None:
    async with async_session() as db:
        result = await db.execute(
            select(FurnitureCatalogItem).where(FurnitureCatalogItem.id == item_id)
        )
        return result.scalar_one_or_none()


async def _count_named(name: str) -> int:
    async with async_session() as db:
        result = await db.execute(
            select(func.count()).select_from(FurnitureCatalogItem).where(
                FurnitureCatalogItem.name == name
            )
        )
        return int(result.scalar_one())


async def _add_supplier(phone: str, *, verified: bool) -> None:
    async with async_session() as db:
        db.add(Supplier(
            name="家具供应商",
            phone=phone,
            category="furniture",
            is_verified=verified,
        ))
        await db.commit()


async def _mark_user_verified(user_id: str) -> None:
    async with async_session() as db:
        await db.execute(
            update(User).where(User.id == user_id).values(is_verified=True)
        )
        await db.commit()


async def _recommend(client: AsyncClient, headers: dict) -> dict:
    resp = await client.get(
        "/api/furniture-catalog/recommend",
        params={
            "room_type": "living_room",
            "room_area": 20,
            "style": "modern",
            "budget": 50000,
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _sofas(payload: dict) -> list[dict]:
    return [row for row in payload["combos"] if row["subcategory"] == "sofa"]


def _assert_recommendation_is_legit(payload: dict, sofa_id: str) -> None:
    sofas = _sofas(payload)
    assert len(sofas) == 3
    for row in sofas:
        assert row["item_id"] == sofa_id
        assert row["name"] == LEGIT_NAME
        assert row["unit_price"] == LEGIT_SALE


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["homeowner", "designer", "contractor"])
async def test_untrusted_role_cannot_create_shared_catalog_item(
    client: AsyncClient, role: str,
):
    """自注册的非供应商角色 POST 不得落库，包括价格、评分、销量和图片地址。"""
    await _seed_legit_pair()
    account = await _register(client, role)
    created = await client.post(
        "/api/furniture-catalog",
        json=_attack_body(),
        headers=account["headers"],
    )
    assert await _count_named(ATTACK_NAME) == 0
    assert created.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["homeowner", "designer", "contractor"])
async def test_untrusted_role_cannot_patch_or_delete_another_catalog_row(
    client: AsyncClient, role: str,
):
    """PATCH/DELETE 必须作用在被拒绝的那一行上：该行与另一行都保持原值。"""
    sofa_id, table_id = await _seed_legit_pair()
    account = await _register(client, role)
    patched = await client.patch(
        f"/api/furniture-catalog/{sofa_id}",
        json={
            "name": "被篡改沙发",
            "price": ATTACK_PRICE,
            "sale_price": ATTACK_SALE,
            "rating": ATTACK_RATING,
            "sales_count": ATTACK_SALES,
            "image_url": "https://example.invalid/tampered.png",
            "status": "active",
        },
        headers=account["headers"],
    )
    sofa = await _load(sofa_id)
    table = await _load(table_id)
    assert sofa is not None and table is not None
    assert sofa.name == LEGIT_NAME
    assert sofa.price == LEGIT_PRICE
    assert sofa.sale_price == LEGIT_SALE
    assert sofa.rating == LEGIT_RATING
    assert sofa.sales_count == LEGIT_SALES
    assert table.name == OTHER_NAME
    assert table.price == OTHER_PRICE
    assert patched.status_code == 403

    deleted = await client.delete(
        f"/api/furniture-catalog/{sofa_id}",
        headers=account["headers"],
    )
    assert await _load(sofa_id) is not None
    assert await _load(table_id) is not None
    assert (await _load(sofa_id)).name == LEGIT_NAME
    assert deleted.status_code == 403


@pytest.mark.asyncio
async def test_real_name_flag_does_not_authorize_catalog_writes(client: AsyncClient):
    """User.is_verified 是实名标记，不能代替管理员或已认证供应商。"""
    sofa_id, _table_id = await _seed_legit_pair()
    account = await _register(client, "homeowner")
    await _mark_user_verified(account["user_id"])
    created = await client.post(
        "/api/furniture-catalog",
        json=_attack_body(),
        headers=account["headers"],
    )
    assert await _count_named(ATTACK_NAME) == 0
    assert created.status_code == 403
    patched = await client.patch(
        f"/api/furniture-catalog/{sofa_id}",
        json={"price": ATTACK_PRICE, "rating": ATTACK_RATING},
        headers=account["headers"],
    )
    sofa = await _load(sofa_id)
    assert sofa is not None
    assert sofa.price == LEGIT_PRICE
    assert sofa.rating == LEGIT_RATING
    assert patched.status_code == 403


@pytest.mark.asyncio
async def test_unverified_supplier_cannot_write_catalog(client: AsyncClient):
    """自注册 supplier，或档案 is_verified=False，都不能写共享目录。"""
    sofa_id, _table_id = await _seed_legit_pair()
    account = await _register(client, "supplier")
    await _add_supplier(account["phone"], verified=False)
    await _mark_user_verified(account["user_id"])
    created = await client.post(
        "/api/furniture-catalog",
        json=_attack_body(),
        headers=account["headers"],
    )
    assert await _count_named(ATTACK_NAME) == 0
    assert created.status_code == 403
    deleted = await client.delete(
        f"/api/furniture-catalog/{sofa_id}",
        headers=account["headers"],
    )
    assert await _load(sofa_id) is not None
    assert deleted.status_code == 403


@pytest.mark.asyncio
async def test_homeowner_post_does_not_win_room_recommendation(client: AsyncClient):
    """攻击路径：业主写入高 rating 与自定售价后，另一用户的推荐仍是原目录行。"""
    sofa_id, _table_id = await _seed_legit_pair()
    attacker = await _register(client, "homeowner")
    victim = await _register(client, "homeowner")
    created = await client.post(
        "/api/furniture-catalog",
        json=_attack_body(),
        headers=attacker["headers"],
    )
    payload = await _recommend(client, victim["headers"])
    _assert_recommendation_is_legit(payload, sofa_id)

    listed = await client.get(
        "/api/furniture-catalog",
        params={"style": "modern", "subcategory": "sofa"},
        headers=victim["headers"],
    )
    assert listed.status_code == 200
    names = [row["name"] for row in listed.json()]
    assert ATTACK_NAME not in names
    assert LEGIT_NAME in names
    assert await _count_named(ATTACK_NAME) == 0
    assert created.status_code == 403


@pytest.mark.asyncio
async def test_homeowner_patch_does_not_change_recommended_price(client: AsyncClient):
    """业主 PATCH 已有单品的售价和评分后，推荐查询仍返回原 sale_price。"""
    sofa_id, table_id = await _seed_legit_pair()
    attacker = await _register(client, "homeowner")
    victim = await _register(client, "homeowner")
    patched = await client.patch(
        f"/api/furniture-catalog/{sofa_id}",
        json={
            "sale_price": ATTACK_SALE,
            "price": ATTACK_PRICE,
            "rating": ATTACK_RATING,
            "sales_count": ATTACK_SALES,
        },
        headers=attacker["headers"],
    )
    payload = await _recommend(client, victim["headers"])
    _assert_recommendation_is_legit(payload, sofa_id)
    sofa = await _load(sofa_id)
    table = await _load(table_id)
    assert sofa is not None and table is not None
    assert sofa.sale_price == LEGIT_SALE
    assert sofa.price == LEGIT_PRICE
    assert sofa.rating == LEGIT_RATING
    assert table.price == OTHER_PRICE
    assert patched.status_code == 403


@pytest.mark.asyncio
async def test_homeowner_delete_leaves_row_for_other_users(client: AsyncClient):
    """业主 DELETE 不得移除其他人推荐仍会命中的那一行。"""
    sofa_id, table_id = await _seed_legit_pair()
    attacker = await _register(client, "homeowner")
    victim = await _register(client, "homeowner")
    deleted = await client.delete(
        f"/api/furniture-catalog/{sofa_id}",
        headers=attacker["headers"],
    )
    payload = await _recommend(client, victim["headers"])
    _assert_recommendation_is_legit(payload, sofa_id)
    assert await _load(sofa_id) is not None
    assert await _load(table_id) is not None
    still_there = await client.get(
        f"/api/furniture-catalog/{sofa_id}",
        headers=victim["headers"],
    )
    assert still_there.status_code == 200
    assert still_there.json()["id"] == sofa_id
    assert still_there.json()["sale_price"] == LEGIT_SALE
    payload = await _recommend(client, victim["headers"])
    _assert_recommendation_is_legit(payload, sofa_id)
    assert deleted.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["admin", "verified_supplier"])
async def test_privileged_writer_sets_price_but_not_client_rating(
    client: AsyncClient, kind: str,
):
    """管理员与平台已认证供应商可改价，但请求体里的 rating/sales_count 不得入库。

    新行没有订单或评价，派生结果只能是 0。更新已有行时，评分与销量要么保持原值，
    要么按空的订单/评价重算为 0，不能变成客户端提交的数字。
    """
    if kind == "admin":
        headers = await _admin_headers()
    else:
        account = await _register(client, "supplier")
        await _add_supplier(account["phone"], verified=True)
        headers = account["headers"]

    created = await client.post(
        "/api/furniture-catalog",
        json=_attack_body(name="供应商新沙发", price=1234.0, sale_price=1000.0),
        headers=headers,
    )
    assert created.status_code == 201, created.text
    created_id = created.json()["id"]
    stored = await _load(created_id)
    assert stored is not None
    assert stored.price == 1234.0
    assert stored.sale_price == 1000.0
    assert stored.rating == 0.0
    assert stored.sales_count == 0
    assert created.json()["rating"] == 0.0
    assert created.json()["sales_count"] == 0

    sofa_id, _table_id = await _seed_legit_pair()
    patched = await client.patch(
        f"/api/furniture-catalog/{sofa_id}",
        json={
            "price": 80.0,
            "sale_price": 70.0,
            "rating": ATTACK_RATING,
            "sales_count": ATTACK_SALES,
        },
        headers=headers,
    )
    assert patched.status_code == 200, patched.text
    sofa = await _load(sofa_id)
    assert sofa is not None
    assert sofa.price == 80.0
    assert sofa.sale_price == 70.0
    assert sofa.rating in (LEGIT_RATING, 0.0)
    assert sofa.rating != ATTACK_RATING
    assert sofa.sales_count in (LEGIT_SALES, 0)
    assert sofa.sales_count != ATTACK_SALES

    removed = await client.delete(
        f"/api/furniture-catalog/{created_id}",
        headers=headers,
    )
    assert removed.status_code == 204
    assert await _load(created_id) is None
    assert await _load(sofa_id) is not None
