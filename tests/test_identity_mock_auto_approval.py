"""未配置身份核验服务商时，业主提交实名不得被自动标为已认证。

漏洞存在时这些用例失败：默认空的阿里云 AppCode 会走本地 mock，
只要姓名不少于 2 个字且证件号长度为 15 或 18，业主申请就会被批准，
用户 is_verified 被写成 True。任务申领、拍照上架和批量产品接口把该标志
当作已完成的身份核验。修复后申请保持 pending，用户保持未认证，上述门禁仍拒绝。
"""

import uuid
from io import BytesIO

import pytest
from httpx import AsyncClient
from PIL import Image
from sqlalchemy import select

from app.auth import invalidate_user_cache
from app.auth.paseto_handler import create_token
from app.config import Settings, get_settings
from app.database import async_session
from app.models.product import Product
from app.models.user import User
from app.services import identity_service


# 合成测试证件号，只满足长度，不对应真实证件。
_ID_18 = "110101199001011234"
_ID_15 = "110101900101123"


def _png() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (1, 1), color="white").save(buf, format="PNG")
    return buf.getvalue()


def _csv() -> bytes:
    return (
        "产品名称,品类,描述,最低价,最高价,单位,标签,库存状态\n"
        "测试瓷砖,tile,描述,10,20,个,标签,in_stock\n"
    ).encode()


@pytest.fixture
def unconfigured_identity_provider(monkeypatch):
    """身份核验按产品默认：阿里云 AppCode 为空，因此会选中本地 mock。"""
    settings = get_settings()
    monkeypatch.setattr(settings, "aliyun_id_verify_appcode", "")
    monkeypatch.setattr(identity_service.settings, "aliyun_id_verify_appcode", "")
    assert Settings.model_fields["aliyun_id_verify_appcode"].default == ""
    assert identity_service.settings.aliyun_id_verify_appcode == ""


async def _register(client: AsyncClient, role: str = "homeowner") -> tuple[str, dict]:
    phone = f"137{uuid.uuid4().int % 10**8:08d}"
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": phone,
            "name": "实名测试",
            "password": "test123456",
            "role": role,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    headers = {"Authorization": f"Bearer {body['access_token']}"}
    return body["user"]["id"], headers


