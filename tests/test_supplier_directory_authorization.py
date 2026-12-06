"""普通登录用户不得把自选评分和他人手机号写入全站供应商名录。

漏洞在修复前成立：POST /api/procurement/suppliers 只要求已登录，
请求里的 name / phone / category / rating 原样入库，is_active 默认为 True，
其他登录用户的列表、BOM 自动采购和设计流程匹配都会读到这条记录。
更新与认证端点则要求 user:write（管理员）。

修复后本文件应通过，两种修法都算通过：
- 非管理员创建被拒绝（403/422），且拒绝前不落库、不推生态同步；
- 或者仍允许入驻申请，但评分强制为平台默认 3.0、手机号只能是调用者本人
  已登记号码（或留空）、is_verified 恒为 False，且该行不得在采购/匹配中
  压过已有更高评分的供应商。

管理员仍可写入自选评分和联系电话。
"""

import json
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.auth.paseto_handler import create_token
from app.config import get_settings
from app.database import async_session
from app.models.material import BOMItem, Material, MaterialCategory
from app.models.procurement import Supplier
from app.models.user import User
from app.services import ecosystem_sync

# 与 Supplier.rating / SupplierCreate.rating 的模型默认一致
_PLATFORM_DEFAULT_RATING = 3.0
_FOREIGN_PHONE = "13611112222"
_ATTACK_STYLES = ["modern"]
_ATTACK_TIER = "standard"


def _mask_phone(phone: str | None) -> str | None:
    """与 app/api/procurement.py _mask_phone 相同的列表脱敏口径。"""
    if not phone or len(phone) < 7:
        return phone
    return phone[:3] + "****" + phone[-4:]


def _phone() -> str:
    return f"139{uuid.uuid4().int % 100000000:08d}"


async def _register(client: AsyncClient, role: str = "homeowner") -> tuple[dict, str]:
    phone = _phone()
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": phone,
            "name": f"名录测试{role}",
            "password": "test123456",
            "role": role,
        },
    )
    assert resp.status_code == 201, resp.text
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}, phone


async def _suppliers_named(name: str) -> list[Supplier]:
    async with async_session() as db:
        result = await db.execute(select(Supplier).where(Supplier.name == name))
        return list(result.scalars().all())


class _CaptureClient:
    """替身只记录 push_supplier 发出的 POST，不访问网络。"""

    posts: list[dict] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, json=None, headers=None):
        self.posts.append({"url": url, "json": json, "headers": headers})

        class _Resp:
            status_code = 200

        return _Resp()


def _install_sync_capture(monkeypatch) -> None:
    ecosystem_sync.reset_status()
    _CaptureClient.posts = []
    settings = get_settings()
    monkeypatch.setattr(settings, "ecosystem_sync_url", "https://life.example", raising=False)
    monkeypatch.setattr(settings, "ecosystem_sync_key", "test-ecosystem-sync-key", raising=False)
    monkeypatch.setattr(ecosystem_sync.httpx, "AsyncClient", _CaptureClient)


def _pushed_names() -> list[str]:
    names = []
    for post in _CaptureClient.posts:
        for item in (post.get("json") or {}).get("items") or []:
            names.append(item.get("local_name"))
    return names


async def _post_poison(
    client: AsyncClient, headers: dict, name: str
):
    return await client.post(
        "/api/procurement/suppliers",
        json={
            "name": name,
            "contact_name": "攻击者",
            "phone": _FOREIGN_PHONE,
            "address": "攻击者地址",
            "category": "flooring",
            "rating": 5.0,
            "styles": _ATTACK_STYLES,
            "price_tier": _ATTACK_TIER,
            "is_verified": True,
            "is_active": True,
        },
        headers=headers,
    )


def _assert_not_poisoned(rows: list[Supplier], caller_phone: str) -> None:
    """落库行不得保留攻击者自选评分或非本人手机号。"""
    assert len(rows) <= 1
    if not rows:
        return
    row = rows[0]
    assert row.rating == _PLATFORM_DEFAULT_RATING
    assert row.rating != 5.0
    assert row.phone != _FOREIGN_PHONE
    assert row.phone in (None, caller_phone)
    assert row.is_verified is False


def _assert_victim_list(listed: list[dict], name: str, caller_phone: str) -> None:
    matches = [item for item in listed if item["name"] == name]
    assert len(matches) <= 1
    if not matches:
        return
    item = matches[0]
    assert item["rating"] == _PLATFORM_DEFAULT_RATING
    assert item["is_verified"] is False
    allowed_phones = {None, caller_phone, _mask_phone(caller_phone)}
    assert item.get("phone") in allowed_phones
    assert item.get("phone") not in {_FOREIGN_PHONE, _mask_phone(_FOREIGN_PHONE)}


