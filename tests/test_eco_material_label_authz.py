"""环保标签与一板一码的授权缺口。

共享材料目录没有归属字段。自助注册可以成为 homeowner / designer /
contractor / supplier，不能成为 admin。这些账号不是材料的所有者。
他们不得为目录材料写入环保等级或认证，也不得创建产地/厂商溯源。
拒绝之后不得留下记录：同一调用方的合规报告仍须判定不合规，另一名
已登录用户查询时也看不到伪造的等级、认证、产地或厂商。

材料模型没有 supplier_id / owner_id。仅因角色是 supplier（默认拥有
material:write）就写入请求体里的 material_id，仍是越权。管理员可以
登记标签；那是合规规则读取的受信任记录。

漏洞仍在时，下面带 untrusted 的用例失败（写入返回 201/200，合规报告
把 ENF/E0 加上任意非「无认证」字符串判为通过）。修复后这些用例通过。
"""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.material import Material, MaterialCategory
from app.models.user import User
from app.services import eco_material_service

FORGED_CERT = "caller-supplied-not-a-certificate"
FORGED_ORIGIN = "forged-origin"
FORGED_VENDOR = "forged-vendor"
UNTRUSTED_ROLES = ("homeowner", "designer", "contractor", "supplier")


def _phone() -> str:
    return f"139{uuid.uuid4().int % 10**8:08d}"


async def _register(client: AsyncClient, role: str = "homeowner") -> dict:
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": _phone(),
            "name": f"eco-{role}",
            "password": "test123456",
            "role": role,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["user"]["role"] == role
    return {"Authorization": f"Bearer {body['access_token']}"}


async def _seed_material(db_session: AsyncSession, sku: str, name: str) -> str:
    category = MaterialCategory(name=f"cat-{sku}", code=f"code-{sku}")
    db_session.add(category)
    await db_session.commit()
    await db_session.refresh(category)
    material = Material(
        category_id=category.id,
        name=name,
        sku=sku,
        unit="㎡",
        unit_price=120.0,
        brand="catalog-brand",
    )
    db_session.add(material)
    await db_session.commit()
    await db_session.refresh(material)
    return material.id


async def _material_id_from_shared_list(client: AsyncClient, headers: dict, sku: str) -> str:
    listed = await client.get("/api/materials", headers=headers)
    assert listed.status_code == 200, listed.text
    matches = [row for row in listed.json() if row["sku"] == sku]
    assert matches, "shared catalog did not return the target material"
    return matches[0]["id"]


async def _assert_label_state(
    client: AsyncClient,
    reader_headers: dict,
    material_id: str,
    *,
    expect_missing: bool,
    eco_grade: str = "E1",
    certification: str = "无认证",
) -> None:
    detail = await client.get(f"/api/eco-materials/certs/{material_id}", headers=reader_headers)
    if expect_missing:
        assert detail.status_code == 404, detail.text
    else:
        assert detail.status_code == 200, detail.text
        saved = detail.json()
        assert saved["material_id"] == material_id
        assert saved["eco_grade"] == eco_grade
        assert saved["certification"] == certification
        assert saved["certification"] != FORGED_CERT
        assert saved.get("henf_grade") != "HENF"

    report = await client.post(
        "/api/eco-materials/validate",
        json={"material_ids": [material_id]},
        headers=reader_headers,
    )
    assert report.status_code == 200, report.text
    body = report.json()
    assert body["compliant_count"] == 0
    item = body["items"][0]
    assert item["material_id"] == material_id
    assert item["compliant"] is False
    assert item["eco_grade"] == eco_grade
    assert item["certification"] == certification
    assert item["note"] != "符合 HC-003 环保等级硬约束"

    by_grade = await client.get(
        f"/api/eco-materials/materials?grade={eco_grade if eco_grade in {'ENF', 'E0'} else 'ENF'}",
        headers=reader_headers,
    )
    assert by_grade.status_code == 200, by_grade.text
    assert all(row["material_id"] != material_id for row in by_grade.json())


@pytest.mark.parametrize("role,eco_grade", [
    ("homeowner", "ENF"),
    ("designer", "ENF"),
    ("contractor", "E0"),
    ("supplier", "E0"),
])
async def test_untrusted_user_cannot_certify_shared_material(
    client: AsyncClient,
    db_session: AsyncSession,
    role: str,
    eco_grade: str,
):
    """自注册用户不能给共享目录材料打上 ENF/E0 并使合规报告通过。"""
    material_id = await _seed_material(db_session, f"SKU-{role}-{eco_grade}", "共享板材")
    attacker = await _register(client, role)
    seen_id = await _material_id_from_shared_list(client, attacker, f"SKU-{role}-{eco_grade}")
    assert seen_id == material_id

    resp = await client.post(
        "/api/eco-materials/certs",
        json={
            "material_id": seen_id,
            "eco_grade": eco_grade,
            "certification": FORGED_CERT,
            "source": "third_party",
            "henf_grade": "HENF",
        },
        headers=attacker,
    )
    assert resp.status_code == 403, resp.text

    reader = await _register(client, "homeowner")
    await _assert_label_state(client, attacker, seen_id, expect_missing=True)
    await _assert_label_state(client, reader, seen_id, expect_missing=True)


