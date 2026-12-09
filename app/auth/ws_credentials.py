"""WebSocket 访问令牌提取。

令牌只从请求头读取，不接受 URL query：访问日志/代理日志会记录完整请求行，
URL 中的令牌等于把会话交给任何能读日志的人。

支持两种载体：
- ``Authorization: Bearer <token>``（原生客户端）
- ``Sec-WebSocket-Protocol``（浏览器 WebSocket 无法设置自定义头）：
  ``["bearer", "<token>"]`` 时回显 ``bearer``；仅 ``["<token>"]`` 时回显该值，
  浏览器要求服务端选中的子协议必须出自客户端所给列表。
"""
from __future__ import annotations

from starlette.websockets import WebSocket

BEARER_SUBPROTOCOL = "bearer"


def extract_ws_access_token(websocket: WebSocket) -> tuple[str | None, str | None]:
    """返回 (token, accept 时应回显的子协议)。"""
    authorization = websocket.headers.get("authorization", "")
    scheme, _, credential = authorization.partition(" ")
    if scheme.lower() == "bearer" and credential.strip():
        return credential.strip(), None

    offered = [p.strip() for p in websocket.scope.get("subprotocols") or [] if p and p.strip()]
    if BEARER_SUBPROTOCOL in offered:
        candidates = [p for p in offered if p != BEARER_SUBPROTOCOL]
        if candidates:
            return candidates[0], BEARER_SUBPROTOCOL
        return None, None
    if len(offered) == 1:
        return offered[0], offered[0]
    return None, None
