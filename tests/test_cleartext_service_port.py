"""Cleartext service port must not carry login secrets or API responses.

The production listener in ``scripts/nginx-stream-ihome.conf`` accepts raw
HTTP on port 8081 and the internal server in ``scripts/nginx-ihome.conf``
serves the console, the webapp, and ``/api/`` on that hop. These tests run
that configuration. They fail while a cleartext client can still obtain the
application or while the application still receives the password, the refresh
token, or the bearer token from that client.

A passing run means port 8081 no longer serves those requests in cleartext:
the connection is refused before an HTTP response, or the response is a
redirect to ``https`` and the application upstream saw nothing. The domain
listener that is ``listen 80`` in the same file must keep redirecting to
HTTPS. That listener is bound to an unprivileged port here only because
binding port 80 requires root; its ``server`` block is otherwise the shipped
one.

Not executed as separate browser calls, because they use the same relative
URL and ``Authorization`` header as the calls this file does run:
``ApiClient.downloadBlob``, ``ApiClient.downloadProjectFile``, and
``ApiClient.streamChat``. The ``/api/`` and ``/api/agents/`` locations those
methods hit are covered by the cleartext requests below. Flutter's default
API base is ``https://i-home.life/api`` (``flutter_app/lib/config.dart``);
the webapp socket that puts the session token in the query string is covered.

Run:
    pytest --noconftest tests/test_cleartext_service_port.py
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HTTP_CONF = REPO / "scripts" / "nginx-ihome.conf"
STREAM_CONF = REPO / "scripts" / "nginx-stream-ihome.conf"
WEB_API = REPO / "webapp" / "src" / "lib" / "api.js"
CONSOLE_API = REPO / "console-src" / "src" / "services" / "api-client.ts"

# Obvious placeholders. These are not credentials.
PHONE = "13800000000"
PASSWORD = "placeholder-password"
ACCESS_TOKEN = "placeholder-access-token"
REFRESH_TOKEN = "placeholder-refresh-token"
UPSTREAM_BODY = b"UPSTREAM_APPLICATION_RESPONSE"
SPA_MARKER = b"SPA_SHELL_MARKER"
CONSOLE_MARKER = b"CONSOLE_SHELL_MARKER"
REDIRECTS = {301, 302, 307, 308}
STREAM_MODULE = "/usr/lib/nginx/modules/ngx_stream_module.so"


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class RecordingUpstream:
    """Stand-in for the application server the nginx ``proxy_pass`` targets."""

    def __init__(self) -> None:
        self.requests: list[bytes] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(64)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            self._sock.settimeout(0.3)
            try:
                conn, _addr = self._sock.accept()
            except socket.timeout:
                continue
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(2)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
            head, _, rest = data.partition(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n")[1:]:
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1].strip() or b"0")
            while len(rest) < length:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                rest += chunk
            raw = head + b"\r\n\r\n" + rest[:length]
            with self._lock:
                self.requests.append(raw)
            body = UPSTREAM_BODY
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/plain\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n"
                b"Connection: close\r\n\r\n" + body
            )
            conn.sendall(response)
        except OSError:
            return
        finally:
            conn.close()

    def matching(self, needle: bytes) -> list[bytes]:
        with self._lock:
            return [item for item in self.requests if needle in item]

    def close(self) -> None:
        self._stop.set()
        self._sock.close()


class CleartextTap:
    """TCP forwarder that records the bytes on the path to the service port."""

    def __init__(self, target_port: int) -> None:
        self.target_port = target_port
        self.client_to_server = bytearray()
        self._lock = threading.Lock()
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(32)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            self._sock.settimeout(0.3)
            try:
                client, _addr = self._sock.accept()
            except socket.timeout:
                continue
            threading.Thread(target=self._join, args=(client,), daemon=True).start()

    def _join(self, client: socket.socket) -> None:
        upstream = socket.create_connection(("127.0.0.1", self.target_port), 3)
        threading.Thread(
            target=self._pump, args=(client, upstream, True), daemon=True
        ).start()
        self._pump(upstream, client, False)
        client.close()
        upstream.close()

    def _pump(self, src: socket.socket, dst: socket.socket, record: bool) -> None:
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                if record:
                    with self._lock:
                        self.client_to_server.extend(data)
                dst.sendall(data)
        except OSError:
            return
        finally:
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                return

    def close(self) -> None:
        self._stop.set()
        self._sock.close()


def _http_exchange(port: int, request: bytes, timeout: float = 3) -> bytes:
    sock = socket.create_connection(("127.0.0.1", port), timeout)
    try:
        sock.sendall(request)
        sock.settimeout(timeout)
        chunks = []
        while True:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        sock.close()


def _request(method: str, path: str, body: bytes = b"", extra_headers: str = "") -> bytes:
    lines = [
        f"{method} {path} HTTP/1.1",
        "Host: 118.31.223.213",
        "Connection: close",
    ]
    if body:
        lines.append("Content-Type: application/json")
        lines.append(f"Content-Length: {len(body)}")
    if extra_headers:
        lines.append(extra_headers.rstrip("\r\n"))
    raw = ("\r\n".join(lines) + "\r\n\r\n").encode()
    return raw + body


def _parse_response(raw: bytes) -> tuple[int | None, dict[str, str]]:
    if not raw.startswith(b"HTTP/"):
        return None, {}
    head = raw.split(b"\r\n\r\n", 1)[0].decode("iso-8859-1", "replace")
    lines = head.split("\r\n")
    parts = lines[0].split()
    status = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            name, value = line.split(":", 1)
            headers[name.strip().lower()] = value.strip()
    return status, headers


def _assert_not_served(raw: bytes, hits: list[bytes]) -> None:
    """Cleartext request was not answered with the application."""
    assert hits == [], "application upstream received the cleartext request"
    assert UPSTREAM_BODY not in raw
    status, headers = _parse_response(raw)
    if status is None:
        return
    assert status in REDIRECTS, f"cleartext listener served HTTP {status}: {raw[:240]!r}"
    location = headers.get("location", "")
    assert location.startswith("https://"), location


def _render_http_conf(root: Path, upstream_port: int, cert: Path, key: Path, domain_http: int) -> str:
    text = HTTP_CONF.read_text(encoding="utf-8")
    required = [
        "listen 127.0.0.1:8084;",
        "listen 80;",
        "return 301 https://$host$request_uri;",
        "location ^~ /api/",
        "location ^~ /api/agents/",
        "location = /api/voice/realtime",
        "location /ws/",
        "location /console/",
        "proxy_pass http://127.0.0.1:8001;",
    ]
    missing = [item for item in required if item not in text]
    if missing:
        raise AssertionError(f"shipped nginx http config lost expected directives: {missing}")
    text = text.replace("proxy_pass http://127.0.0.1:8001", f"proxy_pass http://127.0.0.1:{upstream_port}")
    text = text.replace("root /opt/ihome/webapp/dist;", f"root {root};")
    text = text.replace(
        "/etc/letsencrypt/live/i-home.life/fullchain.pem",
        str(cert),
    )
    text = text.replace(
        "/etc/letsencrypt/live/i-home.life/privkey.pem",
        str(key),
    )
    text = text.replace("listen 80;\n    listen [::]:80;", f"listen 127.0.0.1:{domain_http};")
    text = text.replace(
        "listen 443 ssl http2;\n    listen [::]:443 ssl http2;",
        "listen 127.0.0.1:9443 ssl;",
    )
    return text


def _write_fixtures(root: Path) -> None:
    (root / "console").mkdir(parents=True)
    (root / "client").mkdir()
    (root / "index.html").write_text(
        "<!doctype html><title>spa</title>SPA_SHELL_MARKER\n",
        encoding="utf-8",
    )
    (root / "console" / "index.html").write_text(
        "<!doctype html><title>console</title>CONSOLE_SHELL_MARKER\n",
        encoding="utf-8",
    )
    os.symlink(WEB_API, root / "client" / "api.js")
    stripped = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            (
                "import { readFileSync } from 'node:fs';"
                "import { stripTypeScriptTypes } from 'node:module';"
                "const src = readFileSync(process.argv[1], 'utf8');"
                "process.stdout.write(stripTypeScriptTypes(src));"
            ),
            str(CONSOLE_API),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    client_js = stripped.stdout
    has_base = "BASE_URL = ''" in client_js or 'BASE_URL = ""' in client_js
    if "Authorization" not in client_js or not has_base:
        raise AssertionError("type strip dropped the console credential header")
    (root / "client" / "api-client.js").write_text(client_js, encoding="utf-8")
    (root / "credential-harness.html").write_text(
        """<!doctype html>
