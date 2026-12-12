"""Overlapping refresh rotations must not leave a second live token.

POST /api/auth/refresh is the only rotation. It reads the refresh row, and
when used_at is empty it marks that row and inserts a successor. Two requests
can pass that read before either commits. Production PostgreSQL uses a
connection pool, so the requests do not share a session. The suite engine is
a single SQLite connection and hides that overlap; this test opens two
connections, the way those pooled requests do.

A second look at the same row before the write is not enough. The overlap
waits until both requests have re-read the row, then lets both write. The
family stays safe only when a single successor is minted, or when a lost race
follows the grace or family-revoke path already in the handler.

Sign-in and logout persist or revoke a token. They do not rotate one, so
they are not part of this test.
"""
import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.auth.paseto_handler import create_token_pair
from app.database import Base, get_db
from app.main import app
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.services import refresh_token_store


def _statuses(responses) -> list[int]:
    return [response.status_code for response in responses]


def _install_overlap(monkeypatch: pytest.MonkeyPatch, real_mark):
    """Hold both rotations at a fresh read of the row, then let both write."""
    entered = {"n": 0}
    both_reread = asyncio.Event()

    async def overlapping_mark(db, jti, rotated_to, used_at):
        # Re-read the refresh row after the handler's unused check. Expiring
        # only that row forces a new SELECT; the user object stays loaded.
        # Both calls finish this read before either reaches the real write,
        # unless the second call is blocked on a row lock and the wait times out.
        current = await db.get(RefreshToken, jti)
        if current is not None:
            db.expire(current)
        await refresh_token_store.get_refresh_token(db, jti)
        entered["n"] += 1
        if entered["n"] >= 2:
            both_reread.set()
        else:
            try:
                await asyncio.wait_for(both_reread.wait(), timeout=1.0)
            except TimeoutError:
                both_reread.set()
        return await real_mark(db, jti, rotated_to, used_at)

    monkeypatch.setattr(
        refresh_token_store, "mark_refresh_token_used", overlapping_mark
    )


async def _assert_single_live_successor(client: AsyncClient, raced, original: str):
    issued = []
    for response in raced:
        if response.status_code != 200:
            continue
        token = response.json().get("refresh_token")
        if token:
            issued.append(token)

    grace = await client.post("/api/auth/refresh", json={"refresh_token": original})
    grace_token = None
    if grace.status_code == 200:
        grace_token = grace.json().get("refresh_token")

    async def refresh_status(token: str) -> int:
        follow = await client.post("/api/auth/refresh", json={"refresh_token": token})
        return follow.status_code

    if grace.status_code == 200 and grace_token:
        others = [token for token in dict.fromkeys(issued) if token != grace_token]
        stolen_live = False
        for token in others:
            if await refresh_status(token) == 200:
                stolen_live = True
                break
        successor_status = await refresh_status(grace_token)
        assert not (stolen_live and successor_status == 200)
        if not others:
            assert successor_status == 200
        return

    for token in dict.fromkeys(issued):
        assert await refresh_status(token) != 200
    assert 401 in _statuses(raced) or grace.status_code == 401


async def _issue_original(maker) -> str:
    user_id = str(uuid.uuid4())
    phone = f"138{uuid.uuid4().int % 10**8:08d}"
    now = datetime.now(timezone.utc)
    async with maker() as db:
        db.add(
            User(
                id=user_id,
                phone=phone,
                name="rotation overlap",
                role="homeowner",
                hashed_password="test-hash",
                is_active=True,
                is_verified=False,
                created_at=now,
                updated_at=now,
            )
        )
        pair = create_token_pair(user_id, "homeowner")
        await refresh_token_store.persist_refresh_token(db, pair, user_id)
        await db.commit()
        return pair["refresh_token"]


@pytest.mark.asyncio
async def test_overlapping_refresh_does_not_keep_a_second_live_token(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path
):
    """Two in-flight refreshes of one token must not both stay logged in.

    After the overlap, the original token is presented again inside the grace
    window. The other raced token must not rotate successfully while the
    token returned for that replay still rotates. A family revoke instead of
    grace is also safe: every token from the overlap must then stop working.
    """
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'refresh-overlap.db'}",
        poolclass=NullPool,
    )
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn, tables=[User.__table__, RefreshToken.__table__]
            )
        )

    original = await _issue_original(maker)
    real_mark = refresh_token_store.mark_refresh_token_used
    _install_overlap(monkeypatch, real_mark)

    async def override_get_db():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    try:
        raced = await asyncio.gather(
            client.post("/api/auth/refresh", json={"refresh_token": original}),
            client.post("/api/auth/refresh", json={"refresh_token": original}),
        )
        monkeypatch.setattr(
            refresh_token_store, "mark_refresh_token_used", real_mark
        )
        await _assert_single_live_successor(client, raced, original)
    finally:
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()
