"""公网未授权 Prometheus 抓取必须被拒绝。

漏洞存在时这些用例失败：匿名调用方、仅持有普通账号的调用方、以及
从本机反向代理连入但没有独立抓取凭据的调用方，都能 GET /metrics
拿到完整指标文档。修复后（抓取凭据或等价的拒绝，且公网 nginx 不再
无访问控制地反代该路径）用例通过。
"""
from __future__ import annotations

import re
import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.agents.base import BaseAgent
from app.config import get_settings
from app.main import app
from app.middleware.rate_limit import reset_rate_limit_store

_REPO = Path(__file__).resolve().parents[1]
_NGINX = _REPO / "scripts" / "nginx-ihome.conf"
_STREAM = _REPO / "scripts" / "nginx-stream-ihome.conf"

# 401/403：要求凭据或明确禁止。404：路由已从公开表面移除。
_REFUSED = frozenset({401, 403, 404})

# 抓取文档里标识运行面的序列名。修复前匿名响应包含它们。
_LEAK_MARKERS = (
    "process_resident_memory_bytes",
    "process_open_fds",
    "db_pool_size",
    "db_pool_checked_out",
    "db_pool_overflow",
    "redis_connected",
    "http_requests_total",
    "llm_tier_usage_total",
    "llm_request_total",
    "python_info",
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "[::1]", "localhost"})


def _assert_scrape_refused(response) -> None:
    """未授权响应不得是 Prometheus 文档，也不得带出运行面序列。"""
    assert response.status_code in _REFUSED, (
        f"GET /metrics returned {response.status_code} without a scrape credential"
    )
    body = response.text
    for marker in _LEAK_MARKERS:
        assert marker not in body, marker
    assert 'path="/health"' not in body
    assert 'provider="qwen"' not in body


async def _seed_live_series(client: AsyncClient) -> None:
    """走生产记录路径，使路由计数和供应商标签进入默认注册表。"""
    health = await client.get("/health")
    assert health.status_code == 200
    BaseAgent._record_tier_usage("economy", "concierge", "qwen", "success")


def _external_transport() -> ASGITransport:
    """对端地址是公网文档地址，不是环回。"""
    return ASGITransport(app=app, client=("203.0.113.10", 443))


def _proxy_transport() -> ASGITransport:
    """对端地址是本机，与 nginx 反代连到 API 的方式相同。"""
    return ASGITransport(app=app, client=("127.0.0.1", 8084))


@pytest.mark.asyncio
async def test_public_peer_cannot_read_metrics_document():
    """公网地址直接请求 /metrics 不得拿到指标文档。"""
    transport = _external_transport()
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        await _seed_live_series(client)
        response = await client.get("/metrics")
    _assert_scrape_refused(response)


@pytest.mark.asyncio
async def test_forwarded_for_does_not_authorize_metrics_scrape():
    """伪造 X-Forwarded-For 为环回或内网，不得因此读到抓取文档。"""
    transport = _external_transport()
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        await _seed_live_series(client)
        for forwarded in ("127.0.0.1", "10.0.0.5", "203.0.113.10"):
            response = await client.get(
                "/metrics",
                headers={"X-Forwarded-For": forwarded},
            )
            _assert_scrape_refused(response)


@pytest.mark.asyncio
async def test_loopback_proxy_peer_without_credential_cannot_scrape():
    """本机对端（nginx 反代）在没有抓取凭据时同样不得返回文档。

    仅按 request.client 放行 127.0.0.1 会让公网 nginx 转发继续成功。
    """
    transport = _proxy_transport()
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        await _seed_live_series(client)
        public_client = await client.get(
            "/metrics",
            headers={"X-Forwarded-For": "203.0.113.10", "X-Real-IP": "203.0.113.10"},
        )
        spoofed_internal = await client.get(
            "/metrics",
            headers={"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"},
        )
    _assert_scrape_refused(public_client)
    _assert_scrape_refused(spoofed_internal)


@pytest.mark.asyncio
async def test_ordinary_account_cannot_scrape_metrics():
    """自行注册的普通账号不是抓取凭据，不得读取指标文档。"""
    transport = _external_transport()
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        phone = f"139{str(uuid.uuid4().int)[:8]}"
        registered = await client.post(
            "/api/auth/register",
            json={"phone": phone, "name": "测试用户", "password": "test123456"},
        )
        assert registered.status_code == 201, registered.text
        token = registered.json()["access_token"]
        await _seed_live_series(client)
        response = await client.get(
            "/metrics",
            headers={"Authorization": f"Bearer {token}"},
        )
    _assert_scrape_refused(response)


@pytest.mark.asyncio
async def test_metrics_rate_limit_exemption_does_not_publish_document(monkeypatch):
    """生产默认开启限流，但 /metrics 被豁免；豁免不得变成公开抓取。"""
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
    reset_rate_limit_store()
    transport = _external_transport()
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        await _seed_live_series(client)
        # 普通 API 配额是 60/分钟。超过该配额仍不得返回指标文档。
        for _ in range(70):
            response = await client.get("/metrics")
            _assert_scrape_refused(response)