<meta charset="utf-8">
<script type="module">
import { login, register, refreshTokens, streamChat, setTokens } from '/client/api.js';
import { ApiClient } from '/client/api-client.js';

setTokens('placeholder-access-token', 'placeholder-refresh-token');
const client = new ApiClient();
client.setTokens('placeholder-access-token', 'placeholder-refresh-token');

async function step(fn) {
  try { await fn(); } catch (err) { /* request already left the browser */ }
}
const file = new File(['placeholder-file'], 'note.txt', { type: 'text/plain' });
await step(() => login('13800000000', 'placeholder-password'));
await step(() => register('13800000000', 'placeholder-name', 'placeholder-password'));
await step(() => refreshTokens());
await step(() => client.request('/api/auth/me'));
await step(() => client.refreshTokens());
await step(() => client.uploadFile('/api/files/upload', file, { project_id: 'placeholder-project' }));
await step(() => Promise.race([
  streamChat({ message: 'hello' }, () => {}),
  new Promise((resolve) => setTimeout(resolve, 400)),
]));
document.documentElement.dataset.done = 'yes';
</script>
""",
        encoding="utf-8",
    )


def _make_cert(directory: Path) -> tuple[Path, Path]:
    cert = directory / "cert.pem"
    key = directory / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-subj", "/CN=127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


class ServiceStack:
    def __init__(self) -> None:
        if not Path(STREAM_MODULE).is_file():
            pytest.fail(f"nginx stream module is required at {STREAM_MODULE}")
        if shutil.which("nginx") is None:
            pytest.fail("nginx is required to exercise the shipped listener")
        self.work = Path("/tmp/ihome-cleartext-listener")
        if self.work.exists():
            shutil.rmtree(self.work)
        self.work.mkdir()
        for name in ("client_body_temp", "proxy_temp", "fastcgi_temp", "uwsgi_temp", "scgi_temp"):
            (self.work / name).mkdir()
        self.root = self.work / "root"
        self.root.mkdir()
        _write_fixtures(self.root)
        self.upstream = RecordingUpstream()
        self.domain_http = _free_port()
        cert, key = _make_cert(self.work)
        http_text = _render_http_conf(self.root, self.upstream.port, cert, key, self.domain_http)
        http_path = self.work / "ihome.conf"
        http_path.write_text(http_text, encoding="utf-8")
        main = self.work / "nginx.conf"
        main.write_text(
            "\n".join([
                f"load_module {STREAM_MODULE};",
                f"error_log {self.work / 'error.log'} info;",
                f"pid {self.work / 'nginx.pid'};",
                "worker_processes 1;",
                "events { worker_connections 128; }",
                "stream {",
                f"    include {STREAM_CONF};",
                "}",
                "http {",
                f"    access_log {self.work / 'access.log'};",
                "    include /etc/nginx/mime.types;",
                "    default_type application/octet-stream;",
                f"    client_body_temp_path {self.work / 'client_body_temp'};",
                f"    proxy_temp_path {self.work / 'proxy_temp'};",
                f"    fastcgi_temp_path {self.work / 'fastcgi_temp'};",
                f"    uwsgi_temp_path {self.work / 'uwsgi_temp'};",
                f"    scgi_temp_path {self.work / 'scgi_temp'};",
                f"    include {http_path};",
                "}",
                "",
            ]),
            encoding="utf-8",
        )
        self.proc = subprocess.Popen(
            ["nginx", "-p", str(self.work), "-c", str(main), "-g", "daemon off;"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        deadline = time.time() + 5
        last_error = ""
        while time.time() < deadline:
            if self.proc.poll() is not None:
                _out, err = self.proc.communicate()
                log_path = self.work / "error.log"
                log = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
                pytest.fail(f"nginx exited: {err.decode()} {log}")
            try:
                probe = socket.create_connection(("127.0.0.1", 8081), 0.2)
                probe.close()
                return
            except OSError as exc:
                last_error = str(exc)
                time.sleep(0.05)
        log_path = self.work / "error.log"
        log = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
        pytest.fail(f"nginx did not accept connections on 8081: {last_error}\n{log}")

    def close(self) -> None:
        if self.proc.poll() is None:
            os.killpg(self.proc.pid, 15)
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, 9)
        self.upstream.close()


@pytest.fixture(scope="module")
def stack() -> ServiceStack:
    service = ServiceStack()
    yield service
    service.close()


def _login_body() -> bytes:
    return f'{{"phone":"{PHONE}","password":"{PASSWORD}"}}'.encode()


def _register_body() -> bytes:
    return (
        f'{{"phone":"{PHONE}","name":"placeholder-name","password":"{PASSWORD}"}}'
    ).encode()


def test_cleartext_service_port_does_not_proxy_login(stack: ServiceStack) -> None:
    raw = _http_exchange(8081, _request("POST", "/api/auth/login", _login_body()))
    hits = stack.upstream.matching(b"/api/auth/login")
    _assert_not_served(raw, hits)


def test_cleartext_service_port_does_not_proxy_register(stack: ServiceStack) -> None:
    raw = _http_exchange(8081, _request("POST", "/api/auth/register", _register_body()))
    _assert_not_served(raw, stack.upstream.matching(b"/api/auth/register"))


def test_cleartext_service_port_does_not_proxy_refresh(stack: ServiceStack) -> None:
    body = f'{{"refresh_token":"{REFRESH_TOKEN}"}}'.encode()
    raw = _http_exchange(8081, _request("POST", "/api/auth/refresh", body))
    hits = stack.upstream.matching(b"/api/auth/refresh")
    _assert_not_served(raw, hits)
    assert not any(REFRESH_TOKEN.encode() in hit for hit in hits)


def test_cleartext_service_port_does_not_proxy_logout(stack: ServiceStack) -> None:
    body = f'{{"refresh_token":"{REFRESH_TOKEN}"}}'.encode()
    raw = _http_exchange(8081, _request("POST", "/api/auth/logout", body))
    _assert_not_served(raw, stack.upstream.matching(b"/api/auth/logout"))


def test_cleartext_service_port_does_not_proxy_bearer_session(stack: ServiceStack) -> None:
    raw = _http_exchange(
        8081,
        _request("GET", "/api/auth/me", extra_headers=f"Authorization: Bearer {ACCESS_TOKEN}"),
    )
    hits = stack.upstream.matching(b"/api/auth/me")
    _assert_not_served(raw, hits)


def test_cleartext_service_port_does_not_proxy_project_list(stack: ServiceStack) -> None:
    raw = _http_exchange(
        8081,
        _request("GET", "/api/projects", extra_headers=f"Authorization: Bearer {ACCESS_TOKEN}"),
    )
    _assert_not_served(raw, stack.upstream.matching(b"/api/projects"))


def test_cleartext_service_port_does_not_proxy_payment_read(stack: ServiceStack) -> None:
    path = "/api/payments/project/placeholder-project"
    raw = _http_exchange(
        8081,
        _request("GET", path, extra_headers=f"Authorization: Bearer {ACCESS_TOKEN}"),
    )
    _assert_not_served(raw, stack.upstream.matching(b"/api/payments/project/placeholder-project"))


def test_cleartext_service_port_does_not_proxy_payment_confirm(stack: ServiceStack) -> None:
    path = "/api/payments/placeholder-payment/confirm"
    raw = _http_exchange(
        8081,
        _request("POST", path, b"{}", extra_headers=f"Authorization: Bearer {ACCESS_TOKEN}"),
    )
    _assert_not_served(raw, stack.upstream.matching(b"/api/payments/placeholder-payment/confirm"))


def test_cleartext_service_port_does_not_proxy_agent_stream(stack: ServiceStack) -> None:
    body = b'{"message":"hello"}'
    raw = _http_exchange(
        8081,
        _request(
            "POST",
            "/api/agents/chat/stream",
            body,
            extra_headers=f"Authorization: Bearer {ACCESS_TOKEN}",
        ),
    )
    _assert_not_served(raw, stack.upstream.matching(b"/api/agents/chat/stream"))


def test_cleartext_service_port_does_not_proxy_voice_upgrade(stack: ServiceStack) -> None:
    raw = _http_exchange(
        8081,
        _request(
            "GET",
            "/api/voice/realtime",
            extra_headers="Upgrade: websocket\r\nConnection: Upgrade",
        ),
    )
    _assert_not_served(raw, stack.upstream.matching(b"/api/voice/realtime"))


def test_cleartext_service_port_does_not_proxy_websocket_token(stack: ServiceStack) -> None:
    path = f"/ws/placeholder-project?token={ACCESS_TOKEN}"
    raw = _http_exchange(
        8081,
        _request("GET", path, extra_headers="Upgrade: websocket\r\nConnection: Upgrade"),
    )
    hits = stack.upstream.matching(b"/ws/placeholder-project")
    _assert_not_served(raw, hits)


def test_cleartext_service_port_does_not_proxy_health_or_metrics(stack: ServiceStack) -> None:
    health = _http_exchange(8081, _request("GET", "/health"))
    metrics = _http_exchange(8081, _request("GET", "/metrics"))
    _assert_not_served(health, stack.upstream.matching(b"GET /health"))
    _assert_not_served(metrics, stack.upstream.matching(b"GET /metrics"))


def test_cleartext_service_port_does_not_proxy_well_known(stack: ServiceStack) -> None:
    raw = _http_exchange(8081, _request("GET", "/.well-known/agent-card.json"))
    _assert_not_served(raw, stack.upstream.matching(b"/.well-known/agent-card.json"))


def test_cleartext_service_port_does_not_serve_spa_or_auth_page(stack: ServiceStack) -> None:
    for path in ("/", "/auth"):
        raw = _http_exchange(8081, _request("GET", path))
        assert SPA_MARKER not in raw
        status, headers = _parse_response(raw)
        if status is None:
            continue
        assert status in REDIRECTS, f"{path} was served over cleartext as HTTP {status}"
        assert headers.get("location", "").startswith("https://")


def test_cleartext_service_port_does_not_serve_console(stack: ServiceStack) -> None:
    raw = _http_exchange(8081, _request("GET", "/console/"))
    assert CONSOLE_MARKER not in raw
    status, headers = _parse_response(raw)
    if status is None:
        return
    assert status in REDIRECTS, f"console was served over cleartext as HTTP {status}"
    assert headers.get("location", "").startswith("https://")


def test_domain_port_80_redirects_cleartext_login_to_https(stack: ServiceStack) -> None:
    body = _login_body()
    request = (
        "POST /api/auth/login HTTP/1.1\r\n"
        "Host: i-home.life\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode() + body
    before = len(stack.upstream.matching(b"/api/auth/login"))
    raw = _http_exchange(stack.domain_http, request)
    status, headers = _parse_response(raw)
    assert status in REDIRECTS
    assert headers.get("location", "").startswith("https://i-home.life/")
    assert len(stack.upstream.matching(b"/api/auth/login")) == before


def test_browser_clients_do_not_expose_credentials_on_cleartext_path(stack: ServiceStack) -> None:
    tap = CleartextTap(8081)
    chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
    if chrome is None:
        pytest.fail("google-chrome is required to run the webapp and console clients")
    profile = stack.work / "chrome-profile"
    profile.mkdir(exist_ok=True)
    url = f"http://127.0.0.1:{tap.port}/credential-harness.html"
    proc = subprocess.Popen(
        [
            chrome,
            "--headless=new",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--ignore-certificate-errors",
            f"--user-data-dir={profile}",
            url,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.time() + 8
        while time.time() < deadline:
            captured = bytes(tap.client_to_server)
            saw_credentials = (
                PASSWORD.encode() in captured
                and ACCESS_TOKEN.encode() in captured
                and REFRESH_TOKEN.encode() in captured
            )
            if saw_credentials or proc.poll() is not None:
                break
            time.sleep(0.2)
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, 9)
            proc.wait(timeout=3)
        tap.close()
    captured = bytes(tap.client_to_server)
    if b"credential-harness.html" not in captured:
        pytest.fail("chrome never requested the harness over the cleartext listener")
    assert PASSWORD.encode() not in captured
    assert ACCESS_TOKEN.encode() not in captured
    assert REFRESH_TOKEN.encode() not in captured
