"""产品发布角色门控：拍照确认与批量上传必须与 POST /api/products 一致。

规格（漏洞存在时失败，修复后通过）:
- 已认证的业主 / 设计师 / 施工方不能通过拍照确认或批量上传创建产品。
- 拒绝发生在写入之前：products 表不得新增行。
- 客户端多传的 supplier_id 不能把产品挂到别的供应商。
- 拍照识别与上述两条写路径使用同一道过宽的角色条件，已认证非供应商同样拒绝。
- 供应商与管理员（且账号手机号已绑定供应商档案）仍可发布，
  产品的 supplier_id 必须是该手机号对应的档案，而不是另一条档案。

业主认证走默认 Mock 身份核验（未配置阿里云 AppCode 时）。
设计师 / 施工方的 Mock 核验不会自动通过，测试走管理员审核端点把 is_verified 写成 true，
并清掉进程内用户缓存，等价于缓存 TTL 过期后的下一次请求。
"""

import uuid
from io import BytesIO

import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import func, select

from app.auth import invalidate_user_cache
from app.auth.paseto_handler import create_token
from app.database import async_session
from app.models.product import Product
from app.models.user import User


def _phone() -> str:
    return f"136{uuid.uuid4().int % 100000000:08d}"


def _png() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (1, 1), color="white").save(buf, format="PNG")
    return buf.getvalue()


def _csv_rows() -> bytes:
    # 两行，走与最多 500 行相同的上传处理函数。
    text = (
        "名称,分类,最低价,最高价,单位,描述,标签,库存状态\n"
        "越权地砖,瓷砖,10,20,㎡,描述,标签,in_stock\n"
        "越权涂料,涂料,30,40,桶,描述,标签,in_stock\n"
    )
    return text.encode("utf-8")