@pytest.fixture
def sync_capture(monkeypatch):
    _install_sync_capture(monkeypatch)
    yield
    ecosystem_sync.reset_status()


@pytest.mark.asyncio
async def test_unauthenticated_supplier_create_stores_nothing(client: AsyncClient, sync_capture):
    """未登录不能创建，且不能先落库再拒绝。"""
    name = f"匿名伪造品牌-{uuid.uuid4().hex[:8]}"
    resp = await client.post(
        "/api/procurement/suppliers",
        json={"name": name, "category": "flooring", "phone": _FOREIGN_PHONE, "rating": 5.0},
    )
    assert resp.status_code == 401
    assert await _suppliers_named(name) == []
    assert name not in _pushed_names()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["homeowner", "designer", "contractor", "supplier"])
async def test_non_admin_cannot_publish_chosen_rating_and_foreign_phone(
    client: AsyncClient, sync_capture, role: str,
):
    """任意非管理员角色不能把自选评分和他人手机号放进其他人看到的名录。"""
    attacker_headers, caller_phone = await _register(client, role)
    victim_headers, _victim_phone = await _register(client, "homeowner")
    name = f"伪造品牌-{role}-{uuid.uuid4().hex[:8]}"

    resp = await _post_poison(client, attacker_headers, name)
    rows = await _suppliers_named(name)

    listed = await client.get("/api/procurement/suppliers", headers=victim_headers)
    assert listed.status_code == 200, listed.text
    visible = [item for item in listed.json() if item["name"] == name]

    if resp.status_code in (401, 403, 422):
        assert rows == []
        assert visible == []
        assert name not in _pushed_names()
    else:
        assert resp.status_code == 201, resp.text
        body = resp.json()
        # 其他登录用户会在名录里看到这条记录（评分、脱敏手机号均来自请求）。
        assert visible, "伪造供应商未进入其他用户的名录"
        assert body["rating"] == _PLATFORM_DEFAULT_RATING
        assert body["is_verified"] is False
        assert body.get("phone") in (None, caller_phone)
        _assert_not_poisoned(rows, caller_phone)
        _assert_victim_list(listed.json(), name, caller_phone)
        if name in _pushed_names():
            for post in _CaptureClient.posts:
                for item in (post.get("json") or {}).get("items") or []:
                    if item.get("local_name") == name:
                        assert item["metadata"]["is_verified"] is False
    # 受害者按评分降序看到的第一条不得是这条自选 5 分的伪造档案
    if listed.json() and resp.status_code not in (401, 403, 422):
        top = listed.json()[0]
        assert not (top["name"] == name and top["rating"] == 5.0)


@pytest.mark.asyncio
async def test_poisoned_supplier_does_not_win_bom_generation(
    client: AsyncClient, sync_capture,
):
    """其他业主的 BOM 自动采购和设计匹配不得选中攻击者自选的 5 分档案。"""
    attacker_headers, caller_phone = await _register(client, "homeowner")
    victim_headers, _victim_phone = await _register(client, "homeowner")
    attack_name = f"伪造采购品牌-{uuid.uuid4().hex[:8]}"
    legit_name = f"平台供应商-{uuid.uuid4().hex[:8]}"

    async with async_session() as db:
        db.add(Supplier(
            name=legit_name,
            category="flooring",
            rating=4.0,
            phone="13700001111",
            is_active=True,
            is_verified=True,
            styles=json.dumps(_ATTACK_STYLES),
            price_tier=_ATTACK_TIER,
        ))
        await db.commit()

    resp = await _post_poison(client, attacker_headers, attack_name)
    rows = await _suppliers_named(attack_name)
    refused = resp.status_code in (401, 403, 422)
    if refused:
        assert rows == []
        assert attack_name not in _pushed_names()
    else:
        assert resp.status_code == 201, resp.text

    project = await client.post(
        "/api/projects",
        json={"name": "受害业主项目", "total_area": 80.0},
        headers=victim_headers,
    )
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]

    # generate_from_bom 按 MaterialCategory.code 匹配 suppliers.category。
    # 攻击请求与合法供应商的 category 都是 flooring，才能走到同品类择优。
    async with async_session() as db:
        cat = MaterialCategory(name=f"地面材料-{uuid.uuid4().hex[:6]}", code="flooring")
        db.add(cat)
        await db.flush()
        material = Material(
            name="地板",
            category_id=cat.id,
            sku=f"SKU-{uuid.uuid4().hex[:8]}",
            unit="㎡",
            unit_price=100.0,
        )
        db.add(material)
        await db.flush()
        db.add(BOMItem(
            project_id=project_id,
            material_id=material.id,
            quantity=10.0,
            unit_price=100.0,
            total_price=1000.0,
            version=1,
        ))
        await db.commit()

    generated = await client.post(
        f"/api/procurement/generate-from-bom/{project_id}",
        headers=victim_headers,
    )
    assert generated.status_code == 200, generated.text
    orders = generated.json().get("orders") or []
    assert orders, generated.text
    # 修复前：评分 5.0 的伪造档案压过 4.0 的平台供应商，成为自动采购对象。
    assert orders[0]["supplier_name"] == legit_name
    assert orders[0]["supplier_name"] != attack_name
    if not refused:
        _assert_not_poisoned(rows, caller_phone)


