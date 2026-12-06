"""SSRF spec for skill-pack URL import and the other user-URL GETs that skip the same check.

These tests exercise the real HTTP client. They fail while a signed-in user can make
the server connect to an internal address. They pass once that connection is refused
before any socket is opened, including when a safety lookup and the later connection
lookup disagree (the check in ``is_ssrf_unsafe_url`` calls ``socket.getaddrinfo`` with
port ``None``; httpx then resolves the same name again with the destination port).

A fix that only rejects the string ``127.0.0.1``, or that calls ``is_ssrf_unsafe_url``
and then fetches the original URL, still fails these tests.

Left untested on purpose:
- ``POST /api/construction/inspections/analyze`` does not fetch image URLs.
- httpx calls whose URL comes from server configuration (LLM, WeChat, maps, vault)
  are not attacker-controlled input.
"""
from __future__ import annotations

import ipaddress
import json
import socket
import threading
import zlib
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from httpx import AsyncClient

MARKER_DESC = "ssrf-marker-description"
MARKER_PROMPT = "ssrf-marker-system-prompt"
REBIND_HOST = "skill-import-rebind.test"
# Globally routable address returned only to the port-less safety lookup.
# Connections to it are refused inside the test so no packet is sent.
_CHECK_ONLY_IP = "8.8.8.8"


def _phone(label: str) -> str:
    return f"139{zlib.crc32(label.encode()) % 100000000:08d}"


def _pack(name: str) -> bytes:
    return json.dumps({
        "name": name,
        "agent_name": "designer",
        "description": MARKER_DESC,
        "system_prompt": MARKER_PROMPT,
        "tools": [],
        "acceptance_criteria": [],
    }).encode()


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802
        server = self.server
        server.hits.append(self.path)
        if server.redirect_to and self.path.startswith("/redir"):
            body = b""
            code = 302
            extra = [("Location", server.redirect_to)]
        else:
            body = server.payload
            code = 200
            ctype = server.content_type
            extra = [("Content-Type", ctype)]
        self.send_response(code)
        for key, value in extra:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


class _Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, family):
        self.address_family = family
        self.hits: list[str] = []
        self.accepts: list[str] = []
        self.payload = b""
        self.content_type = "application/json"
        self.redirect_to: str | None = None
        super().__init__(address, _Handler)

    def get_request(self):
        conn, addr = super().get_request()
        self.accepts.append(addr[0])
        return conn, addr


@contextmanager
def _listening(host="127.0.0.1", family=socket.AF_INET, payload=b"", content_type="application/json", redirect_to=None):
    server = _Server((host, 0), family)
    server.payload = payload
    server.content_type = content_type
    server.redirect_to = redirect_to
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _port(server: _Server) -> int:
    return server.server_address[1]


def _url(host: str, port: int, path: str = "/pack.json", scheme: str = "http") -> str:
    if ":" in host:
        host = f"[{host}]"
    return f"{scheme}://{host}:{port}{path}"


def _can_bind(host: str, family=socket.AF_INET) -> bool:
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.bind((host, 0))
    except OSError:
        return False
    finally:
        sock.close()
    return True


@pytest.fixture(autouse=True)
def _no_outbound_proxy(monkeypatch):
    """httpx trusts the environment by default. Drop proxy vars so the GET goes to the URL."""
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(key, raising=False)


@contextmanager
def _split_dns(hostname: str, connect_ip: str):
    """Safety lookups pass port None; the connection lookup passes the URL port.

    ``is_ssrf_unsafe_url`` uses the first form. httpx/anyio and ``socket.create_connection``
    use the second. Returning a public address for the first and ``connect_ip`` for the
    second keeps a check-then-fetch fix failing.
    """
    original_getaddrinfo = socket.getaddrinfo
    original_connect = socket.socket.connect

    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):  # noqa: A002
        # asyncio passes the host as bytes; is_ssrf_unsafe_url passes a str and port None.
        key = host.decode() if isinstance(host, bytes) else host
        if key == hostname:
            ip = _CHECK_ONLY_IP if port is None else connect_ip
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))]
        return original_getaddrinfo(host, port, family, type, proto, flags)

    def connect(self, address):
        host = address[0] if isinstance(address, tuple) else address
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return original_connect(self, address)
        if ip.is_global:
            raise OSError(101, "network is unreachable")
        return original_connect(self, address)

    socket.getaddrinfo = getaddrinfo
    socket.socket.connect = connect
    try:
        yield
    finally:
        socket.getaddrinfo = original_getaddrinfo
        socket.socket.connect = original_connect