async def _submit(client: AsyncClient, headers: dict, id_card: str) -> dict:
    resp = await client.post(
        "/api/identity/submit",
        json={"real_name": "测试", "id_card": id_card},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _user_verified(user_id: str) -> bool:
    invalidate_user_cache(user_id)
    async with async_session() as db:
        user = (await db.execute(select(User).where(User.id == user_id))).scalar_one()
        return bool(user.is_verified)


async def _product_count(user_id: str) -> int:
    async with async_session() as db:
        rows = (
            await db.execute(select(Product.id).where(Product.user_id == user_id))
        ).scalars().all()
        return len(rows)


async def _register_admin() -> dict:
    user_id = str(uuid.uuid4())
    async with async_session() as db:
        db.add(User(
            id=user_id,
            phone=f"136{uuid.uuid4().int % 10**8:08d}",
            name="管理员测试",
            role="admin",
            hashed_password="x",
        ))
        await db.commit()
    return {"Authorization": f"Bearer {create_token(user_id, 'admin')}"}


def _assert_not_auto_approved(body: dict) -> None:
    assert body["status"] == "pending"
    assert body["verified_at"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("id_card", [_ID_18, _ID_15])
async def test_unconfigured_provider_does_not_approve_homeowner(
    client: AsyncClient, unconfigured_identity_provider, id_card: str,
):
    """业主用任意合长度姓名和证件号提交后，申请保持待审，账号不被标为已认证。"""
    user_id, headers = await _register(client)
    body = await _submit(client, headers, id_card)
    _assert_not_auto_approved(body)

    status = await client.get("/api/identity/status", headers=headers)
    assert status.status_code == 200
    assert status.json()["is_verified"] is False
    assert status.json()["status"] == "pending"

    # 同一进程内的后续请求（用户缓存仍热）也不得读到已认证。
    me = await client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["is_verified"] is False

    # 缓存过期或换一个进程重新读库，结果相同。
    assert await _user_verified(user_id) is False
    me_again = await client.get("/api/auth/me", headers=headers)
    assert me_again.json()["is_verified"] is False


@pytest.mark.asyncio
async def test_resubmit_after_rejection_stays_pending(
    client: AsyncClient, unconfigured_identity_provider,
):
    """被拒绝后再次提交仍走同一核验分支，未配置服务商时不得再次自动通过。"""
    user_id, headers = await _register(client)
    first = await _submit(client, headers, _ID_18)

    admin = await _register_admin()
    review = await client.post(
        f"/api/identity/{first['id']}/review",
        json={"status": "rejected", "review_note": "证件无法核验"},
        headers=admin,
    )
    assert review.status_code == 200, review.text
    assert review.json()["status"] == "rejected"

    again = await _submit(client, headers, _ID_18)
    _assert_not_auto_approved(again)
    _assert_not_auto_approved(first)
    assert await _user_verified(user_id) is False


@pytest.mark.asyncio
async def test_mock_identity_does_not_unlock_task_claim(
    client: AsyncClient, unconfigured_identity_provider,
):
    """任务申领把 is_verified 当作已完成的实名核验。伪造提交不得让申领成功。"""
    _, owner_headers = await _register(client)
    project = await client.post(
        "/api/projects",
        json={"name": "待申领项目", "total_area": 80.0},
        headers=owner_headers,
    )
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]

    created = []
    for claim_role in (None, "homeowner"):
        task = await client.post(
            "/api/tasks",
            json={
                "project_id": project_id,
                "task_type": "design",
                "title": f"申领门禁 {claim_role}",
                "assigned_agent": "designer",
                "claimable": True,
                "claim_role": claim_role,
            },
            headers=owner_headers,
        )
        assert task.status_code == 200, task.text
        created.append(task.json())

    attacker_id, attacker_headers = await _register(client)
    await _submit(client, attacker_headers, _ID_18)

    # 提交请求刚结束，认证对象仍在进程缓存里。
    warm = await client.post(
        "/api/tasks/claim",
        json={"task_id": created[0]["id"]},
        headers=attacker_headers,
    )
    assert warm.status_code == 403
    assert "实名" in warm.json()["detail"]

    # 缓存失效后从数据库重新加载，仍不得申领。
    assert await _user_verified(attacker_id) is False
    cold = await client.post(
        "/api/tasks/claim",
        json={"task_id": created[1]["id"]},
        headers=attacker_headers,
    )
    assert cold.status_code == 403

    listed = await client.get(f"/api/tasks/project/{project_id}", headers=owner_headers)
    assert listed.status_code == 200
    by_id = {item["id"]: item for item in listed.json()["tasks"]}
    for task in created:
        assert by_id[task["id"]]["status"] == "pending"
        assert by_id[task["id"]]["assigned_user_id"] is None


@pytest.mark.asyncio
async def test_mock_identity_does_not_unlock_camera_scan(
    client: AsyncClient, unconfigured_identity_provider,
):
    """拍照识别在读图之前就检查 is_verified。伪造实名不得拿到识别结果。"""
    _, headers = await _register(client)
    await _submit(client, headers, _ID_18)
    scan = await client.post(
        "/api/products/camera/scan",
        files={"image": ("product.png", _png(), "image/png")},
        data={"context": "瓷砖"},
        headers=headers,
    )
    assert scan.status_code == 403


@pytest.mark.asyncio
async def test_mock_identity_does_not_unlock_camera_product_endpoints(
    client: AsyncClient, unconfigured_identity_provider,
):
    """确认上架对非供应商要求 is_verified。伪造实名不得通过，也不得先写入产品。"""
    user_id, headers = await _register(client)
    phone = (await client.get("/api/auth/me", headers=headers)).json()["phone"]
    supplier = await client.post(
        "/api/procurement/suppliers",
        json={"name": "自建供应商", "category": "tile", "rating": 4.0, "phone": phone},
        headers=headers,
    )
    assert supplier.status_code == 201, supplier.text

    await _submit(client, headers, _ID_18)

    confirm = await client.post(
        "/api/products/camera/confirm",
        data={
            "name": "防滑地砖",
            "category": "tile",
            "description": "描述",
            "price_min": "50",
            "price_max": "80",
            "unit": "㎡",
            "ai_assisted": "false",
        },
        headers=headers,
    )
    assert confirm.status_code == 403
    assert await _product_count(user_id) == 0

    # 缓存过期后再确认一次，避免只拦住了内存里的旧对象。
    assert await _user_verified(user_id) is False
    confirm_again = await client.post(
        "/api/products/camera/confirm",
        data={"name": "防滑地砖", "category": "tile", "ai_assisted": "false"},
        headers=headers,
    )
    assert confirm_again.status_code == 403
    assert await _product_count(user_id) == 0


@pytest.mark.asyncio
async def test_mock_identity_does_not_unlock_batch_product_upload(
    client: AsyncClient, unconfigured_identity_provider,
):
    """批量上传与拍照上架共用同一 is_verified 门禁。"""
    user_id, headers = await _register(client)
    phone = (await client.get("/api/auth/me", headers=headers)).json()["phone"]
    supplier = await client.post(
        "/api/procurement/suppliers",
        json={"name": "批量供应商", "category": "tile", "rating": 4.0, "phone": phone},
        headers=headers,
    )
    assert supplier.status_code == 201, supplier.text

    await _submit(client, headers, _ID_15)

    upload = await client.post(
        "/api/products/batch/upload",
        files={"file": ("products.csv", _csv(), "text/csv")},
        data={"ai_assisted": "false"},
        headers=headers,
    )
    assert upload.status_code == 403
    assert await _product_count(user_id) == 0

    assert await _user_verified(user_id) is False
    upload_again = await client.post(
        "/api/products/batch/upload",
        files={"file": ("products.csv", _csv(), "text/csv")},
        data={"ai_assisted": "false"},
        headers=headers,
    )
    assert upload_again.status_code == 403
    assert await _product_count(user_id) == 0
