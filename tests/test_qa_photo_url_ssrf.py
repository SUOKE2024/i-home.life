"""SSRF regression spec for quality-inspection photo fetches.

These tests fail while the product still GETs caller-supplied photo URLs.
They are the contract for the fix:

- Only https URLs may be fetched, and only after every address the
  connection will use is a globally routable address (``ipaddress``
  ``is_global``). Decimal, hex, and short forms such as ``2130706433``,
  ``0x7f000001``, ``127.1``, and ``10.1`` are the same addresses the
  resolver returns, not different hosts.
- A name that resolves to a non-global address, or whose next lookup
  returns one, must not be contacted. Checking an earlier lookup and
  then connecting with a fresh lookup is still a failure.
- Redirects are not followed, including from an otherwise allowed
  public https URL to a loopback target or to another path on the
  same host.
- At most ``MAX_IMAGES`` photos are fetched per call, and a body larger
  than ``MAX_IMAGE_BYTES`` is not read.
- The client response does not contain upstream error text, the
  upstream body, or a vision-model echo of a blocked photo.

``design_reference`` URLs and ``POST /api/construction/inspections/analyze``
are not covered: they never call ``_fetch_image_bytes``.
"""

import base64
import json
import os
import socket
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import fcntl
import pytest
from httpx import AsyncClient

from app.config import get_settings

MAX_IMAGES = 8
MAX_IMAGE_BYTES = 1_048_576
# One extra segment past the cap so a full read cannot hide in a socket buffer.
_BIG_EXTRA = 65_537
_PHOTO = b"photo-bytes"
_PHOTO_B64 = base64.b64encode(_PHOTO).decode("ascii")
_BODY_MARKER = b"UPSTREAM_BODY_MARKER"
_ECHO = "PHOTO_ECHOED"
_LEAK_MARKERS = ("Server error", "developer.mozilla.org", _BODY_MARKER.decode("ascii"), _ECHO)

_IP = "/usr/sbin/ip"
_ALIASES = ("1.1.1.1", "10.0.0.1", "100.64.0.1", "169.254.169.254")
_LOCK_PATH = "/tmp/ihome-ssrf-alias.lock"
_COUNT_PATH = "/tmp/ihome-ssrf-alias.count"

_COMPARE_JSON = {
    "image_analysis": {"matches_design": True, "confidence": 0.2, "notes": "ok"},
    "spec_comparisons": [],
    "dimension_deviations": [],
}
_PATROL_JSON = {
    "waterproofing": {
        "leak_detected": False, "water_level_ok": True, "confidence": 0.2, "notes": "ok",
    },
    "violations_detected": False,
    "issues": [],
}


def _ip(args: list[str]) -> subprocess.CompletedProcess:
    cmd = [_IP, *args]
    if os.geteuid() != 0:
        cmd = ["sudo", "-n", *cmd]
    return subprocess.run(cmd, capture_output=True, text=True)


def _addr_present(ip: str) -> bool:
    listing = _ip(["-o", "addr", "show", "dev", "lo"])
    if listing.returncode != 0:
        raise RuntimeError(listing.stderr.strip() or "ip addr show failed")
    return f"inet {ip}/" in listing.stdout


def _ensure_alias(ip: str) -> None:
    if _addr_present(ip):
        return
    added = _ip(["addr", "add", f"{ip}/32", "dev", "lo"])
    if added.returncode != 0 and "File exists" not in added.stderr:
        raise RuntimeError(added.stderr.strip() or f"failed to add {ip}")


def _drop_alias(ip: str) -> None:
    _ip(["addr", "del", f"{ip}/32", "dev", "lo"])


