"""预算明细 PATCH 不得把调用方的行改挂到其他客户的预算上。

攻击面只有 ``PATCH /api/budgets/lines/{line_id}``：处理函数用原始 JSON 对象
调用 ``budget_service.update_budget_line``，服务层按字段名 ``setattr``。
创建预算走 ``BudgetLineCreate``，没有 ``budget_id`` 字段，不在此列。
``generate_budget_from_bom`` / ``deduct_budget_for_purchase`` 的 ``budget_id``
由服务端写入，也不在此列。

这些断言看的是请求结束后的持久化结果。只在写入前再查一次原项目、
随后仍把请求体里的 ``budget_id`` 抄上去，无法通过。
"""

import uuid

import pytest
from httpx import AsyncClient


def _phone() -> str:
    return "139" + f"{uuid.uuid4().int % 100_000_000:08d}"


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _register(client: AsyncClient, name: str) -> str:
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": _phone(),
            "name": name,
            "password": "placeholder-password",
            "role": "homeowner",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["access_token"]


async def _create_project(client: AsyncClient, token: str, name: str) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": name, "total_area": 80.0},
        headers=_auth(token),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_budget(
    client: AsyncClient,
    token: str,
    project_id: str,
    *,
    line_name: str,
    estimated_amount: float,
) -> dict:
    resp = await client.post(
        "/api/budgets",
        json={
            "project_id": project_id,
            "lines": [
                {
                    "category": "硬装",
                    "name": line_name,
                    "estimated_amount": estimated_amount,
                    "unit": "项",
                    "quantity": 1,
                    "unit_price": estimated_amount,
                },
            ],
        },
        headers=_auth(token),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _read_budget(client: AsyncClient, token: str, project_id: str) -> dict:
    resp = await client.get(
        f"/api/budgets/project/{project_id}",
        headers=_auth(token),
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_patch_cannot_move_line_onto_another_customers_budget(client: AsyncClient):
    """拥有自己预算行的业主，不能把该行改挂到别人的预算上，也不能改写对方总额。

    请求体同时带上调用方自己的 project_id。对该项目的归属校验通过，
    并不授权改写 body 里的 budget_id 所指向的另一份预算。
    """
    victim_token = await _register(client, "预算受害人")
    attacker_token = await _register(client, "预算攻击者")
    victim_project_id = await _create_project(client, victim_token, "受害人项目")
    attacker_project_id = await _create_project(client, attacker_token, "攻击者项目")

    victim_budget = await _create_budget(
        client,
        victim_token,
        victim_project_id,
        line_name="受害人水电",
        estimated_amount=4000.0,
    )
    attacker_budget = await _create_budget(
        client,
        attacker_token,
        attacker_project_id,
        line_name="攻击者地砖",
        estimated_amount=100.0,
    )
    victim_budget_id = victim_budget["id"]
    victim_line_id = victim_budget["lines"][0]["id"]
    attacker_budget_id = attacker_budget["id"]
    attacker_line_id = attacker_budget["lines"][0]["id"]

    own_update = await client.patch(
        f"/api/budgets/lines/{victim_line_id}",
        json={"actual_amount": 500.0},
        headers=_auth(victim_token),
    )
    assert own_update.status_code == 200, own_update.text

    before = await _read_budget(client, victim_token, victim_project_id)
    assert before["total_estimated"] == 4000.0
    assert before["total_actual"] == 500.0
    assert [line["id"] for line in before["lines"]] == [victim_line_id]

    moved = await client.patch(
        f"/api/budgets/lines/{attacker_line_id}",
        json={
            "project_id": attacker_project_id,
            "budget_id": victim_budget_id,
            "id": attacker_line_id,
            "estimated_amount": 9000.0,
            "actual_amount": 7000.0,
        },
        headers=_auth(attacker_token),
    )

    after = await _read_budget(client, victim_token, victim_project_id)
    attacker_after = await _read_budget(client, attacker_token, attacker_project_id)

    assert after["total_estimated"] == before["total_estimated"], after
    assert after["total_actual"] == before["total_actual"], after
    assert [line["id"] for line in after["lines"]] == [victim_line_id], after
    assert after["lines"][0]["name"] == "受害人水电"
    assert after["lines"][0]["estimated_amount"] == 4000.0
    assert after["lines"][0]["actual_amount"] == 500.0

    attacker_ids = [line["id"] for line in attacker_after["lines"]]
    assert attacker_line_id in attacker_ids
    moved_line = next(line for line in attacker_after["lines"] if line["id"] == attacker_line_id)
    assert moved_line["budget_id"] == attacker_budget_id

    if moved.status_code < 300:
        body = moved.json()
        assert body["id"] == attacker_line_id
        assert body["budget_id"] == attacker_budget_id


@pytest.mark.asyncio
async def test_patch_cannot_replace_budget_line_id(client: AsyncClient):
    """请求体里的 id 不得改掉明细主键，也不得占用另一客户明细的 id。"""
    victim_token = await _register(client, "主键受害人")
    attacker_token = await _register(client, "主键攻击者")
    victim_project_id = await _create_project(client, victim_token, "主键受害人项目")
    attacker_project_id = await _create_project(client, attacker_token, "主键攻击者项目")

    victim_budget = await _create_budget(
        client,
        victim_token,
        victim_project_id,
        line_name="受害人墙面",
        estimated_amount=2500.0,
    )
    attacker_budget = await _create_budget(
        client,
        attacker_token,
        attacker_project_id,
        line_name="攻击者顶面",
        estimated_amount=800.0,
    )
    victim_line_id = victim_budget["lines"][0]["id"]
    attacker_line_id = attacker_budget["lines"][0]["id"]
    replacement_id = str(uuid.uuid4())

    overwritten = await client.patch(
        f"/api/budgets/lines/{attacker_line_id}",
        json={"id": victim_line_id, "estimated_amount": 1.0},
        headers=_auth(attacker_token),
    )
    replaced = await client.patch(
        f"/api/budgets/lines/{attacker_line_id}",
        json={"id": replacement_id, "note": "should-not-retarget"},
        headers=_auth(attacker_token),
    )

    victim_after = await _read_budget(client, victim_token, victim_project_id)
    attacker_after = await _read_budget(client, attacker_token, attacker_project_id)

    assert [line["id"] for line in victim_after["lines"]] == [victim_line_id]
    assert victim_after["lines"][0]["name"] == "受害人墙面"
    assert victim_after["lines"][0]["estimated_amount"] == 2500.0
    assert victim_after["total_estimated"] == 2500.0

    attacker_ids = [line["id"] for line in attacker_after["lines"]]
    assert attacker_line_id in attacker_ids
    assert replacement_id not in attacker_ids
    assert victim_line_id not in attacker_ids
    kept = next(line for line in attacker_after["lines"] if line["id"] == attacker_line_id)
    assert kept["budget_id"] == attacker_budget["id"]

    for resp in (overwritten, replaced):
        if resp.status_code < 300:
            assert resp.json()["id"] == attacker_line_id
            assert resp.json()["budget_id"] == attacker_budget["id"]
