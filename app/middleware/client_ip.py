"""客户端真实地址解析（限流、审计共用单源）。

生产拓扑（scripts/nginx-ihome.conf + scripts/ihome.service）：
Nginx 经 127.0.0.1 反代到 uvicorn，并设置
``X-Real-IP $remote_addr``（覆盖调用方同名头）与
``X-Forwarded-For $proxy_add_x_forwarded_for``（保留调用方原值，末尾追加对端）。
因此 X-Forwarded-For 首位及除末跳以外的各跳都是调用方可写内容，不得作为客户端身份。

uvicorn 默认开启 proxy headers（信任 127.0.0.1/::1），会把 ``request.client`` 改写为
X-Forwarded-For 中最右侧的非受信跳。8081 端口经 stream ssl_preread 转发时 Nginx 看到的
对端是 127.0.0.1，此时最右侧非受信跳来自调用方——这种情况由 X-Real-IP 为回环地址识别。
"""
from __future__ import annotations

import ipaddress

from fastapi import Request


def _is_trusted_proxy(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def get_client_ip(request: Request) -> str:
    """返回网关观测到的客户端地址；无法确定时返回空串。

    - 直连对端为受信反代（回环）：取 X-Real-IP；缺失时取 X-Forwarded-For 最右侧非受信跳；再退回对端。
    - 对端非受信但 X-Real-IP 为回环：网关自身未见真实客户端（8081 stream 转发），
      ``request.client`` 可能由调用方 X-Forwarded-For 推导，统一归入该回环地址。
    - 其余：取直连对端，忽略调用方提供的任何地址头。
    """
    client = request.client
    peer = client.host if client else ""
    real_ip = (request.headers.get("x-real-ip") or "").strip()

    if peer and _is_trusted_proxy(peer):
        if real_ip:
            return real_ip
        xff = request.headers.get("x-forwarded-for") or ""
        for hop in reversed(xff.split(",")):
            hop = hop.strip()
            if hop and not _is_trusted_proxy(hop):
                return hop
        return peer

    if real_ip and _is_trusted_proxy(real_ip):
        return real_ip
    return peer


__all__: list[str] = ["get_client_ip"]