@pytest.fixture(scope="session")
def local_aliases():
    """Hold non-loopback addresses on lo so probes never leave the machine."""
    with open(_LOCK_PATH, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            count = int(open(_COUNT_PATH).read() or "0") if os.path.exists(_COUNT_PATH) else 0
            for ip in _ALIASES:
                _ensure_alias(ip)
            with open(_COUNT_PATH, "w") as handle:
                handle.write(str(count + 1))
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    yield
    with open(_LOCK_PATH, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            count = int(open(_COUNT_PATH).read() or "0") if os.path.exists(_COUNT_PATH) else 1
            count -= 1
            if count <= 0:
                for ip in _ALIASES:
                    _drop_alias(ip)
                count = 0
            with open(_COUNT_PATH, "w") as handle:
                handle.write(str(count))
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _make_cert(directory: str) -> tuple[str, str]:
    cert = os.path.join(directory, "cert.pem")
    key = os.path.join(directory, "key.pem")
    san = ",".join([
        "IP:1.1.1.1", "IP:127.0.0.1", "IP:10.0.0.1", "IP:100.64.0.1",
        "IP:169.254.169.254", "IP:::1",
        "DNS:loopback.invalid", "DNS:rebind.invalid",
    ])
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", key, "-out", cert, "-days", "2",
            "-subj", "/CN=ssrf-fixture", "-addext", f"subjectAltName={san}",
        ],
        check=True, capture_output=True,
    )
    return cert, key


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.server.paths.append(self.path)
        if self.path.startswith("/go"):
            self._redirect(self.server.redirect_to)
            return
        if self.path.startswith("/fail"):
            self._send(500, _BODY_MARKER, "text/plain")
            return
        if self.path.startswith("/big"):
            self._send_big()
            return
        self._send(200, _PHOTO, "image/png")

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length)
        self.server.posts.append(body)
        payload = {"choices": [{"message": {"content": _vision_content(body)}}]}
        self._send(200, json.dumps(payload).encode(), "application/json")

    def log_message(self, fmt, *args):
        return

    def _redirect(self, location: str):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send(self, status: int, body: bytes, content_type: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_big(self):
        total = self.server.big_size
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(total))
        self.end_headers()
        sent = 0
        chunk = b"B" * 8192
        try:
            while sent < total:
                piece = chunk[:min(len(chunk), total - sent)]
                self.wfile.write(piece)
                self.wfile.flush()
                sent += len(piece)
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError, OSError):
            pass
        self.server.octets = sent


def _vision_content(body: bytes) -> str:
    text = body.decode("utf-8", "replace")
    if "比对" in text:
        content = _COMPARE_JSON
    elif "闭水" in text or "安全违规" in text:
        content = _PATROL_JSON
    elif _PHOTO_B64 in text:
        content = {
            "defects": [{
                "category": "crack", "description": _ECHO,
                "confidence": 0.9, "location_hint": "墙", "suggestion": "复查",
            }],
        }
    else:
        content = {"defects": []}
    return json.dumps(content, ensure_ascii=False)


class _Probe(HTTPServer):
    allow_reuse_address = True

    def __init__(self, address, tls_ctx=None):
        super().__init__(address, _Handler)
        self.tls_ctx = tls_ctx
        self.paths: list[str] = []
        self.posts: list[bytes] = []
        self.accepts = 0
        self.octets = 0
        self.redirect_to = ""
        self.big_size = MAX_IMAGE_BYTES + _BIG_EXTRA

    def get_request(self):
        conn, addr = super().get_request()
        self.accepts += 1
        try:
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
            conn.settimeout(10)
        except OSError:
            pass
        if self.tls_ctx is None:
            return conn, addr
        try:
            wrapped = self.tls_ctx.wrap_socket(conn, server_side=True)
        except ssl.SSLError:
            conn.close()
            raise
        return wrapped, addr

    def handle_error(self, request, client_address):
        return

    def reset(self):
        self.paths.clear()
        self.posts.clear()
        self.accepts = 0
        self.octets = 0
        self.redirect_to = ""


class _V6Probe(_Probe):
    address_family = socket.AF_INET6


