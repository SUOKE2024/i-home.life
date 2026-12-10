"""展厅权益兑换记录的授权规格。

漏洞仍在时这些用例失败：任意已登录用户可以列出工程队，再读取每条付费展厅
兑换记录里的付款账号 id、权益类型和实扣积分。修复后应通过——记录只返回给
该工程队的权益归属账号和管理员；若展厅仍要公开「有生效权益」，响应里不得
出现付款账号 id 或实扣积分。

只覆盖读记录这条缺口。兑换接口本身已限制归属账号/管理员，作品集接口不返回
兑换记录，二者不在本文件断言范围内。
"""

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.models.user import User
from tests.test_crews import (
    _create_benefit_item,
    _create_crew,
    _fund_user,
    _get_user_id,
    _register_admin,
    _register_user,
)

_OWNER_POINTS = 1733
_ADMIN_POINTS = 2841


def _leaks_purchase(resp, payer_ids: set[str], points: set[int]) -> bool:
    """响应是否带出付款账号或实扣积分（数字按值比较，账号 id 按完整匹配）。"""
    try:
        payload = resp.json()
    except Exception:
        payload = resp.text

    def walk(value) -> bool:
        if isinstance(value, dict):
            return any(walk(item) for item in value.values())
        if isinstance(value, list):
            return any(walk(item) for item in value)
        if isinstance(value, str):
            return value in payer_ids
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        return int(value) in points and float(value) == int(value)

    return walk(payload)


def _assert_purchase_hidden(resp, payer_ids: set[str], points: set[int]) -> None:
    """未授权读取：拒绝，或返回不含付款账号与实扣积分的公开标记。"""
    assert resp.status_code in (200, 403, 404), resp.text
    assert not _leaks_purchase(resp, payer_ids, points), resp.text


def _assert_purchase_visible(resp, payer_id: str, points: int, benefit_type: str) -> None:
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert isinstance(rows, list)
    assert any(
        row.get("user_id") == payer_id
        and row.get("points_spent") == points
        and row.get("benefit_type") == benefit_type
        for row in rows
    ), resp.text


async def _bind_owner(client: AsyncClient, crew_id: str, owner_id: str, admin_headers: dict) -> None:
    resp = await client.patch(
        f"/api/crews/{crew_id}",
        json={"owner_id": owner_id},
        headers=admin_headers,
    )
    assert resp.status_code == 200, resp.text