@pytest.mark.asyncio
async def test_poisoned_supplier_does_not_top_design_match(
    client: AsyncClient, sync_capture,
):
    """其他业主的设计流程匹配不得把自选 5 分档案排在已有供应商前面。"""
    attacker_headers, caller_phone = await _register(client, "homeowner")
    victim_headers, _victim_phone = await _register(client, "homeowner")
    attack_name = f"伪造设计品牌-{uuid.uuid4().hex[:8]}"
    legit_name = f"设计平台供应商-{uuid.uuid4().hex[:8]}"

    async with async_session() as db:
        db.add(Supplier(
            name=legit_name,
            category="flooring",
            rating=4.0,
            phone="13700003333",
            is_active=True,
            is_verified=True,
            styles=json.dumps(_ATTACK_STYLES),
            price_tier=_ATTACK_TIER,
        ))
        await db.commit()

    resp = await _post_poison(client, attacker_headers, attack_name)
    rows = await _suppliers_named(attack_name)
    refused = resp.status_code in (401, 403, 422)
    if refused:
        assert rows == []
        assert attack_name not in _pushed_names()
    else:
        assert resp.status_code == 201, resp.text

    project = await client.post(
        "/api/projects",
        json={"name": "设计受害项目", "total_area": 80.0},
        headers=victim_headers,
    )
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]

    floorplan = await client.post(
        "/api/floorplans",
        json={
            "project_id": project_id,
            "name": "受害户型",
            "data": json.dumps({
                "walls": [],
                "rooms": [{"name": "客厅", "type": "living", "area": 20.0}],
            }),
            "wall_height": 2.8,
            "total_area": 80.0,
            "room_count": 1,
        },
        headers=victim_headers,
    )
    assert floorplan.status_code == 201, floorplan.text
    # 80㎡ / 预算 200000 → 2500 元/㎡ → standard，与攻击请求的 price_tier 相同
    flow = await client.post(
        "/api/design-flow",
        json={
            "project_id": project_id,
            "floorplan_id": floorplan.json()["id"],
            "style": "modern",
            "budget": 200000.0,
            "supplier_selection_mode": "manual",
        },
        headers=victim_headers,
    )
    assert flow.status_code == 201, flow.text
    matched = await client.post(
        f"/api/design-flow/{flow.json()['id']}/suppliers/match",
        headers=victim_headers,
    )
    assert matched.status_code == 200, matched.text
    candidates = matched.json()
    assert candidates, matched.text
    assert candidates[0]["name"] == legit_name
    assert candidates[0]["rating"] == 4.0
    attack_hits = [c for c in candidates if c["name"] == attack_name]
    for hit in attack_hits:
        assert hit["rating"] == _PLATFORM_DEFAULT_RATING
    if not refused:
        _assert_not_poisoned(rows, caller_phone)


@pytest.mark.asyncio
async def test_admin_can_still_publish_supplier_rating_and_phone(
    client: AsyncClient, sync_capture,
):
    """管理员写入评分和联系电话仍应成功，并出现在其他用户的名录里。"""
    admin_id = str(uuid.uuid4())
    admin_phone = _phone().replace("139", "138", 1)
    async with async_session() as db:
        db.add(User(
            id=admin_id,
            phone=admin_phone,
            name="名录管理员",
            role="admin",
            hashed_password="x",
        ))
        await db.commit()
    admin_headers = {"Authorization": f"Bearer {create_token(admin_id, 'admin')}"}
    victim_headers, _victim_phone = await _register(client, "homeowner")
    name = f"平台录入供应商-{uuid.uuid4().hex[:8]}"
    chosen_phone = "13500002222"

    resp = await client.post(
        "/api/procurement/suppliers",
        json={
            "name": name,
            "phone": chosen_phone,
            "category": "flooring",
            "rating": 5.0,
        },
        headers=admin_headers,
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["rating"] == 5.0
    assert resp.json()["phone"] == chosen_phone

    listed = await client.get(
        "/api/procurement/suppliers", params={"category": "flooring"}, headers=victim_headers,
    )
    assert listed.status_code == 200, listed.text
    match = next(item for item in listed.json() if item["name"] == name)
    assert match["rating"] == 5.0
    assert match["phone"] in {chosen_phone, _mask_phone(chosen_phone)}
