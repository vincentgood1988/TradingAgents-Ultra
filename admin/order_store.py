"""支付订单：列表与详情、退款。

退款只对已支付订单生效：同一条事务里把订单置为已退款、撤销该用户该套餐仍在生效的订阅，
并清掉收银台开关；同一事务里再由佣金模块撤销该单佣金，已结算的佣金从钱包扣回。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Mapping, Optional
from uuid import uuid4

from sqlalchemy import text

from fusion import db as fusion_db

from admin import billing_store
from admin import commission_store
from admin import subscription_store
from admin.billing_store import InvalidPayload, NotFound

TABLE = billing_store.TABLE_ORDERS

STATUS_PENDING = "pending"
STATUS_PAID = "paid"
STATUS_EXPIRED = "expired"
STATUS_REFUNDED = "refunded"
STATUS_FAILED = "failed"
#: 回调信息不足或开通失败且无法自动恢复：钱可能已到账，必须人工核对后补权益。
STATUS_NEEDS_REVIEW = "needs_review"
STATUSES = (
    STATUS_PENDING,
    STATUS_PAID,
    STATUS_EXPIRED,
    STATUS_REFUNDED,
    STATUS_FAILED,
    STATUS_NEEDS_REVIEW,
)
STATUS_LABELS = {
    STATUS_PENDING: "待支付",
    STATUS_PAID: "已支付",
    STATUS_EXPIRED: "已过期",
    STATUS_REFUNDED: "已退款",
    STATUS_FAILED: "已失败",
    STATUS_NEEDS_REVIEW: "待人工处理",
}

#: 待支付订单有效期（分钟）：下单时写进 ``expires_at``，调度关单只按这一列判定。
#: Boss 2026-11-26 口径固定 30 分钟，不做配置项。
ORDER_TTL_MINUTES = 30

UNKNOWN_STATUS = "订单状态取值非法"
REASON_REQUIRED = "请填写退款原因"
NOT_PAID = "只有已支付的订单可以退款"
ALREADY_REFUNDED = "该订单已退款，无需重复操作"
NOT_PAYABLE = "该订单当前状态不能支付"
ORDER_EXPIRED = "订单已过期，不能支付"
MISSING_ORDER_FIELDS = "订单缺少开通订阅所需信息"
AMOUNT_MISMATCH = "回调金额与订单金额不一致"
CURRENCY_MISMATCH = "回调币种与订单币种不一致"
AMOUNT_INVALID = "回调金额格式非法"

logger = logging.getLogger(__name__)


def _condition(filters: Mapping[str, Any]) -> tuple:
    clauses = ["1 = 1"]
    params: Dict[str, Any] = {}
    trade_id = str(filters.get("trade_id") or "").strip()
    if trade_id:
        clauses.append("trade_id LIKE :trade_id")
        params["trade_id"] = billing_store.like(trade_id)
    status = str(filters.get("status") or "").strip()
    if status:
        if status not in STATUSES:
            raise InvalidPayload(UNKNOWN_STATUS)
        clauses.append("status = :status")
        params["status"] = status
    channel = str(filters.get("channel") or "").strip()
    if channel:
        clauses.append("channel_code = :channel")
        params["channel"] = channel
    email = str(filters.get("email") or "").strip()
    if email:
        clauses.append("user_id = :user_id")
        params["user_id"] = billing_store.user_id_by_email(email) or "__no_such_user__"
    created_from = str(filters.get("created_from") or "").strip()
    if created_from:
        clauses.append("created_at >= :created_from")
        params["created_from"] = subscription_store.iso(subscription_store.parse_stamp(created_from))
    created_to = str(filters.get("created_to") or "").strip()
    if created_to:
        clauses.append("created_at <= :created_to")
        params["created_to"] = subscription_store.iso(subscription_store.parse_stamp(created_to))
    return " AND ".join(clauses), params


def decorate(row: Mapping[str, Any], email: str, plan: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    item = dict(row)
    status = str(row.get("status") or "")
    item["status"] = status
    item["status_label"] = STATUS_LABELS.get(status, status)
    item["amount_cents"] = int(row.get("amount_cents") or 0)
    item["email"] = email
    item["plan_name"] = (plan or {}).get("name")
    return item


def list_orders(filters: Mapping[str, Any], page: Any, page_size: Any, engine: Any = None) -> Dict[str, Any]:
    condition, params = _condition(filters)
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
    plans = subscription_store.plan_map([row.get("plan_id") for row in result["items"]], engine=engine)
    result["items"] = [
        decorate(row, emails.get(str(row.get("user_id")), ""), plans.get(str(row.get("plan_id"))))
        for row in result["items"]
    ]
    return result


def summary(engine: Any = None) -> Dict[str, int]:
    """今日已支付笔数与金额合计，给列表卡片右上角对账用。"""
    today = datetime.now(timezone.utc).date().isoformat()
    row = billing_store.fetch_one(
        f"SELECT COUNT(*) AS total, COALESCE(SUM(amount_cents), 0) AS amount FROM {TABLE} "
        "WHERE status = :status AND substr(created_at, 1, 10) = :day",
        {"status": STATUS_PAID, "day": today},
        engine=engine,
    )
    return {
        "today_count": int((row or {}).get("total") or 0),
        "today_cents": int((row or {}).get("amount") or 0),
    }


def get_order(order_id: str, engine: Any = None) -> Dict[str, Any]:
    row = billing_store.fetch_one(f"SELECT * FROM {TABLE} WHERE id = :id", {"id": str(order_id)}, engine=engine)
    if row is None:
        raise NotFound("订单不存在")
    emails = billing_store.user_emails([row.get("user_id")], engine=engine)
    plans = subscription_store.plan_map([row.get("plan_id")], engine=engine)
    return decorate(row, emails.get(str(row.get("user_id")), ""), plans.get(str(row.get("plan_id"))))


def refund(order_id: str, reason: Any, engine: Any = None) -> Dict[str, Any]:
    """退款：只对已支付订单生效；订阅撤销与订单状态写在同一个事务里。"""
    text_reason = str(reason or "").strip()
    if not text_reason:
        raise InvalidPayload(REASON_REQUIRED)
    row = billing_store.fetch_one(f"SELECT * FROM {TABLE} WHERE id = :id", {"id": str(order_id)}, engine=engine)
    if row is None:
        raise NotFound("订单不存在")
    status = str(row.get("status") or "")
    if status == STATUS_REFUNDED:
        raise InvalidPayload(ALREADY_REFUNDED)
    if status != STATUS_PAID:
        raise InvalidPayload(NOT_PAID)

    now_iso = fusion_db.now_iso()
    target = billing_store.ensure(engine)
    with target.begin() as conn:
        conn.execute(
            text(f"UPDATE {TABLE} SET status = :status, refunded_at = :refunded_at WHERE id = :id"),
            {"status": STATUS_REFUNDED, "refunded_at": now_iso, "id": str(row["id"])},
        )
        revoked = {"revoked": [], "watches_disabled": 0}
        plan_id = str(row.get("plan_id") or "")
        if plan_id:
            revoked = subscription_store.revoke_for_plan(
                str(row.get("user_id") or ""), plan_id, text_reason, connection=conn
            )
        commission = commission_store.revoke_for_order(str(row["id"]), connection=conn)

    item = get_order(order_id, engine=engine)
    item.update(
        {
            "reason": text_reason,
            "revoked_subscriptions": revoked["revoked"],
            "watches_disabled": revoked["watches_disabled"],
            "commission_revoked": bool(commission.get("revoked")),
            "commission_record_id": commission.get("record_id"),
            "commission_clawback_cents": int(commission.get("clawback_cents") or 0),
            "commission_ledger_id": commission.get("ledger_id"),
        }
    )
    return item


def _payload_text(value: Any) -> Optional[str]:
    """回执原文落库：字符串原样存，结构化数据按稳定键序转 JSON，便于对账查询。"""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _failure_payload(
    raw_payload: Any,
    *,
    order_id: str,
    reason: str,
    detail: str,
    missing_fields: Optional[list] = None,
) -> str:
    """失败现场落 ``raw_payload``：保留渠道回执，并写清订单号、原因与缺失字段。"""
    body: Dict[str, Any] = {
        "order_id": order_id,
        "error": {"reason": reason, "detail": detail},
        "receipt": raw_payload,
    }
    if missing_fields:
        body["error"]["missing_fields"] = list(missing_fields)
    return _payload_text(body) or ""


def _mark_needs_review(order_id: str, *, payload: str, engine: Any = None) -> int:
    """待支付订单置为待人工处理；返回真正被推进的行数。"""
    target = billing_store.ensure(engine)
    with target.begin() as conn:
        return int(
            conn.execute(
                text(
                    f"UPDATE {TABLE} SET status = :status, raw_payload = :payload "
                    "WHERE id = :id AND status = :pending"
                ),
                {
                    "status": STATUS_NEEDS_REVIEW,
                    "payload": payload,
                    "id": order_id,
                    "pending": STATUS_PENDING,
                },
            ).rowcount
            or 0
        )


def _revert_pending(order_id: str, *, payload: str, engine: Any = None) -> bool:
    """把本次刚置 paid 的订单回退为 pending；回退失败只留痕，不掩盖原始异常。"""
    target = billing_store.ensure(engine)
    try:
        with target.begin() as conn:
            changed = int(
                conn.execute(
                    text(
                        f"UPDATE {TABLE} SET status = :pending, paid_at = NULL, raw_payload = :payload "
                        "WHERE id = :id AND status = :paid"
                    ),
                    {
                        "pending": STATUS_PENDING,
                        "paid": STATUS_PAID,
                        "payload": payload,
                        "id": order_id,
                    },
                ).rowcount
                or 0
            )
        return changed == 1
    except Exception:  # noqa: BLE001 - 回退失败要保留原始开通异常，同时留下可核对日志
        logger.exception("支付订单回退待支付失败，需人工核对：order_id=%s", order_id)
        return False


def expires_at_for(created_at: str) -> str:
    """下单时刻 + ``ORDER_TTL_MINUTES``：写入 ``payment_order.expires_at`` 的唯一算法。

    固定 6 位微秒（``timespec="microseconds"``）：SQL 里按这一列做范围取候选时，
    等宽 ISO 串的字典序才与时间顺序一致。
    """
    return (
        subscription_store.parse_stamp(created_at) + timedelta(minutes=ORDER_TTL_MINUTES)
    ).isoformat(timespec="microseconds")


def _expires_at(row: Mapping[str, Any]) -> Optional[datetime]:
    """行上的 ``expires_at`` 解析成时间；空值或格式坏了返回 ``None``。"""
    raw = str(row.get("expires_at") or "").strip()
    if not raw:
        return None
    try:
        return subscription_store.parse_stamp(raw)
    except InvalidPayload:
        return None


def _deadline_passed(row: Mapping[str, Any], now: datetime) -> bool:
    """``expires_at`` 是否已过当前时刻；读不到或格式坏了按已过期处理（钱的方向不赌）。"""
    deadline = _expires_at(row)
    return True if deadline is None else deadline < now


def _close_one(order_id: str, engine: Any = None) -> bool:
    """条件关单：只有仍是待支付的这一条会被改成过期，返回是否真的推进了一行。"""
    target = billing_store.ensure(engine)
    with target.begin() as conn:
        changed = int(
            conn.execute(
                text(
                    f"UPDATE {TABLE} SET status = :expired "
                    "WHERE id = :id AND status = :pending"
                ),
                {
                    "expired": STATUS_EXPIRED,
                    "id": order_id,
                    "pending": STATUS_PENDING,
                },
            ).rowcount
            or 0
        )
    return changed == 1


def close_expired(*, now: Optional[str] = None, engine: Any = None) -> Dict[str, int]:
    """把 ``expires_at`` 已过的待支付订单置为过期，返回本轮扫描/关单/跳过计数。

    先用 ``(status, expires_at)`` 索引取「到期时刻早于 now + 1 分钟」的候选，再逐条按
    解析后的时间确认是否真的过期：SQL 范围只负责把候选压小，最终判定不依赖 ISO 串
    字典序。1 分钟余量保证微秒位数或同秒边界不会漏掉刚过期的行。

    确认过期后逐条走 ``_close_one`` 的条件更新：扫描与更新之间用户刚好支付成功的那一条
    ``rowcount = 0``，按「已被支付走掉」跳过，不当成错误。``expires_at`` 坏值的行不关单，
    逐条告警留给人工核对。第二次连跑挑不出任何行，不产生变更也不报错。
    """
    moment = subscription_store.parse_stamp(now) if now else datetime.now(timezone.utc)
    cutoff = (moment + timedelta(minutes=1)).astimezone(timezone.utc).isoformat(
        timespec="microseconds"
    )
    rows = billing_store.fetch_all(
        f"SELECT id, expires_at FROM {TABLE} WHERE status = :pending AND expires_at < :cutoff "
        "ORDER BY expires_at, id",
        {"pending": STATUS_PENDING, "cutoff": cutoff},
        engine=engine,
    )
    closed = 0
    skipped = 0
    due = 0
    for row in rows:
        deadline = _expires_at(row)
        if deadline is None:
            logger.warning(
                "待支付订单 expires_at 不可解析，跳过关单：order_id=%s expires_at=%r",
                row.get("id"),
                row.get("expires_at"),
            )
            continue
        if deadline >= moment:
            continue
        due += 1
        if _close_one(str(row["id"]), engine=engine):
            closed += 1
        else:
            skipped += 1
    if due:
        logger.info(
            "待支付订单超时关单：扫描 %s 条，关单 %s 条，跳过 %s 条",
            due,
            closed,
            skipped,
        )
    return {"scanned": due, "closed": closed, "skipped": skipped}


def mark_paid(
    trade_id: str,
    *,
    channel_txn_id: Any = None,
    raw_payload: Any = None,
    amount_cents: Any = None,
    currency: Any = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """渠道回执：把待支付订单置为已支付并开通订阅；已支付则幂等返回同一结果。

    置 paid 用 ``WHERE status = 'pending'`` 的条件更新并看 ``rowcount``：并发或重投的
    第二个回调拿到 0 行，按幂等返回，不再开通第二次。回调带金额时先与订单金额、币种
    比对，不一致直接拒绝，订单保持 pending。

    订单已过期时不置 paid：状态已是 ``expired`` 直接拒绝；状态仍是 pending 但
    ``expires_at`` 已过（关单任务还没跑到）时，先按同一条件落到过期再拒绝。

    开通订阅失败时订单回退为 pending，错误写进 ``raw_payload``；下一次回调会重新尝试
    开通，不会因为「已付款」幂等短路而永久缺权益。

    开通成功后即时记入一笔待解冻佣金（有推广人时）；同一订单的重复记入由
    ``uk_comm_order`` 唯一约束兜底。记入失败只留日志，不回滚已开通的权益，
    漏记的订单由调度侧的 ``accrue_pending`` 补齐。
    """
    row = billing_store.fetch_one(
        f"SELECT * FROM {TABLE} WHERE trade_id = :trade_id", {"trade_id": str(trade_id)}, engine=engine
    )
    if row is None:
        raise NotFound("订单不存在")
    order_id = str(row["id"])

    if amount_cents is not None:
        try:
            received_cents = int(amount_cents)
        except (TypeError, ValueError) as exc:
            raise InvalidPayload(AMOUNT_INVALID) from exc
        expected_cents = int(row.get("amount_cents") or 0)
        if received_cents != expected_cents:
            logger.warning(
                "支付回调金额与订单不一致，拒绝置 paid：order_id=%s trade_id=%s expected_cents=%s received_cents=%s",
                order_id,
                trade_id,
                expected_cents,
                received_cents,
            )
            raise InvalidPayload(f"{AMOUNT_MISMATCH}：订单 {expected_cents} 分，回调 {received_cents} 分")
    if currency is not None and str(currency).strip():
        received_currency = str(currency).strip().upper()
        order_currency = str(row.get("currency") or "CNY").strip().upper()
        if received_currency != order_currency:
            logger.warning(
                "支付回调币种与订单不一致，拒绝置 paid：order_id=%s trade_id=%s expected=%s received=%s",
                order_id,
                trade_id,
                order_currency,
                received_currency,
            )
            raise InvalidPayload(f"{CURRENCY_MISMATCH}：订单 {order_currency}，回调 {received_currency}")

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    status = str(row.get("status") or "")
    if status == STATUS_PAID:
        item = get_order(order_id, engine=engine)
        item["idempotent"] = True
        return item
    if status == STATUS_EXPIRED or (status == STATUS_PENDING and _deadline_passed(row, now)):
        if status == STATUS_PENDING:
            # 关单任务还没跑到就来了支付回调：先把这一条按同一条件落到过期再拒绝。
            # 条件更新没推进（rowcount=0）说明另一个回调刚把它置 paid：按幂等返回同一
            # 结果，不把已支付订单误报成过期；其余状态（含已被关单任务置过期）继续拒绝。
            if not _close_one(order_id, engine=engine):
                current = billing_store.fetch_one(
                    f"SELECT * FROM {TABLE} WHERE id = :id", {"id": order_id}, engine=engine
                )
                if current is not None and str(current.get("status") or "") == STATUS_PAID:
                    item = get_order(order_id, engine=engine)
                    item["idempotent"] = True
                    return item
        logger.warning(
            "支付回调到达时订单已过期，拒绝置 paid：order_id=%s trade_id=%s expires_at=%s",
            order_id,
            trade_id,
            row.get("expires_at"),
        )
        raise InvalidPayload(ORDER_EXPIRED)
    if status != STATUS_PENDING:
        raise InvalidPayload(NOT_PAYABLE)

    plan_id = str(row.get("plan_id") or "")
    email = billing_store.user_emails([row.get("user_id")], engine=engine).get(str(row.get("user_id") or ""))
    missing = [name for name, value in (("email", email), ("plan_id", plan_id)) if not value]
    if missing:
        detail = f"{MISSING_ORDER_FIELDS}：order_id={order_id}，缺失字段={','.join(missing)}"
        payload = _failure_payload(
            raw_payload,
            order_id=order_id,
            reason="missing_order_fields",
            detail=detail,
            missing_fields=missing,
        )
        _mark_needs_review(order_id, payload=payload, engine=engine)
        logger.error("支付回调缺少开通字段，订单置待人工处理：%s", detail)
        raise InvalidPayload(detail)

    target = billing_store.ensure(engine)
    with target.begin() as conn:
        changed = int(
            conn.execute(
                text(
                    f"UPDATE {TABLE} SET status = :status, paid_at = :paid_at, "
                    "channel_txn_id = :channel_txn_id, raw_payload = :raw_payload "
                    "WHERE id = :id AND status = :pending"
                ),
                {
                    "status": STATUS_PAID,
                    "paid_at": now_iso,
                    "channel_txn_id": None if channel_txn_id is None else str(channel_txn_id),
                    "raw_payload": _payload_text(raw_payload),
                    "id": order_id,
                    "pending": STATUS_PENDING,
                },
            ).rowcount
            or 0
        )
    if changed == 0:
        current = billing_store.fetch_one(
            f"SELECT * FROM {TABLE} WHERE id = :id", {"id": order_id}, engine=engine
        )
        if current is not None and str(current.get("status") or "") == STATUS_PAID:
            item = get_order(order_id, engine=engine)
            item["idempotent"] = True
            return item
        if current is not None and str(current.get("status") or "") == STATUS_EXPIRED:
            raise InvalidPayload(ORDER_EXPIRED)
        raise InvalidPayload(NOT_PAYABLE)
    if changed != 1:
        raise RuntimeError(f"支付订单状态更新影响了 {changed} 行，拒绝继续：order_id={order_id}")

    try:
        subscription = subscription_store.activate_paid(email=email, plan_id=plan_id, engine=engine)
    except Exception as exc:
        payload = _failure_payload(
            raw_payload,
            order_id=order_id,
            reason="activation_failed",
            detail=f"{type(exc).__name__}: {exc}",
        )
        reverted = _revert_pending(order_id, payload=payload, engine=engine)
        logger.exception(
            "订阅开通失败，订单%s：order_id=%s trade_id=%s 原因=%s",
            "已回退为待支付" if reverted else "回退失败，需人工核对",
            order_id,
            trade_id,
            exc,
        )
        raise

    try:
        commission_store.accrue_paid_order(order_id, engine=engine)
    except Exception:  # noqa: BLE001 - 权益已开通，佣金记入失败不回滚支付；调度侧 accrue_pending 会补齐
        logger.exception("支付成功但佣金记入失败，等调度补齐：order_id=%s trade_id=%s", order_id, trade_id)

    item = get_order(order_id, engine=engine)
    item["idempotent"] = False
    item["subscription_id"] = (subscription or {}).get("id")
    return item


def new_trade_id(channel_code: str) -> str:
    """订单号：PAY-{渠道}-{yyyyMMddHHmmss}-{6 位随机}。"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    return f"PAY-{str(channel_code or 'MANUAL').upper()}-{stamp}-{uuid4().hex[:6].upper()}"


__all__ = [
    "ALREADY_REFUNDED",
    "AMOUNT_INVALID",
    "AMOUNT_MISMATCH",
    "CURRENCY_MISMATCH",
    "MISSING_ORDER_FIELDS",
    "NOT_PAID",
    "NOT_PAYABLE",
    "ORDER_EXPIRED",
    "ORDER_TTL_MINUTES",
    "REASON_REQUIRED",
    "STATUSES",
    "STATUS_EXPIRED",
    "STATUS_FAILED",
    "STATUS_LABELS",
    "STATUS_NEEDS_REVIEW",
    "STATUS_PAID",
    "STATUS_PENDING",
    "STATUS_REFUNDED",
    "TABLE",
    "UNKNOWN_STATUS",
    "close_expired",
    "decorate",
    "expires_at_for",
    "get_order",
    "list_orders",
    "mark_paid",
    "new_trade_id",
    "summary",
    "refund",
]
