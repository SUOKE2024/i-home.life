"""入驻审核提交的对象级授权。

这些用例描述 POST /api/crews/{crew_id}/submit 的安全契约：
只有该工程队的 owner_id，或管理员，可以补交执照/保险材料并在驳回后重新入队。
其他已登录用户即使能从工程队列表拿到 crew id，也不能改写这些字段，
也不能把 rejected 打回 pending。

漏洞存在时，非归属人的提交会返回 200 并落库，对应用例失败。
修复后同一请求必须是 403，且目标工程队与调用者自己的工程队都保持原样。
"""

import uuid
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.database import async_session
from app.models.construction_crew import ConstructionCrew

APPLICANT_LICENSE = "APPLICANT-LICENSE-NO"
APPLICANT_LICENSE_TYPE = "营业执照"
APPLICANT_INSURANCE = "APPLICANT-INSURANCE-NO"
ATTACKER_LICENSE = "ATTACKER-LICENSE-NO"
ATTACKER_LICENSE_TYPE = "攻击者执照类型"
ATTACKER_INSURANCE = "ATTACKER-INSURANCE-NO"
# 与 tests/conftest.py 的注册夹具相同，仅用于本地测试账户，不是任何真实口令。
_TEST_PASSWORD = "test123456"

_NON_OWNER_ROLES = ("homeowner", "designer", "contractor", "supplier")


async def _register(client: AsyncClient, role: str = "homeowner") -> tuple[str, dict]:
    phone = f"138{uuid.uuid4().int % 10**8:08d}"
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": phone,
            "name": f"crew-{role}",
            "password": _TEST_PASSWORD,
            "role": role,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return body["user"]["id"], {"Authorization": f"Bearer {body['access_token']}"}


async def _register_admin() -> dict:
    from app.auth.paseto_handler import create_token
    from app.models.user import User

    user_id = str(uuid.uuid4())
    async with async_session() as db:
        db.add(User(
            id=user_id,
            phone=f"137{uuid.uuid4().int % 10**8:08d}",
            name="审核管理员",
            role="admin",
            hashed_password="x",
        ))
        await db.commit()
    return {"Authorization": f"Bearer {create_token(user_id, 'admin')}"}


