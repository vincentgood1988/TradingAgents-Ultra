"""订阅与支付三张表的读写骨架：引擎注入、按需建表、分页与写入小工具。

三个业务模块（套餐、订阅、订单）都从这里取同一套取数与分页，
各模块只声明自己的筛选条件与列映射。
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from fusion import db as fusion_db

from admin import billing_schema
from admin import store

MAX_PAGE_SIZE = 200
DEFAULT_PAGE_SIZE = 20

TABLE_PLANS = "subscription_plan"
TABLE_SUBSCRIPTIONS = "user_subscription"
TABLE_ORDERS = "payment_order"
TABLE_USERS = "users"
TABLE_WATCH = "fusion_monitor_watch"

_ready: set = set()
_ready_lock = threading.Lock()


class NotFound(LookupError):
    """目标行不存在：由接口层转成 404。"""


class InvalidPayload(ValueError):
    """入参不合法：由接口层转成 400，文案直接给页面用。"""


def target(engine: Any = None) -> Any:
    return engine if engine is not None else store.get_engine()


def ensure(engine: Any = None) -> Any:
    """同一引擎只建一次表；注入新引擎后自动重来。"""
    engine = target(engine)
    key = id(engine)
    with _ready_lock:
        if key in _ready:
            return engine
    billing_schema.migrate(engine)
    with _ready_lock:
        _ready.add(key)
    return engine


def reset_ready() -> None:
    """测试换库时清掉「已建表」标记。"""
    with _ready_lock:
        _ready.clear()


def fetch_all(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> List[Dict[str, Any]]:
    return fusion_db.fetch_all(sql, params=params, engine=ensure(engine))


def fetch_one(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> Optional[Dict[str, Any]]:
    return fusion_db.fetch_one(sql, params=params, engine=ensure(engine))


def execute(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> int:
    return fusion_db.execute(sql, params, engine=ensure(engine))


def insert(table: str, row: Mapping[str, Any], engine: Any = None) -> Optional[int]:
    columns: Sequence[str] = tuple(row.keys())
    return fusion_db.insert_row(table, row, columns, engine=ensure(engine))


def update(table: str, values: Mapping[str, Any], where: Mapping[str, Any], engine: Any = None) -> int:
    return fusion_db.update_row(table, values, where, engine=ensure(engine))


def clamp_page(page: Any, page_size: Any) -> Tuple[int, int]:
    """越界分页参数钳到合法区间，不抛 400。"""
    try:
        current = max(1, int(page or 1))
    except (TypeError, ValueError):
        current = 1
    try:
        size = int(page_size or DEFAULT_PAGE_SIZE)
    except (TypeError, ValueError):
        size = DEFAULT_PAGE_SIZE
    return current, max(1, min(MAX_PAGE_SIZE, size))


def like(pattern: Any) -> str:
    text = str(pattern or "").strip()
    return f"%{text}%"


def paged(
    *,
    table: str,
    condition: str,
    params: Mapping[str, Any],
    order_by: str,
    page: Any,
    page_size: Any,
    engine: Any = None,
) -> Dict[str, Any]:
    """按同一套 WHERE 条件取总数与当前页。"""
    current, size = clamp_page(page, page_size)
    total_row = fetch_one(f"SELECT COUNT(*) AS total FROM {table} WHERE {condition}", params, engine=engine)
    total = int((total_row or {}).get("total") or 0)
    items = fetch_all(
        f"SELECT * FROM {table} WHERE {condition} ORDER BY {order_by} LIMIT :limit OFFSET :offset",
        {**dict(params), "limit": size, "offset": (current - 1) * size},
        engine=engine,
    )
    pages = (total + size - 1) // size if total else 0
    return {"items": items, "total": total, "page": current, "page_size": size, "pages": pages}


def user_emails(user_ids: Sequence[str], engine: Any = None) -> Dict[str, str]:
    """一次查完一页的用户邮箱，避免逐行打库。"""
    identifiers = [str(item) for item in user_ids if item]
    if not identifiers:
        return {}
    placeholders = ", ".join(f":id_{index}" for index in range(len(identifiers)))
    rows = fetch_all(
        f"SELECT id, email FROM {TABLE_USERS} WHERE id IN ({placeholders})",
        {f"id_{index}": value for index, value in enumerate(identifiers)},
        engine=engine,
    )
    return {str(row.get("id")): str(row.get("email") or "") for row in rows}


def user_id_by_email(email: str, engine: Any = None) -> Optional[str]:
    cleaned = (email or "").strip().lower()
    if not cleaned:
        return None
    row = fetch_one(f"SELECT id FROM {TABLE_USERS} WHERE lower(email) = :email", {"email": cleaned}, engine=engine)
    return None if row is None else str(row.get("id"))


def active_subscriber_emails(engine: Any = None) -> List[str]:
    """生效中订阅（``status='active'`` 且未过期）的全部用户邮箱。

    运营端通知的邮件收件人就是这一份：收件人跟着订阅走，不靠人工维护一张邮箱串。
    ``expires_at`` 与 ``:now`` 都是 UTC 的 ISO 串，字典序比较即时间比较（与
    ``invite_store.trial_map`` 同一口径）。邮箱去重后排序，同一个用户开了两段订阅也只发一次。
    """
    rows = fetch_all(
        f"SELECT u.email AS email FROM {TABLE_SUBSCRIPTIONS} AS s "
        f"JOIN {TABLE_USERS} AS u ON u.id = s.user_id "
        "WHERE s.status = 'active' AND s.expires_at > :now",
        {"now": datetime.now(timezone.utc).isoformat()},
        engine=engine,
    )
    emails = {str(row.get("email") or "").strip() for row in rows}
    return sorted(item for item in emails if item)


__all__ = [
    "DEFAULT_PAGE_SIZE",
    "MAX_PAGE_SIZE",
    "InvalidPayload",
    "NotFound",
    "TABLE_ORDERS",
    "TABLE_PLANS",
    "TABLE_SUBSCRIPTIONS",
    "TABLE_USERS",
    "TABLE_WATCH",
    "active_subscriber_emails",
    "clamp_page",
    "ensure",
    "execute",
    "fetch_all",
    "fetch_one",
    "insert",
    "like",
    "paged",
    "reset_ready",
    "target",
    "update",
    "user_emails",
    "user_id_by_email",
]
