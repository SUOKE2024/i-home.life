"""DELETE /api/chat/messages/{id} must authorize the exact row before any delete lands.

The route's contract is that only the message sender or an admin may soft-delete
a project chat message. These tests drive the real HTTP handler and the real
database. A refusal has to leave every chat_messages row unchanged: no committed
soft-delete, and no UPDATE of that table during the refused request. A success
may change only the message id in the request URL.
"""
import uuid
from contextlib import contextmanager

import pytest
from httpx import AsyncClient
from sqlalchemy import event, select

from app.auth.paseto_handler import create_token
from app.database import async_session, engine
from app.models.chat import ChatMessage
from app.models.user import User


def _phone() -> str:
    return f"139{uuid.uuid4().int % 100000000:08d}"


async def _register(client: AsyncClient, role: str) -> tuple[dict, str]:
    resp = await client.post(
        "/api/auth/register",
        json={
            "phone": _phone(),
            "name": f"聊天删除{role}",
            "password": "test123456",
            "role": role,
        },
    )
    assert resp.status_code == 201, resp.text
    headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
    me = await client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    return headers, me.json()["id"]


async def _make_admin_headers() -> tuple[dict, str]:
    user_id = str(uuid.uuid4())
    async with async_session() as db:
        db.add(User(
            id=user_id,
            phone=_phone(),
            name="聊天删除管理员",
            role="admin",
            hashed_password="x",
        ))
        await db.commit()
    return {"Authorization": f"Bearer {create_token(user_id, 'admin')}"}, user_id


