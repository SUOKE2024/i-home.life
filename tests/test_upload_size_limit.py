"""Oversized project-file uploads must be refused before the body is stored.

POST /api/files/upload comments a 20 MiB cap and then reads the whole upload
into memory and inserts those bytes into file_attachments. The same attachment
row is written by the splat and construction-snapshot uploads, which only
compare length after the body has been read (64 MiB).

These tests fail while that behavior remains. A fix has to reject an oversized
body with 413 before the request bytes are consumed, and it must not insert a
file_attachments row. A check that runs after the body has already been read
still fails.

Not covered here, because they do not insert file_attachments rows: product
batch upload, CAD import, AI restage, sketch analyze, camera scan, and curtain
map upload. Those handlers also read the uploaded body before any size check.
"""

import uuid
from collections.abc import AsyncIterator

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.database import async_session
from app.models.file_attachment import FileAttachment

# Cap named on the project-file handler. Nginx's shipped client_max_body_size
# uses the same 20 MiB figure; the application itself never enforces it.
PROJECT_FILE_LIMIT = 20 * 1024 * 1024
# Cap applied only after splat and snapshot handlers have read the body.
SPLAT_FILE_LIMIT = 64 * 1024 * 1024
# How far past the cap a streaming reject may read (one transport chunk plus
# the multipart preamble). The offered body is larger than this on purpose.
READ_SLACK = 256 * 1024
OVERSHOOT = 2 * 1024 * 1024
_BOUNDARY = b"----ihomeUploadLimit"
_CHUNK = 64 * 1024


def _phone() -> str:
    return "139" + f"{uuid.uuid4().int % 100_000_000:08d}"


async def _owner_project(client: AsyncClient) -> tuple[str, str]:
    registered = await client.post(
        "/api/auth/register",
        json={"phone": _phone(), "name": "上传限额", "password": "test123456"},
    )
    assert registered.status_code == 201, registered.text
    token = registered.json()["access_token"]
    created = await client.post(
        "/api/projects",
        json={"name": "上传限额项目", "total_area": 80.0},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert created.status_code == 201, created.text
    return token, created.json()["id"]


def _upload_spec(kind: str, project_id: str) -> tuple[str, list[tuple[str, str]], str, str, int]:
    if kind == "files":
        return (
            "/api/files/upload",
            [("project_id", project_id), ("category", "other")],
            "blob.bin",
            "application/octet-stream",
            PROJECT_FILE_LIMIT,
        )
    if kind == "splat":
        return (
            "/api/vr/panoramas/upload-splat",
            [("project_id", project_id), ("room_name", "客厅")],
            "scene.spz",
            "application/octet-stream",
            SPLAT_FILE_LIMIT,
        )
    if kind == "snapshot":
        return (
            f"/api/construction/projects/{project_id}/snapshots",
            [("stage", "preparation")],
            "snapshot.spz",
            "application/octet-stream",
            SPLAT_FILE_LIMIT,
        )
    raise AssertionError(kind)


def _multipart_framing(
    fields: list[tuple[str, str]], filename: str, content_type: str,
) -> tuple[bytes, bytes]:
    head = bytearray()
    for name, value in fields:
        head += b"--" + _BOUNDARY + b"\r\n"
        head += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        head += value.encode() + b"\r\n"
    head += b"--" + _BOUNDARY + b"\r\n"
    disposition = (
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    )
    head += disposition.encode()
    tail = b"\r\n--" + _BOUNDARY + b"--\r\n"
    return bytes(head), tail


async def _body_chunks(head: bytes, file_size: int, tail: bytes) -> AsyncIterator[bytes]:
    yield head
    remaining = file_size
    block = b"\0" * _CHUNK
    while remaining:
        piece = block if remaining >= _CHUNK else block[:remaining]
        remaining -= len(piece)
        yield piece
    yield tail


async def _stored_attachments() -> tuple[int, int]:
    """Return (row count, total stored file_size bytes)."""
    async with async_session() as session:
        result = await session.execute(
            select(
                func.count(),
                func.coalesce(func.sum(FileAttachment.file_size), 0),
            ).select_from(FileAttachment)
        )
        count, total = result.one()
        return int(count), int(total)


async def _post_upload(
    path: str,
    token: str,
    head: bytes,
    file_size: int,
    tail: bytes,
    *,
    declare_length: bool,
) -> tuple[int, int]:
    from app.main import app

    pulled = 0
    status_code: int | None = None
    chunks = _body_chunks(head, file_size, tail)

    async def receive() -> dict:
        nonlocal pulled
        try:
            chunk = await chunks.__anext__()
        except StopAsyncIteration:
            return {"type": "http.request", "body": b"", "more_body": False}
        pulled += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": True}

    async def send(message: dict) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]

    headers = [
        (b"authorization", f"Bearer {token}".encode()),
        (b"content-type", b"multipart/form-data; boundary=" + _BOUNDARY),
    ]
    if declare_length:
        total = len(head) + file_size + len(tail)
        headers.append((b"content-length", str(total).encode()))
    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.3", "version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "client": ("198.51.100.20", 443),
        "server": ("testserver", 80),
        "root_path": "",
    }
    await app(scope, receive, send)
    assert status_code is not None, "application returned no response"
    return status_code, pulled


@pytest.mark.asyncio
async def test_project_file_under_20mb_is_stored(client: AsyncClient):
    """A file well under the stated cap is still accepted and stored."""
    token, project_id = await _owner_project(client)
    payload = b"\x01" * (2 * 1024 * 1024)
    uploaded = await client.post(
        "/api/files/upload",
        headers={"Authorization": f"Bearer {token}"},
        data={"project_id": project_id, "category": "photo"},
        files={"file": ("room.png", payload, "image/png")},
    )
    assert uploaded.status_code == 201, uploaded.text
    body = uploaded.json()
    assert body["file_size"] == len(payload)
    downloaded = await client.get(
        f"/api/files/download/{body['id']}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert downloaded.status_code == 200
    assert downloaded.content == payload


@pytest.mark.asyncio
@pytest.mark.slow
@pytest.mark.parametrize("kind", ["files", "splat", "snapshot"])
@pytest.mark.parametrize("declare_length", [True, False], ids=["content-length", "chunked"])
async def test_oversized_upload_rejected_before_body_is_consumed(
    client: AsyncClient, kind: str, declare_length: bool,
):
    """An ordinary project owner cannot make the API read or store an oversized file.

    declare_length covers a Content-Length larger than the cap. The chunked
    case omits Content-Length, which is how a chunked request reaches the
    ASGI app. Both must stop before the extra bytes are consumed.
    """
    token, project_id = await _owner_project(client)
    path, fields, filename, content_type, limit = _upload_spec(kind, project_id)
    head, tail = _multipart_framing(fields, filename, content_type)
    file_size = limit + OVERSHOOT
    status_code, pulled = await _post_upload(
        path, token, head, file_size, tail, declare_length=declare_length,
    )
    stored_rows, stored_bytes = await _stored_attachments()
    problems: list[str] = []
    if status_code != 413:
        problems.append(f"status={status_code}, expected 413")
    if pulled > limit + READ_SLACK:
        problems.append(
            f"read {pulled} request bytes before responding; "
            f"cap is {limit} plus {READ_SLACK} bytes of slack"
        )
    if stored_rows != 0:
        problems.append(
            f"inserted {stored_rows} file_attachments row(s) totaling {stored_bytes} bytes"
        )
    assert not problems, "; ".join(problems)
