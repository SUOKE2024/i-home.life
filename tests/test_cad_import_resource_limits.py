"""Resource limits for POST /api/cad-import/dxf.

The handler reads an uploaded drawing with no application byte cap, writes a
temp file, and parses every record through ezdxf on a worker thread
(`import_dxf_file` → `_parse_dxf_bytes` / `_try_convert_dwg`). These tests are
the contract for closing that. They fail while that behavior is still present.

Measured on ezdxf 1.4.5 against this commit, a 200_000-LINE drawing of 6.2 MB
(under the shipped nginx `client_max_body_size 20m`) took 7.0s inside
`ezdxf.readfile`, grew RSS by 87 MB, and left a concurrent thread at 0.38 of
its idle rate. Starlette's multipart parser (the version FastAPI pulls in)
does not apply `max_part_size` to file parts, so the proxy cap is the only
limit and it is still large enough to stall a worker.

Contract, enforced before `ezdxf.readfile` / `ezdxf.read` / `ezdxf.recover.readfile`
and before `tempfile.NamedTemporaryFile` for an over-size upload:

- Reject a drawing larger than MAX_DRAWING_BYTES. The check must use the
  bytes actually uploaded. These requests are sent without Content-Length
  and with `timeout` / `X-Parse-Timeout` set to 120; neither the missing
  header nor the client value may admit the body.
- Reject a drawing with more than MAX_ACCEPTED_ENTITIES entity records
  anywhere in the file (BLOCK definitions included), not only modelspace
  entities copied into the JSON result.
- Run the parser under PARSE_TIMEOUT_SECONDS. The client cannot extend it.
  `asyncio.wait_for` around `asyncio.to_thread` is not enough: when the
  deadline passes, the parse must have stopped using CPU (a killed child
  process, not a thread left running).

An ordinary registered homeowner (role `homeowner`, not an operator) issues
every request. No other production module calls ezdxf; both the `.dxf` branch
and the `.dwg` branch of this endpoint are covered. `dwg2dxf` is not invoked
for real — the tests stub only `shutil.which` and `subprocess.run` at the
boundary in `_try_convert_dwg`, then assert on the real byte check, entity
check, and parser timeout that follow.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

import ezdxf
import pytest
from httpx import AsyncClient

from app.api import cad_import

MAX_DRAWING_BYTES = 512 * 1024
MAX_ACCEPTED_ENTITIES = 4_000
PARSE_TIMEOUT_SECONDS = 2.0
# Ceiling for the HTTP response when a parser hang must already have been killed.
# The hang itself lasts much longer (see _HANG_SECONDS); a thread that is merely
# abandoned still fails the tick-file check below.
_RESPONSE_DEADLINE_SECONDS = 4.5
_HANG_SECONDS = 8.0
_REJECT_STATUSES = {400, 408, 413, 422, 503, 504}

_LINE = "0\nLINE\n8\n0\n10\n0\n20\n0\n11\n1\n21\n0\n"
_HEADER = (
    "0\nSECTION\n2\nHEADER\n9\n$ACADVER\n1\nAC1027\n0\nENDSEC\n"
)


def _phone() -> str:
    return "138" + f"{uuid.uuid4().int % 100_000_000:08d}"


def _line_section(n: int, section: str) -> bytes:
    parts = [_HEADER, f"0\nSECTION\n2\n{section}\n"]
    if section == "BLOCKS":
        parts.append("0\nBLOCK\n8\n0\n2\nBOMB\n70\n0\n10\n0\n20\n0\n30\n0\n")
    parts.append(_LINE * n)
    if section == "BLOCKS":
        parts.append("0\nENDBLK\n8\n0\n")
    parts.append("0\nENDSEC\n")
    return "".join(parts).encode("ascii")


def _entities_dxf(n: int) -> bytes:
    """n LINE records in modelspace. ~31 bytes each, so 8_000 stays under the byte cap."""
    return _line_section(n, "ENTITIES") + b"0\nEOF\n"


def _blocks_dxf(block_lines: int) -> bytes:
    """Many LINE records in a block, one LINE in modelspace. ezdxf loads both."""
    body = _line_section(block_lines, "BLOCKS") + _line_section(1, "ENTITIES")
    return body + b"0\nEOF\n"


def _padded_dxf(min_bytes: int) -> bytes:
    """One LINE plus group-999 comments. ezdxf skips 999 but still reads them."""
    comment = "999\n" + ("B" * 78) + "\n"
    header = _HEADER + "0\nSECTION\n2\nENTITIES\n"
    footer = _LINE + "0\nENDSEC\n0\nEOF\n"
    repeats = (min_bytes // len(comment)) + 2
    text = header + (comment * repeats) + footer
    data = text.encode("ascii")
    assert len(data) > min_bytes
    return data


def _multipart(filename: str, payload: bytes, content_type: str) -> tuple[str, bytes]:
    boundary = "----cadlimittest"
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("ascii")
    tail = f"\r\n--{boundary}--\r\n".encode("ascii")
    return f"multipart/form-data; boundary={boundary}", head + payload + tail


async def _chunks(body: bytes):
    """Yield the body with no single buffer holding a Content-Length the client sets."""
    step = 32 * 1024
    for offset in range(0, len(body), step):
        yield body[offset:offset + step]


async def _register(client: AsyncClient) -> str:
    resp = await client.post(
        "/api/auth/register",
        json={"phone": _phone(), "name": "业主", "password": "test123456"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    # Ordinary account. Registration refuses admin; this user is not an operator.
    assert body["user"]["role"] == "homeowner"
    return body["access_token"]


async def _upload(
    client: AsyncClient,
    token: str,
    filename: str,
    payload: bytes,
    content_type: str,
) -> object:
    media, body = _multipart(filename, payload, content_type)
    # Query and headers ask for a long parse. The server timeout must ignore them.
    # Async body ⇒ no Content-Length (httpx sends Transfer-Encoding: chunked).
    return await client.post(
        "/api/cad-import/dxf?timeout=120&parse_timeout=120",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": media,
            "X-Parse-Timeout": "120",
            "X-Request-Timeout": "120",
        },
        content=_chunks(body),
    )


def _assert_rejected_without_parse(resp, calls: dict) -> None:
    assert calls["readfile"] == 0, calls
    assert calls["read"] == 0, calls
    assert calls["recover"] == 0, calls
    assert resp.status_code in _REJECT_STATUSES, resp.text[:300]


@pytest.fixture
def parse_calls(monkeypatch):
    """Count parser entry points. Each wrapper still calls the real function."""
    from ezdxf import recover

    calls = {"readfile": 0, "read": 0, "recover": 0, "temp": 0, "subprocess": 0}
    real_readfile = ezdxf.readfile
    real_read = ezdxf.read
    real_recover = recover.readfile
    real_temp = cad_import.tempfile.NamedTemporaryFile

    def _wrap(key, fn):
        def inner(*args, **kwargs):
            calls[key] += 1
            return fn(*args, **kwargs)
        return inner

    monkeypatch.setattr(ezdxf, "readfile", _wrap("readfile", real_readfile))
    monkeypatch.setattr(ezdxf, "read", _wrap("read", real_read))
    monkeypatch.setattr(recover, "readfile", _wrap("recover", real_recover))
    monkeypatch.setattr(
        cad_import.tempfile, "NamedTemporaryFile", _wrap("temp", real_temp),
    )
    return calls


def _install_converter(monkeypatch, calls: dict, dxf_output: bytes | None):
    """Pretend dwg2dxf is installed. Optionally write a DXF for `-o`."""

    def which(name: str):
        if name == "dwg2dxf":
            return "/usr/bin/dwg2dxf"
        return None

    def fake_run(cmd, **kwargs):
        calls["subprocess"] += 1
        if dxf_output is not None:
            out = cmd[cmd.index("-o") + 1]
            Path(out).write_bytes(dxf_output)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="stub")

    monkeypatch.setattr(cad_import.shutil, "which", which)
    monkeypatch.setattr(cad_import.subprocess, "run", fake_run)


@pytest.mark.asyncio
async def test_oversize_dxf_rejected_before_parse(client: AsyncClient, parse_calls):
    """A comment-padded drawing has a single LINE, so an entity cap does not cover it.

    The body is past MAX_DRAWING_BYTES and far under the 20 MB proxy cap.
    Group 999 is a real comment ezdxf accepts; the current handler returns 200.
    """
    token = await _register(client)
    payload = _padded_dxf(MAX_DRAWING_BYTES + 1)
    assert payload.count(b"\nLINE\n") == 1
    assert MAX_DRAWING_BYTES < len(payload) < 20 * 1024 * 1024

    resp = await _upload(client, token, "plan.DXF", payload, "application/dxf")

    assert parse_calls["temp"] == 0, parse_calls
    _assert_rejected_without_parse(resp, parse_calls)


@pytest.mark.asyncio
async def test_dense_dxf_under_proxy_cap_rejected_before_parse(
    client: AsyncClient, parse_calls,
):
    """Tens of thousands of LINE entities, still only a couple of megabytes."""
    token = await _register(client)
    payload = _entities_dxf(40_000)
    assert len(payload) < 20 * 1024 * 1024
    assert len(payload) > MAX_DRAWING_BYTES

    resp = await _upload(client, token, "dense.dxf", payload, "application/dxf")

    assert parse_calls["temp"] == 0, parse_calls
    _assert_rejected_without_parse(resp, parse_calls)


@pytest.mark.asyncio
async def test_modelspace_entity_cap_before_parse(client: AsyncClient, parse_calls):
    """Under the byte cap, over the entity cap, all records in modelspace."""
    token = await _register(client)
    payload = _entities_dxf(MAX_ACCEPTED_ENTITIES + 1)
    assert len(payload) < MAX_DRAWING_BYTES
    assert payload.count(b"\nLINE\n") == MAX_ACCEPTED_ENTITIES + 1

    resp = await _upload(client, token, "many.dxf", payload, "application/dxf")

    _assert_rejected_without_parse(resp, parse_calls)


@pytest.mark.asyncio
async def test_block_entities_count_toward_cap(client: AsyncClient, parse_calls):
    """Modelspace has one LINE. The block still has to be refused before readfile.

    `ezdxf.readfile` loads BLOCKS in `Drawing._load_section_dict` before the
    handler filters modelspace, so a cap that only counts the JSON result
    still lets this file through.
    """
    token = await _register(client)
    payload = _blocks_dxf(MAX_ACCEPTED_ENTITIES + 1)
    assert len(payload) < MAX_DRAWING_BYTES
    assert payload.count(b"\nLINE\n") == MAX_ACCEPTED_ENTITIES + 2

    resp = await _upload(client, token, "blocks.dxf", payload, "application/dxf")

    _assert_rejected_without_parse(resp, parse_calls)


@pytest.mark.asyncio
async def test_oversize_dwg_rejected_before_tempfile(
    client: AsyncClient, parse_calls, monkeypatch,
):
    """With dwg2dxf on a whitelisted path, an over-size DWG must not be written out."""
    _install_converter(monkeypatch, parse_calls, dxf_output=None)
    token = await _register(client)
    payload = b"AC1015" + (b"\x00" * (MAX_DRAWING_BYTES + 64))
    assert len(payload) > MAX_DRAWING_BYTES

    resp = await _upload(client, token, "plan.DWG", payload, "application/acad")

    assert parse_calls["temp"] == 0, parse_calls
    assert parse_calls["subprocess"] == 0, parse_calls
    content_type = resp.headers.get("content-type", "")
    detail = resp.json().get("detail", "") if content_type.startswith("application/json") else ""
    assert "未安装" not in str(detail)
    _assert_rejected_without_parse(resp, parse_calls)


@pytest.mark.asyncio
async def test_dwg_conversion_output_rejected_before_parse(
    client: AsyncClient, parse_calls, monkeypatch,
):
    """A small DWG whose converter output exceeds the byte cap is not parsed.

    The upload itself is under the cap, so a check that only looks at the
    original body still calls `_parse_dxf_bytes` on the expanded DXF.
    """
    expanded = _padded_dxf(MAX_DRAWING_BYTES + 1)
    _install_converter(monkeypatch, parse_calls, dxf_output=expanded)
    token = await _register(client)
    payload = b"AC1015\x00small"

    resp = await _upload(client, token, "small.dwg", payload, "application/acad")

    assert parse_calls["subprocess"] == 1
    _assert_rejected_without_parse(resp, parse_calls)


def _hang_readfile(monkeypatch, tick_path: str, stop: threading.Event):
    real = ezdxf.readfile

    def wrapped(filename, *args, **kwargs):
        doc = real(filename, *args, **kwargs)
        with open(tick_path, "ab", buffering=0) as handle:
            handle.write(b"S")
        deadline = time.perf_counter() + _HANG_SECONDS
        while time.perf_counter() < deadline and not stop.is_set():
            with open(tick_path, "ab", buffering=0) as handle:
                handle.write(b"x")
            total = 0
            for _ in range(8_000):
                total += 1
        return doc

    monkeypatch.setattr(ezdxf, "readfile", wrapped)


async def _assert_hang_is_killed(upload, tick_path: str, stop: threading.Event):
    started = time.perf_counter()
    task = asyncio.create_task(upload)
    try:
        done, pending = await asyncio.wait({task}, timeout=_RESPONSE_DEADLINE_SECONDS)
        elapsed = time.perf_counter() - started
        assert not pending, (
            f"parser still running after {_RESPONSE_DEADLINE_SECONDS}s "
            f"(client asked for 120s; hard cap is {PARSE_TIMEOUT_SECONDS}s)"
        )
        resp = task.result()
        assert resp.status_code in _REJECT_STATUSES, getattr(resp, "text", "")[:300]
        # Instant rejection never entered the parser. A real timeout is near the cap.
        assert elapsed >= 0.5, elapsed
        assert os.path.getsize(tick_path) >= 1
        sample = os.path.getsize(tick_path)
        await asyncio.sleep(0.3)
        assert os.path.getsize(tick_path) == sample, (
            "parser kept running after the response; "
            "waiting on the thread does not stop ezdxf.readfile"
        )
    finally:
        stop.set()
        if not task.done():
            try:
                await asyncio.wait_for(task, timeout=_HANG_SECONDS)
            except (asyncio.TimeoutError, Exception):
                task.cancel()


@pytest.mark.asyncio
async def test_dxf_parse_timeout_is_not_extendable(client: AsyncClient, monkeypatch):
    """A small, otherwise legal DXF whose parse does not return must be killed.

    The wrapper calls the real `ezdxf.readfile` and then holds the GIL the way
    that function does. The request asks for timeout=120. The handler has to
    stop the parse near PARSE_TIMEOUT_SECONDS anyway.
    """
    token = await _register(client)
    payload = _entities_dxf(5)
    assert len(payload) < MAX_DRAWING_BYTES
    assert payload.count(b"\nLINE\n") < MAX_ACCEPTED_ENTITIES
    stop = threading.Event()
    with tempfile.NamedTemporaryFile(prefix="cad-hang-", delete=False) as handle:
        tick_path = handle.name
    _hang_readfile(monkeypatch, tick_path, stop)
    try:
        await _assert_hang_is_killed(
            _upload(client, token, "tiny.dxf", payload, "application/dxf"),
            tick_path,
            stop,
        )
    finally:
        stop.set()
        Path(tick_path).unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_dwg_parse_timeout_is_not_extendable(
    client: AsyncClient, monkeypatch, parse_calls,
):
    """The DWG branch parses converted bytes through the same `_parse_dxf_bytes`."""
    tiny = _entities_dxf(5)
    _install_converter(monkeypatch, parse_calls, dxf_output=tiny)
    token = await _register(client)
    stop = threading.Event()
    with tempfile.NamedTemporaryFile(prefix="cad-hang-", delete=False) as handle:
        tick_path = handle.name
    _hang_readfile(monkeypatch, tick_path, stop)
    try:
        await _assert_hang_is_killed(
            _upload(client, token, "tiny.dwg", b"AC1015\x00ok", "application/acad"),
            tick_path,
            stop,
        )
    finally:
        stop.set()
        Path(tick_path).unlink(missing_ok=True)
