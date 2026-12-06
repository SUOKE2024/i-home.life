"""用户提供 URL 的出站请求防 SSRF 传输层

拦截发生在建连层而非 URL 字符串层：每次 TCP 建连只做一次 DNS 解析，
全部解析结果须为公网地址（判定复用 mcp_security.is_unsafe_ip），随后直接连接该已校验 IP；
TLS 仍按原 hostname 做 SNI 与证书校验。由此：
- 校验与连接使用同一份解析结果，DNS rebinding 无法在两者之间换址；
- 重定向的每一跳新建连接同样经过校验；
- 显式传入 transport 后 httpx 不再读取环境代理，请求不会绕道代理。
"""
from __future__ import annotations

import socket
import typing
from contextlib import nullcontext

import anyio
import httpcore
import httpx

from app.services.mcp_security import is_unsafe_ip

_SocketOptions = typing.Iterable[typing.Any] | None


def _public_addresses(host: str, infos: list) -> list[str]:
    addresses: list[str] = []
    for info in infos:
        ip = str(info[4][0])
        if ip not in addresses:
            addresses.append(ip)
    if not addresses:
        raise httpcore.ConnectError(f"no address resolved for {host}")
    if any(is_unsafe_ip(ip) for ip in addresses):
        raise httpcore.ConnectError(f"blocked non-public address for {host}")
    return addresses


class _PublicOnlyAsyncBackend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: _SocketOptions = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            with anyio.fail_after(timeout) if timeout else nullcontext():
                infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout(f"resolve timeout for {host}") from exc
        except OSError as exc:
            raise httpcore.ConnectError(f"resolve failed for {host}: {exc}") from exc
        last_exc: Exception | None = None
        for ip in _public_addresses(host, list(infos)):
            try:
                return await self._inner.connect_tcp(
                    ip, port, timeout=timeout, local_address=local_address, socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: _SocketOptions = None,
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("unix socket connections are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _PublicOnlySyncBackend(httpcore.NetworkBackend):
    def __init__(self) -> None:
        self._inner = httpcore.SyncBackend()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: _SocketOptions = None,
    ) -> httpcore.NetworkStream:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise httpcore.ConnectError(f"resolve failed for {host}: {exc}") from exc
        last_exc: Exception | None = None
        for ip in _public_addresses(host, list(infos)):
            try:
                return self._inner.connect_tcp(
                    ip, port, timeout=timeout, local_address=local_address, socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
        assert last_exc is not None
        raise last_exc

    def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: _SocketOptions = None,
    ) -> httpcore.NetworkStream:
        raise httpcore.ConnectError("unix socket connections are not allowed")


class _PublicOnlyAsyncTransport(httpx.AsyncHTTPTransport):
    def __init__(self) -> None:
        super().__init__()
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            network_backend=_PublicOnlyAsyncBackend(),
        )


class _PublicOnlyTransport(httpx.HTTPTransport):
    def __init__(self) -> None:
        super().__init__()
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            network_backend=_PublicOnlySyncBackend(),
        )


def public_only_async_transport() -> httpx.AsyncBaseTransport:
    """供 httpx.AsyncClient(transport=...) 使用：只允许连接公网地址。"""
    return _PublicOnlyAsyncTransport()


def public_only_transport() -> httpx.BaseTransport:
    """供 httpx.Client(transport=...) 使用：只允许连接公网地址。"""
    return _PublicOnlyTransport()
