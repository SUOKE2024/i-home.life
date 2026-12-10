"""AR 扫描应用测量记录时，survey 必须属于已授权的同一个项目。

漏洞在时这些用例失败：已登录用户用自己的项目创建扫描会话，把别人的
survey_id 挂上去，把会话标成 completed 后调用 apply，受害者的面积、层高、
房间清单、测量方式和状态会被改写。修复后应在创建或应用时拒绝，且拒绝前
不得写入该测量记录。

未覆盖：floorplan_id 同样由创建请求自由写入，但本缺陷只涉及 survey。
ScanSessionUpdate 不含 survey_id，更新接口不能改挂测量记录。
"""

import json

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.database import async_session
from app.models.ar_scan import ScanSession
from app.models.survey import Survey

VICTIM_ROOM = {"name": "主卧", "room_type": "bedroom", "width": 4.0, "length": 5.0}


async def _register(client: AsyncClient, phone: str, name: str) -> dict:
    resp = await client.post(
        "/api/auth/register",
        json={"phone": phone, "name": name, "password": "test123456", "role": "homeowner"},
    )
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _create_project(client: AsyncClient, headers: dict, name: str) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": name, "total_area": 80.0},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _create_survey(client: AsyncClient, headers: dict, project_id: str) -> str:
    resp = await client.post(
        "/api/surveys",
        json={
            "project_id": project_id,
            "name": "现场实测",
            "method": "manual",
            "wall_height": 2.9,
            "rooms": [VICTIM_ROOM],
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _survey_row(survey_id: str) -> Survey:
    async with async_session() as db:
        result = await db.execute(select(Survey).where(Survey.id == survey_id))
        return result.scalar_one()


def _snapshot(survey: Survey) -> dict:
    return {
        "project_id": survey.project_id,
        "method": survey.method,
        "status": survey.status,
        "wall_height": survey.wall_height,
        "total_area": survey.total_area,
        "rooms_data": survey.rooms_data,
    }


async def _assert_survey_unchanged(survey_id: str, before: dict) -> None:
    survey = await _survey_row(survey_id)
    assert _snapshot(survey) == before


async def _sessions_bound_to(survey_id: str) -> list[ScanSession]:
    async with async_session() as db:
        result = await db.execute(select(ScanSession).where(ScanSession.survey_id == survey_id))
        return list(result.scalars().all())


async def _session_ids_for_project(project_id: str) -> set[str]:
    async with async_session() as db:
        result = await db.execute(select(ScanSession.id).where(ScanSession.project_id == project_id))
        return set(result.scalars().all())


async def _survey_ids_for_project(project_id: str) -> set[str]:
    async with async_session() as db:
        result = await db.execute(select(Survey.id).where(Survey.project_id == project_id))
        return set(result.scalars().all())


def _assert_rejected(status_code: int) -> None:
    assert status_code in (400, 403, 404, 409, 422)


@pytest.mark.asyncio
async def test_other_user_cannot_update_survey_directly(client: AsyncClient):
    """对照：测量记录自身的更新接口按项目归属拒绝，攻击者本来改不了这条记录。"""
    victim_headers = await _register(client, "13800071001", "测量业主")
    attacker_headers = await _register(client, "13800071002", "其他业主")
    project_id = await _create_project(client, victim_headers, "业主项目")
    survey_id = await _create_survey(client, victim_headers, project_id)
    before = _snapshot(await _survey_row(survey_id))

    resp = await client.put(
        f"/api/surveys/{survey_id}",
        json={"wall_height": 4.0, "status": "completed", "method": "lidar"},
        headers=attacker_headers,
    )
    assert resp.status_code == 403
    await _assert_survey_unchanged(survey_id, before)


@pytest.mark.asyncio
async def test_create_session_rejects_survey_from_another_project(client: AsyncClient):
    """创建会话时挂上别人的 survey_id 必须被拒绝，且不能先把关联落库。"""
    victim_headers = await _register(client, "13800071003", "测量业主")
    attacker_headers = await _register(client, "13800071004", "其他业主")
    victim_project = await _create_project(client, victim_headers, "业主项目")
    attacker_project = await _create_project(client, attacker_headers, "攻击者项目")
    survey_id = await _create_survey(client, victim_headers, victim_project)
    before = _snapshot(await _survey_row(survey_id))

    denied = await client.get(f"/api/surveys/{survey_id}", headers=attacker_headers)
    assert denied.status_code == 403

    sessions_before = await _session_ids_for_project(attacker_project)
    resp = await client.post(
        "/api/surveys/ar/sessions",
        json={
            "project_id": attacker_project,
            "survey_id": survey_id,
            "name": "跨项目扫描",
            "platform": "ios",
            "requested_method": "lidar",
        },
        headers=attacker_headers,
    )
    _assert_rejected(resp.status_code)
    assert await _session_ids_for_project(attacker_project) == sessions_before
    assert await _sessions_bound_to(survey_id) == []
    await _assert_survey_unchanged(survey_id, before)


@pytest.mark.asyncio
async def test_apply_does_not_write_survey_outside_authorized_project(client: AsyncClient):
    """已授权的是攻击者自己的会话项目；apply 写到的测量记录必须是同一个项目。

    会话事先已处于 completed，并带有攻击者选定的面积、层高和房间数。
    只再次校验会话项目、或先查出测量记录再按原 survey_id 重载后写入，都不能通过。
    """
    victim_headers = await _register(client, "13800071005", "测量业主")
    attacker_headers = await _register(client, "13800071006", "其他业主")
    victim_project = await _create_project(client, victim_headers, "业主项目")
    attacker_project = await _create_project(client, attacker_headers, "攻击者项目")
    survey_id = await _create_survey(client, victim_headers, victim_project)
    before = _snapshot(await _survey_row(survey_id))

    created = await client.post(
        "/api/surveys/ar/sessions",
        json={
            "project_id": attacker_project,
            "name": "攻击者扫描",
            "platform": "ios",
            "requested_method": "lidar",
            "wall_height": 2.8,
        },
        headers=attacker_headers,
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    async with async_session() as db:
        session = (
            await db.execute(select(ScanSession).where(ScanSession.id == session_id))
        ).scalar_one()
        assert session.project_id == attacker_project
        session.survey_id = survey_id
        session.status = "completed"
        session.total_area = 88.8
        session.wall_height = 4.2
        session.room_count = 2
        await db.commit()

    attacker_surveys_before = await _survey_ids_for_project(attacker_project)
    resp = await client.post(
        f"/api/surveys/ar/sessions/{session_id}/apply",
        headers=attacker_headers,
    )
    _assert_rejected(resp.status_code)
    assert await _survey_ids_for_project(attacker_project) == attacker_surveys_before
    await _assert_survey_unchanged(survey_id, before)
    survey = await _survey_row(survey_id)
    assert survey.project_id == victim_project
    assert json.loads(survey.rooms_data)[0]["name"] == "主卧"


@pytest.mark.asyncio
async def test_attack_path_patch_completed_then_apply_leaves_survey(client: AsyncClient):
    """攻击路径：自建项目、创建时写入受害者 survey_id、PATCH 成 completed 并改测量值、apply。"""
    victim_headers = await _register(client, "13800071007", "测量业主")
    attacker_headers = await _register(client, "13800071008", "其他业主")
    victim_project = await _create_project(client, victim_headers, "业主项目")
    attacker_project = await _create_project(client, attacker_headers, "攻击者项目")
    survey_id = await _create_survey(client, victim_headers, victim_project)
    before = _snapshot(await _survey_row(survey_id))

    created = await client.post(
        "/api/surveys/ar/sessions",
        json={
            "project_id": attacker_project,
            "survey_id": survey_id,
            "name": "攻击者扫描",
            "platform": "ios",
            "requested_method": "lidar",
        },
        headers=attacker_headers,
    )
    if created.status_code == 201:
        session_id = created.json()["id"]
        assert created.json()["survey_id"] == survey_id
        patched = await client.patch(
            f"/api/surveys/ar/sessions/{session_id}",
            json={
                "status": "completed",
                "total_area": 66.6,
                "wall_height": 3.6,
                "room_count": 4,
            },
            headers=attacker_headers,
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["status"] == "completed"
        assert patched.json()["total_area"] == 66.6
        applied = await client.post(
            f"/api/surveys/ar/sessions/{session_id}/apply",
            headers=attacker_headers,
        )
        _assert_rejected(applied.status_code)
    else:
        _assert_rejected(created.status_code)
        assert await _sessions_bound_to(survey_id) == []

    await _assert_survey_unchanged(survey_id, before)


@pytest.mark.asyncio
async def test_process_then_apply_does_not_write_foreign_survey(client: AsyncClient):
    """不走自由 status：start → process 把会话合法推进到 completed 后，apply 仍不能改别人的测量。"""
    victim_headers = await _register(client, "13800071009", "测量业主")
    attacker_headers = await _register(client, "13800071010", "其他业主")
    victim_project = await _create_project(client, victim_headers, "业主项目")
    attacker_project = await _create_project(client, attacker_headers, "攻击者项目")
    survey_id = await _create_survey(client, victim_headers, victim_project)
    before = _snapshot(await _survey_row(survey_id))

    created = await client.post(
        "/api/surveys/ar/sessions",
        json={
            "project_id": attacker_project,
            "platform": "ios",
            "requested_method": "lidar",
            "device_capability": {"platform": "ios", "has_lidar": True, "arkit_version": "7.0"},
        },
        headers=attacker_headers,
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    async with async_session() as db:
        session = (
            await db.execute(select(ScanSession).where(ScanSession.id == session_id))
        ).scalar_one()
        session.survey_id = survey_id
        await db.commit()

    started = await client.post(
        f"/api/surveys/ar/sessions/{session_id}/start",
        headers=attacker_headers,
    )
    assert started.status_code == 200, started.text
    processed = await client.post(
        f"/api/surveys/ar/sessions/{session_id}/process",
        json={"model_format": "usdz"},
        headers=attacker_headers,
    )
    assert processed.status_code == 200, processed.text
    assert processed.json()["status"] == "completed"

    attacker_surveys_before = await _survey_ids_for_project(attacker_project)
    applied = await client.post(
        f"/api/surveys/ar/sessions/{session_id}/apply",
        headers=attacker_headers,
    )
    _assert_rejected(applied.status_code)
    assert await _survey_ids_for_project(attacker_project) == attacker_surveys_before
    await _assert_survey_unchanged(survey_id, before)


@pytest.mark.asyncio
async def test_apply_same_project_survey_still_updates_it(client: AsyncClient):
    """同一项目上的测量记录仍可由该项目所有者通过扫描应用更新。"""
    headers = await _register(client, "13800071011", "测量业主")
    project_id = await _create_project(client, headers, "业主项目")
    survey_id = await _create_survey(client, headers, project_id)

    created = await client.post(
        "/api/surveys/ar/sessions",
        json={
            "project_id": project_id,
            "survey_id": survey_id,
            "platform": "ios",
            "requested_method": "lidar",
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]

    patched = await client.patch(
        f"/api/surveys/ar/sessions/{session_id}",
        json={"status": "completed", "total_area": 42.0, "wall_height": 3.0, "room_count": 1},
        headers=headers,
    )
    assert patched.status_code == 200, patched.text
    applied = await client.post(
        f"/api/surveys/ar/sessions/{session_id}/apply",
        headers=headers,
    )
    assert applied.status_code == 200, applied.text
    body = applied.json()
    assert body.get("survey_id") == survey_id
    assert "error" not in body

    survey = await _survey_row(survey_id)
    assert survey.project_id == project_id
    assert survey.total_area == 42.0
    assert survey.wall_height == 3.0
    assert survey.status == "completed"
    assert survey.method == "lidar"
    rooms = json.loads(survey.rooms_data)
    assert len(rooms) == 1
    assert rooms[0]["area"] == 42.0