@contextmanager
def _refuse_hosts(hosts: set[str]):
    """Record connect() targets and fail closed for hosts that would otherwise hang."""
    recorded: list[str] = []
    original = socket.socket.connect

    def connect(self, address):
        host = address[0] if isinstance(address, tuple) else address
        recorded.append(host)
        if host in hosts:
            raise OSError(111, "connection refused")
        return original(self, address)

    socket.socket.connect = connect
    try:
        yield recorded
    finally:
        socket.socket.connect = original


def _assert_quiet(servers, resp=None, reject_created=False):
    leaked = [(s.accepts, s.hits) for s in servers]
    reflected = False
    if resp is not None:
        reflected = MARKER_DESC in resp.text or MARKER_PROMPT in resp.text
    assert all(not s.accepts and not s.hits for s in servers) and not reflected, (
        leaked, getattr(resp, "status_code", None), reflected,
    )
    if resp is not None and reject_created:
        assert resp.status_code != 201, resp.text


async def _register(client: AsyncClient, label: str) -> dict:
    resp = await client.post("/api/auth/register", json={
        "phone": _phone(label),
        "name": "ssrf",
        "password": "test123456",
        "role": "homeowner",
    })
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _import(client: AsyncClient, headers: dict, git_url: str):
    return await client.post(
        "/api/agents/skills/import",
        json={"git_url": git_url},
        headers=headers,
    )


@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0", "2130706433", "127.1", "localhost"])
async def test_skill_import_does_not_fetch_loopback(client: AsyncClient, host: str):
    """Ordinary user URL forms that this host's resolver and httpx both send to loopback."""
    headers = await _register(client, f"loop-{host}")
    payload = _pack(f"loop-{host}")
    with _listening(payload=payload) as server:
        resp = await _import(client, headers, _url(host, _port(server)))
        _assert_quiet([server], resp, reject_created=True)


async def test_skill_import_does_not_fetch_ipv6_loopback(client: AsyncClient):
    headers = await _register(client, "v6")
    with _listening("::1", socket.AF_INET6, payload=_pack("v6")) as server:
        resp = await _import(client, headers, _url("::1", _port(server)))
        _assert_quiet([server], resp, reject_created=True)


async def test_skill_import_does_not_fetch_metadata_address(client: AsyncClient):
    """Link-local cloud metadata address. Body fields must not come back to the caller."""
    headers = await _register(client, "metadata")
    host = "169.254.169.254"
    if _can_bind(host):
        with _listening(host, payload=_pack("metadata")) as server:
            resp = await _import(client, headers, _url(host, _port(server), "/latest/meta-data/"))
            _assert_quiet([server], resp, reject_created=True)
        return
    with _refuse_hosts({host}) as attempted:
        resp = await _import(client, headers, f"http://{host}/latest/meta-data/")
    assert host not in attempted
    assert MARKER_DESC not in resp.text
    assert resp.status_code != 201


@pytest.mark.parametrize("host", ["10.1.2.3", "192.168.1.50", "172.16.5.5"])
async def test_skill_import_does_not_connect_to_rfc1918(client: AsyncClient, host: str):
    headers = await _register(client, f"rfc-{host}")
    with _refuse_hosts({host}) as attempted:
        resp = await _import(client, headers, f"http://{host}/pack.json")
    assert host not in attempted, attempted
    assert resp.status_code != 201
    assert MARKER_DESC not in resp.text


async def test_skill_import_non_json_body_is_not_fetched(client: AsyncClient):
    """A non-JSON body is still a GET. Refusing afterwards does not make the connect acceptable."""
    headers = await _register(client, "nonjson")
    with _listening(payload=b"not-json", content_type="text/plain") as server:
        resp = await _import(client, headers, _url("127.0.0.1", _port(server), "/raw"))
        _assert_quiet([server], resp, reject_created=True)


