"""总览看板读数：用户规模、有效订阅、今日收入、待办计数与七日趋势。

四个指标与趋势全部现算，时间边界一律按北京时间自然日折算成 UTC 区间；
某张业务表读不到时只把该段记 0 并把原因带回响应，不编造数字。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from admin import rbac
from admin import realname_store, store, withdraw_store
from admin.task_registry import CST

LOGGER = logging.getLogger(__name__)

UTC = timezone.utc

#: 趋势图固定的天数：含今天在内往前数七天。
TREND_DAYS = 7

STAMP_FORMAT = "%Y-%m-%d %H:%M:%S"

TIMEZONE_NAME = "Asia/Shanghai"

USERS_TABLE = "users"
ORDERS_TABLE = "payment_order"
SUBSCRIPTIONS_TABLE = "user_subscription"

ORDER_PAID = "paid"
SUBSCRIPTION_ACTIVE = "active"
SUBSCRIPTION_PAID_SOURCE = "paid"

EMPTY_USERS = {"total": 0, "today": 0, "week": 0}
EMPTY_SUBSCRIPTIONS = {"active": 0, "paid": 0, "granted": 0, "week_new": 0, "week_net": 0}
EMPTY_REVENUE = {"today_cents": 0, "yesterday_cents": 0, "orders": 0, "delta_ratio": None}
EMPTY_PENDING = {"total": 0, "withdraw": 0, "realname": 0}


def bj_now() -> datetime:
    """北京时间现在：宿主时区是 UTC，直接用 UTC 取日期会在 08:00 前差一天。"""
    return datetime.now(CST)


def bj_today() -> date:
    return bj_now().date()


def utc_stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(STAMP_FORMAT)


def day_bounds(day: date) -> Tuple[str, str]:
    """北京时间某个自然日折算成 UTC 的闭开区间：左闭右开，跨日不会重复计数。"""
    start = datetime.combine(day, time.min, tzinfo=CST)
    return utc_stamp(start), utc_stamp(start + timedelta(days=1))


def week_start(day: date) -> date:
    """自然周的第一天：周一零点，与「本周新增」的口径一致。"""
    return day - timedelta(days=day.weekday())


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _span(day: date) -> Tuple[str, str]:
    """今天这一天的 UTC 区间，供「今日」与「本周」共用同一右边界。"""
    return day_bounds(day)


def _within(column: str, start_key: str, end_key: str) -> str:
    """闭开区间的 WHERE 片段：列值直接与边界参数比较，按线上库 MySQL 8.4 取数。"""
    return f"{column} >= :{start_key} AND {column} < :{end_key}"


def user_counts(engine: Any = None) -> Dict[str, int]:
    """注册用户总数、今日新增与本周新增；已软删除的账号不计入任何一段。"""
    today = bj_today()
    day_from, day_to = _span(today)
    week_from, _ = day_bounds(week_start(today))
    row = store.fetch_one(
        f"SELECT COUNT(*) AS total, "
        f"COALESCE(SUM(CASE WHEN {_within('created_at', 'day_from', 'day_to')} THEN 1 ELSE 0 END), 0) AS today, "
        f"COALESCE(SUM(CASE WHEN {_within('created_at', 'week_from', 'day_to')} THEN 1 ELSE 0 END), 0) AS week "
        f"FROM {USERS_TABLE} WHERE COALESCE(is_deleted, 0) = 0 AND role = :role",
        {"role": rbac.ROLE_USER, "day_from": day_from, "day_to": day_to, "week_from": week_from},
        engine=engine,
    ) or {}
    return {"total": _int(row.get("total")), "today": _int(row.get("today")), "week": _int(row.get("week"))}


def subscription_counts(engine: Any = None) -> Dict[str, int]:
    """有效订阅份数、付费与授予的构成、本周新增与净增。"""
    today = bj_today()
    day_from, day_to = _span(today)
    week_from, _ = day_bounds(week_start(today))
    now = utc_stamp(bj_now())
    active = "status = :active AND expires_at > :now"
    row = store.fetch_one(
        f"SELECT "
        f"COALESCE(SUM(CASE WHEN {active} THEN 1 ELSE 0 END), 0) AS active, "
        f"COALESCE(SUM(CASE WHEN {active} AND source = :paid_source THEN 1 ELSE 0 END), 0) AS paid, "
        f"COALESCE(SUM(CASE WHEN {_within('created_at', 'week_from', 'day_to')} THEN 1 ELSE 0 END), 0) AS week_new, "
        f"COALESCE(SUM(CASE WHEN {active} AND {_within('expires_at', 'week_from', 'day_to')} THEN 1 ELSE 0 END), 0) AS week_expired "
        f"FROM {SUBSCRIPTIONS_TABLE}",
        {
            "active": SUBSCRIPTION_ACTIVE,
            "now": now,
            "paid_source": SUBSCRIPTION_PAID_SOURCE,
            "week_from": week_from,
            "day_to": day_to,
        },
        engine=engine,
    ) or {}
    active_total = _int(row.get("active"))
    paid = _int(row.get("paid"))
    return {
        "active": active_total,
        "paid": paid,
        "granted": max(0, active_total - paid),
        "week_new": _int(row.get("week_new")),
        "week_net": _int(row.get("week_new")) - _int(row.get("week_expired")),
    }


def revenue_counts(engine: Any = None) -> Dict[str, Any]:
    """今日已收款金额（分）、今日已付订单笔数与较昨日的涨跌幅。"""
    today = bj_today()
    day_from, day_to = _span(today)
    yesterday_from, yesterday_to = day_bounds(today - timedelta(days=1))
    row = store.fetch_one(
        f"SELECT "
        f"COALESCE(SUM(CASE WHEN {_within('paid_at', 'day_from', 'day_to')} THEN amount_cents ELSE 0 END), 0) AS today_cents, "
        f"COALESCE(SUM(CASE WHEN {_within('paid_at', 'day_from', 'day_to')} THEN 1 ELSE 0 END), 0) AS orders, "
        f"COALESCE(SUM(CASE WHEN {_within('paid_at', 'yesterday_from', 'yesterday_to')} THEN amount_cents ELSE 0 END), 0) AS yesterday_cents "
        f"FROM {ORDERS_TABLE} WHERE status = :status",
        {
            "status": ORDER_PAID,
            "day_from": day_from,
            "day_to": day_to,
            "yesterday_from": yesterday_from,
            "yesterday_to": yesterday_to,
        },
        engine=engine,
    ) or {}
    today_cents = _int(row.get("today_cents"))
    yesterday_cents = _int(row.get("yesterday_cents"))
    ratio: Optional[float] = None
    if yesterday_cents > 0:
        ratio = round((today_cents - yesterday_cents) / yesterday_cents, 6)
    return {
        "today_cents": today_cents,
        "yesterday_cents": yesterday_cents,
        "orders": _int(row.get("orders")),
        "delta_ratio": ratio,
    }


def pending_counts(engine: Any = None, warnings: Optional[List[str]] = None) -> Dict[str, int]:
    """待审批事项：提现待审与实名待审之和，两段各自可降级。"""
    bucket = warnings if warnings is not None else []
    withdrawals = _guarded("提现待审", lambda: withdraw_store.summary(engine=engine)["pending_count"], bucket, 0)
    realname = _guarded(
        "实名待审",
        lambda: realname_store.summary(engine=engine)[realname_store.STATUS_PENDING],
        bucket,
        0,
    )
    return {"total": withdrawals + realname, "withdraw": withdrawals, "realname": realname}


def _daily_counts(
    table: str,
    condition: Optional[str],
    days: Sequence[date],
    engine: Any = None,
    extra_params: Optional[Mapping[str, Any]] = None,
) -> List[int]:
    """按天计数一次取完：每个自然日一段闭开区间，避免逐天各跑一条语句。"""
    params: Dict[str, Any] = dict(extra_params or {})
    cases: List[str] = []
    for index, day in enumerate(days):
        start, end = day_bounds(day)
        params[f"from_{index}"] = start
        params[f"to_{index}"] = end
        cases.append(
            f"COALESCE(SUM(CASE WHEN {_within('created_at', f'from_{index}', f'to_{index}')} "
            f"THEN 1 ELSE 0 END), 0) AS day_{index}"
        )
    params["first_from"] = day_bounds(days[0])[0]
    conditions = ["created_at >= :first_from"]
    if condition:
        conditions.append(condition)
    row = store.fetch_one(
        f"SELECT {', '.join(cases)} FROM {table} WHERE {' AND '.join(conditions)}",
        params,
        engine=engine,
    ) or {}
    return [_int(row.get(f"day_{index}")) for index in range(len(days))]


def trend(engine: Any = None) -> List[Dict[str, Any]]:
    """最近七天每天的注册数与新增订阅数，最后一项是今天。"""
    days = [bj_today() - timedelta(days=offset) for offset in range(TREND_DAYS - 1, -1, -1)]
    users = _daily_counts(
        USERS_TABLE,
        "COALESCE(is_deleted, 0) = 0 AND role = :role",
        days,
        engine,
        {"role": rbac.ROLE_USER},
    )
    subscriptions = _daily_counts(SUBSCRIPTIONS_TABLE, None, days, engine)
    return [
        {
            "date": day.isoformat(),
            "label": day.strftime("%m-%d"),
            "users": users[index],
            "subscriptions": subscriptions[index],
        }
        for index, day in enumerate(days)
    ]


def _guarded(label: str, call: Callable[[], Any], warnings: List[str], default: Any) -> Any:
    """读一段聚合：表还没建或读失败时记默认值并留下原因，不让整页变成 500。"""
    try:
        return call()
    except Exception as exc:  # noqa: BLE001 - 单段读失败只降级该段
        LOGGER.warning("总览看板读取失败（%s）：%s", label, type(exc).__name__)
        warnings.append(f"{label}读数暂不可用，请核对数据是否完成升级")
        return default


def payload(engine: Any = None) -> Dict[str, Any]:
    """整页读数：四个指标 + 七日趋势 + 降级原因。"""
    warnings: List[str] = []
    metrics = {
        "users": _guarded("注册用户", lambda: user_counts(engine), warnings, dict(EMPTY_USERS)),
        "subscriptions": _guarded(
            "当前有效订阅", lambda: subscription_counts(engine), warnings, dict(EMPTY_SUBSCRIPTIONS)
        ),
        "revenue": _guarded("今日收入", lambda: revenue_counts(engine), warnings, dict(EMPTY_REVENUE)),
        "pending": pending_counts(engine, warnings),
    }
    return {
        "generated_at": bj_now().isoformat(),
        "timezone": TIMEZONE_NAME,
        "metrics": metrics,
        "trend": {"days": TREND_DAYS, "items": _guarded("注册与订阅趋势", lambda: trend(engine), warnings, [])},
        "warnings": warnings,
    }


__all__ = [
    "EMPTY_PENDING",
    "EMPTY_REVENUE",
    "EMPTY_SUBSCRIPTIONS",
    "EMPTY_USERS",
    "TIMEZONE_NAME",
    "TREND_DAYS",
    "bj_now",
    "bj_today",
    "day_bounds",
    "payload",
    "pending_counts",
    "revenue_counts",
    "subscription_counts",
    "trend",
    "user_counts",
    "utc_stamp",
    "week_start",
]