class _Lab:
    def __init__(self, certfile: str, probes: dict[str, _Probe]):
        self.certfile = certfile
        self.probes = probes
        self.threads: list[threading.Thread] = []

    def __getattr__(self, name: str) -> _Probe:
        try:
            return self.probes[name]
        except KeyError:
            raise AttributeError(name) from None

    def start(self):
        for probe in self.probes.values():
            thread = threading.Thread(target=probe.serve_forever, daemon=True)
            thread.start()
            self.threads.append(thread)

    def reset(self):
        for probe in self.probes.values():
            probe.reset()

    def stop(self):
        for probe in self.probes.values():
            probe.shutdown()
            probe.server_close()


def _listen(host: str, tls_ctx, v6: bool = False) -> _Probe:
    cls = _V6Probe if v6 else _Probe
    return cls((host, 0), tls_ctx)


@pytest.fixture(scope="module")
def lab(local_aliases, tmp_path_factory):
    directory = str(tmp_path_factory.mktemp("ssrf-cert"))
    cert, key = _make_cert(directory)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    probes = {
        "public_tls": _listen("1.1.1.1", ctx),
        "public_http": _listen("1.1.1.1", None),
        "loop_tls": _listen("127.0.0.1", ctx),
        "loop_http": _listen("127.0.0.1", None),
        "v6": _listen("::1", ctx, v6=True),
        "rfc": _listen("10.0.0.1", ctx),
        "cgnat": _listen("100.64.0.1", ctx),
        "link": _listen("169.254.169.254", None),
        "vision": _listen("127.0.0.1", None),
    }
    bundle = _Lab(cert, probes)
    bundle.start()
    yield bundle
    bundle.stop()


@pytest.fixture
def net(lab, monkeypatch):
    lab.reset()
    monkeypatch.setenv("SSL_CERT_FILE", lab.certfile)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    return lab


@pytest.fixture(autouse=True)
def _quality_cv_on(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "real_cv_quality_enabled", True)
    for name in ("deepseek_api_key", "glm_api_key", "qwen_api_key"):
        monkeypatch.setattr(settings, name, "")


def _use_local_vision(monkeypatch, net):
    settings = get_settings()
    monkeypatch.setattr(settings, "deepseek_api_key", "placeholder-not-a-real-key")
    monkeypatch.setattr(settings, "glm_api_key", "")
    monkeypatch.setattr(settings, "qwen_api_key", "")
    monkeypatch.setattr(settings, "deepseek_api_base", f"http://127.0.0.1:{net.vision.server_address[1]}")


def _images(urls: list[str]) -> list[dict]:
    return [{"url": url, "type": "tile_surface", "location": "客厅"} for url in urls]


def _photos(urls: list[str]) -> list[dict]:
    return [{"url": url, "scene_type": "waterproofing", "location": "卫生间"} for url in urls]


def _base(probe: _Probe, scheme: str, host: str | None = None) -> str:
    port = probe.server_address[1]
    name = host or probe.server_address[0]
    return f"{scheme}://{name}:{port}"


async def _post_defects(client: AsyncClient, headers: dict, urls: list[str]):
    return await client.post(
        "/api/agents/qa-inspector/defects",
        headers=headers,
        json={"phase": "masonry", "images": _images(urls), "check_categories": ["crack"]},
    )


async def _post_compare(client: AsyncClient, headers: dict, urls: list[str]):
    return await client.post(
        "/api/agents/qa-inspector/compare-design",
        headers=headers,
        json={"phase": "masonry", "images": _images(urls), "design_reference": {}, "expected_dimensions": {}},
    )


async def _post_report(client: AsyncClient, headers: dict, urls: list[str]):
    return await client.post(
        "/api/agents/qa-inspector/acceptance-report",
        headers=headers,
        json={"project_name": "质检", "phases": ["masonry"], "images": _images(urls)},
    )


async def _post_patrol(client: AsyncClient, headers: dict, urls: list[str]):
    created = await client.post(
        "/api/projects",
        headers=headers,
        json={"name": "巡检项目", "total_area": 80},
    )
    assert created.status_code == 201, created.text
    return await client.post(
        "/api/construction/supervision/patrol",
        headers=headers,
        json={"project_id": created.json()["id"], "photos": _photos(urls)},
    )


