"""套餐档位：列表、新增、改价改周期改排序、上下架。

套餐不做物理删除：已产生订阅的档位只能下架，历史订阅与历史订单继续按原值成立。
改价只写入套餐行本身，任何订单行都不跟着改。
"""

from __future__ import annotations

import uuid
from typing import Any, Dict, Mapping, Optional, Sequence

from fusion import db as fusion_db

from admin import billing_store
from admin.billing_store import InvalidPayload, NotFound

TABLE = billing_store.TABLE_PLANS

PERIOD_UNIT_DAYS: Dict[str, int] = {"day": 1, "month": 30, "year": 365}
PERIOD_UNITS: Sequence[str] = tuple(PERIOD_UNIT_DAYS)

MAX_PRICE_CENTS = 100_000_000
MAX_PERIOD_COUNT = 3650

UNKNOWN_PERIOD_UNIT = "计费周期单位只能是 day、month 或 year"
EMPTY_NAME = "套餐名称不能为空"
BAD_PRICE = "价格必须是 0 到 1000000 元之间的整数分"
BAD_PERIOD_COUNT = "计费周期数量必须是 1 到 3650 之间的整数"
BAD_SORT_ORDER = "排序值必须是整数"


def period_days(unit: Any, count: Any = 1) -> int:
    """把「单位 + 数量」折算成天数，用于算到期时间与展示周期。"""
    key = str(unit or "").strip().lower()
    if key not in PERIOD_UNIT_DAYS:
        raise InvalidPayload(UNKNOWN_PERIOD_UNIT)
    try:
        amount = int(count or 1)
    except (TypeError, ValueError) as exc:
        raise InvalidPayload(BAD_PERIOD_COUNT) from exc
    if amount < 1 or amount > MAX_PERIOD_COUNT:
        raise InvalidPayload(BAD_PERIOD_COUNT)
    return PERIOD_UNIT_DAYS[key] * amount


def _integer(value: Any, message: str) -> int:
    if isinstance(value, bool) or value is None:
        raise InvalidPayload(message)
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise InvalidPayload(message) from exc
    if float(value) != float(number):
        raise InvalidPayload(message)
    return number


def _price(value: Any) -> int:
    price = _integer(value, BAD_PRICE)
    if price < 0 or price > MAX_PRICE_CENTS:
        raise InvalidPayload(BAD_PRICE)
    return price


