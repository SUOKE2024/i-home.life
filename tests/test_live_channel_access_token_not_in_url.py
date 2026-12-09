"""Live-channel access tokens must not be URL credentials that access logs record.

The project channel and the voice channel currently authenticate the access
token from the query string, and the shipped clients place it there. Nginx
locations for those paths leave access_log inherited, so the default combined
format records the request line, including the query. These tests describe the
fixed behavior and fail until then.

Replacement channels the server must accept (the browser client cannot set
an Authorization header; the native client can):

- ``Authorization: Bearer`` header
- WebSocket subprotocol whose value is the access token

A ``token`` query parameter must not authenticate either channel. The shipped
clients must stop putting that parameter on the WebSocket URL. Every
``location /ws/`` and ``location = /api/voice/realtime`` block in
``scripts/nginx-ihome.conf`` must stop recording the query string.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import textwrap
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app

REPO = Path(__file__).resolve().parents[1]
NGINX_CONF = REPO / "scripts" / "nginx-ihome.conf"
CLIENTS = {
    "flutter_ws": REPO / "flutter_app" / "lib" / "services" / "websocket_service.dart",
    "flutter_voice": REPO / "flutter_app" / "lib" / "services" / "voice_realtime_service.dart",
    "webapp_ws": REPO / "webapp" / "src" / "hooks" / "useProjectSocket.js",
}
_QUERY_LOG_VARS = ("$request", "$request_uri", "$args", "$query_string", "$uri")
_LOCATION_MARKERS = ("location /ws/", "location = /api/voice/realtime")
_PLACEHOLDER = "PLACEHOLDER_NOT_A_SECRET"


def _register_owner(client: TestClient) -> tuple[str, str]:
    """Return (access token, project id) for a freshly registered owner."""
    registered = client.post(
        "/api/auth/register",
        json={"phone": "13945114511", "name": "频道令牌测试", "password": "test123456"},
    )
    if registered.status_code != 201:
        raise AssertionError("owner registration failed with status %s" % registered.status_code)
    token = registered.json()["access_token"]
    created = client.post(
        "/api/projects",
        json={"name": "频道令牌项目", "total_area": 80.0},
        headers={"Authorization": "Bearer " + token},
    )
    if created.status_code != 201:
        raise AssertionError("project create failed with status %s" % created.status_code)
    return token, created.json()["id"]


def _bearer_reads_project_and_records_payment(client: TestClient, token: str, project_id: str) -> None:
    """The access token is a bearer for the project read and a payment write."""
    headers = {"Authorization": "Bearer " + token}
    project = client.get("/api/projects/" + project_id, headers=headers)
    if project.status_code != 200 or project.json().get("id") != project_id:
        raise AssertionError("bearer credential could not read the owner project")
    payment = client.post(
        "/api/payments",
        json={"project_id": project_id, "amount": 12.0, "payment_method": "bank_transfer"},
        headers=headers,
    )
    if payment.status_code != 201 or payment.json().get("project_id") != project_id:
        raise AssertionError(
            "bearer credential could not record a payment (status %s)" % payment.status_code
        )


def _authenticated(path: str, kind: str, headers: dict | None = None, subprotocols: list | None = None) -> bool:
    """True when the live channel accepts the socket and names the session."""
    client = TestClient(app)
    kwargs = {}
    if headers is not None:
        kwargs["headers"] = headers
    if subprotocols is not None:
        kwargs["subprotocols"] = subprotocols
    try:
        with client.websocket_connect(path, **kwargs) as sock:
            message = sock.receive_json()
    except Exception:
        return False
    if kind == "project":
        return message.get("event") == "connected" and bool(message.get("data", {}).get("user_id"))
    return message.get("type") == "connected" and bool(message.get("session_id"))


def test_project_channel_rejects_access_token_in_query():
    client = TestClient(app)
    token, project_id = _register_owner(client)
    _bearer_reads_project_and_records_payment(client, token, project_id)
    query = urllib.parse.quote(token, safe="")
    if _authenticated("/ws/%s?token=%s" % (project_id, query), "project"):
        raise AssertionError(
            "project live channel authenticated an access token supplied only in the query string"
        )


def test_voice_channel_rejects_access_token_in_query():
    client = TestClient(app)
    token, project_id = _register_owner(client)
    _bearer_reads_project_and_records_payment(client, token, project_id)
    path = "/api/voice/realtime?token=%s&project_id=%s" % (urllib.parse.quote(token, safe=""), project_id)
    if _authenticated(path, "voice"):
        raise AssertionError(
            "voice live channel authenticated an access token supplied only in the query string"
        )


def test_project_channel_accepts_authorization_header():
    client = TestClient(app)
    token, project_id = _register_owner(client)
    headers = {"Authorization": "Bearer " + token}
    if not _authenticated("/ws/" + project_id, "project", headers=headers):
        raise AssertionError("project live channel did not accept the Authorization bearer credential")


def test_voice_channel_accepts_authorization_header():
    client = TestClient(app)
    token, project_id = _register_owner(client)
    headers = {"Authorization": "Bearer " + token}
    path = "/api/voice/realtime?project_id=" + project_id
    if not _authenticated(path, "voice", headers=headers):
        raise AssertionError("voice live channel did not accept the Authorization bearer credential")


def test_project_channel_accepts_subprotocol_credential():
    client = TestClient(app)
    token, project_id = _register_owner(client)
    if not _authenticated("/ws/" + project_id, "project", subprotocols=[token]):
        raise AssertionError("project live channel did not accept the access token as a WebSocket subprotocol")


def test_voice_channel_accepts_subprotocol_credential():
    client = TestClient(app)
    token, project_id = _register_owner(client)
    path = "/api/voice/realtime?project_id=" + project_id
    if not _authenticated(path, "voice", subprotocols=[token]):
        raise AssertionError("voice live channel did not accept the access token as a WebSocket subprotocol")


def _function_body(source: str, signature: str) -> str:
    start = source.find(signature)
    if start < 0:
        raise AssertionError("missing %s" % signature)
    brace = source.find("{", start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    raise AssertionError("unclosed %s" % signature)


def test_flutter_project_channel_url_omits_access_token():
    body = _function_body(CLIENTS["flutter_ws"].read_text(), "Uri _buildUri()")
    if "token=" in body or "encodeQueryComponent(_token" in body:
        raise AssertionError("flutter project channel still places the access token in the WebSocket URL")


def test_flutter_voice_channel_url_omits_access_token():
    body = _function_body(CLIENTS["flutter_voice"].read_text(), "Uri _buildUri()")
    if re.search(r"""['"]token['"]\s*:""", body) or "token=" in body:
        raise AssertionError("flutter voice channel still places the access token in the WebSocket URL")