async def _redeem(
    client: AsyncClient,
    crew_id: str,
    item_id: str,
    headers: dict,
    points: int,
    benefit_type: str,
) -> None:
    resp = await client.post(
        f"/api/crews/{crew_id}/benefits/redeem",
        json={"item_id": item_id},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["user_id"]
    assert body["points_spent"] == points
    assert body["benefit_type"] == benefit_type


async def _admin_user_id(db_session) -> str:
    result = await db_session.execute(select(User).where(User.role == "admin"))
    return result.scalar_one().id


async def _setup_two_paid_crews(client: AsyncClient, db_session):
    """归属账号与管理员各为一支工程队兑换置顶，并下架商品、改掉目录标价。

    返回 (admin_headers, owner_headers, owner_id, admin_id, crew_owner, crew_admin)。
    """
    owner_headers, owner_phone = await _register_user(client, "权益归属人")
    owner_id = await _get_user_id(db_session, owner_phone)
    admin_headers = await _register_admin(client)
    admin_id = await _admin_user_id(db_session)

    crew_owner = await _create_crew(client, owner_headers, "归属账号付费队")
    crew_admin = await _create_crew(client, owner_headers, "管理员代付队")
    await _bind_owner(client, crew_owner, owner_id, admin_headers)
    await _bind_owner(client, crew_admin, owner_id, admin_headers)

    owner_item = await _create_benefit_item(
        db_session, "showroom_featured", "作品集置顶·归属", _OWNER_POINTS,
    )
    admin_item = await _create_benefit_item(
        db_session, "showroom_featured", "作品集置顶·代付", _ADMIN_POINTS,
    )
    # 两笔不能同时为 active 的同一 benefit_type 落在同一工程队，故分属两支队伍。
    await _fund_user(db_session, owner_id, _OWNER_POINTS)
    await _fund_user(db_session, admin_id, _ADMIN_POINTS)
    await _redeem(
        client, crew_owner, owner_item.id, owner_headers, _OWNER_POINTS, "showroom_featured",
    )
    await _redeem(
        client, crew_admin, admin_item.id, admin_headers, _ADMIN_POINTS, "showroom_featured",
    )

    # 目录标价改掉并下架后，商城列表不再等于历史实扣。
    owner_item.is_active = False
    admin_item.is_active = False
    owner_item.points_required = 50
    admin_item.points_required = 60
    await db_session.commit()

    return admin_headers, owner_headers, owner_id, admin_id, crew_owner, crew_admin


@pytest.mark.asyncio
async def test_ordinary_user_cannot_collect_benefit_payer_and_points_from_showroom(
    client: AsyncClient, db_session,
):
    """攻击路径：普通账号注册 → 列出展厅工程队 → 逐个读取权益记录。"""
    admin_headers, owner_headers, owner_id, admin_id, crew_owner, crew_admin = (
        await _setup_two_paid_crews(client, db_session)
    )
    payer_ids = {owner_id, admin_id}
    points = {_OWNER_POINTS, _ADMIN_POINTS}

    stranger_headers, stranger_phone = await _register_user(client, "展厅访客")
    stranger_id = await _get_user_id(db_session, stranger_phone)
    stranger_row = await db_session.execute(select(User).where(User.id == stranger_id))
    stranger_user = stranger_row.scalar_one()
    assert stranger_user.role == "homeowner"
    assert stranger_id not in payer_ids

    # 同一笔实扣在积分兑换记录上只属于付款人，访客拿不到。
    own_redemptions = await client.get("/api/points/redemptions", headers=stranger_headers)
    assert own_redemptions.status_code == 200, own_redemptions.text
    assert not _leaks_purchase(own_redemptions, payer_ids, points)

    mall = await client.get("/api/points/mall", params={"category": "vip"}, headers=stranger_headers)
    assert mall.status_code == 200, mall.text
    assert not _leaks_purchase(mall, payer_ids, points)

    before_owner = await client.get(f"/api/crews/{crew_owner}/benefits", headers=owner_headers)
    before_admin = await client.get(f"/api/crews/{crew_admin}/benefits", headers=admin_headers)
    _assert_purchase_visible(before_owner, owner_id, _OWNER_POINTS, "showroom_featured")
    _assert_purchase_visible(before_admin, admin_id, _ADMIN_POINTS, "showroom_featured")

    listed = await client.get("/api/crews", headers=stranger_headers)
    assert listed.status_code == 200, listed.text
    listed_ids = {row["id"] for row in listed.json()}
    assert {crew_owner, crew_admin} <= listed_ids

    for crew_id in listed_ids:
        history = await client.get(f"/api/crews/{crew_id}/benefits", headers=stranger_headers)
        _assert_purchase_hidden(history, payer_ids, points)

    # 读取被拒绝之前不得改写兑换记录。
    after_owner = await client.get(f"/api/crews/{crew_owner}/benefits", headers=owner_headers)
    after_admin = await client.get(f"/api/crews/{crew_admin}/benefits", headers=admin_headers)
    assert after_owner.json() == before_owner.json()
    assert after_admin.json() == before_admin.json()


@pytest.mark.asyncio
async def test_benefit_history_authorization_is_bound_to_the_requested_crew(
    client: AsyncClient, db_session,
):
    """授权对象必须是路径上的那支工程队。

    归属账号能读自己的记录；把本人队伍 id 放在查询参数里、路径换成另一支
    已付费队伍时，仍不得读到后者的付款账号和实扣积分。只核对「调用者名下有
    某支队伍」再按路径返回记录的修复，不能通过本用例。
    """
    admin_headers, owner_headers, owner_id, admin_id, crew_owner, crew_admin = (
        await _setup_two_paid_crews(client, db_session)
    )
    other_headers, other_phone = await _register_user(client, "另一支队伍的归属人")
    other_id = await _get_user_id(db_session, other_phone)
    other_crew = await _create_crew(client, other_headers, "另一支未代付队")
    await _bind_owner(client, other_crew, other_id, admin_headers)

    own_history = await client.get(f"/api/crews/{other_crew}/benefits", headers=other_headers)
    assert own_history.status_code == 200, own_history.text
    assert own_history.json() == []

    # 查询参数指向调用者自己的队伍，路径指向管理员代付的队伍。
    crossed = await client.get(
        f"/api/crews/{crew_admin}/benefits",
        params={"crew_id": other_crew},
        headers=other_headers,
    )
    _assert_purchase_hidden(crossed, {admin_id, owner_id}, {_ADMIN_POINTS, _OWNER_POINTS})

    # 归属账号读自己付过款的那支队伍，确认授权没有误伤到正确对象。
    own_paid = await client.get(
        f"/api/crews/{crew_owner}/benefits",
        params={"crew_id": other_crew},
        headers=owner_headers,
    )
    _assert_purchase_visible(own_paid, owner_id, _OWNER_POINTS, "showroom_featured")


@pytest.mark.asyncio
async def test_crew_owner_and_admin_still_receive_full_benefit_history(
    client: AsyncClient, db_session,
):
    """归属账号和管理员仍能看到付款账号、权益类型和实扣积分。"""
    admin_headers, owner_headers, owner_id, admin_id, crew_owner, crew_admin = (
        await _setup_two_paid_crews(client, db_session)
    )

    owner_view = await client.get(f"/api/crews/{crew_owner}/benefits", headers=owner_headers)
    _assert_purchase_visible(owner_view, owner_id, _OWNER_POINTS, "showroom_featured")

    admin_on_owner_crew = await client.get(f"/api/crews/{crew_owner}/benefits", headers=admin_headers)
    _assert_purchase_visible(admin_on_owner_crew, owner_id, _OWNER_POINTS, "showroom_featured")

    admin_on_admin_crew = await client.get(f"/api/crews/{crew_admin}/benefits", headers=admin_headers)
    _assert_purchase_visible(admin_on_admin_crew, admin_id, _ADMIN_POINTS, "showroom_featured")

    # 代付记录的付款人是管理员，归属账号同样可以读取自己队伍的完整记录。
    owner_on_admin_crew = await client.get(f"/api/crews/{crew_admin}/benefits", headers=owner_headers)
    _assert_purchase_visible(owner_on_admin_crew, admin_id, _ADMIN_POINTS, "showroom_featured")
