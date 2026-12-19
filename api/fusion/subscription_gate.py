"""订阅到期只读引导：订阅判定与 ``ensure_active`` 闸门。

能力清单与禁用清单的读法都在 ``admin.readonly_capabilities``（唯一一份），本模块只负责
「当前用户是否已到期」与「这道闸门怎么拦」，避免同一份 11 项清单在两处漂移。

判定口径：

1. **到期立即禁用，没有宽限期**：只看 ``user_subscription.expires_at`` 与 ``status``，
   免费试用到期与付费订阅到期同一套规则（试用落库同样是 ``user_subscription`` 的一行）。
2. **从未订阅过的用户不判定为到期**：一行订阅记录都没有时不进入只读引导，
   否则新注册用户连控制台都进不去（既有 18 条业务路由会整片 403）。
3. **读不到状态就放行**：读库异常按「未到期」处理，宁可少拦一次，
   也不因为一次读失败把所有人关在门外（与维护模式闸门同一取舍）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from admin import billing_store, readonly_capabilities, subscription_store

LOGGER = logging.getLogger(__name__)

#: 命中禁用清单且订阅已到期时的拒绝口径：正文就是这串，前端据此渲染引导页。
SUBSCRIPTION_EXPIRED = "subscription_expired"

TABLE = billing_store.TABLE_SUBSCRIPTIONS

STATUS_ACTIVE = subscription_store.STATUS_ACTIVE
STATUS_EXPIRED = subscription_store.STATUS_EXPIRED
STATUS_REVOKED = subscription_store.STATUS_REVOKED
STATUS_NONE = "none"
STATUS_LABELS = {
    STATUS_ACTIVE: "生效中",
    STATUS_EXPIRED: "已到期",
    STATUS_REVOKED: "已撤销",
    STATUS_NONE: "未订阅",
}

#: 能力清单与默认禁用清单：对外仍从本模块取，避免调用方跨包引用两处。
CAPABILITIES = readonly_capabilities.CAPABILITIES
DEFAULT_DISABLED = readonly_capabilities.DEFAULT_DISABLED
ALWAYS_AVAILABLE = readonly_capabilities.ALWAYS_AVAILABLE

_auth_scheme = HTTPBearer(auto_error=False)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def disabled_keys(engine: Any = None):
    return readonly_capabilities.disabled_keys(engine)


def capability_for_path(path: str) -> Optional[str]:
    return readonly_capabilities.capability_for_path(path)


def capability_payload(locked: bool, engine: Any = None) -> Dict[str, Any]:
    return readonly_capabilities.payload(locked, engine)


def user_id_of(user: Any) -> str:
    """``ensure_active`` 既接受登录用户对象，也接受用户 ID 字符串。"""
    if isinstance(user, str):
        return user.strip()
    return str(getattr(user, "id", "") or "").strip()


def subscription_rows(user_id: str, engine: Any = None) -> List[Dict[str, Any]]:
    if not user_id:
        return []
    return billing_store.fetch_all(
        f"SELECT * FROM {TABLE} WHERE user_id = :user_id ORDER BY expires_at DESC, created_at DESC",
        {"user_id": user_id},
        engine=engine,
    )


def current_row(rows: Sequence[Mapping[str, Any]], now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """展示用的那一行：生效中的优先，否则取到期时间最晚的一条。"""
    for row in rows:
        if subscription_store.status_of(row, now) == STATUS_ACTIVE:
            return dict(row)
    return dict(rows[0]) if rows else None


def subscription_summary(user_id: str, engine: Any = None) -> Dict[str, Any]:
    """当前用户的订阅读数：状态、到期时间、剩余天数与是否过期。"""
    now = _now()
    rows = subscription_rows(user_id, engine=engine)
    row = current_row(rows, now)
    if row is None:
        return {
            "status": STATUS_NONE,
            "status_label": STATUS_LABELS[STATUS_NONE],
            "expired": False,
            "subscribed": False,
            "days_left": 0,
            "plan_id": None,
            "plan_name": None,
            "started_at": None,
            "expires_at": None,
            "source": None,
            "source_label": "",
        }
    status_value = subscription_store.status_of(row, now)
    deadline = subscription_store.parse_stamp(row.get("expires_at"))
    seconds_left = int((deadline - now).total_seconds())
    return {
        "status": status_value,
        "status_label": subscription_store.STATUS_LABELS.get(status_value, status_value),
        "expired": status_value != STATUS_ACTIVE,
        "subscribed": True,
        "days_left": max(0, -(-seconds_left // 86400)),
        "plan_id": row.get("plan_id"),
        "plan_name": None,
        "started_at": row.get("started_at"),
        "expires_at": row.get("expires_at"),
        "source": row.get("source"),
        "source_label": subscription_store.SOURCE_LABELS.get(str(row.get("source") or ""), ""),
    }


def subscription_locked(user_id: str, engine: Any = None) -> bool:
    """是否进入只读引导：有过订阅记录、但当前没有任何生效中的订阅。"""
    try:
        rows = subscription_rows(user_id, engine=engine)
    except Exception as exc:  # noqa: BLE001 - 读不到订阅状态按未到期处理，不拦人
        LOGGER.warning("订阅状态读取失败，本次放行：%s", type(exc).__name__)
        return False
    if not rows:
        return False
    now = _now()
    return all(subscription_store.status_of(row, now) != STATUS_ACTIVE for row in rows)


def blocked_reason(user_id: str, path: str, engine: Any = None) -> Optional[str]:
    """命中的禁用能力名；不该拦时返回 ``None``。

    命中 ``ALWAYS_AVAILABLE`` 的能力一律放行——那四项是续费与收款的入口，
    任由运营端把它们写进禁用清单会把到期用户关在门外（付不了钱、续不了费）。
    """
    key = capability_for_path(path)
    if key is None or key in ALWAYS_AVAILABLE:
        return None
    if key not in disabled_keys(engine):
        return None
    return key if subscription_locked(user_id, engine) else None


def ensure_active(user: Any, path: Optional[str] = None, engine: Any = None) -> None:
    """订阅已到期且该路径属禁用清单 → 403 ``subscription_expired``。

    ``path`` 为空时只做订阅判定（不看路径）；给路径时先看该路径是否在禁用清单里。
    """
    user_id = user_id_of(user)
    if not user_id:
        return
    if path is not None and blocked_reason(user_id, path, engine) is None:
        return
    if path is None and not subscription_locked(user_id, engine):
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=SUBSCRIPTION_EXPIRED)


def token_user_id(credentials: Optional[HTTPAuthorizationCredentials]) -> str:
    """只解令牌取 ``sub``，不查库：运营端令牌（``aud=admin``）一律当作未登录。"""
    if credentials is None:
        return ""
    try:
        from api.services import auth_service

        payload = auth_service.decode_access_token(credentials.credentials)
    except Exception:  # noqa: BLE001 - 任何解码失败都按未登录处理，交给路由自己的鉴权回 401
        return ""
    if payload.get("aud") == auth_service.ADMIN_AUDIENCE:
        return ""
    return str(payload.get("sub") or "").strip()


def subscription_guard(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_auth_scheme),
) -> None:
    """全局依赖：只对禁用清单里的接口前缀做订阅判定，其余请求零成本放行。

    判定顺序是刻意的——先按路径短路（纯字符串比较），再看禁用清单（一次配置读取），
    最后才解令牌与查订阅；因此清单外的接口不会因为这道闸多点一次库。
    """
    path = request.url.path or "/"
    key = capability_for_path(path)
    if key is None or key in ALWAYS_AVAILABLE:
        return
    if key not in disabled_keys():
        return
    user_id = token_user_id(credentials)
    if not user_id:
        return
    ensure_active(user_id, path)


__all__ = [
    "ALWAYS_AVAILABLE",
    "CAPABILITIES",
    "DEFAULT_DISABLED",
    "STATUS_LABELS",
    "STATUS_NONE",
    "SUBSCRIPTION_EXPIRED",
    "blocked_reason",
    "capability_for_path",
    "capability_payload",
    "current_row",
    "disabled_keys",
    "ensure_active",
    "subscription_guard",
    "subscription_locked",
    "subscription_rows",
    "subscription_summary",
    "token_user_id",
    "user_id_of",
]
