"""请求体大小上限（纯 ASGI 中间件）。

在请求体流入应用的过程中计数：声明的 Content-Length 超限时首次读取即拒绝，
无 Content-Length（chunked）时累计字节一旦越过上限立即拒绝——不会先把整个请求体
读入内存/临时文件再比较长度。超限抛出 413 HTTPException，由全局 HTTP 异常处理器
统一格式化；若异常未被内层处理（如响应尚未开始），本中间件兜底返回 413。

按 (method, path 正则) 匹配路由专属上限，未匹配的请求使用默认上限。
"""
from __future__ import annotations

import re
from collections.abc import Iterable

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# multipart 边界与字段头的余量：路由上限按「文件上限 + 余量」设置请求体上限
MULTIPART_OVERHEAD_BYTES = 64 * 1024


class RequestBodyTooLargeError(HTTPException):
    def __init__(self, limit: int) -> None:
        super().__init__(
            status_code=413,
            detail=f"请求体超过大小限制 {limit // (1024 * 1024)}MB",
        )


class RequestBodySizeLimitMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        default_limit: int,
        route_limits: Iterable[tuple[str, str, int]] = (),
    ) -> None:
        self.app = app
        self.default_limit = default_limit
        self.route_limits = [
            (method.upper(), re.compile(pattern), limit) for method, pattern, limit in route_limits
        ]

    def _limit_for(self, method: str, path: str) -> int:
        for route_method, pattern, limit in self.route_limits:
            if route_method == method and pattern.fullmatch(path):
                return limit
        return self.default_limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = self._limit_for(scope.get("method", "GET").upper(), scope.get("path", ""))
        declared: int | None
        try:
            raw = Headers(scope=scope).get("content-length")
            declared = int(raw) if raw is not None else None
        except ValueError:
            declared = None

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            if declared is not None and declared > limit:
                raise RequestBodyTooLargeError(limit)
            if received > limit:
                raise RequestBodyTooLargeError(limit)
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise RequestBodyTooLargeError(limit)
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except RequestBodyTooLargeError as exc:
            if response_started:
                raise
            # 惰性导入：app.main 在本模块导入期尚未初始化完成，模块级导入会形成循环依赖。
            from app.main import error_payload

            response = JSONResponse(
                status_code=413,
                content=error_payload(413, exc.detail, exc.detail, scope.get("path", "")),
            )
            await response(scope, receive, send)


__all__ = [
    "MULTIPART_OVERHEAD_BYTES",
    "RequestBodySizeLimitMiddleware",
    "RequestBodyTooLargeError",
]
