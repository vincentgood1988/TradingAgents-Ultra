"""会话版本：改密后让其它设备上的令牌失效，当前设备换发新令牌继续用。

运营账号的版本落在 ``users.token_version``；账号表里没有对应行时，
版本落在 ``admin_accounts.token_version``，两处只有一处生效。
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

from admin import accounts as accounts_store
from admin import user_store
from api.services import auth_service

LOGGER = logging.getLogger(__name__)


def _row(email: str, engine: Any = None):
    try:
        return user_store.find_by_email(email, engine=engine)
    except Exception as exc:  # noqa: BLE001 - 账号表还没升级时按无行处理
        LOGGER.warning("读取会话版本失败：%s", type(exc).__name__)
        return None


def current(email: str, engine: Any = None) -> int:
    """当前生效的会话版本；两处都没有记录时按 0 处理。"""
    row = _row(email, engine=engine)
    if row is not None:
        try:
            return int(row.get("token_version") or 0)
        except (TypeError, ValueError):
            return 0
    return accounts_store.session_version(engine=engine, email=email)


def bump(email: str, *, actor: Any = None, engine: Any = None) -> int:
    """递增一次会话版本并返回新值；令牌里带着旧版本的请求随后一律失效。"""
    row = _row(email, engine=engine)
    if row is not None:
        user_store.bump_token_version(str(row.get("id") or ""), engine=engine)
        return current(email, engine=engine)
    return accounts_store.bump_session_version(actor=actor, engine=engine, email=email)


def matches(payload: dict, email: str, engine: Any = None) -> bool:
    """令牌里的版本是否仍是当前版本；令牌不带该声明时一律放行。"""
    holder = SimpleNamespace(token_version=current(email, engine=engine))
    return auth_service.token_version_matches(payload, holder)


__all__ = ["bump", "current", "matches"]
