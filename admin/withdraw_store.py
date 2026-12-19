"""提现申请：列表与详情、一级审批、大额复审、驳回解冻、凭证与打款。

状态机只认 ``wallet_store.TRANSITIONS`` 里的边，其余跳转一律拒绝；
冻结、解冻、打款都在同一个事务里改钱包并补流水，驳回后可用余额原样回到用户账上。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import text

from admin import billing_store, filters as filters_kit, store, wallet_store
from admin.billing_store import InvalidPayload, NotFound

logger = logging.getLogger(__name__)

TABLE = wallet_store.TABLE_WITHDRAW

LEVEL_SINGLE = "single"
LEVEL_TWO_GRADE = "two_grade"
LEVEL_LABELS = {LEVEL_SINGLE: "单级", LEVEL_TWO_GRADE: "两级"}

STEP_APPLY = "提交申请"
STEP_APPROVE = "一级审批"
STEP_LARGE_REVIEW = "大额复审"
STEP_REJECT = "驳回"
STEP_PAY = "打款"

AUDIT_PREFIX = "admin.withdrawals."
STEP_BY_ACTION = {
    f"{AUDIT_PREFIX}approve": STEP_APPROVE,
    f"{AUDIT_PREFIX}large_review": STEP_LARGE_REVIEW,
    f"{AUDIT_PREFIX}reject": STEP_REJECT,
    f"{AUDIT_PREFIX}paid": STEP_PAY,
}

ALREADY_CLOSED = "提现单已打款或已驳回，不能再操作"
CONCURRENT_ADVANCE = "提现单已被其他操作推进，请刷新后重试"
VOUCHER_NEEDED_FIRST = "请先上传打款凭证再标记打款"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_request_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    return f"WDR-{stamp}-{uuid.uuid4().hex[:6].upper()}"


def amount_level(amount_cents: int, threshold: int) -> str:
    return LEVEL_TWO_GRADE if int(amount_cents) >= int(threshold) else LEVEL_SINGLE


def realname_map(user_ids: Sequence[str], engine: Any = None) -> Dict[str, str]:
    """实名状态取实名表；实名表还没建时统一按「未提交」展示。"""
    identifiers = [str(item) for item in user_ids if item]
    if not identifiers:
        return {}
    with wallet_store.ensure(engine).begin() as conn:
        if not wallet_store.table_exists(conn, wallet_store.TABLE_REALNAME):
            return {}
        placeholders = ", ".join(f":id_{index}" for index in range(len(identifiers)))
        rows = conn.execute(
            text(
                f"SELECT user_id, status FROM {wallet_store.TABLE_REALNAME} "
                f"WHERE user_id IN ({placeholders})"
            ),
            {f"id_{index}": value for index, value in enumerate(identifiers)},
        ).fetchall()
    return {str(row[0]): str(row[1] or "") for row in rows}


def audit_stamps(request_ids: Sequence[str], engine: Any = None) -> Dict[Tuple[str, str], str]:
    """审批链的时间取审计留痕：库里的提现行只记了一级审批时间。"""
    identifiers = [str(item) for item in request_ids if item]
    if not identifiers:
        return {}
    placeholders = ", ".join(f":id_{index}" for index in range(len(identifiers)))
    rows = store.fetch_all(
        f"SELECT target, action, created_at FROM {store.AUDIT_TABLE} "
        f"WHERE target IN ({placeholders}) AND action LIKE :prefix ORDER BY id",
        {**{f"id_{index}": value for index, value in enumerate(identifiers)}, "prefix": f"{AUDIT_PREFIX}%"},
        engine=engine,
    )
    stamps: Dict[Tuple[str, str], str] = {}
    for row in rows:
        stamps.setdefault((str(row.get("target")), str(row.get("action"))), str(row.get("created_at") or ""))
    return stamps


def decoration(row: Mapping[str, Any], *, email: str, card: Mapping[str, Any], realname: str,
               threshold: int, stamps: Optional[Mapping[Tuple[str, str], str]] = None) -> Dict[str, Any]:
    item = dict(row)
    status = str(row.get("status") or "")
    amount = int(row.get("amount_cents") or 0)
    level = amount_level(amount, threshold)
    item["email"] = email
    item["amount_cents"] = amount
    item["amount_yuan"] = f"{amount / 100:.2f}"
    item["card_tail"] = card.get("card_tail")
    item["card_display"] = card.get("card_display")
    item["bank_name"] = card.get("bank_name")
    item["realname_status"] = realname_label(realname)
    item["approval_level"] = level
    item["approval_label"] = LEVEL_LABELS[level]
    item["status"] = status
    item["status_label"] = wallet_store.STATUS_LABELS.get(status, status)
    item["approval_chain"] = _chain(row, stamps or {})
    return item


def realname_label(raw: str) -> str:
    return wallet_store.REALNAME_LABELS.get(str(raw or ""), wallet_store.REALNAME_MISSING)


def _chain(row: Mapping[str, Any], stamps: Mapping[Tuple[str, str], str]) -> List[Dict[str, Any]]:
    request_id = str(row.get("id") or "")
    chain = [{"step": STEP_APPLY, "actor": str(row.get("user_id") or ""), "at": row.get("created_at"), "result": "已提交"}]
    if row.get("reviewer_id"):
        target = wallet_store.STATUS_LARGE_REVIEW if row.get("large_reviewer_id") else str(row.get("status") or "")
        chain.append(
            {
                "step": STEP_APPROVE,
                "actor": str(row.get("reviewer_id")),
                "at": row.get("reviewed_at") or stamps.get((request_id, f"{AUDIT_PREFIX}approve")),
                "result": "转大额复审" if row.get("large_reviewer_id") else wallet_store.STATUS_LABELS.get(target, target),
            }
        )
    if row.get("large_reviewer_id"):
        chain.append(
            {
                "step": STEP_LARGE_REVIEW,
                "actor": str(row.get("large_reviewer_id")),
                "at": stamps.get((request_id, f"{AUDIT_PREFIX}large_review")),
                "result": "已通过" if row.get("status") in (wallet_store.STATUS_APPROVED, wallet_store.STATUS_PAID) else "复审中",
            }
        )
    if row.get("reject_reason"):
        chain.append(
            {
                "step": STEP_REJECT,
                "actor": str(row.get("reviewer_id") or ""),
                "at": stamps.get((request_id, f"{AUDIT_PREFIX}reject")),
                "result": str(row.get("reject_reason")),
            }
        )
    if row.get("paid_at"):
        chain.append(
            {
                "step": STEP_PAY,
                "actor": "",
                "at": row.get("paid_at"),
                "result": "已打款",
            }
        )
    return chain


def _decorate_rows(rows: List[Dict[str, Any]], engine: Any = None) -> List[Dict[str, Any]]:
    threshold = wallet_store.threshold_cents(engine=engine)
    emails = billing_store.user_emails([row.get("user_id") for row in rows], engine=engine)
    names = realname_map([row.get("user_id") for row in rows], engine=engine)
    stamps = audit_stamps([row.get("id") for row in rows], engine=engine)
    cards: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        card_id = str(row.get("card_id") or "")
        if card_id and card_id not in cards:
            try:
                cards[card_id] = wallet_store.card(card_id, engine=engine)
            except NotFound:
                cards[card_id] = {}
    return [
        decoration(
            row,
            email=emails.get(str(row.get("user_id")), ""),
            card=cards.get(str(row.get("card_id")), {}),
            realname=names.get(str(row.get("user_id")), ""),
            threshold=threshold,
            stamps=stamps,
        )
        for row in rows
    ]


def _condition(filters: Mapping[str, Any]) -> Tuple[str, Dict[str, Any]]:
    clauses = ["1 = 1"]
    params: Dict[str, Any] = {}
    # 用户端「我的提现记录」只传自己的 user_id：精确等值过滤，不参与模糊匹���。
    owner = str(filters.get("user_id") or "").strip()
    if owner:
        clauses.append("user_id = :user_id")
        params["user_id"] = owner
    filters_kit.contains(clauses, params, "id", filters.get("keyword"))
    status = str(filters.get("status") or "").strip()
    if status:
        if status not in wallet_store.STATUSES:
            raise InvalidPayload(wallet_store.UNKNOWN_STATUS)
        clauses.append("status = :status")
        params["status"] = status
    for key, operator in (("amount_min", ">="), ("amount_max", "<=")):
        raw = str(filters.get(key) or "").strip()
        if not raw:
            continue
        try:
            params[key] = int(round(float(raw) * 100))
        except ValueError as exc:
            raise InvalidPayload("金额区间请按元填写数字") from exc
        clauses.append(f"amount_cents {operator} :{key}")
    filters_kit.between(clauses, params, "created_at", filters, "created_from", "created_to")
    return " AND ".join(clauses), params


def list_requests(filters: Mapping[str, Any], page: Any, page_size: Any, engine: Any = None) -> Dict[str, Any]:
    condition, params = _condition(filters)
    result = wallet_store.paged(
        table=TABLE, condition=condition, params=params,
        order_by="created_at DESC, id DESC", page=page, page_size=page_size, engine=engine,
    )
    result["items"] = _decorate_rows(result["items"], engine=engine)
    result["summary"] = summary(engine=engine)
    return result


def summary(engine: Any = None) -> Dict[str, int]:
    rows = wallet_store.fetch_all(
        f"SELECT status, COUNT(*) AS hits FROM {TABLE} GROUP BY status", {}, engine=engine
    )
    counts = {str(row.get("status")): int(row.get("hits") or 0) for row in rows}
    pending = sum(counts.get(key, 0) for key in (wallet_store.STATUS_PENDING, wallet_store.STATUS_REVIEWING))
    return {
        "pending_count": pending,
        "large_review_count": counts.get(wallet_store.STATUS_LARGE_REVIEW, 0),
        "paid_count": counts.get(wallet_store.STATUS_PAID, 0),
        "total": sum(counts.values()),
    }


def raw(request_id: str, engine: Any = None) -> Dict[str, Any]:
    row = wallet_store.fetch_one(f"SELECT * FROM {TABLE} WHERE id = :id", {"id": str(request_id)}, engine=engine)
    if row is None:
        raise NotFound("提现单不存在")
    return row


def get_request(request_id: str, engine: Any = None) -> Dict[str, Any]:
    row = raw(request_id, engine=engine)
    return _decorate_rows([row], engine=engine)[0]


def _notify_submitted(item: Mapping[str, Any], engine: Any = None) -> None:
    """新提现单落库后触发一次运营告警；告警失败不影响已受理的提现。"""
    try:
        from api.fusion import operator_alerts

        operator_alerts.trigger_withdraw_pending(
            request_id=str(item.get("id") or ""),
            user_id=str(item.get("user_id") or ""),
            amount_cents=int(item.get("amount_cents") or 0),
            applicant=str(item.get("email") or item.get("user_id") or ""),
            engine=engine,
        )
    except Exception:  # noqa: BLE001 - 受理成功优先，告警失败只留日志
        logger.warning("提现待审批运营告警触发失败", exc_info=True)


def create_request(*, user_id: str, amount_cents: Any, card_id: str, engine: Any = None) -> Dict[str, Any]:
    """受理提现：先把金额从可用余额挪到冻结，再落一条待审批单。"""
    amount = wallet_store.cents(amount_cents)
    found = wallet_store.card(card_id, engine=engine)
    if found["user_id"] != str(user_id):
        raise InvalidPayload(wallet_store.NO_CARD)
    request_id = new_request_id()
    stamp = now()
    with wallet_store.ensure(engine).begin() as conn:
        wallet_store.freeze_for_withdraw(
            conn, user_id=str(user_id), amount_cents=amount, ref_id=request_id, stamp=stamp
        )
        conn.execute(
            text(
                f"INSERT INTO {TABLE} (id, user_id, amount_cents, card_id, status, reviewer_id, large_reviewer_id, "
                "reject_reason, voucher_path, created_at, reviewed_at, paid_at) "
                "VALUES (:id, :user_id, :amount, :card_id, :status, NULL, NULL, NULL, NULL, :created_at, NULL, NULL)"
            ),
            {
                "id": request_id,
                "user_id": str(user_id),
                "amount": amount,
                "card_id": str(card_id),
                "status": wallet_store.STATUS_PENDING,
                "created_at": stamp,
            },
        )
    item = get_request(request_id, engine=engine)
    _notify_submitted(item, engine=engine)
    return item


def _assert_open(row: Mapping[str, Any]) -> None:
    if str(row.get("status")) in (wallet_store.STATUS_PAID, wallet_store.STATUS_REJECTED):
        raise InvalidPayload(ALREADY_CLOSED)


def _assert_edge(current: str, target: str) -> None:
    if (current, target) not in wallet_store.TRANSITIONS:
        raise InvalidPayload(f"{wallet_store.ILLEGAL_TRANSITION}：{current} → {target}")


def _apply(conn: Any, row: Mapping[str, Any], target: str, *, expected: str, stamp: str,
           reviewer_id: Optional[str] = None, large_reviewer_id: Optional[str] = None,
           reviewed_at: Optional[str] = None, paid_at: Optional[str] = None,
           reject_reason: Optional[str] = None, reviewer_write_once: bool = False,
           large_reviewer_write_once: bool = False) -> None:
    """按「当前状态仍是 ``expected``」做条件更新，``rowcount`` 不是 1 就整笔拒绝。

    ``expected`` 是调用方读到的当前状态：另一条事务先把单子推进过，这条 UPDATE 就匹配
    不到行，按 :data:`CONCURRENT_ADVANCE` 拒绝，不会把后到的状态静默覆盖上去。
    审批人用 ``reviewer_write_once`` / ``large_reviewer_write_once`` 把「同一单这一级只有
    一个审批人」写进 WHERE：该列已有值就不再写，第二个审批人拿到 0 行。
    """
    assignments = ["status = :status"]
    params: Dict[str, Any] = {"status": target, "id": str(row["id"]), "expected": expected}
    for column, value in (
        ("reviewer_id", reviewer_id),
        ("large_reviewer_id", large_reviewer_id),
        ("reviewed_at", reviewed_at),
        ("paid_at", paid_at),
        ("reject_reason", reject_reason),
    ):
        if value is None:
            continue
        assignments.append(f"{column} = :{column}")
        params[column] = value
    conditions = ["id = :id", "status = :expected"]
    if reviewer_write_once:
        conditions.append("reviewer_id IS NULL")
    if large_reviewer_write_once:
        conditions.append("large_reviewer_id IS NULL")
    result = conn.execute(
        text(f"UPDATE {TABLE} SET {', '.join(assignments)} WHERE {' AND '.join(conditions)}"), params
    )
    updated = result.rowcount
    if updated is None or updated < 0:
        raise RuntimeError(f"提现状态更新未返回有效 rowcount：{row['id']}")
    if updated != 1:
        raise InvalidPayload(CONCURRENT_ADVANCE)


def advance(request_id: str, target: str, *, actor: str, rejection_reason: Optional[str] = None,
            engine: Any = None) -> Dict[str, Any]:
    """按目标状态推进一张提现单；调用方负责给出目标状态与操作人。"""
    row = raw(request_id, engine=engine)
    _assert_open(row)
    current = str(row.get("status") or "")
    _assert_edge(current, target)
    stamp = now()
    amount = int(row.get("amount_cents") or 0)
    with wallet_store.ensure(engine).begin() as conn:
        if target == wallet_store.STATUS_APPROVED:
            _apply(conn, row, target, expected=current, stamp=stamp, reviewer_id=actor,
                   reviewed_at=stamp, reviewer_write_once=True)
        elif target == wallet_store.STATUS_LARGE_REVIEW:
            _apply(conn, row, target, expected=current, stamp=stamp,
                   reviewer_id=actor or row.get("reviewer_id"), reviewed_at=stamp,
                   reviewer_write_once=True)
        elif target == wallet_store.STATUS_REVIEWING:
            _apply(conn, row, target, expected=current, stamp=stamp)
        elif target == wallet_store.STATUS_PAID:
            _apply(conn, row, target, expected=current, stamp=stamp, paid_at=stamp)
            moved = wallet_store.bump(conn, str(row["user_id"]), frozen_delta=-amount, stamp=stamp)
            wallet_store.write_ledger(
                conn, user_id=str(row["user_id"]), kind=wallet_store.KIND_PAID, amount_cents=0,
                balance_after=int(moved["balance_cents"]),
                ref_id=str(row["id"]), remark="冻结款已打款", stamp=stamp,
            )
    return get_request(request_id, engine=engine)


def approve(request_id: str, *, actor: str, engine: Any = None) -> Dict[str, Any]:
    """一级审批：金额达到大额阈值就转复审，否则直接通过。"""
    row = raw(request_id, engine=engine)
    _assert_open(row)
    threshold = wallet_store.threshold_cents(engine=engine)
    target = (
        wallet_store.STATUS_LARGE_REVIEW
        if amount_level(int(row.get("amount_cents") or 0), threshold) == LEVEL_TWO_GRADE
        else wallet_store.STATUS_APPROVED
    )
    return advance(request_id, target, actor=actor, engine=engine)


def large_review(request_id: str, *, actor: str, engine: Any = None) -> Dict[str, Any]:
    """超管复审：复审人必须与一级审批人不同。"""
    row = raw(request_id, engine=engine)
    _assert_open(row)
    if str(row.get("status")) != wallet_store.STATUS_LARGE_REVIEW:
        raise InvalidPayload(f"{wallet_store.ILLEGAL_TRANSITION}：{row.get('status')} → {wallet_store.STATUS_APPROVED}")
    reviewer = str(row.get("reviewer_id") or "")
    if reviewer and reviewer.strip().lower() == str(actor or "").strip().lower():
        raise InvalidPayload(wallet_store.SAME_REVIEWER)
    stamp = now()
    with wallet_store.ensure(engine).begin() as conn:
        _apply(conn, row, wallet_store.STATUS_APPROVED, expected=str(row.get("status") or ""), stamp=stamp,
               large_reviewer_id=actor, reviewed_at=stamp, large_reviewer_write_once=True)
    return get_request(request_id, engine=engine)


def reject(request_id: str, reason: Any, *, actor: str, engine: Any = None) -> Dict[str, Any]:
    """驳回：解冻金额，可用余额回到驳回前的水平，钱包总额不变。"""
    text_reason = str(reason or "").strip()
    if not text_reason:
        raise InvalidPayload(wallet_store.REASON_REQUIRED)
    row = raw(request_id, engine=engine)
    _assert_open(row)
    if str(row.get("status")) not in wallet_store.OPEN_STATUSES:
        raise InvalidPayload(wallet_store.ILLEGAL_TRANSITION)
    amount = int(row.get("amount_cents") or 0)
    stamp = now()
    with wallet_store.ensure(engine).begin() as conn:
        _apply(conn, row, wallet_store.STATUS_REJECTED, expected=str(row.get("status") or ""), stamp=stamp,
               reject_reason=text_reason, reviewer_id=row.get("reviewer_id") or actor,
               reviewed_at=row.get("reviewed_at") or stamp)
        moved = wallet_store.bump(conn, str(row["user_id"]), balance_delta=amount, frozen_delta=-amount,
                                  stamp=stamp)
        wallet_store.write_ledger(
            conn, user_id=str(row["user_id"]), kind=wallet_store.KIND_REFUND, amount_cents=amount,
            balance_after=int(moved["balance_cents"]),
            ref_id=str(row["id"]), remark=f"提现驳回解冻：{text_reason}", stamp=stamp,
        )
    return get_request(request_id, engine=engine)


def attach_voucher(request_id: str, voucher_path: Any, engine: Any = None) -> Dict[str, Any]:
    """登记打款凭证：只对已通过或已打款的单生效。"""
    path = str(voucher_path or "").strip()
    if not path:
        raise InvalidPayload(wallet_store.VOUCHER_REQUIRED)
    row = raw(request_id, engine=engine)
    if str(row.get("status")) not in (wallet_store.STATUS_APPROVED, wallet_store.STATUS_PAID):
        raise InvalidPayload("提现单通过审批后才能登记打款凭证")
    wallet_store.execute(
        f"UPDATE {TABLE} SET voucher_path = :path WHERE id = :id", {"path": path, "id": str(row["id"])}, engine=engine
    )
    return get_request(request_id, engine=engine)


def _notify_paid(item: Mapping[str, Any]) -> None:
    """打款到账通知：一个后台线程发一条，不阻塞打款请求。

    ``approve()`` / ``large_review()`` 不调这里：审批通过还不到账，避免重复打扰。
    """
    user_id = str(item.get("user_id") or "")
    if not user_id:
        return
    amount = int(item.get("amount_cents") or 0)

    def _run() -> None:
        from api.fusion.notifications import send_user_message

        try:
            asyncio.run(
                send_user_message(
                    user_id,
                    "提现已打款到账",
                    f"你的提现申请 {item.get('id')}（{amount // 100}.{amount % 100:02d} 元）已打款到账。",
                    "withdraw_paid",
                )
            )
        except Exception as exc:  # noqa: BLE001 - 通知失败不影响已完成的打款
            logger.warning("提现到账用户通知发送失败：%s: %s", type(exc).__name__, exc)

    try:
        threading.Thread(target=_run, daemon=True, name="user-notice-withdraw").start()
    except Exception as exc:  # noqa: BLE001 - 钱已打款，通知线程起不来不能反向报错
        logger.warning("提现到账用户通知线程启动失败：%s: %s", type(exc).__name__, exc)


def mark_paid(request_id: str, *, actor: str, engine: Any = None) -> Dict[str, Any]:
    """打款：已通过且有凭证的单才能标记，标记后冻结金额从账户里清掉。"""
    row = raw(request_id, engine=engine)
    _assert_open(row)
    if not str(row.get("voucher_path") or "").strip():
        raise InvalidPayload(VOUCHER_NEEDED_FIRST)
    before = str(row.get("status") or "")
    paid = advance(request_id, wallet_store.STATUS_PAID, actor=actor, engine=engine)
    if before != wallet_store.STATUS_PAID and str(paid.get("status")) == wallet_store.STATUS_PAID:
        _notify_paid(paid)
    return paid


def begin_review(request_id: str, *, actor: str, engine: Any = None) -> Dict[str, Any]:
    """把待审批单推进到审批中；审批动作本身可以跳过这一步。"""
    return advance(request_id, wallet_store.STATUS_REVIEWING, actor=actor, engine=engine)


__all__ = [
    "CONCURRENT_ADVANCE",
    "LEVEL_LABELS",
    "LEVEL_SINGLE",
    "LEVEL_TWO_GRADE",
    "TABLE",
    "advance",
    "amount_level",
    "approve",
    "attach_voucher",
    "audit_stamps",
    "begin_review",
    "create_request",
    "decoration",
    "get_request",
    "large_review",
    "list_requests",
    "mark_paid",
    "new_request_id",
    "now",
    "raw",
    "realname_map",
    "reject",
    "summary",
]