async def _create_crew(client: AsyncClient, headers: dict, name: str) -> str:
    resp = await client.post(
        "/api/crews",
        json={"name": name, "leader": "刘工", "city": "昆明", "specialties": ["mep"]},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _stamp_crew(
    crew_id: str,
    *,
    owner_id: str | None,
    review_status: str,
    license_no: str = APPLICANT_LICENSE,
    license_type: str = APPLICANT_LICENSE_TYPE,
    insurance_no: str = APPLICANT_INSURANCE,
    review_note: str | None = None,
) -> None:
    async with async_session() as db:
        crew = await db.get(ConstructionCrew, crew_id)
        assert crew is not None
        crew.owner_id = owner_id
        crew.review_status = review_status
        crew.license_no = license_no
        crew.license_type = license_type
        crew.insurance_no = insurance_no
        crew.review_note = review_note
        crew.reviewed_at = datetime.now(timezone.utc) if review_status == "rejected" else None
        await db.commit()


async def _snapshot(crew_id: str) -> dict:
    async with async_session() as db:
        crew = await db.get(ConstructionCrew, crew_id)
        assert crew is not None
        return {
            "owner_id": crew.owner_id,
            "review_status": crew.review_status,
            "review_note": crew.review_note,
            "reviewed_at_set": crew.reviewed_at is not None,
            "license_no": crew.license_no,
            "license_type": crew.license_type,
            "insurance_no": crew.insurance_no,
        }


async def _crew_count() -> int:
    async with async_session() as db:
        result = await db.execute(select(func.count()).select_from(ConstructionCrew))
        return int(result.scalar_one())


def _attacker_materials() -> dict:
    return {
        "license_no": ATTACKER_LICENSE,
        "license_type": ATTACKER_LICENSE_TYPE,
        "insurance_no": ATTACKER_INSURANCE,
    }


def _assert_untouched(before: dict, after: dict) -> None:
    assert after == before


async def _id_from_public_list(client: AsyncClient, headers: dict, crew_id: str) -> str:
    """攻击路径的第一步：任意已登录用户从工程队列表取得目标 id。"""
    listed = await client.get("/api/crews", headers=headers)
    assert listed.status_code == 200, listed.text
    match = next((row for row in listed.json() if row["id"] == crew_id), None)
    assert match is not None, "已登录的非归属人应从列表拿到目标工程队 id"
    assert match["license_no"] == APPLICANT_LICENSE
    assert match["review_status"] in {"pending", "rejected"}
    return match["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", _NON_OWNER_ROLES)
async def test_non_owner_cannot_replace_pending_crew_license(
    client: AsyncClient, role: str,
):
    """待审核工程队的执照与保险号不能被其他已登录用户换掉。"""
    owner_id, owner_headers = await _register(client, "homeowner")
    _stranger_id, stranger_headers = await _register(client, role)
    crew_id = await _create_crew(client, owner_headers, f"待审核-{role}")
    await _stamp_crew(crew_id, owner_id=owner_id, review_status="pending")
    before = await _snapshot(crew_id)
    count_before = await _crew_count()

    target_id = await _id_from_public_list(client, stranger_headers, crew_id)
    resp = await client.post(
        f"/api/crews/{target_id}/submit",
        json=_attacker_materials(),
        headers=stranger_headers,
    )

    assert resp.status_code == 403, resp.text
    assert ATTACKER_LICENSE not in resp.text
    _assert_untouched(before, await _snapshot(crew_id))
    assert await _crew_count() == count_before

    admin_headers = await _register_admin()
    approved = await client.post(
        f"/api/crews/{crew_id}/review",
        json={"action": "approve", "note": "按在档材料通过"},
        headers=admin_headers,
    )
    assert approved.status_code == 200, approved.text
    stored = await _snapshot(crew_id)
    assert stored["review_status"] == "approved"
    assert stored["license_no"] == APPLICANT_LICENSE
    assert stored["license_type"] == APPLICANT_LICENSE_TYPE
    assert stored["insurance_no"] == APPLICANT_INSURANCE


@pytest.mark.asyncio
@pytest.mark.parametrize("role", _NON_OWNER_ROLES)
async def test_non_owner_cannot_requeue_rejected_crew(
    client: AsyncClient, role: str,
):
    """已驳回工程队不能被其他已登录用户换号后打回待审核队列。"""
    owner_id, owner_headers = await _register(client, "contractor")
    _stranger_id, stranger_headers = await _register(client, role)
    crew_id = await _create_crew(client, owner_headers, f"已驳回-{role}")
    await _stamp_crew(
        crew_id,
        owner_id=owner_id,
        review_status="rejected",
        review_note="保险单号无法核验",
    )
    before = await _snapshot(crew_id)
    assert before["reviewed_at_set"] is True

    target_id = await _id_from_public_list(client, stranger_headers, crew_id)
    resp = await client.post(
        f"/api/crews/{target_id}/submit",
        json=_attacker_materials(),
        headers=stranger_headers,
    )

    assert resp.status_code == 403, resp.text
    _assert_untouched(before, await _snapshot(crew_id))

    admin_headers = await _register_admin()
    review = await client.post(
        f"/api/crews/{crew_id}/review",
        json={"action": "approve"},
        headers=admin_headers,
    )
    assert review.status_code == 400, review.text
    stored = await _snapshot(crew_id)
    assert stored["review_status"] == "rejected"
    assert stored["license_no"] == APPLICANT_LICENSE
    assert stored["insurance_no"] == APPLICANT_INSURANCE
    assert stored["review_note"] == "保险单号无法核验"
    assert stored["reviewed_at_set"] is True


@pytest.mark.asyncio
async def test_non_owner_cannot_requeue_rejected_crew_without_new_numbers(
    client: AsyncClient,
):
    """不带新材料的重新提交同样不能把别人的驳回记录打回 pending。"""
    owner_id, owner_headers = await _register(client)
    _stranger_id, stranger_headers = await _register(client, "designer")
    crew_id = await _create_crew(client, owner_headers, "空体重提")
    await _stamp_crew(
        crew_id, owner_id=owner_id, review_status="rejected", review_note="材料不符",
    )
    before = await _snapshot(crew_id)

    resp = await client.post(f"/api/crews/{crew_id}/submit", headers=stranger_headers)

    assert resp.status_code == 403, resp.text
    _assert_untouched(before, await _snapshot(crew_id))


@pytest.mark.asyncio
async def test_non_owner_partial_material_does_not_stick(client: AsyncClient):
    """只提交保险号一项时，其余材料与审核状态也必须保持原值。"""
    owner_id, owner_headers = await _register(client)
    _stranger_id, stranger_headers = await _register(client, "supplier")
    crew_id = await _create_crew(client, owner_headers, "部分材料")
    await _stamp_crew(crew_id, owner_id=owner_id, review_status="pending")
    before = await _snapshot(crew_id)

    resp = await client.post(
        f"/api/crews/{crew_id}/submit",
        json={"insurance_no": ATTACKER_INSURANCE},
        headers=stranger_headers,
    )

    assert resp.status_code == 403, resp.text
    _assert_untouched(before, await _snapshot(crew_id))


@pytest.mark.asyncio
async def test_unbound_crew_is_not_writable_by_a_signed_in_stranger(client: AsyncClient):
    """owner_id 尚未绑定时，其他已登录用户仍不能代交材料或重新入队。"""
    _creator_id, creator_headers = await _register(client)
    _stranger_id, stranger_headers = await _register(client)
    crew_id = await _create_crew(client, creator_headers, "未绑定归属")
    await _stamp_crew(crew_id, owner_id=None, review_status="rejected", review_note="驳回")
    before = await _snapshot(crew_id)

    resp = await client.post(
        f"/api/crews/{crew_id}/submit",
        json=_attacker_materials(),
        headers=stranger_headers,
    )

    assert resp.status_code == 403, resp.text
    _assert_untouched(before, await _snapshot(crew_id))


@pytest.mark.asyncio
async def test_submit_targets_the_authorized_crew_only(client: AsyncClient):
    """调用者名下另有工程队时，对他人 id 的提交不能改到其中任何一个。"""
    attacker_id, attacker_headers = await _register(client, "contractor")
    victim_id, victim_headers = await _register(client, "homeowner")
    attacker_crew = await _create_crew(client, attacker_headers, "攻击者自己的队")
    victim_crew = await _create_crew(client, victim_headers, "受害者的队")
    await _stamp_crew(
        attacker_crew,
        owner_id=attacker_id,
        review_status="pending",
        license_no="OWN-LICENSE",
        license_type="自有执照",
        insurance_no="OWN-INSURANCE",
    )
    await _stamp_crew(
        victim_crew,
        owner_id=victim_id,
        review_status="rejected",
        review_note="已驳回",
    )
    attacker_before = await _snapshot(attacker_crew)
    victim_before = await _snapshot(victim_crew)

    listed_id = await _id_from_public_list(client, attacker_headers, victim_crew)
    resp = await client.post(
        f"/api/crews/{listed_id}/submit",
        json=_attacker_materials(),
        headers=attacker_headers,
    )

    assert resp.status_code == 403, resp.text
    _assert_untouched(attacker_before, await _snapshot(attacker_crew))
    _assert_untouched(victim_before, await _snapshot(victim_crew))


@pytest.mark.asyncio
async def test_owner_submit_updates_only_that_crew(client: AsyncClient):
    """归属人可以更新自己的材料，并只能更新路径上的那一支工程队。"""
    owner_id, owner_headers = await _register(client)
    other_id, other_headers = await _register(client)
    own_crew = await _create_crew(client, owner_headers, "归属人的队")
    other_crew = await _create_crew(client, other_headers, "另一支队")
    await _stamp_crew(own_crew, owner_id=owner_id, review_status="pending")
    await _stamp_crew(
        other_crew,
        owner_id=other_id,
        review_status="rejected",
        review_note="保持驳回",
    )
    other_before = await _snapshot(other_crew)

    resp = await client.post(
        f"/api/crews/{own_crew}/submit",
        json=_attacker_materials(),
        headers=owner_headers,
    )

    assert resp.status_code == 200, resp.text
    stored = await _snapshot(own_crew)
    assert stored["license_no"] == ATTACKER_LICENSE
    assert stored["license_type"] == ATTACKER_LICENSE_TYPE
    assert stored["insurance_no"] == ATTACKER_INSURANCE
    assert stored["review_status"] == "pending"
    assert stored["owner_id"] == owner_id
    _assert_untouched(other_before, await _snapshot(other_crew))


@pytest.mark.asyncio
async def test_owner_can_requeue_own_rejected_crew(client: AsyncClient):
    """归属人可以把自己被驳回的工程队重新送审，并换上新的执照与保险号。"""
    owner_id, owner_headers = await _register(client, "supplier")
    crew_id = await _create_crew(client, owner_headers, "归属人重提")
    await _stamp_crew(
        crew_id, owner_id=owner_id, review_status="rejected", review_note="请补充保险",
    )

    resp = await client.post(
        f"/api/crews/{crew_id}/submit",
        json=_attacker_materials(),
        headers=owner_headers,
    )

    assert resp.status_code == 200, resp.text
    stored = await _snapshot(crew_id)
    assert stored["review_status"] == "pending"
    assert stored["reviewed_at_set"] is False
    assert stored["license_no"] == ATTACKER_LICENSE
    assert stored["insurance_no"] == ATTACKER_INSURANCE
    assert stored["owner_id"] == owner_id


@pytest.mark.asyncio
async def test_admin_submit_updates_only_the_addressed_crew(client: AsyncClient):
    """管理员可以代交材料，写入的必须是路径中的工程队，而不是另一支。"""
    owner_id, owner_headers = await _register(client)
    _other_id, other_headers = await _register(client)
    crew_id = await _create_crew(client, owner_headers, "管理员代交")
    other_crew = await _create_crew(client, other_headers, "未被点名的队")
    await _stamp_crew(
        crew_id, owner_id=owner_id, review_status="rejected", review_note="驳回",
    )
    await _stamp_crew(other_crew, owner_id=owner_id, review_status="pending")
    other_before = await _snapshot(other_crew)
    admin_headers = await _register_admin()

    resp = await client.post(
        f"/api/crews/{crew_id}/submit",
        json=_attacker_materials(),
        headers=admin_headers,
    )

    assert resp.status_code == 200, resp.text
    stored = await _snapshot(crew_id)
    assert stored["review_status"] == "pending"
    assert stored["reviewed_at_set"] is False
    assert stored["license_no"] == ATTACKER_LICENSE
    assert stored["license_type"] == ATTACKER_LICENSE_TYPE
    assert stored["insurance_no"] == ATTACKER_INSURANCE
    assert stored["owner_id"] == owner_id
    _assert_untouched(other_before, await _snapshot(other_crew))


@pytest.mark.asyncio
async def test_submit_without_token_is_unauthorized(client: AsyncClient):
    """未登录不能提交审核。"""
    owner_id, owner_headers = await _register(client)
    crew_id = await _create_crew(client, owner_headers, "匿名提交")
    await _stamp_crew(crew_id, owner_id=owner_id, review_status="pending")
    before = await _snapshot(crew_id)

    resp = await client.post(
        f"/api/crews/{crew_id}/submit",
        json=_attacker_materials(),
    )

    assert resp.status_code == 401, resp.text
    _assert_untouched(before, await _snapshot(crew_id))
