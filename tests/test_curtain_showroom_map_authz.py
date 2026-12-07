"""共享窗帘展厅贴图上传的授权规格。

漏洞存在时这些用例失败，修复后通过。目录是全店一份（``curtain_products``），
``POST /api/curtain-showroom/products/{id}/maps/{texture|normal|roughness}``
只要求登录，然后把字节和 URL 写进展品行。下一位顾客的列表和贴图 GET
会读到这份共享数据。

规格：
- 可自助注册的非管理员（homeowner / designer / contractor / supplier）
  对任意展品、任意贴图类型的上传必须 403，且不得改共享行。
- 断言打在请求返回之后、用新会话读出的行，以及另一位顾客的
  ``GET /products`` 与 ``GET .../maps/{map_type}``。授权对象若不是
  被写入的那一行（写到别的展品、或先拒绝再落库），用例仍然失败。
- 管理员仍可替换请求路径里点名的那一个贴图，且只改那一行的那一列。
"""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.auth.paseto_handler import create_token
from app.database import async_session
from app.models.curtain_showroom import CurtainProduct, CurtainSeries, CurtainShowroom
from app.models.user import User

MAP_TYPES = ("texture", "normal", "roughness")
ORDINARY_ROLES = ("homeowner", "designer", "contractor", "supplier")


def _map_columns(map_type: str) -> tuple[str, str, str]:
    return (f"{map_type}_url", f"{map_type}_data", f"{map_type}_content_type")


def _row_maps(product: CurtainProduct) -> dict:
    maps = {}
    for map_type in MAP_TYPES:
        url_attr, data_attr, ct_attr = _map_columns(map_type)
        data = getattr(product, data_attr)
        maps[map_type] = {
            "url": getattr(product, url_attr),
            "data": bytes(data) if data is not None else None,
            "content_type": getattr(product, ct_attr),
        }
    return maps


async def _register(client: AsyncClient, role: str) -> tuple[dict, str]:
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": f"139{uuid.uuid4().int % 100000000:08d}",
            "name": f"展厅贴图{role}",
            "password": "test123456",
            "role": role,
        },
    )
    assert resp.status_code == 201, resp.text
    headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
    me = await client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    assert me.json()["role"] == role
    return headers, me.json()["id"]


async def _make_admin_headers() -> dict:
    user_id = str(uuid.uuid4())
    async with async_session() as db:
        db.add(User(
            id=user_id,
            phone=f"138{uuid.uuid4().hex[:8]}",
            name="展厅目录管理员",
            role="admin",
            hashed_password="x",
        ))
        await db.commit()
    return {"Authorization": f"Bearer {create_token(user_id, 'admin')}"}


async def _seed_catalog() -> tuple[str, dict[str, dict]]:
    """两家展厅、四条展品。顾客列表只含第一家展厅里 is_active 的行。"""
    async with async_session() as db:
        primary = CurtainShowroom(name="官渡区帘享空间窗帘布艺经营部", description="共享目录")
        db.add(primary)
        await db.flush()
        primary_series = CurtainSeries(showroom_id=primary.id, name="轻奢提花系列")
        db.add(primary_series)
        await db.flush()

        def add_product(showroom_id: str, series_id: str, sku: str, active: bool, with_maps: bool) -> CurtainProduct:
            product = CurtainProduct(
                showroom_id=showroom_id,
                series_id=series_id,
                name=sku,
                sku=sku,
                fabric="提花",
                color="米白",
                unit="米",
                unit_price=168.0,
                is_active=active,
            )
            if with_maps:
                for map_type in MAP_TYPES:
                    url_attr, data_attr, ct_attr = _map_columns(map_type)
                    setattr(product, data_attr, f"merchant-{sku}-{map_type}".encode())
                    setattr(product, url_attr, f"/catalog/{sku}/{map_type}")
                    setattr(product, ct_attr, "image/png")
            db.add(product)
            return product

        published = add_product(primary.id, primary_series.id, "PUB-MAP-1", True, True)
        empty = add_product(primary.id, primary_series.id, "EMPTY-MAP-1", True, False)
        inactive = add_product(primary.id, primary_series.id, "INACT-MAP-1", False, True)

        other = CurtainShowroom(name="另一展厅", description="非顾客列表锚点")
        db.add(other)
        await db.flush()
        other_series = CurtainSeries(showroom_id=other.id, name="其他系列")
        db.add(other_series)
        await db.flush()
        foreign = add_product(other.id, other_series.id, "FOREIGN-MAP-1", True, True)
        await db.commit()

        listed_ids = {published.id, empty.id}
        catalog = {}
        for product in (published, empty, inactive, foreign):
            catalog[product.id] = {
                "sku": product.sku,
                "is_active": product.is_active,
                "listed": product.id in listed_ids,
                "maps": _row_maps(product),
            }
        return primary.id, catalog


async def _persisted_catalog() -> dict[str, dict]:
    async with async_session() as db:
        result = await db.execute(select(CurtainProduct))
        return {product.id: _row_maps(product) for product in result.scalars().all()}


def _attacker_png(role: str, product_id: str, map_type: str) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + f"attacker-{role}-{product_id}-{map_type}".encode()