async def _register(client: AsyncClient, role: str, phone: str | None = None) -> dict:
    phone = phone or _phone()
    resp = await client.post(
        "/api/auth/register",
        json={"phone": phone, "name": f"角色{role}", "password": "test123456", "role": role},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return {
        "headers": {"Authorization": f"Bearer {body['access_token']}"},
        "phone": phone,
        "user_id": body["user"]["id"],
        "role": role,
    }


async def _admin_headers() -> dict:
    user_id = str(uuid.uuid4())
    async with async_session() as db:
        db.add(User(
            id=user_id,
            phone=_phone(),
            name="审核管理员",
            role="admin",
            hashed_password="x",
        ))
        await db.commit()
    return {"Authorization": f"Bearer {create_token(user_id, 'admin')}"}


async def _create_supplier(client: AsyncClient, headers: dict, phone: str, name: str) -> str:
    resp = await client.post(
        "/api/procurement/suppliers",
        json={"name": name, "category": "tile", "phone": phone, "rating": 3.0},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _product_count() -> int:
    async with async_session() as db:
        return (await db.execute(select(func.count()).select_from(Product))).scalar_one()


async def _products_for_supplier(supplier_id: str) -> list[Product]:
    async with async_session() as db:
        result = await db.execute(select(Product).where(Product.supplier_id == supplier_id))
        return list(result.scalars().all())


async def _submit_identity(client: AsyncClient, headers: dict) -> dict:
    # 18 位占位号，只满足 Mock 核验的长度检查，不是真实证件号。
    resp = await client.post(
        "/api/identity/submit",
        json={"real_name": "测试用户", "id_card": "000000000000000000"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _verify_non_supplier(client: AsyncClient, account: dict) -> None:
    """把非供应商账号变成已认证。业主走 Mock 自动通过；其他角色走管理员审核。"""
    submitted = await _submit_identity(client, account["headers"])
    if account["role"] == "homeowner":
        assert submitted["status"] == "approved", submitted
        return
    assert submitted["status"] == "pending", submitted
    admin = await _admin_headers()
    review = await client.post(
        f"/api/identity/{submitted['id']}/review",
        json={"status": "approved", "review_note": "身份材料齐全"},
        headers=admin,
    )
    assert review.status_code == 200, review.text
    assert review.json()["status"] == "approved"
    # 审核写在另一会话。调用方缓存里仍是提交时的未认证对象，TTL 内会挡住真实库值。
    # 清缓存等于攻击者等到缓存过期后的下一次请求。
    invalidate_user_cache(account["user_id"])


async def _confirm(client: AsyncClient, headers: dict, name: str, supplier_id: str | None = None):
    data = {
        "name": name,
        "category": "tile",
        "description": "规格测试",
        "price_min": "10",
        "price_max": "20",
        "unit": "㎡",
        "stock_status": "in_stock",
        "ai_assisted": "false",
    }
    # 调用方不能指定供应商。多传该字段时，修复后仍只能挂到手机号对应的档案。
    if supplier_id is not None:
        data["supplier_id"] = supplier_id
    return await client.post("/api/products/camera/confirm", data=data, headers=headers)


async def _upload(client: AsyncClient, headers: dict):
    return await client.post(
        "/api/products/batch/upload",
        files={"file": ("products.csv", _csv_rows(), "text/csv")},
        data={"ai_assisted": "false"},
        headers=headers,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["homeowner", "designer", "contractor"])
async def test_verified_non_supplier_cannot_confirm_or_batch_upload(client: AsyncClient, role: str):
    """已认证非供应商不能拍照确认或批量上传，且拒绝前不落库。"""
    account = await _register(client, role)
    own_supplier = await _create_supplier(client, account["headers"], account["phone"], "同号档案")
    other = await _register(client, "homeowner")
    other_supplier = await _create_supplier(client, other["headers"], other["phone"], "他人档案")
    await _verify_non_supplier(client, account)

    me = await client.get("/api/auth/me", headers=account["headers"])
    assert me.status_code == 200, me.text
    assert me.json()["is_verified"] is True
    assert me.json()["role"] == role

    before = await _product_count()

    confirm = await _confirm(
        client, account["headers"], f"越权确认-{role}", supplier_id=other_supplier,
    )
    upload = await _upload(client, account["headers"])
    assert (confirm.status_code, upload.status_code) == (403, 403), (
        confirm.status_code, confirm.text, upload.status_code, upload.text,
    )
    # 拒绝必须发生在写入之前，客户端多传的 supplier_id 也不能落成产品。
    assert await _product_count() == before
    assert await _products_for_supplier(own_supplier) == []
    assert await _products_for_supplier(other_supplier) == []

    # 主创建端点已经是供应商/管理员门控，这里锁定它没有被放宽。
    direct = await client.post(
        "/api/products",
        json={"name": f"越权直建-{role}", "category": "tile"},
        headers=account["headers"],
    )
    assert direct.status_code == 403, direct.text
    assert await _product_count() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["homeowner", "designer", "contractor"])
async def test_verified_non_supplier_cannot_scan(client: AsyncClient, role: str):
    """拍照识别与确认共用过宽条件：已认证非供应商在识别前被拒绝。"""
    account = await _register(client, role)
    await _verify_non_supplier(client, account)
    resp = await client.post(
        "/api/products/camera/scan",
        files={"image": ("product.png", _png(), "image/png")},
        data={"context": "瓷砖"},
        headers=account["headers"],
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_supplier_confirm_and_batch_bind_phone_matched_supplier(client: AsyncClient):
    """供应商仍可发布，且 supplier_id 是手机号命中的档案，忽略客户端多传的另一档案。"""
    account = await _register(client, "supplier")
    own_supplier = await _create_supplier(client, account["headers"], account["phone"], "本人档案")
    other = await _register(client, "supplier")
    other_supplier = await _create_supplier(client, other["headers"], other["phone"], "另一档案")

    confirm = await _confirm(
        client, account["headers"], "供应商地砖", supplier_id=other_supplier,
    )
    assert confirm.status_code == 200, confirm.text
    body = confirm.json()
    assert body["supplier_id"] == own_supplier
    assert body["supplier_id"] != other_supplier
    assert body["user_id"] == account["user_id"]
    assert body["status"] == "draft"
    assert await _products_for_supplier(other_supplier) == []

    upload = await _upload(client, account["headers"])
    # 供应商角色必须通过门控。批量插入当前会因 Product 构造参数失败，
    # 角色修复不改变这一结果，所以这里只要求门控放行且不挂到另一档案。
    assert upload.status_code == 200, upload.text
    assert await _products_for_supplier(other_supplier) == []


@pytest.mark.asyncio
async def test_admin_confirm_and_batch_bind_phone_matched_supplier(client: AsyncClient):
    """管理员与产品创建端点同一门控，手机号仍决定挂靠哪条供应商档案。"""
    user_id = str(uuid.uuid4())
    phone = _phone()
    async with async_session() as db:
        db.add(User(
            id=user_id,
            phone=phone,
            name="产品管理员",
            role="admin",
            hashed_password="x",
            is_verified=False,
        ))
        await db.commit()
    headers = {"Authorization": f"Bearer {create_token(user_id, 'admin')}"}
    own_supplier = await _create_supplier(client, headers, phone, "管理员档案")
    other = await _register(client, "supplier")
    other_supplier = await _create_supplier(client, other["headers"], other["phone"], "他人档案")

    confirm = await _confirm(client, headers, "管理员地砖", supplier_id=other_supplier)
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["supplier_id"] == own_supplier
    assert confirm.json()["user_id"] == user_id

    upload = await _upload(client, headers)
    assert upload.status_code == 200, upload.text
    assert await _products_for_supplier(other_supplier) == []


@pytest.mark.asyncio
async def test_supplier_publish_lists_product_for_other_users(client: AsyncClient):
    """对照：自注册供应商经主创建端点发布后，其他登录用户能在默认市场列表看到。"""
    account = await _register(client, "supplier")
    await _create_supplier(client, account["headers"], account["phone"], "市场档案")
    created = await client.post(
        "/api/products",
        json={"name": "市场在售地砖", "category": "tile", "ai_assisted": False},
        headers=account["headers"],
    )
    assert created.status_code == 200, created.text
    product_id = created.json()["id"]
    assert created.json()["status"] == "draft"

    published = await client.post(f"/api/products/{product_id}/publish", headers=account["headers"])
    assert published.status_code == 200, published.text
    assert published.json()["status"] == "published"

    viewer = await _register(client, "homeowner")
    listed = await client.get("/api/products", headers=viewer["headers"])
    assert listed.status_code == 200, listed.text
    assert any(item["name"] == "市场在售地砖" for item in listed.json())