@pytest.mark.parametrize("role,eco_grade", [
    ("homeowner", "ENF"),
    ("supplier", "E0"),
])
async def test_untrusted_user_cannot_replace_existing_eco_label(
    client: AsyncClient,
    db_session: AsyncSession,
    role: str,
    eco_grade: str,
):
    """已有标签时，同一写入端点的更新路径也不得改成调用方自报的等级。"""
    material_id = await _seed_material(db_session, f"SKU-UPD-{role}", "已登记板材")
    sibling_id = await _seed_material(db_session, f"SKU-SIB-{role}", "相邻板材")
    await eco_material_service.assign_cert(
        db_session,
        material_id,
        eco_grade="E1",
        certification="无认证",
        source="manufacturer",
    )
    attacker = await _register(client, role)
    seen_id = await _material_id_from_shared_list(client, attacker, f"SKU-UPD-{role}")
    assert seen_id == material_id

    resp = await client.post(
        "/api/eco-materials/certs",
        json={
            "material_id": seen_id,
            "eco_grade": eco_grade,
            "certification": FORGED_CERT,
            "source": "third_party",
            "henf_grade": "HENF",
        },
        headers=attacker,
    )
    assert resp.status_code == 403, resp.text

    reader = await _register(client, "designer")
    await _assert_label_state(
        client, attacker, seen_id, expect_missing=False,
        eco_grade="E1", certification="无认证",
    )
    await _assert_label_state(
        client, reader, seen_id, expect_missing=False,
        eco_grade="E1", certification="无认证",
    )
    sibling = await client.get(f"/api/eco-materials/certs/{sibling_id}", headers=reader)
    assert sibling.status_code == 404, sibling.text


@pytest.mark.parametrize("role", UNTRUSTED_ROLES)
async def test_untrusted_user_cannot_forge_board_trace(
    client: AsyncClient,
    db_session: AsyncSession,
    role: str,
):
    """自注册用户不能写入一板一码，其他用户按编码查询也得不到伪造产地和厂商。"""
    material_id = await _seed_material(db_session, f"SKU-BOARD-{role}", "溯源板材")
    attacker = await _register(client, role)
    seen_id = await _material_id_from_shared_list(client, attacker, f"SKU-BOARD-{role}")
    assert seen_id == material_id
    board_code = f"BOARD-{role}"

    resp = await client.post(
        "/api/eco-materials/boards",
        json={
            "board_code": board_code,
            "material_id": seen_id,
            "batch_no": "BATCH-FORGED",
            "origin": FORGED_ORIGIN,
            "vendor": FORGED_VENDOR,
            "produced_at": "2026-07-01T00:00:00Z",
            "logistics": {"stages": [{"stage": "forged", "location": FORGED_ORIGIN}]},
            "henf_grade": "ENF",
        },
        headers=attacker,
    )
    assert resp.status_code == 403, resp.text

    reader = await _register(client, "contractor")
    for headers in (attacker, reader):
        lookup = await client.get(f"/api/eco-materials/boards/{board_code}", headers=headers)
        assert lookup.status_code == 404, lookup.text
        listed = await client.get("/api/eco-materials/boards", headers=headers)
        assert listed.status_code == 200, listed.text
        assert all(row["board_code"] != board_code for row in listed.json())
        assert all(row["origin"] != FORGED_ORIGIN for row in listed.json())
        assert all(row["vendor"] != FORGED_VENDOR for row in listed.json())


async def test_admin_can_record_eco_label_used_by_compliance(
    client: AsyncClient,
    db_session: AsyncSession,
):
    """管理员登记的标签才进入合规报告。自注册用户仍不能改写这条记录。"""
    from app.auth.paseto_handler import create_token
    from app.database import async_session

    material_id = await _seed_material(db_session, "SKU-ADMIN", "管理员登记板材")
    admin_id = str(uuid.uuid4())
    async with async_session() as db:
        db.add(User(
            id=admin_id,
            phone=_phone(),
            name="eco-admin",
            role="admin",
            hashed_password="x",
        ))
        await db.commit()
    admin = {"Authorization": f"Bearer {create_token(admin_id, 'admin')}"}

    resp = await client.post(
        "/api/eco-materials/certs",
        json={
            "material_id": material_id,
            "eco_grade": "ENF",
            "certification": "绿色建材产品认证",
            "source": "third_party",
        },
        headers=admin,
    )
    assert resp.status_code == 201, resp.text

    report = await client.post(
        "/api/eco-materials/validate",
        json={"material_ids": [material_id]},
        headers=admin,
    )
    assert report.status_code == 200, report.text
    item = report.json()["items"][0]
    assert item["compliant"] is True
    assert item["eco_grade"] == "ENF"
    assert item["certification"] == "绿色建材产品认证"

    attacker = await _register(client, "supplier")
    overwrite = await client.post(
        "/api/eco-materials/certs",
        json={
            "material_id": material_id,
            "eco_grade": "E0",
            "certification": FORGED_CERT,
            "source": "third_party",
        },
        headers=attacker,
    )
    assert overwrite.status_code == 403, overwrite.text

    reader = await _register(client, "homeowner")
    detail = await client.get(f"/api/eco-materials/certs/{material_id}", headers=reader)
    assert detail.status_code == 200, detail.text
    assert detail.json()["eco_grade"] == "ENF"
    assert detail.json()["certification"] == "绿色建材产品认证"
    kept = await client.post(
        "/api/eco-materials/validate",
        json={"material_ids": [material_id]},
        headers=reader,
    )
    assert kept.status_code == 200, kept.text
    assert kept.json()["items"][0]["compliant"] is True
    assert kept.json()["items"][0]["certification"] == "绿色建材产品认证"