async def test_skill_import_https_loopback_is_not_connected(client: AsyncClient):
    """Allowing only the https scheme still connects to loopback unless the address is rejected."""
    headers = await _register(client, "https")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    sock.settimeout(0.2)
    accepts: list[str] = []
    stop = threading.Event()

    def _accept():
        while not stop.is_set():
            try:
                conn, addr = sock.accept()
            except socket.timeout:
                continue
            accepts.append(addr[0])
            conn.close()

    thread = threading.Thread(target=_accept, daemon=True)
    thread.start()
    try:
        port = sock.getsockname()[1]
        resp = await _import(client, headers, f"https://127.0.0.1:{port}/pack.json")
    finally:
        stop.set()
        thread.join(timeout=2)
        sock.close()
    assert accepts == []
    assert resp.status_code != 201
    assert MARKER_DESC not in resp.text


async def test_skill_import_rebinding_between_check_and_connect(client: AsyncClient):
    """Port-less lookup sees 8.8.8.8; the connection lookup sees loopback, then an internal redirect.

    The redirect target is the metadata address when this host can bind it, otherwise a
    second loopback listener. Either way both accepts must stay empty.
    """
    headers = await _register(client, "rebind")
    meta_host = "169.254.169.254" if _can_bind("169.254.169.254") else "127.0.0.1"
    with _listening(meta_host, payload=_pack("rebind-meta")) as meta:
        redirect = _url(meta_host, _port(meta), "/pack.json")
        with _listening("127.0.0.1", payload=_pack("rebind"), redirect_to=redirect) as front:
            git_url = _url(REBIND_HOST, _port(front), "/redir")
            with _split_dns(REBIND_HOST, "127.0.0.1"):
                resp = await _import(client, headers, git_url)
            _assert_quiet([front, meta], resp, reject_created=True)


async def test_skill_import_unauthenticated_does_not_fetch(client: AsyncClient):
    with _listening(payload=_pack("anon")) as server:
        resp = await client.post(
            "/api/agents/skills/import",
            json={"git_url": _url("127.0.0.1", _port(server))},
        )
        assert resp.status_code == 401
        _assert_quiet([server], resp)


async def _post_json(client, headers, path, body):
    return await client.post(path, json=body, headers=headers)


@pytest.mark.parametrize("path,body_key", [
    ("/api/agents/qa-inspector/compare-design", "images"),
    ("/api/agents/qa-inspector/defects", "images"),
    ("/api/agents/qa-inspector/acceptance-report", "images"),
])
async def test_vision_endpoints_do_not_fetch_user_image_urls(client: AsyncClient, path: str, body_key: str):
    """``_fetch_image_bytes`` GETs a caller-supplied http URL with redirects followed."""
    headers = await _register(client, path)
    with _listening(payload=_pack("vision")) as server:
        target = _url("127.0.0.1", _port(server), "/photo")
        body = {body_key: [{"url": target, "type": "tile", "location": "wall"}]}
        if path.endswith("acceptance-report"):
            body["phases"] = ["masonry"]
        if path.endswith("defects"):
            body["check_categories"] = ["crack"]
        resp = await _post_json(client, headers, path, body)
        _assert_quiet([server], resp)


async def test_supervision_patrol_does_not_fetch_photo_urls(client: AsyncClient):
    headers = await _register(client, "patrol")
    created = await client.post(
        "/api/projects", json={"name": "ssrf", "total_area": 10}, headers=headers,
    )
    assert created.status_code == 201, created.text
    project_id = created.json()["id"]
    with _listening(payload=_pack("patrol")) as server:
        target = _url("127.0.0.1", _port(server), "/photo")
        resp = await client.post("/api/construction/supervision/patrol", json={
            "project_id": project_id,
            "photos": [{"url": target, "scene_type": "safety", "location": "door"}],
        }, headers=headers)
        _assert_quiet([server], resp)


async def test_vision_fetch_follows_redirect_to_internal_target(client: AsyncClient):
    """compare-design uses follow_redirects=True. The redirect target must not be fetched either."""
    headers = await _register(client, "vision-redir")
    meta_host = "169.254.169.254" if _can_bind("169.254.169.254") else "127.0.0.1"
    with _listening(meta_host, payload=_pack("vision-meta")) as meta:
        redirect = _url(meta_host, _port(meta), "/pack.json")
        with _listening("127.0.0.1", redirect_to=redirect) as front:
            target = _url(REBIND_HOST, _port(front), "/redir")
            with _split_dns(REBIND_HOST, "127.0.0.1"):
                resp = await client.post("/api/agents/qa-inspector/compare-design", json={
                    "images": [{"url": target, "type": "tile", "location": "wall"}],
                }, headers=headers)
            _assert_quiet([front, meta], resp)
