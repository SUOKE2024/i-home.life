"""One ordinary account must not be able to exhaust a worker's connection budget.

The service unit starts each worker with ``--limit-concurrency``. Project
live-channel sockets and the voice realtime socket are accepted for any
registered account, answer application heartbeats, and stay open. These
tests open that many sockets and then require sign-in and a project action
from another connection to succeed. They fail while those sockets occupy
the budget and the worker refuses the later HTTP calls.
"""

import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest
import websockets

REPO = Path(__file__).resolve().parents[1]
SERVICE_UNIT = REPO / "scripts" / "ihome.service"
_LIMITS = httpx.Limits(max_keepalive_connections=0, max_connections=10)


def _worker_connection_budget() -> int:
    """Per-worker cap declared by the shipped service unit."""
    text = SERVICE_UNIT.read_text()
    match = re.search(r"--limit-concurrency\s+(\d+)", text)
    assert match, "scripts/ihome.service does not set --limit-concurrency"
    return int(match.group(1))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _phone() -> str:
    return f"138{uuid.uuid4().int % 10**8:08d}"


def _start_worker(db_path: Path, port: int, budget: int, log_path: Path) -> subprocess.Popen:
    """One worker, same concurrency flag the service unit passes to uvicorn."""
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"
    env["PASETO_STRICT_MODE"] = "false"
    env["DEBUG"] = "true"
    env["ENVIRONMENT"] = "test"
    env["QWEN_AUDIO_API_KEY"] = ""
    env["DEEPSEEK_API_KEY"] = ""
    env["RATE_LIMIT_ENABLED"] = "true"
    log_file = log_path.open("wb")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--workers",
            "1",
            "--limit-concurrency",
            str(budget),
            "--log-level",
            "warning",
        ],
        cwd=REPO,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    proc._log_file = log_file  # type: ignore[attr-defined]
    return proc


def _stop_worker(proc: subprocess.Popen) -> None:
    log_file = getattr(proc, "_log_file", None)
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    if log_file is not None:
        log_file.close()


def _wait_ready(port: int, proc: subprocess.Popen, log_path: Path) -> None:
    deadline = time.time() + 45
    url = f"http://127.0.0.1:{port}/health"
    last = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"worker exited {proc.returncode}: {log_path.read_text()[-2000:]}")
        try:
            resp = httpx.get(url, timeout=1.0)
            if resp.status_code == 200:
                return
            last = f"{resp.status_code} {resp.text[:200]}"
        except httpx.HTTPError as exc:
            last = str(exc)
        time.sleep(0.25)
    detail = log_path.read_text()[-2000:] if log_path.exists() else ""
    raise RuntimeError(f"worker not ready ({last}). log: {detail}")


@pytest.fixture
def worker(tmp_path):
    budget = _worker_connection_budget()
    port = _free_port()
    log_path = tmp_path / "uvicorn.log"
    proc = _start_worker(tmp_path / "budget.db", port, budget, log_path)
    try:
        _wait_ready(port, proc, log_path)
        yield {"port": port, "budget": budget, "log": log_path}
    finally:
        _stop_worker(proc)


def _register(client: httpx.Client, phone: str) -> httpx.Response:
    return client.post(
        "/api/auth/register",
        json={"phone": phone, "name": "连接预算", "password": "test123456"},
    )


async def _hold(url: str, ping_body: str, budget: int) -> list:
    """Open sockets until one is refused or ``budget`` of them stay up.

    Each socket reads the server's first frame and answers with the
    application heartbeat the live channel and voice socket understand.
    """
    held = []
    for _ in range(budget):
        try:
            ws = await asyncio.wait_for(websockets.connect(url, open_timeout=5), timeout=8)
        except Exception:
            break
        try:
            await asyncio.wait_for(ws.recv(), timeout=5)
            await ws.send(ping_body)
            await asyncio.wait_for(ws.recv(), timeout=5)
        except Exception:
            await ws.close()
            break
        if ws.close_code is not None:
            break
        held.append(ws)
    return held


