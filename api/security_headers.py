"""安全响应头中间件（Q-06 / SEC-05）。

裁定（`docs/2026-11-26全量业务审计-复核结论.md` · Q-06）：限流放反向代理层
（nginx / Cloudflare），安全响应头在应用中间件补齐。两层都写同名头时以「同值、
不重复追加」收口，详见 `deploy/nginx/ai_trading.conf` 的注释。

写法是纯 ASGI 中间件而不是 ``BaseHTTPMiddleware``：只在 ``http.response.start`` 上补头，
不读请求体、不缓冲响应，``/v1/chat/completions`` 这类流式输出照旧逐段下发。

幂等：目标响应里已有同名头（大小写不敏感）就不再追加 —— 路由自己写过的头、
同一中间件被重复注册，都不会产生第二个值。

HSTS 只在 HTTPS 下发出。scheme 取 ASGI ``scope["scheme"]``：uvicorn 开启
``--proxy-headers``（默认开）且请求来自可信代理（默认仅 127.0.0.1）时，
会按 ``X-Forwarded-Proto`` 还原成 https。反代没传该头时这里就不发 ——
宁可少发一次，也不在明文 HTTP 上发 HSTS。
"""

from __future__ import annotations

from typing import Tuple

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: 五项安全响应头。前四项任何响应都发；第五项（HSTS）只在 HTTPS 下发。
SECURITY_HEADERS: Tuple[Tuple[str, str], ...] = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "strict-origin-when-cross-origin"),
    (
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' data: blob:; "
        "connect-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'; "
        "form-action 'self'",
    ),
)

HSTS_HEADERS: Tuple[Tuple[str, str], ...] = (
    ("Strict-Transport-Security", "max-age=31536000"),
)


def headers_for_scheme(scheme: str | None) -> Tuple[Tuple[str, str], ...]:
    """按请求 scheme 给出该发的头；https 才带 HSTS。"""
    if scheme == "https":
        return SECURITY_HEADERS + HSTS_HEADERS
    return SECURITY_HEADERS


class SecurityHeadersMiddleware:
    """给所有 HTTP 响应补安全头；同名头已存在时跳过（幂等）。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = headers_for_scheme(scope.get("scheme"))

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                target = MutableHeaders(scope=message)
                for name, value in headers:
                    target.setdefault(name, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)
