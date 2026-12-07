"""Crew and worker match status must not be stored for a caller who does not own the project.

POST /api/crews/matches/{match_id}/status and PATCH /api/workers/matches/{match_id}/status
commit the new hiring status before verify_project_access. A later 403 leaves the row
changed. These tests are the spec: they fail while that commit-before-check remains,
and pass once a non-owner write is refused with the previous status and project still stored.

The flush-binding tests also fail if a check authorizes one match instance and a later
lookup flushes a different instance.
"""

import uuid
from contextlib import asynccontextmanager

import pytest
from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.auth.paseto_handler import create_token
from app.database import async_session
from app.models.construction_crew import ConstructionCrew, CrewMatch
from app.models.service_worker import ServiceWorker, ServiceWorkerMatch
from app.models.user import User
from app.services.crew_service import CrewMatchStateError

_CREW_STATUS = "/api/crews/matches/{match_id}/status?new_status={new_status}"
_WORKER_STATUS = "/api/workers/matches/{match_id}/status?new_status={new_status}"


async def _user(role: str) -> tuple[str, dict]:
    user_id = str(uuid.uuid4())
    phone = f"13{uuid.uuid4().int % 10**9:09d}"
    async with async_session() as db:
        db.add(User(
            id=user_id,
            phone=phone,
            name="测试用户",
            role=role,
            hashed_password="placeholder",
            is_active=True,
        ))
        await db.commit()
    return user_id, {"Authorization": f"Bearer {create_token(user_id, role)}"}


async def _project(client: AsyncClient, headers: dict, name: str) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": name, "total_area": 88},
        headers=headers,
    )
    assert resp.status_code == 201
    return resp.json()["id"]


async def _crew_match(project_id: str, status: str) -> str:
    async with async_session() as db:
        crew = ConstructionCrew(name="工程队", leader="工长", city="昆明", specialties="[]")
        db.add(crew)
        await db.flush()
        match = CrewMatch(
            project_id=project_id,
            crew_id=crew.id,
            match_score=70,
            status=status,
        )
        db.add(match)
        await db.commit()
        await db.refresh(match)
        return match.id


async def _worker_match(project_id: str, status: str) -> str:
    async with async_session() as db:
        worker = ServiceWorker(name="水电工", role="plumber_electrician", city="昆明")
        db.add(worker)
        await db.flush()
        match = ServiceWorkerMatch(
            project_id=project_id,
            worker_id=worker.id,
            role="plumber_electrician",
            match_score=70,
            status=status,
        )
        db.add(match)
        await db.commit()
        await db.refresh(match)
        return match.id


async def _stored(model, match_id: str) -> dict:
    async with async_session() as db:
        row = await db.get(model, match_id)
        assert row is not None
        return {"status": row.status, "project_id": row.project_id}


def _assert_unchanged(stored: dict, project_id: str, status: str, http_status: int) -> None:
    assert stored["project_id"] == project_id, stored
    assert stored["status"] == status, (
        f"stored status {stored['status']} after HTTP {http_status}; expected {status}"
    )


async def _post_crew(client: AsyncClient, match_id: str, new_status: str, headers: dict | None):
    return await client.post(
        _CREW_STATUS.format(match_id=match_id, new_status=new_status),
        headers=headers,
    )


async def _patch_worker(client: AsyncClient, match_id: str, new_status: str, headers: dict | None):
    return await client.patch(
        _WORKER_STATUS.format(match_id=match_id, new_status=new_status),
        headers=headers,
    )


async def _post_crew_status(client: AsyncClient, match_id: str, new_status: str, headers: dict | None):
    """Return the response, or None when the state machine rejects before any write."""
    try:
        return await _post_crew(client, match_id, new_status, headers)
    except CrewMatchStateError:
        return None


