"""Homeowner showroom must not rank unreviewed, self-reported crews.

The directory the showroom reads is GET /api/crews (webapp listCrews).
These tests describe the authorization that is missing today:

- only a contractor may create a crew, and the insert must not happen
  when that check fails
- rating, completed-project count, qualification, and license fields
  supplied by the client are not stored
- a crew still pending review is absent from the homeowner directory,
  including the city and status filters that share list_crews
- after an administrator approves it, the directory lists that crew
  without the client-supplied rating or case count

GET /api/crews/{id} is a separate read of the same row and is not covered
here. POST /api/crews/{id}/submit is not covered: it does not set the
displayed rating.
"""

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.models.construction_crew import ConstructionCrew


def _phone() -> str:
    return "139" + str(uuid.uuid4().int)[:8]


async def _register(client: AsyncClient, role: str = "homeowner") -> dict:
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": _phone(),
            "name": f"{role}用户",
            "password": "test123456",
            "role": role,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return {
        "headers": {"Authorization": f"Bearer {body['access_token']}"},
        "user_id": body["user"]["id"],
        "role": body["user"]["role"],
    }


def _attacker_crew(name: str) -> dict:
    return {
        "name": name,
        "leader": "自报工长",
        "phone": "13800001999",
        "city": "昆明",
        "district": "五华区",
        "qualification": "A",
        "specialties": ["mep"],
        "rating": 5,
        "completed_projects": 99999,
        "avg_duration": 10,
        "daily_rate": 1,
        "status": "available",
        "introduction": "未审核即展示的高分工程队",
        "license_no": "FAKE-LICENSE-NO",
        "license_type": "伪造执照",
        "insurance_no": "FAKE-INSURANCE",
    }


async def _crew_count(db_session) -> int:
    result = await db_session.execute(select(func.count()).select_from(ConstructionCrew))
    return int(result.scalar_one())


async def _reload(db_session, crew_id: str) -> ConstructionCrew:
    db_session.expire_all()
    result = await db_session.execute(
        select(ConstructionCrew).where(ConstructionCrew.id == crew_id)
    )
    return result.scalar_one()


def _assert_trust_fields_ignored(payload: dict) -> None:
    assert payload["rating"] != 5
    assert payload["completed_projects"] != 99999
    assert payload["qualification"] != "A"
    assert payload["license_no"] != "FAKE-LICENSE-NO"
    assert payload["license_type"] != "伪造执照"


@pytest.mark.asyncio
async def test_non_contractor_cannot_create_self_reported_crew(
    client: AsyncClient, db_session,
):
    """A signed-in homeowner, designer, or supplier cannot insert a crew."""
    assert await _crew_count(db_session) == 0
    for role in ("homeowner", "designer", "supplier"):
        account = await _register(client, role=role)
        assert account["role"] == role
        resp = await client.post(
            "/api/crews",
            json=_attacker_crew(f"未授权{role}队"),
            headers=account["headers"],
        )
        assert resp.status_code == 403, resp.text
        assert await _crew_count(db_session) == 0


@pytest.mark.asyncio
async def test_contractor_create_discards_self_reported_trust_fields(
    client: AsyncClient, db_session,
):
    """Contractor creation keeps the application, not the caller's score."""
    account = await _register(client, role="contractor")
    assert account["role"] == "contractor"
    resp = await client.post(
        "/api/crews",
        json=_attacker_crew("承包方入驻队"),
        headers=account["headers"],
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["review_status"] == "pending"
    _assert_trust_fields_ignored(body)

    stored = await _reload(db_session, body["id"])
    _assert_trust_fields_ignored(
        {
            "rating": stored.rating,
            "completed_projects": stored.completed_projects,
            "qualification": stored.qualification,
            "license_no": stored.license_no,
            "license_type": stored.license_type,
        }
    )


@pytest.mark.asyncio
async def test_homeowner_directory_hides_pending_crew_above_approved(
    client: AsyncClient, db_session,
):
    """Showroom list is rating-ordered and must not contain an unreviewed card."""
    approved = ConstructionCrew(
        name="已审核工程队",
        leader="平台工长",
        phone="13800001001",
        city="昆明",
        district="五华区",
        qualification="B",
        specialties="[]",
        rating=3.2,
        completed_projects=4,
        avg_duration=60,
        daily_rate=800,
        status="available",
        review_status="approved",
    )
    db_session.add(approved)
    await db_session.commit()
    await db_session.refresh(approved)

    contractor = await _register(client, role="contractor")
    created = await client.post(
        "/api/crews",
        json=_attacker_crew("未审核高分队"),
        headers=contractor["headers"],
    )
    assert created.status_code == 201, created.text
    pending_id = created.json()["id"]

    homeowner = await _register(client, role="homeowner")
    for query in ("", "?city=昆明", "?status=available", "?city=昆明&status=available"):
        listing = await client.get(f"/api/crews{query}", headers=homeowner["headers"])
        assert listing.status_code == 200, listing.text
        rows = listing.json()
        ids = [row["id"] for row in rows]
        assert approved.id in ids
        assert pending_id not in ids
        assert all(row.get("phone") != "13800001999" for row in rows)
        assert all(row.get("review_status") == "approved" for row in rows)
        assert ids.index(approved.id) == 0 or pending_id not in ids


@pytest.mark.asyncio
async def test_approved_crew_is_listed_without_client_supplied_score(
    client: AsyncClient, db_session,
):
    """Admin approval publishes the crew, still without the caller's rating."""
    contractor = await _register(client, role="contractor")
    created = await client.post(
        "/api/crews",
        json=_attacker_crew("审核后入驻队"),
        headers=contractor["headers"],
    )
    assert created.status_code == 201, created.text
    crew_id = created.json()["id"]
    _assert_trust_fields_ignored(created.json())

    admin = await _register_admin(client)
    review = await client.post(
        f"/api/crews/{crew_id}/review",
        json={"action": "approve", "note": "材料已核验"},
        headers=admin["headers"],
    )
    assert review.status_code == 200, review.text
    assert review.json()["review_status"] == "approved"
    _assert_trust_fields_ignored(review.json())

    stored = await _reload(db_session, crew_id)
    assert stored.review_status == "approved"
    _assert_trust_fields_ignored(
        {
            "rating": stored.rating,
            "completed_projects": stored.completed_projects,
            "qualification": stored.qualification,
            "license_no": stored.license_no,
            "license_type": stored.license_type,
        }
    )

    homeowner = await _register(client, role="homeowner")
    listing = await client.get("/api/crews", headers=homeowner["headers"])
    assert listing.status_code == 200, listing.text
    match = next(row for row in listing.json() if row["id"] == crew_id)
    assert match["review_status"] == "approved"
    _assert_trust_fields_ignored(match)
    assert match["phone"] == "13800001999"


async def _register_admin(client: AsyncClient) -> dict:
    """Admin accounts are not self-serve; mint one the way review tests do."""
    from app.auth.paseto_handler import create_token
    from app.database import async_session
    from app.models.user import User

    user_id = str(uuid.uuid4())
    async with async_session() as db:
        db.add(
            User(
                id=user_id,
                phone=_phone(),
                name="审核管理员",
                role="admin",
                hashed_password="x",
            )
        )
        await db.commit()
    return {"headers": {"Authorization": f"Bearer {create_token(user_id, 'admin')}"}}
