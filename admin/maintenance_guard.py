"""维护模式对用户端的拦截：运营端永不拦截，白名单账号放行。

判定顺序固定：先看是不是运营端与只读入口（这些一律放行），
再看维护开关，最后看白名单。读库失败一律放行——宁可少拦一次，
也不能因为读不到状态把所有人都关在门外。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional, Tuple

from fastapi import Request
from fastapi.responses import JSONResponse

from admin import maintenance_store

LOGGER = logging.getLogger(__name__)

STATUS_MAINTENANCE = 503

MAINTENANCE_CODE = "maintenance_mode"

#: 运营端入口与这些只读路径永远不受维护模式影响。
EXEMPT_PREFIXES: Tuple[str, ...] = (
    "/healthz",
    "/assets",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/favicon.ico",
)

#: 用户端仍放行的入口：登录、验证码、订阅查询、支付渠道回调、公告与健康检查。
#: 支付回调不是用户发起的请求，维护模式拦下会让渠道回执丢失、用户已付款却开不了订阅。
USER_ALLOWED_PREFIXES: Tuple[str, ...] = (
    "/v1/auth",
    "/v1/captcha",
    "/v1/billing/subscription",
    "/v1/pay",
    "/v1/announcements",
    "/v1/sponsors",
    "/v1/fusion/health",
)

#: 影响范围 → 受影响的路由前缀。
SCOPE_PREFIXES: Dict[str, Tuple[str, ...]] = {
    maintenance_store.SCOPE_ALL: ("/v1/",),
    maintenance_store.SCOPE_ANALYSIS: (
        "/v1/analyze",
        "/v1/jobs",
        "/v1/chat",
        "/v1/backtest",
        "/v1/reports",
        "/v1/fusion/picker",
        "/v1/fusion/batch",
        "/v1/fusion/macro",
        "/v1/fusion/news",
        "/v1/fusion/sector",
        "/v1/fusion/longhubang",
        "/v1/fusion/review",
        "/v1/fusion/activity",
    ),
    maintenance_store.SCOPE_TRADING: (
        "/v1/fusion/trading",
        "/v1/fusion/monitor",
        "/v1/fusion/portfolio",
        "/v1/portfolio",
    ),
}


def admin_prefix() -> str:
    """运营端入口前缀；读参数失败时按默认值，保证运营端不因读库异常被拦。"""
    try:
        from admin import settings

        return f"/{settings.admin_path()}"
    except Exception:
        from admin import settings

        return f"/{settings.DEFAULT_PATH}"


def bearer_token(request: Request) -> Optional[str]:
    header = request.headers.get("authorization") or ""
    body = header.strip()
    if body.lower().startswith("bearer "):
        return body[7:].strip() or None
    return None


def user_id_of(request: Request) -> Optional[str]:
    """用户端令牌里的 sub；解析失败按未登录处理。"""
    token = bearer_token(request)
    if not token:
        return None
    try:
        from api.services import auth_service

        payload = auth_service.decode_access_token(token)
    except Exception:
        return None
    return str(payload.get("sub") or "").strip() or None


def is_exempt(path: str) -> bool:
    if any(path.startswith(prefix) for prefix in EXEMPT_PREFIXES):
        return True
    prefix = admin_prefix()
    return path == prefix or path.startswith(prefix + "/")


def in_scope(path: str, scope: str) -> bool:
    prefixes = SCOPE_PREFIXES.get(scope, SCOPE_PREFIXES[maintenance_store.SCOPE_ALL])
    return any(path.startswith(prefix) for prefix in prefixes)


def is_user_allowed(path: str) -> bool:
    return any(path.startswith(prefix) for prefix in USER_ALLOWED_PREFIXES)


def blocked_body(state: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "detail": state.get("notice") or maintenance_store.DEFAULT_NOTICE,
        "code": MAINTENANCE_CODE,
        "maintenance": {
            "enabled": True,
            "started_at": state.get("started_at"),
            "expected_end": state.get("expected_end"),
            "scope": state.get("scope"),
            "notice": state.get("notice") or maintenance_store.DEFAULT_NOTICE,
        },
    }


def should_block(request: Request, state: Dict[str, Any], user_id: Optional[str]) -> bool:
    path = request.url.path or "/"
    if is_exempt(path):
        return False
    if not state.get("enabled"):
        return False
    if not in_scope(path, str(state.get("scope") or maintenance_store.DEFAULT_SCOPE)):
        return False
    if is_user_allowed(path):
        return False
    return not (user_id and user_id in state.get("allow_list", []))


async def maintenance_guard(request: Request, call_next: Any):
    """中间件本体：只在用户端业务接口上做判定，其余请求原样放行。"""
    try:
        state = maintenance_store.read_state()
    except Exception as exc:
        LOGGER.warning("维护状态读取失败，本次放行：%s", type(exc).__name__)
        return await call_next(request)
    if not state.get("enabled"):
        return await call_next(request)
    try:
        user_id = user_id_of(request)
    except Exception:
        user_id = None
    if not should_block(request, state, user_id):
        return await call_next(request)
    return JSONResponse(status_code=STATUS_MAINTENANCE, content=blocked_body(state))


__all__ = [
    "EXEMPT_PREFIXES",
    "MAINTENANCE_CODE",
    "SCOPE_PREFIXES",
    "STATUS_MAINTENANCE",
    "USER_ALLOWED_PREFIXES",
    "admin_prefix",
    "blocked_body",
    "in_scope",
    "is_exempt",
    "is_user_allowed",
    "maintenance_guard",
    "should_block",
    "user_id_of",
]
