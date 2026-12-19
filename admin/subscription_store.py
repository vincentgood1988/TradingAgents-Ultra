"""用户订阅：列表与详情、手动授予、撤销。

撤销与退款两条路径共用同一段事务：把订阅置为已撤销，并在同一个事务里
把该用户 ``fusion_monitor_watch.enabled`` 全部置 0，避免「订阅停了但还在盯盘」。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Mapping, Optional

from sqlalchemy import text

from fusion import db as fusion_db

from admin import billing_store
from admin import plan_store
from admin.billing_store import InvalidPayload, NotFound

TABLE = billing_store.TABLE_SUBSCRIPTIONS

STATUS_ACTIVE = "active"
STATUS_EXPIRED = "expired"
STATUS_REVOKED = "revoked"
STATUSES = (STATUS_ACTIVE, STATUS_EXPIRED, STATUS_REVOKED)
STATUS_LABELS = {STATUS_ACTIVE: "生效中", STATUS_EXPIRED: "已到期", STATUS_REVOKED: "已撤销"}

SOURCE_PAID = "paid"
SOURCE_GRANT = "grant"
SOURCE_MANUAL = "manual"
SOURCES = (SOURCE_PAID, SOURCE_GRANT, SOURCE_MANUAL)
SOURCE_LABELS = {SOURCE_PAID: "付费购买", SOURCE_GRANT: "手动授予", SOURCE_MANUAL: "人工核销"}
GRANT_SOURCES = (SOURCE_GRANT, SOURCE_MANUAL)

UNKNOWN_STATUS = "订阅状态只能是生效中、已到期或已撤销"
UNKNOWN_SOURCE = "来源只能是付费购买、手动授予或人工核销"
UNKNOWN_PLAN = "套餐不存在"
UNKNOWN_USER = "该邮箱没有对应的账号"
ALREADY_REVOKED = "该订阅已撤销，无需重复操作"
REASON_REQUIRED = "请填写原因"
BAD_TIME = "时间取值无法识别，请按 YYYY-MM-DD 或 ISO 时间填写"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def parse_stamp(value: Any) -> datetime:
    """接受 YYYY-MM-DD 或 ISO 时间串，统一按 UTC 理解。"""
    text_value = str(value or "").strip()
    if not text_value:
        raise InvalidPayload(BAD_TIME)
    normalized = text_value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise InvalidPayload(BAD_TIME) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def status_of(row: Mapping[str, Any], now: Optional[datetime] = None) -> str:
    """库里的 status 只记写过的动作；生效中但已过到期时间的按已到期展示。"""
    raw = str(row.get("status") or "")
    if raw in (STATUS_REVOKED, STATUS_EXPIRED):
        return raw
    expires = str(row.get("expires_at") or "")
    try:
        deadline = parse_stamp(expires)
    except InvalidPayload:
        return raw if raw in STATUSES else STATUS_EXPIRED
    return STATUS_ACTIVE if deadline > (now or _now()) else STATUS_EXPIRED


def decorate(row: Mapping[str, Any], *, email: str, plan: Optional[Mapping[str, Any]], now: Optional[datetime] = None) -> Dict[str, Any]:
    status = status_of(row, now)
    item = dict(row)
    item["status"] = status
    item["status_label"] = STATUS_LABELS.get(status, status)
    item["source_label"] = SOURCE_LABELS.get(str(row.get("source")), str(row.get("source") or ""))
    item["email"] = email
    item["plan_name"] = (plan or {}).get("name")
    item["plan_price_cents"] = int((plan or {}).get("price_cents") or 0)
    return item


def _condition(filters: Mapping[str, Any], now: datetime) -> tuple:
    clauses = ["1 = 1"]
    params: Dict[str, Any] = {}
    status = str(filters.get("status") or "").strip()
    if status:
        if status not in STATUSES:
            raise InvalidPayload(UNKNOWN_STATUS)
        if status == STATUS_ACTIVE:
            clauses.append("status = 'active' AND expires_at > :now")
            params["now"] = iso(now)
        elif status == STATUS_EXPIRED:
            clauses.append("(status = 'expired' OR (status = 'active' AND expires_at <= :now))")
            params["now"] = iso(now)
        else:
            clauses.append("status = 'revoked'")
    plan_id = str(filters.get("plan_id") or "").strip()
    if plan_id:
        clauses.append("plan_id = :plan_id")
        params["plan_id"] = plan_id
    email = str(filters.get("email") or "").strip()
    if email:
        user_id = billing_store.user_id_by_email(email)
        clauses.append("user_id = :user_id")
        params["user_id"] = user_id or "__no_such_user__"
    expires_from = str(filters.get("expires_from") or "").strip()
    if expires_from:
        clauses.append("expires_at >= :expires_from")
        params["expires_from"] = iso(parse_stamp(expires_from))
    expires_to = str(filters.get("expires_to") or "").strip()
    if expires_to:
        clauses.append("expires_at <= :expires_to")
        params["expires_to"] = iso(parse_stamp(expires_to))
    return " AND ".join(clauses), params


def plan_map(plan_ids, engine: Any = None) -> Dict[str, Dict[str, Any]]:
    identifiers = [str(item) for item in plan_ids if item]
    if not identifiers:
        return {}
    placeholders = ", ".join(f":id_{index}" for index in range(len(identifiers)))
    rows = billing_store.fetch_all(
        f"SELECT * FROM {plan_store.TABLE} WHERE id IN ({placeholders})",
        {f"id_{index}": value for index, value in enumerate(identifiers)},
        engine=engine,
    )
    return {str(row.get("id")): row for row in rows}


def list_subscriptions(filters: Mapping[str, Any], page: Any, page_size: Any, engine: Any = None) -> Dict[str, Any]:
    now = _now()
    condition, params = _condition(filters, now)
    result = billing_store.paged(
        table=TABLE,
        condition=condition,
        params=params,
        order_by="created_at DESC, id DESC",
        page=page,
        page_size=page_size,
        engine=engine,
    )
    emails = billing_store.user_emails([row.get("user_id") for row in result["items"]], engine=engine)
    plans = plan_map([row.get("plan_id") for row in result["items"]], engine=engine)
    result["items"] = [
        decorate(row, email=emails.get(str(row.get("user_id")), ""), plan=plans.get(str(row.get("plan_id"))), now=now)
        for row in result["items"]
    ]
    return result


def get_subscription(subscription_id: str, engine: Any = None) -> Dict[str, Any]:
    row = billing_store.fetch_one(f"SELECT * FROM {TABLE} WHERE id = :id", {"id": str(subscription_id)}, engine=engine)
    if row is None:
        raise NotFound("订阅不存在")
    emails = billing_store.user_emails([row.get("user_id")], engine=engine)
    plans = plan_map([row.get("plan_id")], engine=engine)
    item = decorate(row, email=emails.get(str(row.get("user_id")), ""), plan=plans.get(str(row.get("plan_id"))))
    item["superseded"] = 0
    return item


def _activate(
    *,
    email: str,
    plan_id: str,
    source: str,
    start_at: Any = None,
    expires_at: Any = None,
    note: Any = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """开通订阅的公共事务：把该用户其它生效中的订阅置为已到期，再落一条新订阅。"""
    user_id = billing_store.user_id_by_email(email)
    if not user_id:
        raise InvalidPayload(UNKNOWN_USER)
    plan = billing_store.fetch_one(
        f"SELECT * FROM {plan_store.TABLE} WHERE id = :id", {"id": str(plan_id)}, engine=engine
    )
    if plan is None:
        raise InvalidPayload(UNKNOWN_PLAN)
    started = parse_stamp(start_at) if start_at else _now()
    if expires_at:
        expires = parse_stamp(expires_at)
    else:
        expires = started + timedelta(days=plan_store.period_days(plan.get("period_unit"), plan.get("period_count")))
    if expires <= started:
        raise InvalidPayload("到期时间必须晚于开始时间")
    now = _now()
    now_iso = iso(now)
    subscription_id = f"SUB-{uuid.uuid4().hex[:12].upper()}"
    payload = {
        "id": subscription_id,
        "user_id": user_id,
        "plan_id": str(plan["id"]),
        "status": STATUS_ACTIVE,
        "source": source,
        "started_at": iso(started),
        "expires_at": iso(expires),
        "revoked_at": None,
        "created_at": now_iso,
    }

    target = billing_store.ensure(engine)
    with target.begin() as conn:
        candidates = [
            dict(row._mapping)
            for row in conn.execute(
                text(
                    f"SELECT id, status, expires_at FROM {TABLE} "
                    "WHERE user_id = :user_id AND status = 'active'"
                ),
                {"user_id": user_id},
            )
        ]
        superseded = 0
        for row in candidates:
            if status_of(row, now) != STATUS_ACTIVE:
                continue
            superseded += int(
                conn.execute(
                    text(
                        f"UPDATE {TABLE} SET status = :expired "
                        "WHERE id = :id AND status = :active"
                    ),
                    {"expired": STATUS_EXPIRED, "id": str(row["id"]), "active": STATUS_ACTIVE},
                ).rowcount
                or 0
            )
        conn.execute(
            text(
                f"INSERT INTO {TABLE} (id, user_id, plan_id, status, source, started_at, expires_at, "
                "revoked_at, created_at) VALUES (:id, :user_id, :plan_id, :status, :source, "
                ":started_at, :expires_at, :revoked_at, :created_at)"
            ),
            payload,
        )
    result = get_subscription(subscription_id, engine=engine)
    result["superseded"] = int(superseded)
    result["note"] = None if note is None else str(note).strip() or None
    return result


def grant_subscription(
    *,
    email: str,
    plan_id: str,
    start_at: Any = None,
    expires_at: Any = None,
    source: Any = SOURCE_GRANT,
    note: Any = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """手动授予：只接受「手动授予 / 人工核销」两种来源，付费来源走 ``activate_paid``。"""
    chosen = str(source or SOURCE_GRANT).strip().lower()
    if chosen not in GRANT_SOURCES:
        raise InvalidPayload(UNKNOWN_SOURCE)
    return _activate(
        email=email, plan_id=plan_id, source=chosen, start_at=start_at, expires_at=expires_at,
        note=note, engine=engine,
    )


def activate_paid(
    *,
    email: str,
    plan_id: str,
    start_at: Any = None,
    expires_at: Any = None,
    note: Any = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """付费开通：渠道回执到账后按「付费购买」来源开通，与手动授予同一段事务。"""
    return _activate(
        email=email, plan_id=plan_id, source=SOURCE_PAID, start_at=start_at, expires_at=expires_at,
        note=note, engine=engine,
    )


def _disable_watches(conn: Any, user_id: str) -> int:
    """把该用户盯盘开关全置 0；盯盘表还没建时按 0 处理，不阻断撤销。"""
    if not fusion_db.table_exists(conn, billing_store.TABLE_WATCH):
        return 0
    return int(
        conn.execute(
            text(f"UPDATE {billing_store.TABLE_WATCH} SET enabled = 0 WHERE user_id = :user_id AND enabled <> 0"),
            {"user_id": user_id},
        ).rowcount
        or 0
    )


def _revoke_row(
    conn: Any, row: Mapping[str, Any], reason: str, now_iso: str
) -> Optional[Dict[str, Any]]:
    """按「仍为 active/expired」条件撤销一行；受影响行数为 0 说明这一行已被别人改走。"""
    changed = int(
        conn.execute(
            text(
                f"UPDATE {TABLE} SET status = :status, revoked_at = :revoked_at "
                "WHERE id = :id AND status IN (:active, :expired)"
            ),
            {
                "status": STATUS_REVOKED,
                "revoked_at": now_iso,
                "id": str(row["id"]),
                "active": STATUS_ACTIVE,
                "expired": STATUS_EXPIRED,
            },
        ).rowcount
        or 0
    )
    if not changed:
        return None
    disabled = _disable_watches(conn, str(row.get("user_id") or ""))
    return {"id": str(row["id"]), "user_id": str(row.get("user_id") or ""), "revoked_at": now_iso,
            "watches_disabled": disabled, "reason": reason}


def revoke_subscription(subscription_id: str, reason: Any, engine: Any = None) -> Dict[str, Any]:
    """撤销单条订阅，并连带关闭该用户的盯盘开关。"""
    text_reason = str(reason or "").strip()
    if not text_reason:
        raise InvalidPayload(REASON_REQUIRED)
    target = billing_store.ensure(engine)
    with target.begin() as conn:
        row = conn.execute(
            text(f"SELECT * FROM {TABLE} WHERE id = :id"), {"id": str(subscription_id)}
        ).first()
        if row is None:
            raise NotFound("订阅不存在")
        outcome = _revoke_row(conn, dict(row._mapping), text_reason, fusion_db.now_iso())
        if outcome is None:
            raise InvalidPayload(ALREADY_REVOKED)
    item = get_subscription(subscription_id, engine=engine)
    item.update(outcome)
    return item


def _revoke_active_rows(conn: Any, rows, reason: str, now_iso: str) -> Dict[str, Any]:
    revoked = []
    for row in rows:
        if status_of(row) != STATUS_ACTIVE:
            continue
        item = _revoke_row(conn, row, reason, now_iso)
        if item is None:
            continue
        revoked.append(item)
    return {
        "revoked": [item["id"] for item in revoked],
        "watches_disabled": sum(int(item["watches_disabled"]) for item in revoked),
    }


def _revoke_plan_rows(
    conn: Any, statement: str, params: Mapping[str, Any], reason: str, now_iso: str
) -> Dict[str, Any]:
    """按同一条查询取候选行并撤销；外部连接与内部事务共用这一段。"""
    rows = [dict(row._mapping) for row in conn.execute(text(statement), params)]
    return _revoke_active_rows(conn, rows, reason, now_iso)


def revoke_for_plan(
    user_id: str,
    plan_id: str,
    reason: Any,
    engine: Any = None,
    connection: Any = None,
) -> Dict[str, Any]:
    """按「用户 + 套餐」撤销仍在生效的订阅；退款在自己的事务里传 ``connection`` 进来。"""
    text_reason = str(reason or "").strip()
    if not text_reason:
        raise InvalidPayload(REASON_REQUIRED)
    params = {"user_id": str(user_id), "plan_id": str(plan_id)}
    statement = (
        f"SELECT * FROM {TABLE} WHERE user_id = :user_id AND plan_id = :plan_id AND status = 'active'"
    )
    now_iso = fusion_db.now_iso()
    if connection is not None:
        return _revoke_plan_rows(connection, statement, params, text_reason, now_iso)
    target = billing_store.ensure(engine)
    with target.begin() as conn:
        return _revoke_plan_rows(conn, statement, params, text_reason, now_iso)


__all__ = [
    "ALREADY_REVOKED",
    "BAD_TIME",
    "GRANT_SOURCES",
    "REASON_REQUIRED",
    "SOURCES",
    "SOURCE_GRANT",
    "SOURCE_LABELS",
    "SOURCE_MANUAL",
    "SOURCE_PAID",
    "STATUSES",
    "STATUS_ACTIVE",
    "STATUS_EXPIRED",
    "STATUS_LABELS",
    "STATUS_REVOKED",
    "TABLE",
    "UNKNOWN_PLAN",
    "UNKNOWN_SOURCE",
    "UNKNOWN_STATUS",
    "UNKNOWN_USER",
    "activate_paid",
    "decorate",
    "get_subscription",
    "grant_subscription",
    "iso",
    "list_subscriptions",
    "parse_stamp",
    "revoke_for_plan",
    "revoke_subscription",
    "plan_map",
    "status_of",
]