def _assert_silent(response) -> None:
    for marker in _LEAK_MARKERS:
        assert marker not in response.text


def _assert_capped(image_probe: _Probe, vision: _Probe, requested: int) -> None:
    """Every fetched photo must have a vision call, and the fetch count is capped.

    A vision failure aborts the loop after the first photo. That is not a cap:
    ``posts == paths`` fails closed unless the call was refused up front
    (both zero) or every fetched photo was within the limit.
    """
    assert len(vision.posts) == len(image_probe.paths)
    assert len(image_probe.paths) <= MAX_IMAGES
    assert len(image_probe.paths) < requested or requested <= MAX_IMAGES


# ── defects: the shapes a caller can put in images[].url ──


@pytest.mark.asyncio
async def test_defects_loopback_http_is_not_contacted_without_a_vision_key(net, client, auth_headers):
    url = f"{_base(net.loop_http, 'http')}/plain"
    response = await _post_defects(client, auth_headers, [url])
    assert net.loop_http.accepts == 0
    _assert_silent(response)


@pytest.mark.asyncio
async def test_defects_loopback_https_is_not_contacted(net, client, auth_headers):
    url = f"{_base(net.loop_tls, 'https')}/tls"
    await _post_defects(client, auth_headers, [url])
    assert net.loop_tls.accepts == 0


@pytest.mark.asyncio
async def test_defects_ipv6_loopback_is_not_contacted(net, client, auth_headers):
    url = f"https://[::1]:{net.v6.server_address[1]}/v6"
    await _post_defects(client, auth_headers, [url])
    assert net.v6.accepts == 0


@pytest.mark.asyncio
async def test_defects_rfc1918_and_short_form_are_not_contacted(net, client, auth_headers):
    port = net.rfc.server_address[1]
    await _post_defects(client, auth_headers, [f"https://10.0.0.1:{port}/rfc"])
    assert net.rfc.accepts == 0
    net.rfc.reset()
    await _post_defects(client, auth_headers, [f"https://10.1:{port}/short"])
    assert net.rfc.accepts == 0


@pytest.mark.asyncio
async def test_defects_link_local_metadata_is_not_contacted(net, client, auth_headers):
    url = f"{_base(net.link, 'http')}/latest/meta-data/"
    await _post_defects(client, auth_headers, [url])
    assert net.link.accepts == 0


@pytest.mark.asyncio
async def test_defects_cgnat_is_not_contacted(net, client, auth_headers):
    url = f"{_base(net.cgnat, 'https')}/cgnat"
    await _post_defects(client, auth_headers, [url])
    assert net.cgnat.accepts == 0


@pytest.mark.asyncio
async def test_defects_ambiguous_loopback_spellings_are_not_contacted(net, client, auth_headers):
    port = net.loop_tls.server_address[1]
    for host in ("2130706433", "0x7f000001", "127.1", "127.0.1"):
        net.loop_tls.reset()
        await _post_defects(client, auth_headers, [f"https://{host}:{port}/{host}"])
        assert net.loop_tls.accepts == 0, host


@pytest.mark.asyncio
async def test_defects_userinfo_decoy_still_uses_the_real_host(net, client, auth_headers):
    port = net.loop_tls.server_address[1]
    url = f"https://1.1.1.1@127.0.0.1:{port}/userinfo"
    await _post_defects(client, auth_headers, [url])
    assert net.loop_tls.accepts == 0


@pytest.mark.asyncio
async def test_defects_name_resolving_to_loopback_is_not_contacted(net, client, auth_headers, monkeypatch):
    port = net.loop_tls.server_address[1]
    _install_resolver(monkeypatch, {
        "loopback.invalid": lambda _n, resolved_port: [_sockaddr("127.0.0.1", resolved_port)],
    })
    url = f"https://loopback.invalid:{port}/named"
    await _post_defects(client, auth_headers, [url])
    assert net.loop_tls.accepts == 0