async def _release(sockets: list) -> None:
    for ws in sockets:
        try:
            await ws.close()
        except Exception:
            pass


def _still_open(sockets: list) -> int:
    return sum(1 for ws in sockets if ws.close_code is None)


def _probe_other_user(base: str, phone: str) -> tuple[httpx.Response, httpx.Response, httpx.Response | None]:
    """Sign-in, registration, and a project create on fresh connections."""
    with httpx.Client(base_url=base, timeout=10.0, limits=_LIMITS) as client:
        signed_in = client.post(
            "/api/auth/login",
            json={"phone": phone, "password": "test123456"},
        )
        victim_phone = _phone()
        registered = _register(client, victim_phone)
        created = None
        if registered.status_code == 201:
            token = registered.json()["access_token"]
            created = client.post(
                "/api/projects",
                json={"name": "其他人的项目", "total_area": 42.0},
                headers={"Authorization": f"Bearer {token}"},
            )
        return signed_in, registered, created


def _assert_http_still_served(held: int, budget: int, signed_in, registered, created) -> None:
    detail = (
        f"one account still held {held} sockets against the worker budget of {budget}"
    )
    assert signed_in.status_code == 200, (
        f"sign-in refused while {detail}: {signed_in.status_code} {signed_in.text[:180]}"
    )
    assert registered.status_code == 201, (
        f"registration refused while {detail}: {registered.status_code} {registered.text[:180]}"
    )
    assert created is not None and created.status_code == 201, (
        f"project create refused while {detail}: "
        f"{None if created is None else created.status_code} "
        f"{'' if created is None else created.text[:180]}"
    )


@pytest.mark.websocket
@pytest.mark.timeout(120)
def test_project_live_channel_cannot_exhaust_worker_budget(worker):
    """A project owner answering live-channel heartbeats must not fill the worker."""
    port = worker["port"]
    budget = worker["budget"]
    base = f"http://127.0.0.1:{port}"
    owner_phone = _phone()
    with httpx.Client(base_url=base, timeout=10.0, limits=_LIMITS) as client:
        registered = _register(client, owner_phone)
        assert registered.status_code == 201, registered.text
        token = registered.json()["access_token"]
        created = client.post(
            "/api/projects",
            json={"name": "直播通道", "total_area": 80.0},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert created.status_code == 201, created.text
        project_id = created.json()["id"]

    query = urlencode({"token": token})
    url = f"ws://127.0.0.1:{port}/ws/{project_id}?{query}"
    sockets = asyncio.run(_hold(url, json.dumps({"event": "ping"}), budget))
    try:
        assert sockets, "project live channel accepted no sockets; the path was not exercised"
        signed_in, victim, project = _probe_other_user(base, owner_phone)
        _assert_http_still_served(_still_open(sockets), budget, signed_in, victim, project)
    finally:
        asyncio.run(_release(sockets))


@pytest.mark.websocket
@pytest.mark.timeout(120)
def test_voice_realtime_socket_cannot_exhaust_worker_budget(worker):
    """The voice realtime socket is the same uncapped hold on the worker budget."""
    port = worker["port"]
    budget = worker["budget"]
    base = f"http://127.0.0.1:{port}"
    owner_phone = _phone()
    with httpx.Client(base_url=base, timeout=10.0, limits=_LIMITS) as client:
        registered = _register(client, owner_phone)
        assert registered.status_code == 201, registered.text
        token = registered.json()["access_token"]

    query = urlencode({"token": token})
    url = f"ws://127.0.0.1:{port}/api/voice/realtime?{query}"
    sockets = asyncio.run(_hold(url, json.dumps({"type": "ping"}), budget))
    try:
        assert sockets, "voice realtime accepted no sockets; the path was not exercised"
        signed_in, victim, project = _probe_other_user(base, owner_phone)
        _assert_http_still_served(_still_open(sockets), budget, signed_in, victim, project)
    finally:
        asyncio.run(_release(sockets))