def _js_websocket_url_argument(source: str) -> str:
    marker = "new WebSocket("
    start = source.find(marker)
    if start < 0:
        raise AssertionError("webapp project channel does not open a WebSocket")
    depth = 0
    begin = start + len(marker)
    for index in range(begin, len(source)):
        char = source[index]
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                return source[begin:index]
            depth -= 1
    raise AssertionError("unclosed WebSocket constructor")


def test_webapp_project_channel_url_omits_access_token():
    argument = _js_websocket_url_argument(CLIENTS["webapp_ws"].read_text())
    first_arg = argument.split(",", 1)[0]
    if "token" in first_arg:
        raise AssertionError("webapp project channel still places the access token in the WebSocket URL")


def _strip_hash_comments(text: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def _extract_locations(text: str, marker: str) -> list[str]:
    blocks = []
    cursor = 0
    while True:
        found = text.find(marker, cursor)
        if found < 0:
            return blocks
        brace = text.find("{", found)
        depth = 0
        for index in range(brace, len(text)):
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
                if depth == 0:
                    blocks.append(text[found:index + 1])
                    cursor = index + 1
                    break
        else:
            raise AssertionError("unclosed nginx location %s" % marker)


def _format_records_query(conf_text: str, name: str) -> bool:
    if name in {"combined", "combinedio"}:
        return True
    match = re.search(
        r"log_format\s+%s\s+((?:'[^']*'|\"[^\"]*\"|\S+)+)\s*;" % re.escape(name),
        conf_text,
        re.S,
    )
    if match is None:
        return True
    return any(var in match.group(1) for var in _QUERY_LOG_VARS)


def _location_records_query(block: str, conf_text: str) -> bool:
    stripped = _strip_hash_comments(block)
    directives = re.findall(r"access_log\s+([^;]+);", stripped)
    if not directives:
        return True
    for directive in directives:
        parts = directive.split()
        if parts[0] == "off":
            continue
        fmt = parts[1] if len(parts) > 1 else "combined"
        if _format_records_query(conf_text, fmt):
            return True
    return False


class _SilentHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(204)
        self.end_headers()

    def log_message(self, fmt, *args):
        return


def _probe_nginx(blocks: list[str]) -> str:
    """Request each shipped location through nginx and return the access log text."""
    backend = ThreadingHTTPServer(("127.0.0.1", 0), _SilentHandler)
    port = backend.server_address[1]
    thread = threading.Thread(target=backend.serve_forever, daemon=True)
    thread.start()
    root = Path("/tmp/ihome-live-channel-nginx")
    if root.exists():
        shutil.rmtree(root)
    for name in ("body", "proxy", "fastcgi", "uwsgi", "scgi"):
        (root / name).mkdir(parents=True)
    servers = []
    for offset, block in enumerate(blocks):
        rewritten = block.replace("http://127.0.0.1:8001", "http://127.0.0.1:%s" % port)
        listen = 19080 + offset
        servers.append("server {\n    listen 127.0.0.1:%s;\n    %s\n}" % (listen, rewritten))
    conf = textwrap.dedent(
        """
        pid %s/nginx.pid;
        error_log %s/error.log;
        events { worker_connections 64; }
        http {
            access_log %s/access.log;
            client_body_temp_path %s/body;
            proxy_temp_path %s/proxy;
            fastcgi_temp_path %s/fastcgi;
            uwsgi_temp_path %s/uwsgi;
            scgi_temp_path %s/scgi;
            %s
        }
        """
        % (root, root, root, root, root, root, root, root, "\n".join(servers))
    )
    (root / "nginx.conf").write_text(conf)
    started = subprocess.run(
        ["nginx", "-c", str(root / "nginx.conf")],
        check=False,
        capture_output=True,
        text=True,
    )
    if started.returncode != 0:
        backend.shutdown()
        raise AssertionError("nginx failed to load the shipped live-channel locations")
    try:
        for offset, block in enumerate(blocks):
            listen = 19080 + offset
            if "location = /api/voice/realtime" in block:
                target = "/api/voice/realtime?token=%s&project_id=p1" % _PLACEHOLDER
            else:
                target = "/ws/project-1?token=%s" % _PLACEHOLDER
            url = "http://127.0.0.1:%s%s" % (listen, target)
            try:
                urllib.request.urlopen(url, timeout=3).read()
            except urllib.error.HTTPError:
                pass
        log_path = root / "access.log"
        return log_path.read_text() if log_path.exists() else ""
    finally:
        subprocess.run(["nginx", "-c", str(root / "nginx.conf"), "-s", "quit"], check=False)
        backend.shutdown()


def test_nginx_live_channel_logs_omit_query_credentials():
    conf_text = NGINX_CONF.read_text()
    blocks = []
    for marker in _LOCATION_MARKERS:
        found = _extract_locations(conf_text, marker)
        if len(found) < 3:
            raise AssertionError("%s is missing from a shipped server block" % marker)
        blocks.extend(found)
    recording = [block for block in blocks if _location_records_query(block, conf_text)]
    if shutil.which("nginx"):
        logged = _probe_nginx(blocks)
        if _PLACEHOLDER in logged:
            raise AssertionError("nginx access log recorded the live-channel query credential")
    if recording:
        raise AssertionError(
            "%s live-channel nginx locations still record the query string" % len(recording)
        )