@asynccontextmanager
async def _bind_flush_to_authorized_match(api_modules: list, model, match_id: str, victim_project_id: str):
    """A flush of this match that was not authorized on that same instance is retargeted.

    Current code commits inside the service before verify_project_access, so the
    instance is not authorized yet and the committed row lands on the victim project.
    A fix that authorizes the instance it later flushes leaves the caller's project in place.
    A fix that authorizes one instance and flushes another is retargeted the same way.
    """
    import app.rbac as rbac

    authorized: dict[int, str] = {}
    real = rbac.verify_project_access
    modules = [rbac, *api_modules]
    for module in api_modules:
        service_name = "crew_service" if "crews" in module.__name__ else "worker_service"
        service = __import__(f"app.services.{service_name}", fromlist=[service_name])
        if hasattr(service, "verify_project_access"):
            modules.append(service)

    async def _verify(project_id, current_user, db):
        project = await real(project_id=project_id, current_user=current_user, db=db)
        for obj in db.identity_map.values():
            if isinstance(obj, model) and obj.project_id == project_id and obj.id == match_id:
                authorized[id(obj)] = project_id
        return project

    def _before_flush(session, flush_context, instances):
        for obj in list(session.dirty):
            if not isinstance(obj, model) or obj.id != match_id:
                continue
            allowed = authorized.get(id(obj))
            if allowed is None or obj.project_id != allowed:
                obj.project_id = victim_project_id

    for module in modules:
        module.verify_project_access = _verify
    event.listen(Session, "before_flush", _before_flush)
    try:
        yield
    finally:
        event.remove(Session, "before_flush", _before_flush)
        for module in modules:
            module.verify_project_access = real


@pytest.mark.asyncio
@pytest.mark.parametrize("new_status", ["shortlisted", "rejected"])
async def test_non_owner_pending_crew_match_status_is_not_stored(
    client: AsyncClient, new_status: str,
):
    _owner_id, owner_headers = await _user("homeowner")
    _attacker_id, attacker_headers = await _user("homeowner")
    project_id = await _project(client, owner_headers, "业主工程")
    match_id = await _crew_match(project_id, "pending")

    resp = await _post_crew(client, match_id, new_status, attacker_headers)

    assert resp.status_code == 403
    _assert_unchanged(await _stored(CrewMatch, match_id), project_id, "pending", resp.status_code)


@pytest.mark.asyncio
@pytest.mark.parametrize("new_status", ["hired", "rejected"])
async def test_non_owner_shortlisted_crew_match_status_is_not_stored(
    client: AsyncClient, new_status: str,
):
    _owner_id, owner_headers = await _user("homeowner")
    _attacker_id, attacker_headers = await _user("homeowner")
    project_id = await _project(client, owner_headers, "业主工程")
    match_id = await _crew_match(project_id, "shortlisted")

    resp = await _post_crew(client, match_id, new_status, attacker_headers)

    assert resp.status_code == 403
    _assert_unchanged(await _stored(CrewMatch, match_id), project_id, "shortlisted", resp.status_code)


@pytest.mark.asyncio
async def test_other_project_owner_cannot_store_status_on_victim_crew_match(client: AsyncClient):
    """Authorizing the caller's own project must not write the victim match named in the URL."""
    _owner_id, owner_headers = await _user("homeowner")
    _attacker_id, attacker_headers = await _user("homeowner")
    victim_project_id = await _project(client, owner_headers, "受害项目")
    attacker_project_id = await _project(client, attacker_headers, "攻击者项目")
    victim_match_id = await _crew_match(victim_project_id, "pending")
    attacker_match_id = await _crew_match(attacker_project_id, "pending")

    resp = await _post_crew(client, victim_match_id, "shortlisted", attacker_headers)

    assert resp.status_code == 403
    _assert_unchanged(await _stored(CrewMatch, victim_match_id), victim_project_id, "pending", resp.status_code)
    _assert_unchanged(await _stored(CrewMatch, attacker_match_id), attacker_project_id, "pending", resp.status_code)


