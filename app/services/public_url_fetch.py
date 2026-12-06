"""抓取调用方提供的远程 URL（SSRF 防护）。

- 仅 https，且 URL 不得携带账号信息；
- 建连时单次解析主机，任一解析结果非公网即拒绝，之后只连接已校验的 IP
  （TLS 仍按原主机名校验证书），不会再按主机名二次解析；
- 不跟随重定向（非 200 一律拒绝），不读取环境变量代理；
- 限制总耗时与响应体字节数。
"""

import time

import httpcore
import httpx

from app.services.mcp_security import resolve_public_addresses

_TIMEOUTS = {"connect": 5.0, "read": 5.0, "write": 5.0, "pool": 5.0}
_MAX_ADDRESSES_TRIED = 2


class PublicFetchError(ValueError):
    """远程 URL 不允许抓取或抓取失败（消息为固定文案，可安全记录）。"""


class _PublicOnlyBackend(httpcore.SyncBackend):
    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        last_exc: Exception | None = None
        for ip in resolve_public_addresses(host, port)[:_MAX_ADDRESSES_TRIED]:
            try:
                return super().connect_tcp(ip, port, timeout, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
        raise last_exc or httpcore.ConnectError("无法连接")


def _header_value(headers: list[tuple[bytes, bytes]], name: bytes) -> str | None:
    for key, value in headers:
        if key.lower() == name:
            return value.decode("latin-1").strip()
    return None


def fetch_public_https(
    url: str,
    *,
    max_bytes: int,
    accept: bytes = b"*/*",
    deadline_seconds: float = 10.0,
) -> tuple[bytes, str]:
    """GET 公网 https URL，返回 (body, content_type)。不允许或失败时抛 PublicFetchError。"""
    try:
        target = httpx.URL(url)
    except httpx.InvalidURL as exc:
        raise PublicFetchError("URL 无效") from exc
    if target.scheme != "https" or not target.raw_host or target.userinfo:
        raise PublicFetchError("仅支持不含账号信息的 https 地址")

    deadline = time.monotonic() + deadline_seconds
    request_url = httpcore.URL(scheme=b"https", host=target.raw_host, port=target.port, target=target.raw_path)
    try:
        with httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            network_backend=_PublicOnlyBackend(),
            max_connections=1,
        ) as pool:
            with pool.stream(
                "GET",
                request_url,
                headers=[(b"Host", target.netloc), (b"Accept", accept)],
                extensions={"timeout": _TIMEOUTS},
            ) as resp:
                if resp.status != 200:
                    raise PublicFetchError(f"远程地址返回 HTTP {resp.status}")
                length = _header_value(resp.headers, b"content-length")
                if length is not None and (not length.isdigit() or int(length) > max_bytes):
                    raise PublicFetchError("响应体超过大小上限")
                body = bytearray()
                for chunk in resp.iter_stream():
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        raise PublicFetchError("响应体超过大小上限")
                    if time.monotonic() > deadline:
                        raise PublicFetchError("下载超时")
                content_type = _header_value(resp.headers, b"content-type") or ""
                return bytes(body), content_type.split(";")[0].strip()
    except httpcore.TimeoutException as exc:
        raise PublicFetchError("下载超时") from exc
    except httpcore.NetworkError as exc:
        raise PublicFetchError("无法连接远程地址") from exc
    except httpcore.ProtocolError as exc:
        raise PublicFetchError("远程地址响应异常") from exc