def _strip_hash_comments(text: str) -> str:
    lines: list[str] = []
    for line in text.splitlines():
        quote = False
        kept: list[str] = []
        for char in line:
            if char == '"':
                quote = not quote
            elif char == "#" and not quote:
                break
            kept.append(char)
        lines.append("".join(kept))
    return "\n".join(lines)


def _top_level_blocks(text: str, keyword: str) -> list[str]:
    """返回顶层 `keyword ... { ... }` 的花括号内部文本。"""
    blocks: list[str] = []
    cursor = 0
    length = len(text)
    while True:
        found = text.find(keyword, cursor)
        if found < 0:
            return blocks
        before_ok = found == 0 or not (text[found - 1].isalnum() or text[found - 1] == "_")
        end = found + len(keyword)
        after_ok = end >= length or not (text[end].isalnum() or text[end] == "_")
        if not (before_ok and after_ok):
            cursor = end
            continue
        brace = text.find("{", end)
        if brace < 0:
            return blocks
        if ";" in text[end:brace]:
            cursor = end
            continue
        depth = 0
        closed = False
        for index in range(brace, length):
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
                if depth == 0:
                    blocks.append(text[brace + 1:index])
                    cursor = index + 1
                    closed = True
                    break
        if not closed:
            return blocks


def _listen_directives(body: str) -> list[str]:
    return re.findall(r"(?m)^\s*listen\s+([^;]+);", body)


def _listen_host(directive: str) -> str:
    token = directive.split()[0]
    if token.startswith("unix:"):
        return token
    if token.startswith("["):
        end = token.find("]")
        return token[: end + 1] if end >= 0 else token
    if token.count(":") == 1:
        host, port = token.rsplit(":", 1)
        if port.isdigit():
            return host
    if token.isdigit() or token == "*":
        return "*"
    return token


def _is_public_listen(directive: str) -> bool:
    return _listen_host(directive) not in _LOOPBACK_HOSTS


def _exact_locations(server_body: str, path: str) -> list[str]:
    blocks: list[str] = []
    marker = f"location = {path}"
    cursor = 0
    while True:
        found = server_body.find(marker, cursor)
        if found < 0:
            return blocks
        brace = server_body.find("{", found + len(marker))
        if brace < 0:
            return blocks
        if ";" in server_body[found + len(marker):brace]:
            cursor = found + len(marker)
            continue
        depth = 0
        closed = False
        for index in range(brace, len(server_body)):
            if server_body[index] == "{":
                depth += 1
            elif server_body[index] == "}":
                depth -= 1
                if depth == 0:
                    blocks.append(server_body[brace + 1:index])
                    cursor = index + 1
                    closed = True
                    break
        if not closed:
            return blocks


def _published_upstreams(stream_text: str) -> set[str]:
    """公网 stream 监听反代到的上游地址（含 map 里的目标）。"""
    cleaned = _strip_hash_comments(stream_text)
    servers = _top_level_blocks(cleaned, "server")
    maps = _top_level_blocks(cleaned, "map")
    map_targets = set(re.findall(r"\b(?:\d+\.\d+\.\d+\.\d+|\[::1\]):\d+\b", "\n".join(maps)))
    published: set[str] = set()
    for server in servers:
        listens = _listen_directives(server)
        if not any(_is_public_listen(item) for item in listens):
            continue
        if re.search(r"(?m)^\s*proxy_pass\b", server):
            published |= map_targets
            published |= set(re.findall(r"proxy_pass\s+(\S+);", server))
    return published


def _socket_name(directive: str) -> str:
    return directive.split()[0]


def _location_is_open_proxy(location_body: str) -> bool:
    """反代且没有 deny all / 认证 / internal 时，公网可以转到上游。"""
    if not re.search(r"(?m)^\s*proxy_pass\b", location_body):
        return False
    restricted = re.search(
        r"(?m)^\s*(deny\s+all|auth_basic|auth_request|internal)\b",
        location_body,
    )
    return restricted is None


def test_public_nginx_does_not_proxy_metrics_without_access_control():
    """443 与经 stream 公开的内部 server 不得无限制反代 /metrics。"""
    nginx = _strip_hash_comments(_NGINX.read_text(encoding="utf-8"))
    published = _published_upstreams(_STREAM.read_text(encoding="utf-8"))
    offenders: list[str] = []
    for server in _top_level_blocks(nginx, "server"):
        listens = _listen_directives(server)
        sockets = [_socket_name(item) for item in listens]
        reachable = any(_is_public_listen(item) for item in listens) or any(
            socket in published for socket in sockets
        )
        if not reachable:
            continue
        for location in _exact_locations(server, "/metrics"):
            if _location_is_open_proxy(location):
                offenders.append(",".join(sockets) or "(no listen)")
    assert offenders == [], (
        "public nginx listeners proxy /metrics without access control: "
        + "; ".join(offenders)
    )