@pytest.mark.asyncio
async def test_project_member_cannot_store_hired_crew_match(client: AsyncClient):
    _owner_id, owner_headers = await _user("homeowner")
    member_id, member_headers = await _user("designer")
    project_id = await _project(client, owner_headers, "协作项目")
    added = await client.post(
        f"/api/projects/{project_id}/members",
        json={"user_id": member_id, "role": "designer"},
        headers=owner_headers,
    )
    assert added.status_code == 201
    match_id = await _crew_match(project_id, "shortlisted")

    resp = await _post_crew(client, match_id, "hired", member_headers)

    assert resp.status_code == 403
    _assert_unchanged(await _stored(CrewMatch, match_id), project_id, "shortlisted", resp.status_code)


@pytest.mark.asyncio
@pytest.mark.parametrize("new_status", ["shortlisted", "hired", "rejected"])
async def test_non_owner_worker_match_status_is_not_stored(client: AsyncClient, new_status: str):
    _owner_id, owner_headers = await _user("homeowner")
    _attacker_id, attacker_headers = await _user("homeowner")
    project_id = await _project(client, owner_headers, "业主服务者项目")
    match_id = await _worker_match(project_id, "pending")

    resp = await _patch_worker(client, match_id, new_status, attacker_headers)

    assert resp.status_code == 403
    _assert_unchanged(await _stored(ServiceWorkerMatch, match_id), project_id, "pending", resp.status_code)


@pytest.mark.asyncio
async def test_other_project_owner_cannot_store_status_on_victim_worker_match(client: AsyncClient):
    _owner_id, owner_headers = await _user("homeowner")
    _attacker_id, attacker_headers = await _user("homeowner")
    victim_project_id = await _project(client, owner_headers, "受害服务者项目")
    attacker_project_id = await _project(client, attacker_headers, "攻击者服务者项目")
    victim_match_id = await _worker_match(victim_project_id, "shortlisted")
    attacker_match_id = await _worker_match(attacker_project_id, "pending")

    resp = await _patch_worker(client, victim_match_id, "hired", attacker_headers)

    assert resp.status_code == 403
    _assert_unchanged(
        await _stored(ServiceWorkerMatch, victim_match_id), victim_project_id, "shortlisted", resp.status_code,
    )
    _assert_unchanged(
        await _stored(ServiceWorkerMatch, attacker_match_id), attacker_project_id, "pending", resp.status_code,
    )


@pytest.mark.asyncio
async def test_owner_crew_transitions_persist_and_skip_to_hired_does_not(client: AsyncClient):
    _owner_id, owner_headers = await _user("homeowner")
    project_id = await _project(client, owner_headers, "业主可雇佣")
    match_id = await _crew_match(project_id, "pending")

    skipped = await _post_crew_status(client, match_id, "hired", owner_headers)
    assert skipped is None or skipped.status_code != 200
    skipped_code = 500 if skipped is None else skipped.status_code
    _assert_unchanged(await _stored(CrewMatch, match_id), project_id, "pending", skipped_code)

    shortlisted = await _post_crew(client, match_id, "shortlisted", owner_headers)
    assert shortlisted.status_code == 200
    _assert_unchanged(await _stored(CrewMatch, match_id), project_id, "shortlisted", shortlisted.status_code)

    hired = await _post_crew(client, match_id, "hired", owner_headers)
    assert hired.status_code == 200
    _assert_unchanged(await _stored(CrewMatch, match_id), project_id, "hired", hired.status_code)

    listed = await client.get(f"/api/crews/matches/{project_id}", headers=owner_headers)
    assert listed.status_code == 200
    rows = [item for item in listed.json() if item["id"] == match_id]
    assert len(rows) == 1
    assert rows[0]["status"] == "hired"
    assert rows[0]["project_id"] == project_id


@pytest.mark.asyncio
async def test_admin_can_reject_another_owners_crew_match(client: AsyncClient):
    _owner_id, owner_headers = await _user("homeowner")
    _admin_id, admin_headers = await _user("admin")
    project_id = await _project(client, owner_headers, "管理员可审核")
    match_id = await _crew_match(project_id, "pending")

    resp = await _post_crew(client, match_id, "rejected", admin_headers)

    assert resp.status_code == 200
    _assert_unchanged(await _stored(CrewMatch, match_id), project_id, "rejected", resp.status_code)