async def _create_project(client: AsyncClient, owner_headers: dict) -> str:
    resp = await client.post(
        "/api/projects",
        json={"name": f"聊天删除项目-{uuid.uuid4().hex[:6]}", "total_area": 90.0},
        headers=owner_headers,
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["id"]


async def _add_member(
    client: AsyncClient, owner_headers: dict, project_id: str, user_id: str, role: str,
):
    resp = await client.post(
        f"/api/projects/{project_id}/members",
        json={"user_id": user_id, "role": role},
        headers=owner_headers,
    )
    assert resp.status_code == 201, resp.text


async def _send(client: AsyncClient, headers: dict, project_id: str, content: str) -> dict:
    resp = await client.post(
        "/api/chat/messages",
        json={"project_id": project_id, "content": content},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _listed_ids(client: AsyncClient, headers: dict, project_id: str) -> list[str]:
    resp = await client.get(f"/api/chat/messages/{project_id}", headers=headers)
    assert resp.status_code == 200, resp.text
    return [row["id"] for row in resp.json()]


async def _snapshot() -> dict[str, tuple]:
    """Read committed chat rows from a new session, after the request session closed."""
    async with async_session() as db:
        rows = (await db.execute(select(ChatMessage))).scalars().all()
        return {
            row.id: (
                bool(row.is_deleted),
                row.deleted_at.isoformat() if row.deleted_at else None,
                row.content,
                row.project_id,
                row.sender_id,
            )
            for row in rows
        }


def _chat_message_update(statement: str) -> bool:
    compact = " ".join(statement.split()).lower()
    return compact.startswith("update") and "chat_messages" in compact


@contextmanager
def _recording_chat_updates():
    """Record UPDATE statements against chat_messages on the real engine.

    A refusal that writes the soft-delete and then puts the row back still
    records the UPDATE. Listening on the sync engine covers the AsyncSession
    path the request uses.
    """
    updates: list[tuple[str, object]] = []

    def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        if isinstance(statement, str) and _chat_message_update(statement):
            updates.append((statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", _before_cursor_execute)
    try:
        yield updates
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _before_cursor_execute)


def _assert_refused_delete_is_a_noop(
    before: dict, after: dict, updates: list, still_listed: list[str], listed: list[str],
):
    """A refusal must not write chat_messages, and the listing must still show the rows."""
    problems: list[str] = []
    if updates:
        problems.append(f"refused delete wrote chat_messages: {updates!r}")
    if after != before:
        problems.append(f"committed rows changed: before={before!r} after={after!r}")
    for message_id in still_listed:
        if message_id not in listed:
            problems.append(f"listing omitted {message_id} after the refused delete")
    assert not problems, "\n".join(problems)


def _bound_values(parameters: object) -> str:
    if parameters is None:
        return ""
    if isinstance(parameters, dict):
        return " ".join(str(value) for value in parameters.values())
    if isinstance(parameters, (list, tuple)):
        parts: list[str] = []
        for item in parameters:
            if isinstance(item, dict):
                parts.extend(str(value) for value in item.values())
            else:
                parts.append(str(item))
        return " ".join(parts)
    return str(parameters)


async def _room(
    client: AsyncClient, role: str,
) -> tuple[dict, dict, str, dict, dict]:
    """Owner project, one member of ``role``, and one message from each of them."""
    owner_headers, owner_id = await _register(client, "homeowner")
    project_id = await _create_project(client, owner_headers)
    member_headers, member_id = await _register(client, role)
    await _add_member(client, owner_headers, project_id, member_id, role)
    owner_msg = await _send(client, owner_headers, project_id, "业主：水电验收记录保留")
    member_msg = await _send(client, member_headers, project_id, f"{role}：现场进度")
    assert owner_msg["sender_id"] == owner_id
    assert member_msg["sender_id"] == member_id
    return owner_headers, member_headers, project_id, owner_msg, member_msg


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["designer", "contractor", "supplier"])
async def test_collaborator_delete_of_another_message_does_not_commit(
    client: AsyncClient, role: str,
):
    """A project member who can list the room must not soft-delete someone else's message.

    The handler returns forbidden for a non-sender. The row must still be listed
    afterwards, and the request must not UPDATE chat_messages at all.
    """
    owner_headers, member_headers, project_id, owner_msg, member_msg = await _room(client, role)
    before = await _snapshot()
    listed = await _listed_ids(client, member_headers, project_id)
    assert owner_msg["id"] in listed

    with _recording_chat_updates() as updates:
        resp = await client.delete(
            f"/api/chat/messages/{owner_msg['id']}",
            headers=member_headers,
        )

    assert resp.status_code == 403, resp.text
    listed = await _listed_ids(client, owner_headers, project_id)
    _assert_refused_delete_is_a_noop(
        before, await _snapshot(), updates, [owner_msg["id"], member_msg["id"]], listed,
    )


@pytest.mark.asyncio
async def test_member_cannot_delete_message_from_another_project(client: AsyncClient):
    """Membership in project A must not delete a message that belongs to project B.

    The id in the URL is the only object the caller names. Refusing the call
    has to leave that row, and every other chat row, unchanged.
    """
    owner_headers, _owner_id = await _register(client, "homeowner")
    project_a = await _create_project(client, owner_headers)
    project_b = await _create_project(client, owner_headers)
    member_headers, member_id = await _register(client, "designer")
    await _add_member(client, owner_headers, project_a, member_id, "designer")
    await _send(client, member_headers, project_a, "设计师只在项目 A 发言")
    foreign = await _send(client, owner_headers, project_b, "项目 B 的业主记录")
    before = await _snapshot()

    with _recording_chat_updates() as updates:
        resp = await client.delete(
            f"/api/chat/messages/{foreign['id']}",
            headers=member_headers,
        )

    assert resp.status_code == 403, resp.text
    listed = await _listed_ids(client, owner_headers, project_b)
    _assert_refused_delete_is_a_noop(
        before, await _snapshot(), updates, [foreign["id"]], listed,
    )


@pytest.mark.asyncio
async def test_non_member_with_known_id_cannot_delete(client: AsyncClient):
    """Any signed-in user who is not the sender learns the id only as an input.

    Knowing the id is enough to hit this route. The route must not commit a
    soft-delete before it rejects the caller.
    """
    owner_headers, _owner_id = await _register(client, "homeowner")
    project_id = await _create_project(client, owner_headers)
    owner_msg = await _send(client, owner_headers, project_id, "仅业主可见的讨论")
    stranger_headers, _stranger_id = await _register(client, "designer")
    before = await _snapshot()

    with _recording_chat_updates() as updates:
        resp = await client.delete(
            f"/api/chat/messages/{owner_msg['id']}",
            headers=stranger_headers,
        )

    assert resp.status_code in (403, 404), resp.text
    listed = await _listed_ids(client, owner_headers, project_id)
    _assert_refused_delete_is_a_noop(
        before, await _snapshot(), updates, [owner_msg["id"]], listed,
    )


@pytest.mark.asyncio
async def test_anonymous_delete_leaves_rows_unchanged(client: AsyncClient):
    owner_headers, _owner_id = await _register(client, "homeowner")
    project_id = await _create_project(client, owner_headers)
    owner_msg = await _send(client, owner_headers, project_id, "未登录不能删")
    before = await _snapshot()

    with _recording_chat_updates() as updates:
        resp = await client.delete(f"/api/chat/messages/{owner_msg['id']}")

    assert resp.status_code == 401, resp.text
    _assert_refused_delete_is_a_noop(
        before, await _snapshot(), updates, [], [],
    )


def _assert_only_target_soft_deleted(before: dict, after: dict, target_id: str, updates: list):
    """The committed diff and the UPDATE parameters both name ``target_id`` only."""
    assert set(before) == set(after)
    changed = [mid for mid in before if before[mid] != after[mid]]
    assert changed == [target_id]
    target_before = before[target_id]
    target_after = after[target_id]
    assert target_after[0] is True
    assert target_after[1] is not None
    assert target_after[2:] == target_before[2:]
    assert updates, "successful delete did not UPDATE chat_messages"
    bound = " ".join(_bound_values(parameters) for _statement, parameters in updates)
    assert target_id in bound
    for other_id in before:
        if other_id != target_id:
            assert other_id not in bound


@pytest.mark.asyncio
async def test_sender_delete_commits_only_that_message(client: AsyncClient):
    owner_headers, _member_headers, project_id, owner_msg, member_msg = await _room(
        client, "designer",
    )
    before = await _snapshot()

    with _recording_chat_updates() as updates:
        resp = await client.delete(
            f"/api/chat/messages/{owner_msg['id']}",
            headers=owner_headers,
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["message_id"] == owner_msg["id"]
    assert resp.json()["deleted"] is True
    _assert_only_target_soft_deleted(before, await _snapshot(), owner_msg["id"], updates)
    listed = await _listed_ids(client, owner_headers, project_id)
    assert owner_msg["id"] not in listed
    assert member_msg["id"] in listed


@pytest.mark.asyncio
async def test_collaborator_can_delete_only_their_own_message(client: AsyncClient):
    owner_headers, member_headers, project_id, owner_msg, member_msg = await _room(
        client, "contractor",
    )
    before = await _snapshot()

    with _recording_chat_updates() as updates:
        resp = await client.delete(
            f"/api/chat/messages/{member_msg['id']}",
            headers=member_headers,
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["message_id"] == member_msg["id"]
    _assert_only_target_soft_deleted(before, await _snapshot(), member_msg["id"], updates)
    listed = await _listed_ids(client, owner_headers, project_id)
    assert owner_msg["id"] in listed
    assert member_msg["id"] not in listed


@pytest.mark.asyncio
async def test_admin_delete_commits_only_the_named_message(client: AsyncClient):
    owner_headers, _member_headers, project_id, owner_msg, member_msg = await _room(
        client, "supplier",
    )
    admin_headers, _admin_id = await _make_admin_headers()
    before = await _snapshot()

    with _recording_chat_updates() as updates:
        resp = await client.delete(
            f"/api/chat/messages/{owner_msg['id']}",
            headers=admin_headers,
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["message_id"] == owner_msg["id"]
    _assert_only_target_soft_deleted(before, await _snapshot(), owner_msg["id"], updates)
    listed = await _listed_ids(client, owner_headers, project_id)
    assert owner_msg["id"] not in listed
    assert member_msg["id"] in listed


@pytest.mark.asyncio
async def test_second_delete_of_same_message_does_not_touch_other_rows(client: AsyncClient):
    """After the sender deletes a message, deleting that id again must not rewrite other rows."""
    owner_headers, _member_headers, _project_id, owner_msg, member_msg = await _room(
        client, "designer",
    )
    first = await client.delete(
        f"/api/chat/messages/{owner_msg['id']}",
        headers=owner_headers,
    )
    assert first.status_code == 200, first.text
    before = await _snapshot()
    assert before[member_msg["id"]][0] is False

    with _recording_chat_updates() as updates:
        resp = await client.delete(
            f"/api/chat/messages/{owner_msg['id']}",
            headers=owner_headers,
        )

    assert resp.status_code == 404, resp.text
    assert updates == []
    assert await _snapshot() == before
