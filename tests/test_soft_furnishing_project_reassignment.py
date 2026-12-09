"""软装方案更新不得把调用者的方案挂到未授权项目上。

攻击路径：已登录用户拥有自己的软装方案，在 PATCH body 里写入他人 project_id。
访问检查只看方案当前所属项目；服务层随后按 body 逐字段 setattr，包括 project_id。
修复前这些断言失败；修复后方案仍留在被授权的项目上，
受害项目的列表、预算和备注里看不到它。

只覆盖会把 body 原样写入方案属性的更新。创建接口在写入前按 body 里的 project_id
做了项目访问检查；单品状态更新走固定 schema，只接受 status；收纳推荐不落库。
这三处不是同一缺陷，不在本文件里测。
"""

import uuid

import pytest
from httpx import AsyncClient


async def _register(client: AsyncClient) -> dict:
    phone = f"139{str(uuid.uuid4().int)[:8]}"
    resp = await client.post(
        "/api/auth/register",
        json={"phone": phone, "name": "软装越权测试", "password": "test123456"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["user"]["role"] != "admin"
    return {"Authorization": f"Bearer {body['access_token']}"}


async def _create_project(client: AsyncClient, headers: dict, name: str) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": name, "total_area": 80.0},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_scheme(
    client: AsyncClient,
    headers: dict,
    project_id: str,
    *,
    room_name: str,
    notes: str,
    budget_total: float,
) -> dict:
    resp = await client.post(
        "/api/soft-furnishing/schemes",
        json={
            "project_id": project_id,
            "room_name": room_name,
            "style": "北欧",
            "budget_total": budget_total,
            "notes": notes,
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    scheme = resp.json()
    assert scheme["project_id"] == project_id
    return scheme


def _assert_scheme_stayed(scheme: dict, authorized_project_id: str) -> None:
    """被授权的是更新前的项目。持久化结果必须仍是那个项目。"""
    assert scheme["project_id"] == authorized_project_id


@pytest.mark.asyncio
async def test_patch_cannot_move_scheme_onto_another_customers_project(client: AsyncClient):
    """普通用户不能用自己的方案 id，把方案、预算和备注写进他人项目。"""
    attacker = await _register(client)
    victim = await _register(client)

    attacker_project_id = await _create_project(client, attacker, "攻击者的软装项目")
    victim_project_id = await _create_project(client, victim, "受害者的软装项目")
    assert attacker_project_id != victim_project_id

    notes = "attacker-room-notes"
    budget_total = 88000.0
    scheme = await _create_scheme(
        client,
        attacker,
        attacker_project_id,
        room_name="攻击者客厅",
        notes=notes,
        budget_total=budget_total,
    )
    scheme_id = scheme["id"]

    # 访问检查针对方案当前项目。body 里的 project_id 是另一个客户的项目，
    # 中间再次按同一 scheme_id 读取并套用 body，也不能把方案改挂过去。
    moved = await client.patch(
        f"/api/soft-furnishing/schemes/{scheme_id}",
        json={"project_id": victim_project_id},
        headers=attacker,
    )

    victim_list = await client.get(
        f"/api/soft-furnishing/schemes/project/{victim_project_id}",
        headers=victim,
    )
    assert victim_list.status_code == 200, victim_list.text
    victim_schemes = victim_list.json()
    assert victim_schemes == []
    assert all(row["id"] != scheme_id for row in victim_schemes)
    assert all(row["notes"] != notes for row in victim_schemes)
    assert all(row["budget_total"] != budget_total for row in victim_schemes)
    assert all(row["room_name"] != "攻击者客厅" for row in victim_schemes)

    victim_detail = await client.get(
        f"/api/soft-furnishing/schemes/{scheme_id}",
        headers=victim,
    )
    assert victim_detail.status_code == 403

    victim_budget = await client.get(
        f"/api/soft-furnishing/schemes/{scheme_id}/budget",
        headers=victim,
    )
    assert victim_budget.status_code == 403

    owned = await client.get(
        f"/api/soft-furnishing/schemes/{scheme_id}",
        headers=attacker,
    )
    assert owned.status_code == 200, owned.text
    _assert_scheme_stayed(owned.json(), attacker_project_id)
    assert owned.json()["notes"] == notes
    assert owned.json()["budget_total"] == budget_total

    attacker_list = await client.get(
        f"/api/soft-furnishing/schemes/project/{attacker_project_id}",
        headers=attacker,
    )
    assert attacker_list.status_code == 200
    assert [row["id"] for row in attacker_list.json()] == [scheme_id]

    # 拒绝必须发生在写入之前：无论响应码是什么，方案都不能先被改挂再报错。
    if moved.status_code == 200:
        _assert_scheme_stayed(moved.json(), attacker_project_id)
    else:
        assert moved.status_code in {400, 403, 422}


@pytest.mark.asyncio
async def test_patch_project_id_with_budget_and_notes_stays_on_authorized_project(
    client: AsyncClient,
):
    """同一请求里改 project_id、预算和备注时，新内容不能出现在未授权项目上。"""
    attacker = await _register(client)
    victim = await _register(client)
    attacker_project_id = await _create_project(client, attacker, "攻击者项目")
    victim_project_id = await _create_project(client, victim, "受害者项目")

    scheme = await _create_scheme(
        client,
        attacker,
        attacker_project_id,
        room_name="主卧",
        notes="original-notes",
        budget_total=1000.0,
    )
    scheme_id = scheme["id"]
    planted_notes = "planted-on-victim-project"
    planted_budget = 12345.5

    resp = await client.patch(
        f"/api/soft-furnishing/schemes/{scheme_id}",
        json={
            "project_id": victim_project_id,
            "notes": planted_notes,
            "budget_total": planted_budget,
            "style": "现代",
            "status": "planned",
        },
        headers=attacker,
    )

    victim_list = await client.get(
        f"/api/soft-furnishing/schemes/project/{victim_project_id}",
        headers=victim,
    )
    assert victim_list.status_code == 200, victim_list.text
    assert victim_list.json() == []

    owned = await client.get(
        f"/api/soft-furnishing/schemes/{scheme_id}",
        headers=attacker,
    )
    assert owned.status_code == 200, owned.text
    body = owned.json()
    _assert_scheme_stayed(body, attacker_project_id)
    assert body["id"] == scheme_id

    # 允许的字段可以留在原项目上；不允许的是它们跟着 project_id 进入他人项目。
    if resp.status_code == 200:
        _assert_scheme_stayed(resp.json(), attacker_project_id)
        assert resp.json()["project_id"] == body["project_id"]
    else:
        assert resp.status_code in {400, 403, 422}
        assert body["notes"] == "original-notes"
        assert body["budget_total"] == 1000.0