async def _victim_sees_original(
    client: AsyncClient, victim_headers: dict, product_id: str, original: dict,
) -> list[str]:
    """下一位顾客从列表和贴图 GET 看到的必须仍是上传前的目录。"""
    problems = []
    if original["listed"]:
        listed = await client.get("/api/curtain-showroom/products", headers=victim_headers)
        if listed.status_code != 200:
            problems.append(f"victim list HTTP {listed.status_code}")
        else:
            row = next((item for item in listed.json() if item["id"] == product_id), None)
            if row is None:
                problems.append(f"victim list missing {original['sku']}")
            else:
                for map_type in MAP_TYPES:
                    if row[f"{map_type}_url"] != original["maps"][map_type]["url"]:
                        problems.append(
                            f"victim list {original['sku']} {map_type}_url="
                            f"{row[f'{map_type}_url']!r}"
                        )
    for map_type in MAP_TYPES:
        fetched = await client.get(
            f"/api/curtain-showroom/products/{product_id}/maps/{map_type}",
            headers=victim_headers,
        )
        expected = original["maps"][map_type]["data"]
        if expected is None:
            if fetched.status_code != 404:
                problems.append(
                    f"victim GET {original['sku']} {map_type} HTTP {fetched.status_code} "
                    f"body={fetched.content[:40]!r}"
                )
        elif fetched.status_code != 200 or fetched.content != expected:
            problems.append(
                f"victim GET {original['sku']} {map_type} HTTP {fetched.status_code} "
                f"body={fetched.content[:40]!r}"
            )
    return problems


@pytest.mark.asyncio
async def test_ordinary_accounts_cannot_replace_shared_curtain_maps(client: AsyncClient):
    """自助注册用户不能改共享展品贴图，下一位顾客仍看到原目录。"""
    _primary_id, catalog = await _seed_catalog()
    victim_headers, victim_id = await _register(client, "homeowner")
    violations = []

    for role in ORDINARY_ROLES:
        attacker_headers, attacker_id = await _register(client, role)
        assert attacker_id != victim_id
        for product_id, original in catalog.items():
            for map_type in MAP_TYPES:
                before = await _persisted_catalog()
                resp = await client.post(
                    f"/api/curtain-showroom/products/{product_id}/maps/{map_type}",
                    files={"file": (
                        "fabric.png",
                        _attacker_png(role, product_id, map_type),
                        "image/png",
                    )},
                    headers=attacker_headers,
                )
                after = await _persisted_catalog()
                label = f"{role} {original['sku']} {map_type}"
                if after != before:
                    changed = [
                        pid for pid, maps in after.items()
                        if maps != before.get(pid)
                    ]
                    violations.append(f"{label} persisted changes on {changed}")
                if resp.status_code != 403:
                    violations.append(f"{label} HTTP {resp.status_code}")
                violations.extend(
                    f"{label}: {problem}"
                    for problem in await _victim_sees_original(
                        client, victim_headers, product_id, original,
                    )
                )

    assert not violations, "shared curtain maps changed for ordinary accounts:\n" + "\n".join(violations)


@pytest.mark.asyncio
async def test_admin_map_upload_replaces_only_the_named_product_map(client: AsyncClient):
    """管理员可以替换路径里点名的那一张贴图，不能波及其他展品或其他贴图。"""
    _primary_id, catalog = await _seed_catalog()
    admin_headers = await _make_admin_headers()
    victim_headers, _victim_id = await _register(client, "homeowner")

    target_id = next(pid for pid, row in catalog.items() if row["sku"] == "PUB-MAP-1")
    target = catalog[target_id]
    png = b"\x89PNG\r\n\x1a\nadmin-normal-only"

    before = await _persisted_catalog()
    resp = await client.post(
        f"/api/curtain-showroom/products/{target_id}/maps/normal",
        files={"file": ("fabric.png", png, "image/png")},
        headers=admin_headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["id"] == target_id
    assert body["normal_url"] == f"/api/curtain-showroom/products/{target_id}/maps/normal"
    assert body["texture_url"] == target["maps"]["texture"]["url"]
    assert body["roughness_url"] == target["maps"]["roughness"]["url"]

    after = await _persisted_catalog()
    stored = after[target_id]
    assert stored["normal"]["data"] == png
    assert stored["normal"]["url"] == f"/api/curtain-showroom/products/{target_id}/maps/normal"
    assert stored["normal"]["content_type"] == "image/png"
    assert stored["texture"] == before[target_id]["texture"]
    assert stored["roughness"] == before[target_id]["roughness"]
    for product_id, maps in before.items():
        if product_id != target_id:
            assert after[product_id] == maps

    fetched = await client.get(
        f"/api/curtain-showroom/products/{target_id}/maps/normal",
        headers=victim_headers,
    )
    assert fetched.status_code == 200
    assert fetched.content == png
    listed = await client.get("/api/curtain-showroom/products", headers=victim_headers)
    assert listed.status_code == 200
    row = next(item for item in listed.json() if item["id"] == target_id)
    assert row["normal_url"] == f"/api/curtain-showroom/products/{target_id}/maps/normal"
    assert row["texture_url"] == target["maps"]["texture"]["url"]
    assert row["roughness_url"] == target["maps"]["roughness"]["url"]