def _name(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise InvalidPayload(EMPTY_NAME)
    return text


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def normalize(payload: Mapping[str, Any], *, partial: bool = False) -> Dict[str, Any]:
    """校验并归一化入参；``partial=True`` 时只处理出现的字段。"""
    fields: Dict[str, Any] = {}
    if "name" in payload or not partial:
        fields["name"] = _name(payload.get("name"))
    if "period_unit" in payload or not partial:
        unit = str(payload.get("period_unit") or "").strip().lower()
        if unit not in PERIOD_UNIT_DAYS:
            raise InvalidPayload(UNKNOWN_PERIOD_UNIT)
        fields["period_unit"] = unit
    if "period_count" in payload or not partial:
        count = _integer(payload.get("period_count", 1), BAD_PERIOD_COUNT)
        if count < 1 or count > MAX_PERIOD_COUNT:
            raise InvalidPayload(BAD_PERIOD_COUNT)
        fields["period_count"] = count
    if "price_cents" in payload or not partial:
        fields["price_cents"] = _price(payload.get("price_cents"))
    if "sort_order" in payload:
        fields["sort_order"] = _integer(payload["sort_order"], BAD_SORT_ORDER)
    if "description" in payload:
        fields["description"] = _text(payload.get("description"))
    if "enabled" in payload:
        fields["enabled"] = 1 if payload.get("enabled") else 0
    period_days(fields.get("period_unit", "day"), fields.get("period_count", 1))
    return fields


def decorate(row: Mapping[str, Any], active_counts: Mapping[str, int]) -> Dict[str, Any]:
    """补展示字段：周期天数、金额单位与有效订阅份数。"""
    item = dict(row)
    unit = str(item.get("period_unit") or "day")
    count = int(item.get("period_count") or 1)
    item["enabled"] = bool(item.get("enabled"))
    item["period_days"] = period_days(unit, count) if unit in PERIOD_UNIT_DAYS else 0
    item["price_cents"] = int(item.get("price_cents") or 0)
    item["active_subscriptions"] = int(active_counts.get(str(item.get("id")), 0))
    return item


def active_counts(plan_ids: Sequence[str], engine: Any = None) -> Dict[str, int]:
    identifiers = [str(item) for item in plan_ids if item]
    if not identifiers:
        return {}
    placeholders = ", ".join(f":id_{index}" for index in range(len(identifiers)))
    rows = billing_store.fetch_all(
        f"SELECT plan_id, COUNT(*) AS total FROM {billing_store.TABLE_SUBSCRIPTIONS} "
        f"WHERE status = 'active' AND plan_id IN ({placeholders}) GROUP BY plan_id",
        {f"id_{index}": value for index, value in enumerate(identifiers)},
        engine=engine,
    )
    return {str(row.get("plan_id")): int(row.get("total") or 0) for row in rows}


def list_plans(engine: Any = None) -> Dict[str, Any]:
    """全部档位，含已下架；排序值小的靠前，同值按创建时间升序。"""
    rows = billing_store.fetch_all(
        f"SELECT * FROM {TABLE} ORDER BY sort_order ASC, created_at ASC", engine=engine
    )
    counts = active_counts([str(row.get("id")) for row in rows], engine=engine)
    items = [decorate(row, counts) for row in rows]
    return {"items": items, "total": len(items)}


def get_plan(plan_id: str, engine: Any = None) -> Dict[str, Any]:
    row = billing_store.fetch_one(f"SELECT * FROM {TABLE} WHERE id = :id", {"id": str(plan_id)}, engine=engine)
    if row is None:
        raise NotFound("套餐不存在")
    return decorate(row, active_counts([str(row.get("id"))], engine=engine))


def create_plan(payload: Mapping[str, Any], engine: Any = None) -> Dict[str, Any]:
    fields = normalize(payload)
    now = fusion_db.now_iso()
    plan_id = f"PLAN-{uuid.uuid4().hex[:12].upper()}"
    billing_store.insert(
        TABLE,
        {
            "id": plan_id,
            "name": fields["name"],
            "period_unit": fields["period_unit"],
            "period_count": fields["period_count"],
            "price_cents": fields["price_cents"],
            "sort_order": fields.get("sort_order", 0),
            "enabled": fields.get("enabled", 1),
            "description": fields.get("description"),
            "created_at": now,
            "updated_at": now,
        },
        engine=engine,
    )
    return get_plan(plan_id, engine=engine)


def update_plan(plan_id: str, payload: Mapping[str, Any], engine: Any = None) -> Dict[str, Any]:
    current = get_plan(plan_id, engine=engine)
    fields = normalize(payload, partial=True)
    if not fields:
        return current
    fields["updated_at"] = fusion_db.now_iso()
    billing_store.update(TABLE, fields, {"id": str(current["id"])}, engine=engine)
    return get_plan(str(current["id"]), engine=engine)


def toggle_plan(plan_id: str, enabled: Optional[bool] = None, engine: Any = None) -> Dict[str, Any]:
    current = get_plan(plan_id, engine=engine)
    target = (not current["enabled"]) if enabled is None else bool(enabled)
    billing_store.update(
        TABLE, {"enabled": 1 if target else 0, "updated_at": fusion_db.now_iso()}, {"id": str(current["id"])}, engine=engine
    )
    return get_plan(str(current["id"]), engine=engine)


__all__ = [
    "BAD_PERIOD_COUNT",
    "BAD_PRICE",
    "BAD_SORT_ORDER",
    "EMPTY_NAME",
    "MAX_PERIOD_COUNT",
    "MAX_PRICE_CENTS",
    "PERIOD_UNITS",
    "PERIOD_UNIT_DAYS",
    "TABLE",
    "UNKNOWN_PERIOD_UNIT",
    "active_counts",
    "create_plan",
    "decorate",
    "get_plan",
    "list_plans",
    "normalize",
    "period_days",
    "toggle_plan",
    "update_plan",
]