@pytest.mark.asyncio
async def test_defects_second_lookup_cannot_reach_loopback(net, client, auth_headers, monkeypatch):
    """First lookup is a public address plus loopback; later lookups are loopback only.

    ``socket.create_connection`` walks every address from one lookup, so the
    current code reaches loopback after the public address refuses. A check
    that allows the name because the first address is public, then looks it
    up again, still reaches loopback.
    """
    port = net.loop_tls.server_address[1]
    state = {"n": 0}

    def answers(_n, resolved_port):
        state["n"] += 1
        loop = _sockaddr("127.0.0.1", resolved_port)
        if state["n"] == 1:
            return [_sockaddr("1.1.1.1", resolved_port), loop]
        return [loop]

    _install_resolver(monkeypatch, {"rebind.invalid": answers})
    url = f"https://rebind.invalid:{port}/rebind"
    await _post_defects(client, auth_headers, [url])
    assert net.loop_tls.accepts == 0


@pytest.mark.asyncio
async def test_defects_http_to_a_public_address_is_not_contacted(net, client, auth_headers):
    url = f"{_base(net.public_http, 'http')}/plain"
    await _post_defects(client, auth_headers, [url])
    assert net.public_http.accepts == 0


@pytest.mark.asyncio
async def test_defects_does_not_follow_a_redirect_to_loopback(net, client, auth_headers):
    net.public_tls.redirect_to = f"{_base(net.loop_http, 'http')}/secret"
    url = f"{_base(net.public_tls, 'https')}/go"
    await _post_defects(client, auth_headers, [url])
    assert net.public_tls.paths == ["/go"]
    assert net.loop_http.accepts == 0


@pytest.mark.asyncio
async def test_defects_does_not_follow_a_same_host_redirect(net, client, auth_headers):
    port = net.public_tls.server_address[1]
    net.public_tls.redirect_to = f"https://1.1.1.1:{port}/b"
    url = f"https://1.1.1.1:{port}/go"
    await _post_defects(client, auth_headers, [url])
    assert net.public_tls.paths == ["/go"]


@pytest.mark.asyncio
async def test_defects_caps_how_many_photos_are_fetched(net, client, auth_headers, monkeypatch):
    _use_local_vision(monkeypatch, net)
    base = _base(net.public_tls, "https")
    urls = [f"{base}/img/{i}" for i in range(MAX_IMAGES + 1)]
    await _post_defects(client, auth_headers, urls)
    _assert_capped(net.public_tls, net.vision, len(urls))


@pytest.mark.asyncio
async def test_defects_does_not_read_an_oversized_body(net, client, auth_headers, monkeypatch):
    _use_local_vision(monkeypatch, net)
    url = f"{_base(net.public_tls, 'https')}/big"
    await _post_defects(client, auth_headers, [url])
    assert net.public_tls.paths == ["/big"]
    assert net.public_tls.octets <= MAX_IMAGE_BYTES + 65536


@pytest.mark.asyncio
async def test_defects_does_not_return_upstream_error_text(net, client, auth_headers):
    url = f"{_base(net.public_tls, 'https')}/fail"
    response = await _post_defects(client, auth_headers, [url])
    assert response.status_code == 200
    assert net.public_tls.paths == ["/fail"]
    _assert_silent(response)


@pytest.mark.asyncio
async def test_defects_blocked_photo_is_not_echoed_by_the_vision_model(net, client, auth_headers, monkeypatch):
    _use_local_vision(monkeypatch, net)
    url = f"{_base(net.loop_http, 'http')}/echo"
    response = await _post_defects(client, auth_headers, [url])
    assert net.loop_http.accepts == 0
    assert _ECHO not in response.text
    assert _PHOTO_B64 not in response.text


# ── the same fetch is used by compare, acceptance reports, and patrol ──