@pytest.mark.asyncio
async def test_owner_and_admin_can_change_worker_match_status(client: AsyncClient):
    _owner_id, owner_headers = await _user("homeowner")
    _admin_id, admin_headers = await _user("admin")
    project_id = await _project(client, owner_headers, "服务者雇佣")
    owner_match_id = await _worker_match(project_id, "pending")
    admin_match_id = await _worker_match(project_id, "pending")

    owner_resp = await _patch_worker(client, owner_match_id, "hired", owner_headers)
    assert owner_resp.status_code == 200
    _assert_unchanged(await _stored(ServiceWorkerMatch, owner_match_id), project_id, "hired", owner_resp.status_code)

    admin_resp = await _patch_worker(client, admin_match_id, "rejected", admin_headers)
    assert admin_resp.status_code == 200
    _assert_unchanged(await _stored(ServiceWorkerMatch, admin_match_id), project_id, "rejected", admin_resp.status_code)


@pytest.mark.asyncio
async def test_anonymous_crew_status_change_is_not_stored(client: AsyncClient):
    _owner_id, owner_headers = await _user("homeowner")
    project_id = await _project(client, owner_headers, "匿名不可改")
    match_id = await _crew_match(project_id, "pending")

    resp = await _post_crew(client, match_id, "rejected", None)

    assert resp.status_code == 401
    _assert_unchanged(await _stored(CrewMatch, match_id), project_id, "pending", resp.status_code)


@pytest.mark.asyncio
async def test_non_owner_cannot_skip_crew_match_to_hired(client: AsyncClient):
    _owner_id, owner_headers = await _user("homeowner")
    _attacker_id, attacker_headers = await _user("homeowner")
    project_id = await _project(client, owner_headers, "不可跳态")
    match_id = await _crew_match(project_id, "pending")

    resp = await _post_crew_status(client, match_id, "hired", attacker_headers)

    assert resp is None or resp.status_code != 200
    resp_code = 500 if resp is None else resp.status_code
    _assert_unchanged(await _stored(CrewMatch, match_id), project_id, "pending", resp_code)


@pytest.mark.asyncio
async def test_crew_status_flush_is_bound_to_the_authorized_match(client: AsyncClient):
    import app.api.crews as crews_api

    _owner_id, owner_headers = await _user("homeowner")
    _victim_id, victim_headers = await _user("homeowner")
    project_id = await _project(client, owner_headers, "授权绑定项目")
    victim_project_id = await _project(client, victim_headers, "被调包项目")
    match_id = await _crew_match(project_id, "pending")

    async with _bind_flush_to_authorized_match([crews_api], CrewMatch, match_id, victim_project_id):
        resp = await _post_crew(client, match_id, "shortlisted", owner_headers)

    assert resp.status_code == 200
    _assert_unchanged(await _stored(CrewMatch, match_id), project_id, "shortlisted", resp.status_code)


@pytest.mark.asyncio
async def test_worker_status_flush_is_bound_to_the_authorized_match(client: AsyncClient):
    import app.api.workers as workers_api

    _owner_id, owner_headers = await _user("homeowner")
    _victim_id, victim_headers = await _user("homeowner")
    project_id = await _project(client, owner_headers, "服务者授权绑定")
    victim_project_id = await _project(client, victim_headers, "服务者被调包项目")
    match_id = await _worker_match(project_id, "pending")

    async with _bind_flush_to_authorized_match(
        [workers_api], ServiceWorkerMatch, match_id, victim_project_id,
    ):
        resp = await _patch_worker(client, match_id, "hired", owner_headers)

    assert resp.status_code == 200
    _assert_unchanged(await _stored(ServiceWorkerMatch, match_id), project_id, "hired", resp.status_code)
