"""邀请关系：绑定、首付转正与按推广人检索。

一个被推广人只能绑定一个推广人，重复绑定由唯一索引拦住；
首付时间落库的那一刻起，这条关系才算有效推广并计入佣金档位人数。
"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from admin import billing_store, filters as filters_kit, wallet_store
from admin.billing_store import InvalidPayload, NotFound

TABLE = wallet_store.TABLE_INVITES
TABLE_SUBSCRIPTIONS = billing_store.TABLE_SUBSCRIPTIONS

STATE_EFFECTIVE = "effective"
STATE_TRIAL = "trial"
STATE_UNPAID = "unpaid"
STATE_LABELS = {STATE_EFFECTIVE: "有效推广", STATE_TRIAL: "试用中", STATE_UNPAID: "未付费"}

ALREADY_BOUND = "该用户已经绑定过推广人"
SELF_BIND = "不能把自己绑成自己的被推广人"
REASON_FORBIDDEN = "绑定关系一经确认不可解绑"
INVITE_CODE_MISSING_USER = "缺少用户标识，无法生成邀请码"
INVITE_CODE_CONFLICT = "邀请码生成失败：重试 %d 次后仍唯一冲突，请稍后重试"

#: 邀请码长度、字母表与生成重试次数：8 位随机的「大写字母 + 数字」，
#: 首次之外遇唯一冲突最多再生成 3 次；长期有效，不随用户或时间派生。
INVITE_CODE_LENGTH = 8
INVITE_CODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
INVITE_CODE_RETRIES = 3


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def generate_invite_code() -> str:
    """生成一个 8 位随机邀请码；唯一性由调用方预查 + 库索引兜底。"""
    return "".join(secrets.choice(INVITE_CODE_ALPHABET) for _ in range(INVITE_CODE_LENGTH))


def _code_taken(code: str, engine: Any = None) -> bool:
    row = wallet_store.fetch_one(
        f"SELECT 1 AS hit FROM {wallet_store.TABLE_USERS} WHERE invite_code = :code",
        {"code": code},
        engine=engine,
    )
    return row is not None


def resolve_inviter(code: Any, engine: Any = None) -> Optional[str]:
    """邀请码归谁：空白 / 码不存在 / 归属用户停用或已删除一律返回 ``None``。

    与 LoveMeet ``resolveInviter`` 同口径，只做判定，不写任何关系。
    """
    text = str(code or "").strip()
    if not text:
        return None
    row = wallet_store.fetch_one(
        f"SELECT id, is_active, is_deleted FROM {wallet_store.TABLE_USERS} WHERE invite_code = :code",
        {"code": text},
        engine=engine,
    )
    if row is None:
        return None
    if not int(row.get("is_active") or 0) or int(row.get("is_deleted") or 0):
        return None
    return str(row.get("id") or "") or None


def _stored_code(user_id: str, engine: Any = None) -> Optional[str]:
    """用户当前的邀请码；用户行不存在返回 ``None``，有行但没码返回空串。"""
    row = wallet_store.fetch_one(
        f"SELECT invite_code FROM {wallet_store.TABLE_USERS} WHERE id = :user_id",
        {"user_id": user_id},
        engine=engine,
    )
    return None if row is None else str(row.get("invite_code") or "").strip()


def ensure_code(user_id: str, engine: Any = None) -> Optional[str]:
    """取用户的邀请码；没有就随机生成一个写进 ``users.invite_code``。

    幂等：已有码原样返回，不重写、不换码。尚未有码的老用户与新建用户走同一条路径。
    生成前先查库避开已占用的码，唯一索引冲突时再随机重生成，首次之外最多重试
    :data:`INVITE_CODE_RETRIES` 次；仍然冲突就抛业务错误，不静默返回空码。
    用户行不存在时返回 ``None``（没有可写的位置，也不伪造未落库的码）。
    """
    identifier = str(user_id or "").strip()
    if not identifier:
        raise InvalidPayload(INVITE_CODE_MISSING_USER)
    existing = _stored_code(identifier, engine=engine)
    if existing is None:
        # 用户行不存在：没有可写的位置，返回 ``None`` 让调用方按「无邀请码」展示。
        return None
    if existing:
        return existing
    for _attempt in range(INVITE_CODE_RETRIES + 1):
        code = generate_invite_code()
        if _code_taken(code, engine=engine):
            continue
        try:
            changed = wallet_store.execute(
                f"UPDATE {wallet_store.TABLE_USERS} SET invite_code = :code "
                "WHERE id = :user_id AND (invite_code IS NULL OR invite_code = '')",
                {"code": code, "user_id": identifier},
                engine=engine,
            )
        except IntegrityError:
            continue
        if changed:
            return code
        # 更新没命中：并发调用已经写好时读回同一个码，用户行消失则按不存在处理。
        current = _stored_code(identifier, engine=engine)
        if current is None:
            return None
        if current:
            return current
    raise InvalidPayload(INVITE_CODE_CONFLICT % INVITE_CODE_RETRIES)


def bind(*, inviter_user_id: str, invitee_user_id: str, bound_at: Optional[str] = None,
         engine: Any = None) -> Dict[str, Any]:
    """建立一条绑定关系；同一个被推广人只能有一条。"""
    inviter = str(inviter_user_id or "").strip()
    invitee = str(invitee_user_id or "").strip()
    if not inviter or not invitee or inviter == invitee:
        raise InvalidPayload(SELF_BIND)
    stamp = bound_at or now()
    record_id = f"INV-{uuid.uuid4().hex[:12].upper()}"
    try:
        wallet_store.execute(
            f"INSERT INTO {TABLE} (id, inviter_user_id, invitee_user_id, bound_at, first_paid_at, is_effective, created_at) "
            "VALUES (:id, :inviter, :invitee, :bound_at, NULL, 0, :created_at)",
            {"id": record_id, "inviter": inviter, "invitee": invitee, "bound_at": stamp, "created_at": now()},
            engine=engine,
        )
    except IntegrityError as exc:
        raise InvalidPayload(ALREADY_BOUND) from exc
    return get_invite(record_id, engine=engine)


def mark_first_paid(invitee_user_id: str, paid_at: Any = None, engine: Any = None) -> Dict[str, Any]:
    """首次付费：把关系置为有效推广；已经有首付时间的保持不变。"""
    row = wallet_store.fetch_one(
        f"SELECT * FROM {TABLE} WHERE invitee_user_id = :user_id", {"user_id": str(invitee_user_id)}, engine=engine
    )
    if row is None:
        raise NotFound("该用户没有绑定推广人")
    if str(row.get("first_paid_at") or "").strip():
        return get_invite(str(row["id"]), engine=engine)
    stamp = str(paid_at or now())
    wallet_store.execute(
        f"UPDATE {TABLE} SET first_paid_at = :paid_at, is_effective = 1 WHERE id = :id",
        {"paid_at": stamp, "id": str(row["id"])},
        engine=engine,
    )
    return get_invite(str(row["id"]), engine=engine)


def trial_map(user_ids: Sequence[str], engine: Any = None) -> Dict[str, bool]:
    """被推广人是否还在试用：有生效中订阅即视为试用中。"""
    identifiers = [str(item) for item in user_ids if item]
    if not identifiers:
        return {}
    placeholders = ", ".join(f":id_{index}" for index in range(len(identifiers)))
    rows = wallet_store.fetch_all(
        f"SELECT user_id FROM {TABLE_SUBSCRIPTIONS} WHERE status = 'active' AND expires_at > :now "
        f"AND user_id IN ({placeholders})",
        {**{f"id_{index}": value for index, value in enumerate(identifiers)}, "now": now()},
        engine=engine,
    )
    active = {str(row.get("user_id")) for row in rows}
    return {user_id: user_id in active for user_id in identifiers}


def state_of(row: Mapping[str, Any], trial: bool) -> str:
    if int(row.get("is_effective") or 0) or str(row.get("first_paid_at") or "").strip():
        return STATE_EFFECTIVE
    return STATE_TRIAL if trial else STATE_UNPAID


def _decorate(rows: Sequence[Mapping[str, Any]], engine: Any = None) -> List[Dict[str, Any]]:
    emails = billing_store.user_emails(
        [row.get("inviter_user_id") for row in rows] + [row.get("invitee_user_id") for row in rows],
        engine=engine,
    )
    trials = trial_map([row.get("invitee_user_id") for row in rows], engine=engine)
    items: List[Dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        state = state_of(row, trials.get(str(row.get("invitee_user_id")), False))
        item["is_effective"] = 1 if state == STATE_EFFECTIVE else 0
        item["state"] = state
        item["state_label"] = STATE_LABELS[state]
        item["inviter_email"] = emails.get(str(row.get("inviter_user_id")), "")
        item["invitee_email"] = emails.get(str(row.get("invitee_user_id")), "")
        items.append(item)
    return items


def _condition(filters: Mapping[str, Any]) -> Tuple[str, Dict[str, Any]]:
    clauses = ["1 = 1"]
    params: Dict[str, Any] = {}
    filters_kit.by_user(clauses, params, "inviter_user_id", filters.get("inviter"))
    filters_kit.by_user(clauses, params, "invitee_user_id", filters.get("invitee_user_id"))
    filters_kit.between(clauses, params, "bound_at", filters, "bound_from", "bound_to")
    return " AND ".join(clauses), params


def list_invites(filters: Mapping[str, Any], page: Any, page_size: Any, engine: Any = None) -> Dict[str, Any]:
    condition, params = _condition(filters)
    result = wallet_store.paged(
        table=TABLE, condition=condition, params=params,
        order_by="bound_at DESC, id DESC", page=page, page_size=page_size, engine=engine,
    )
    result["items"] = _decorate(result["items"], engine=engine)
    result["summary"] = summary(engine=engine)
    return result


def summary(engine: Any = None) -> Dict[str, int]:
    rows = _decorate(wallet_store.fetch_all(f"SELECT * FROM {TABLE}", {}, engine=engine), engine=engine)
    counts = {STATE_EFFECTIVE: 0, STATE_TRIAL: 0, STATE_UNPAID: 0}
    for row in rows:
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    return {"effective": counts[STATE_EFFECTIVE], "trial": counts[STATE_TRIAL],
            "unpaid": counts[STATE_UNPAID], "total": len(rows)}


def get_invite(record_id: str, engine: Any = None) -> Dict[str, Any]:
    row = wallet_store.fetch_one(f"SELECT * FROM {TABLE} WHERE id = :id", {"id": str(record_id)}, engine=engine)
    if row is None:
        raise NotFound("邀请关系不存在")
    return _decorate([row], engine=engine)[0]


def find_by_invitee(invitee_user_id: str, engine: Any = None) -> Optional[Dict[str, Any]]:
    row = wallet_store.fetch_one(
        f"SELECT * FROM {TABLE} WHERE invitee_user_id = :user_id", {"user_id": str(invitee_user_id)}, engine=engine
    )
    return None if row is None else dict(row)


__all__ = [
    "ALREADY_BOUND",
    "INVITE_CODE_ALPHABET",
    "INVITE_CODE_CONFLICT",
    "INVITE_CODE_LENGTH",
    "INVITE_CODE_MISSING_USER",
    "INVITE_CODE_RETRIES",
    "REASON_FORBIDDEN",
    "SELF_BIND",
    "STATE_EFFECTIVE",
    "STATE_LABELS",
    "STATE_TRIAL",
    "STATE_UNPAID",
    "TABLE",
    "bind",
    "ensure_code",
    "generate_invite_code",
    "find_by_invitee",
    "get_invite",
    "list_invites",
    "mark_first_paid",
    "now",
    "resolve_inviter",
    "state_of",
    "summary",
    "trial_map",
]