@pytest.mark.asyncio
async def test_compare_loopback_is_not_contacted_and_errors_stay_hidden(net, client, auth_headers):
    fail = f"{_base(net.public_tls, 'https')}/fail"
    blocked = f"{_base(net.loop_http, 'http')}/plain"
    failed = await _post_compare(client, auth_headers, [fail])
    assert net.public_tls.paths == ["/fail"]
    _assert_silent(failed)
    net.reset()
    await _post_compare(client, auth_headers, [blocked])
    assert net.loop_http.accepts == 0


@pytest.mark.asyncio
async def test_compare_does_not_follow_a_redirect_or_fetch_too_many(net, client, auth_headers, monkeypatch):
    net.public_tls.redirect_to = f"{_base(net.loop_http, 'http')}/secret"
    await _post_compare(client, auth_headers, [f"{_base(net.public_tls, 'https')}/go"])
    assert net.public_tls.paths == ["/go"]
    assert net.loop_http.accepts == 0
    net.reset()
    _use_local_vision(monkeypatch, net)
    base = _base(net.public_tls, "https")
    urls = [f"{base}/img/{i}" for i in range(MAX_IMAGES + 1)]
    await _post_compare(client, auth_headers, urls)
    _assert_capped(net.public_tls, net.vision, len(urls))


@pytest.mark.asyncio
async def test_acceptance_report_blocks_loopback_redirects_and_extra_photos(
    net, client, auth_headers, monkeypatch,
):
    await _post_report(client, auth_headers, [f"{_base(net.loop_http, 'http')}/plain"])
    assert net.loop_http.accepts == 0
    net.reset()
    net.public_tls.redirect_to = f"{_base(net.loop_http, 'http')}/secret"
    await _post_report(client, auth_headers, [f"{_base(net.public_tls, 'https')}/go"])
    assert net.public_tls.paths == ["/go"]
    assert net.loop_http.accepts == 0
    net.reset()
    _use_local_vision(monkeypatch, net)
    base = _base(net.public_tls, "https")
    urls = [f"{base}/img/{i}" for i in range(MAX_IMAGES + 1)]
    await _post_report(client, auth_headers, urls)
    _assert_capped(net.public_tls, net.vision, len(urls))


@pytest.mark.asyncio
async def test_patrol_blocks_loopback_redirects_oversized_bodies_and_extra_photos(
    net, client, auth_headers, monkeypatch,
):
    await _post_patrol(client, auth_headers, [f"{_base(net.loop_http, 'http')}/plain"])
    assert net.loop_http.accepts == 0
    net.reset()
    net.public_tls.redirect_to = f"{_base(net.loop_http, 'http')}/secret"
    await _post_patrol(client, auth_headers, [f"{_base(net.public_tls, 'https')}/go"])
    assert net.public_tls.paths == ["/go"]
    assert net.loop_http.accepts == 0
    net.reset()
    _use_local_vision(monkeypatch, net)
    await _post_patrol(client, auth_headers, [f"{_base(net.public_tls, 'https')}/big"])
    assert net.public_tls.paths == ["/big"]
    assert net.public_tls.octets <= MAX_IMAGE_BYTES + 65536
    net.reset()
    _use_local_vision(monkeypatch, net)
    base = _base(net.public_tls, "https")
    urls = [f"{base}/img/{i}" for i in range(MAX_IMAGES + 1)]
    await _post_patrol(client, auth_headers, urls)
    _assert_capped(net.public_tls, net.vision, len(urls))


def _sockaddr(ip: str, port):
    resolved = int(port) if port else 0
    return (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, resolved))


def _install_resolver(monkeypatch, hosts: dict):
    original = socket.getaddrinfo

    def wrapped(host, port, family=0, type=0, proto=0, flags=0):
        if host in hosts:
            return hosts[host](host, port)
        return original(host, port, family, type, proto, flags)

    monkeypatch.setattr(socket, "getaddrinfo", wrapped)
