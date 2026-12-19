"""佣金规则与流水：分档比例、T+7 解冻、批量结算与退款撤销。

分档规则存 ``admin_config`` 的 ``commission.rules``（JSON），档位边界必须单调递增；
推广人的 ``locked_tier`` 只升不降。佣金金额按订单实付分乘以万分比取整，全程整数分。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from admin import billing_store, filters as filters_kit, invite_store, store, sysconfig, wallet_store
from admin.billing_store import InvalidPayload, NotFound
from fusion import db as fusion_db

logger = logging.getLogger(__name__)

TABLE = wallet_store.TABLE_COMMISSION
PROFILE_TABLE = wallet_store.TABLE_PROFILE
RULES_KEY = "commission.rules"

STATUS_PENDING = "pending"
STATUS_FROZEN = "frozen"
STATUS_SETTLED = "settled"
STATUS_REVOKED = "revoked"
STATUSES: Tuple[str, ...] = (STATUS_PENDING, STATUS_FROZEN, STATUS_SETTLED, STATUS_REVOKED)
STATUS_LABELS = {
    STATUS_PENDING: "待解冻",
    STATUS_FROZEN: "冻结中",
    STATUS_SETTLED: "已结算",
    STATUS_REVOKED: "已撤销",
}

DEFAULT_UNLOCK_DAYS = 7
DEFAULT_TIERS: Tuple[Dict[str, Any], ...] = (
    {"min_invitee": 0, "max_invitee": 0, "ratio_bp": 0},
    {"min_invitee": 1, "max_invitee": 9, "ratio_bp": 2000},
    {"min_invitee": 10, "max_invitee": 29, "ratio_bp": 3000},
    {"min_invitee": 30, "max_invitee": 49, "ratio_bp": 4000},
    {"min_invitee": 50, "max_invitee": None, "ratio_bp": 5000},
)

#: 兜底比例兜住的那一段人数：第 2 档（1–9 人）被删掉时，这段不再转手去拿最后一档的高比例。
FALLBACK_BAND: Tuple[int, int] = (1, 9)

RATIO_MAX_BP = 10000
BAD_TIERS = "分档规则不能为空"
BAD_BOUNDS = "档位边界必须单调递增且不重叠"
BAD_MAX = "人数上限不能小于人数下限"
BAD_OPEN_TAIL = "只有最后一档可以不设人数上限"
BAD_RATIO = "佣金比例必须落在 0% 到 100% 之间"
BAD_DAYS = "解冻天数必须是 0 到 365 之间的整数"
TIER_DROP = "推广人档位只升不降，不能降到更低的档"
UNKNOWN_STATUS = "佣金状态不在允许的取值里"
UNKNOWN_ORDER = "订单不存在或未支付"
ALREADY_REVOKED = "该订单的佣金已撤销"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_stamp(raw: Any) -> Optional[datetime]:
    text_value = str(raw or "").strip()
    if not text_value:
        return None
    try:
        parsed = datetime.fromisoformat(text_value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def ratio_percent(ratio_bp: Any) -> str:
    """万分比转百分比文本：2000 → 20，1550 → 15.5。"""
    value = int(ratio_bp or 0) / 100
    return f"{value:.2f}".rstrip("0").rstrip(".") if value % 1 else f"{int(value)}"


def _normalize_tiers(raw: Any) -> List[Dict[str, Any]]:
    """校验并归一化分档：边界单调递增、不重叠、比例落在 0–100%。"""
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Iterable):
        raise InvalidPayload(BAD_TIERS)
    items = list(raw)
    tiers: List[Dict[str, Any]] = []
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise InvalidPayload(BAD_TIERS)
        try:
            lower = int(item.get("min_invitee"))
        except (TypeError, ValueError) as exc:
            raise InvalidPayload(BAD_BOUNDS) from exc
        upper_raw = item.get("max_invitee")
        upper: Optional[int]
        if upper_raw is None or str(upper_raw).strip() == "":
            upper = None
        else:
            try:
                upper = int(upper_raw)
            except (TypeError, ValueError) as exc:
                raise InvalidPayload(BAD_BOUNDS) from exc
        try:
            ratio = int(item.get("ratio_bp"))
        except (TypeError, ValueError) as exc:
            raise InvalidPayload(BAD_RATIO) from exc
        if lower < 0:
            raise InvalidPayload(BAD_BOUNDS)
        if upper is not None and upper < lower:
            raise InvalidPayload(BAD_MAX)
        if upper is None and index != len(items) - 1:
            raise InvalidPayload(BAD_OPEN_TAIL)
        if not 0 <= ratio <= RATIO_MAX_BP:
            raise InvalidPayload(BAD_RATIO)
        tiers.append({"min_invitee": lower, "max_invitee": upper, "ratio_bp": ratio})
    if not tiers:
        raise InvalidPayload(BAD_TIERS)
    for position in range(1, len(tiers)):
        previous, current = tiers[position - 1], tiers[position]
        if current["min_invitee"] <= previous["min_invitee"]:
            raise InvalidPayload(BAD_BOUNDS)
        if previous["max_invitee"] is not None and current["min_invitee"] <= previous["max_invitee"]:
            raise InvalidPayload(BAD_BOUNDS)
    return tiers


def _default_rules() -> Dict[str, Any]:
    return {"unlock_days": DEFAULT_UNLOCK_DAYS, "tiers": [dict(item) for item in DEFAULT_TIERS]}


def stored_rules(engine: Any = None) -> Dict[str, Any]:
    raw = store.config_get(RULES_KEY, engine=engine)
    if not raw:
        return _default_rules()
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        return _default_rules()
    if not isinstance(decoded, Mapping):
        return _default_rules()
    tiers = decoded.get("tiers")
    try:
        normalized = _normalize_tiers(tiers)
    except InvalidPayload:
        return _default_rules()
    days = decoded.get("unlock_days", DEFAULT_UNLOCK_DAYS)
    try:
        unlock_days = max(0, min(365, int(days)))
    except (TypeError, ValueError):
        unlock_days = DEFAULT_UNLOCK_DAYS
    return {"unlock_days": unlock_days, "tiers": normalized}


def trial_counted(engine: Any = None) -> bool:
    """「免费试用是否计入」的当前值：读运营端配置中心的功能开关，默认关闭。"""
    return bool(sysconfig.nonsecret_value(sysconfig.COMMISSION_TRIAL_COUNTED_KEY, engine))


def describe_rules(engine: Any = None) -> Dict[str, Any]:
    rules = stored_rules(engine=engine)
    rows = store.fetch_one(
        f"SELECT updated_at, updated_by FROM {store.CONFIG_TABLE} WHERE {store.CONFIG_KEY} = :key",
        {"key": RULES_KEY},
        engine=engine,
    ) or {}
    limits = wallet_store.amount_limits(engine=engine)
    return {
        "tiers": [
            {
                **tier,
                "tier": position + 1,
                "ratio_percent": ratio_percent(tier["ratio_bp"]),
            }
            for position, tier in enumerate(rules["tiers"])
        ],
        "unlock_days": rules["unlock_days"],
        "updated_at": rows.get("updated_at"),
        "updated_by": rows.get("updated_by"),
        "settings": {
            "unlock_days": rules["unlock_days"],
            "trial_counted": trial_counted(engine),
            "refund_revokes": True,
            "settle_batch": "手动触发 · 到期自动可结",
            "min_withdraw_cents": limits["min_cents"],
            "max_withdraw_cents": limits["max_cents"],
            "large_threshold_cents": limits["large_threshold_cents"],
        },
    }


def save_rules(tiers: Any, unlock_days: Any = None, *, actor: Optional[str] = None, engine: Any = None) -> Dict[str, Any]:
    """保存分档规则：边界必须单调递增，比例落在 0–100%，解冻天数 0–365。"""
    normalized = _normalize_tiers(tiers)
    try:
        days = int(DEFAULT_UNLOCK_DAYS if unlock_days is None else unlock_days)
    except (TypeError, ValueError) as exc:
        raise InvalidPayload(BAD_DAYS) from exc
    if not 0 <= days <= 365:
        raise InvalidPayload(BAD_DAYS)
    payload = {"unlock_days": days, "tiers": normalized}
    store.config_set(RULES_KEY, json.dumps(payload, ensure_ascii=False), actor=actor, engine=engine)
    return describe_rules(engine=engine)


def _tiers_enabled(engine: Any = None) -> bool:
    """分档规则开关的当前值。"""
    return bool(sysconfig.nonsecret_value(sysconfig.COMMISSION_TIERS_KEY, engine))


def _default_ratio_bp(engine: Any = None) -> int:
    """分档关闭、或 1–9 人这一段没有任何档覆盖时统一结算用的万分比。"""
    return int(sysconfig.nonsecret_value(sysconfig.COMMISSION_DEFAULT_RATIO_KEY, engine) or 0)


def _fallback_tier(engine: Any = None) -> Dict[str, Any]:
    """兜底档：不带人数区间（``tier`` 为 0），只给一个统一比例。"""
    return {
        "min_invitee": None,
        "max_invitee": None,
        "ratio_bp": _default_ratio_bp(engine),
        "tier": 0,
    }


def _tier_covering(tiers: Sequence[Dict[str, Any]], value: int) -> Optional[Dict[str, Any]]:
    """返回覆盖该人数的档；没有任何一档覆盖时返回 ``None``。"""
    for tier in tiers:
        upper = tier["max_invitee"]
        if value >= tier["min_invitee"] and (upper is None or value <= upper):
            return tier
    return None


def tier_for(count: Any, engine: Any = None) -> Dict[str, Any]:
    """按有效被推广人数落在哪一档取值。

    分档关闭时统一取兜底比例（``tier`` 为 0）。分档开启、但 1–9 人这一段没有任何档覆盖时
    同样落兜底比例 —— 这段是多数推广人的起点，规则页把该档删掉不该让人反手拿到最后一档的高比例。
    其余人数沿用原行为：命中哪档用哪档，超过最高档用最后一档。
    """
    if not _tiers_enabled(engine):
        return _fallback_tier(engine)
    try:
        value = int(count or 0)
    except (TypeError, ValueError):
        value = 0
    tiers = stored_rules(engine=engine)["tiers"]
    chosen = _tier_covering(tiers, value)
    if chosen is None:
        low, high = FALLBACK_BAND
        if low <= value <= high:
            return _fallback_tier(engine)
        chosen = tiers[-1]
    return {**chosen, "tier": tiers.index(chosen) + 1}


def profile(user_id: str, engine: Any = None) -> Dict[str, Any]:
    row = wallet_store.fetch_one(
        f"SELECT * FROM {PROFILE_TABLE} WHERE user_id = :user_id", {"user_id": str(user_id)}, engine=engine
    )
    if row is None:
        return {"user_id": str(user_id), "locked_tier": 0, "effective_invitee": 0, "updated_at": None}
    return {
        "user_id": str(row["user_id"]),
        "locked_tier": int(row.get("locked_tier") or 0),
        "effective_invitee": int(row.get("effective_invitee") or 0),
        "updated_at": row.get("updated_at"),
    }


def lock_tier(user_id: str, tier: Any, engine: Any = None) -> Dict[str, Any]:
    """落一次档位：只能升不能降，降档请求直接拒绝。"""
    target = int(tier)
    current = profile(user_id, engine=engine)
    if target < current["locked_tier"]:
        raise InvalidPayload(f"{TIER_DROP}（当前第 {current['locked_tier']} 档，请求第 {target} 档）")
    stamp = now()
    wallet_store.execute(
        fusion_db.upsert_sql(
            PROFILE_TABLE,
            ("user_id", "locked_tier", "effective_invitee", "updated_at"),
            conflict_columns=("user_id",),
            update_columns=("locked_tier", "updated_at"),
        ),
        {"user_id": str(user_id), "locked_tier": target, "effective_invitee": current["effective_invitee"], "updated_at": stamp},
        engine=engine,
    )
    return profile(user_id, engine=engine)


def bump_effective(conn: Any, user_id: str, stamp: str) -> Dict[str, Any]:
    """有效被推广人数加一；只升不降，档位取「已锁定」与「按人数算出来」的较大者。"""
    row = conn.execute(
        text(f"SELECT * FROM {PROFILE_TABLE} WHERE user_id = :user_id"), {"user_id": str(user_id)}
    ).fetchone()
    locked = int((row._mapping if row is not None else {}).get("locked_tier") or 0)
    effective = int((row._mapping if row is not None else {}).get("effective_invitee") or 0) + 1
    conn.execute(
        text(
            fusion_db.upsert_sql(
                PROFILE_TABLE,
                ("user_id", "locked_tier", "effective_invitee", "updated_at"),
                conflict_columns=("user_id",),
                update_columns=("effective_invitee", "updated_at"),
            )
        ),
        {"user_id": str(user_id), "locked_tier": locked, "effective_invitee": effective, "updated_at": stamp},
    )
    return {"user_id": str(user_id), "locked_tier": locked, "effective_invitee": effective}


def _raise_locked(conn: Any, user_id: str, tier: int, stamp: str) -> None:
    row = conn.execute(
        text(f"SELECT locked_tier FROM {PROFILE_TABLE} WHERE user_id = :user_id"), {"user_id": str(user_id)}
    ).fetchone()
    current = int(row[0]) if row is not None else 0
    if tier <= current:
        return
    conn.execute(
        text(f"UPDATE {PROFILE_TABLE} SET locked_tier = :tier, updated_at = :updated_at WHERE user_id = :user_id"),
        {"tier": tier, "updated_at": stamp, "user_id": str(user_id)},
    )


def _decorate(rows: Sequence[Mapping[str, Any]], engine: Any = None) -> List[Dict[str, Any]]:
    inviters = billing_store.user_emails([row.get("inviter_user_id") for row in rows], engine=engine)
    invitees = billing_store.user_emails([row.get("invitee_user_id") for row in rows], engine=engine)
    items: List[Dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["order_amount_cents"] = int(row.get("order_amount_cents") or 0)
        item["amount_cents"] = int(row.get("amount_cents") or 0)
        item["ratio_bp"] = int(row.get("ratio_bp") or 0)
        item["ratio_percent"] = ratio_percent(row.get("ratio_bp"))
        item["inviter_email"] = inviters.get(str(row.get("inviter_user_id")), "")
        item["invitee_email"] = invitees.get(str(row.get("invitee_user_id")), "")
        item["status_label"] = STATUS_LABELS.get(str(row.get("status")), str(row.get("status") or ""))
        items.append(item)
    return items


def _condition(filters: Mapping[str, Any]) -> Tuple[str, Dict[str, Any]]:
    clauses = ["1 = 1"]
    params: Dict[str, Any] = {}
    filters_kit.by_user(clauses, params, "inviter_user_id", filters.get("inviter"))
    status = str(filters.get("status") or "").strip()
    if status:
        if status not in STATUSES:
            raise InvalidPayload(UNKNOWN_STATUS)
        clauses.append("status = :status")
        params["status"] = status
    filters_kit.between(clauses, params, "created_at", filters, "created_from", "created_to")
    filters_kit.between(clauses, params, "unlock_at", filters, "unlock_from", "unlock_to")
    filters_kit.contains(clauses, params, "order_id", filters.get("order_id"))
    return " AND ".join(clauses), params


def list_records(filters: Mapping[str, Any], page: Any, page_size: Any, engine: Any = None) -> Dict[str, Any]:
    condition, params = _condition(filters)
    result = wallet_store.paged(
        table=TABLE, condition=condition, params=params,
        order_by="created_at DESC, id DESC", page=page, page_size=page_size, engine=engine,
    )
    result["items"] = _decorate(result["items"], engine=engine)
    return result


def get_record(record_id: str, engine: Any = None) -> Dict[str, Any]:
    row = wallet_store.fetch_one(f"SELECT * FROM {TABLE} WHERE id = :id", {"id": str(record_id)}, engine=engine)
    if row is None:
        raise NotFound("佣金明细不存在")
    item = _decorate([row], engine=engine)[0]
    item["profile"] = profile(str(row.get("inviter_user_id")), engine=engine)
    return item


def _unlock_at(paid_at: Any, unlock_days: int, stamp: str) -> str:
    base = _parse_stamp(paid_at) or _parse_stamp(stamp)
    return (base + timedelta(days=unlock_days)).isoformat()


def _profile_in_conn(conn: Any, user_id: str) -> Dict[str, Any]:
    """事务内的推广人计数：不另开连接，避免读不到同一批里刚 bump 的值。"""
    row = conn.execute(
        text(f"SELECT locked_tier, effective_invitee FROM {PROFILE_TABLE} WHERE user_id = :user_id"),
        {"user_id": str(user_id)},
    ).fetchone()
    values = row._mapping if row is not None else {}
    return {
        "user_id": str(user_id),
        "locked_tier": int(values.get("locked_tier") or 0),
        "effective_invitee": int(values.get("effective_invitee") or 0),
    }


def accrue_order(
    conn: Any,
    order_id: str,
    stamp: str,
    *,
    engine: Any = None,
    trial_enabled: Optional[bool] = None,
) -> Optional[Dict[str, Any]]:
    """订单首次付费时为推广人生成一条佣金；已有同订单佣金时跳过。

    ``trial_enabled`` 是「免费试用是否计入佣金档位」的当前值：被推广人仍处于试用期
    （有生效中订阅）且该开关关闭时，这笔订单照常生成佣金，但不计入有效推广人数、
    不写 ``first_paid_at``，因此不推进推广人的档位。判定复用 ``invite_store.trial_map``，
    不在这里另写一套试用定义；判定时点取本次结算（与邀请列表的「生效中订阅」同一口径）。
    """
    order = conn.execute(
        text("SELECT * FROM payment_order WHERE id = :id"), {"id": str(order_id)}
    ).fetchone()
    if order is None:
        return None
    order_row = dict(order._mapping)
    if str(order_row.get("status")) != "paid":
        return None
    invite = conn.execute(
        text(f"SELECT * FROM {wallet_store.TABLE_INVITES} WHERE invitee_user_id = :user_id"),
        {"user_id": str(order_row.get("user_id"))},
    ).fetchone()
    if invite is None:
        return None
    invite_row = dict(invite._mapping)
    inviter_id = str(invite_row.get("inviter_user_id") or "")
    invitee_id = str(order_row.get("user_id"))
    paid_at = str(order_row.get("paid_at") or stamp)
    if not str(invite_row.get("first_paid_at") or "").strip():
        counted = trial_enabled if trial_enabled is not None else trial_counted(engine)
        in_trial = bool(invite_store.trial_map([invitee_id], engine=engine).get(invitee_id, False))
        if in_trial and not counted:
            # 试用期订单不计入档位：佣金照常按当前档位生成，但不推进有效人数与首付标记。
            counters = _profile_in_conn(conn, inviter_id)
        else:
            conn.execute(
                text(
                    f"UPDATE {wallet_store.TABLE_INVITES} SET first_paid_at = :paid_at, is_effective = 1 WHERE id = :id"
                ),
                {"paid_at": paid_at, "id": str(invite_row["id"])},
            )
            counters = bump_effective(conn, inviter_id, stamp)
    else:
        counters = profile(inviter_id)
    rules = stored_rules()
    tier = tier_for(counters["effective_invitee"], engine=None)
    # 用户级覆盖：NULL 走分档；0 是合法的 0%，不能用真值判断。
    override_bp = conn.execute(
        text("SELECT commission_ratio_bp_override FROM users WHERE id = :id"), {"id": inviter_id}
    ).scalar()
    ratio_bp = int(override_bp) if override_bp is not None else int(tier["ratio_bp"])
    amount = int(order_row.get("amount_cents") or 0)
    commission_cents = amount * ratio_bp // RATIO_MAX_BP
    record_id = f"COM-{uuid.uuid4().hex[:12].upper()}"
    try:
        conn.execute(
            text(
                f"INSERT INTO {TABLE} (id, inviter_user_id, invitee_user_id, order_id, order_amount_cents, "
                "ratio_bp, amount_cents, status, unlock_at, settled_at, created_at) "
                "VALUES (:id, :inviter, :invitee, :order_id, :order_amount, :ratio, :amount, :status, "
                ":unlock_at, NULL, :created_at)"
            ),
            {
                "id": record_id,
                "inviter": inviter_id,
                "invitee": str(order_row.get("user_id")),
                "order_id": str(order_row.get("id")),
                "order_amount": amount,
                "ratio": ratio_bp,
                "amount": commission_cents,
                "status": STATUS_PENDING,
                "unlock_at": _unlock_at(paid_at, rules["unlock_days"], stamp),
                "created_at": stamp,
            },
        )
    except IntegrityError:
        return None
    _raise_locked(conn, inviter_id, int(tier["tier"]), stamp)
    return {
        "id": record_id,
        "inviter_user_id": inviter_id,
        "invitee_user_id": str(order_row.get("user_id")),
        "order_id": str(order_row.get("id")),
        "amount_cents": commission_cents,
        "ratio_bp": ratio_bp,
        "tier": int(tier["tier"]),
    }


def accrue_pending(engine: Any = None) -> List[Dict[str, Any]]:
    """把「已支付、已绑定推广人、还没有佣金」的订单补齐；重复调用不会重复生成。"""
    rows = wallet_store.fetch_all(
        "SELECT o.id AS order_id FROM payment_order o "
        f"JOIN {wallet_store.TABLE_INVITES} i ON i.invitee_user_id = o.user_id "
        f"LEFT JOIN {TABLE} c ON c.order_id = o.id "
        "WHERE o.status = 'paid' AND c.id IS NULL ORDER BY o.created_at",
        {},
        engine=engine,
    )
    created: List[Dict[str, Any]] = []
    if not rows:
        return created
    stamp = now()
    counted = trial_counted(engine)
    with wallet_store.ensure(engine).begin() as conn:
        for row in rows:
            item = accrue_order(conn, str(row["order_id"]), stamp, engine=engine, trial_enabled=counted)
            if item is not None:
                created.append(item)
    return created


def accrue_paid_order(order_id: str, *, engine: Any = None) -> Optional[Dict[str, Any]]:
    """支付成功后即时记入一条佣金：单开一笔事务，重复调用由 ``uk_comm_order`` 兜底。

    返回新建的佣金摘要；订单不满足记入条件（未支付 / 没有推广人 / 已有佣金）时返回 ``None``。
    """
    stamp = now()
    counted = trial_counted(engine)
    with wallet_store.ensure(engine).begin() as conn:
        return accrue_order(conn, str(order_id), stamp, engine=engine, trial_enabled=counted)


def _settle_one(conn: Any, row: Mapping[str, Any], stamp: str) -> bool:
    """结算单条到期佣金：状态复校与入账只在同一行更新成功时发生。

    ``UPDATE … WHERE id = :id AND status = 'pending'`` 的 ``rowcount`` 是幂等判据：
    两个并发请求都从 ``settle_due`` 的 SELECT 里拿到同一条记录时，只有一个能把它从
    pending 改成 settled，另一个拿到 0 行、不再往钱包入账。
    """
    amount = int(row.get("amount_cents") or 0)
    updated = conn.execute(
        text(
            f"UPDATE {TABLE} SET status = :status, settled_at = :settled_at "
            "WHERE id = :id AND status = :pending"
        ),
        {
            "status": STATUS_SETTLED,
            "settled_at": stamp,
            "id": str(row["id"]),
            "pending": STATUS_PENDING,
        },
    )
    rowcount = updated.rowcount
    if rowcount is None or rowcount < 0:
        # DBAPI 没给出行数（None / -1）时不能当成「已结算」或「并发输家」：抛出去让整笔回滚并留痕。
        raise RuntimeError(f"结算更新未返回有效 rowcount，无法判定佣金 {row['id']} 是否入账")
    if rowcount != 1:
        return False
    wallet_store.credit(
        conn, user_id=str(row.get("inviter_user_id")), amount_cents=amount,
        kind=wallet_store.KIND_COMMISSION, ref_id=str(row["id"]),
        remark="推广佣金解冻", stamp=stamp,
    )
    return True


def _notify_settled(notices: List[Dict[str, Any]]) -> None:
    """一批结算完成后集中发用户通知：一个后台线程逐笔一条，不阻塞结算请求。

    只在本次真正从 pending 改成 settled 的笔上发（``_settle_one`` 返回 True），
    重复调用 ``settle_due`` 不会有第二次入账，也就不会有第二条通知。
    """
    def _run() -> None:
        from api.fusion.notifications import send_user_message

        async def _send_all() -> None:
            for item in notices:
                try:
                    amount = int(item["amount_cents"])
                    await send_user_message(
                        str(item["user_id"]),
                        "推广佣金已解冻入账",
                        f"你的推广佣金 {amount // 100}.{amount % 100:02d} 元已解冻并入账（流水 {item['ref_id']}）。",
                        "commission_settled",
                    )
                except Exception as exc:  # noqa: BLE001 - 单笔失败不拖停同批其它佣金
                    logger.warning(
                        "佣金结算用户通知发送失败 user=%s：%s: %s",
                        item.get("user_id"), type(exc).__name__, exc,
                    )

        try:
            asyncio.run(_send_all())
        except Exception as exc:  # noqa: BLE001 - 批次启动失败不影响已完成的结算
            logger.warning("佣金结算用户通知批次失败：%s: %s", type(exc).__name__, exc)

    try:
        threading.Thread(target=_run, daemon=True, name="user-notice-commission").start()
    except Exception as exc:  # noqa: BLE001 - 佣金已入账，通知线程起不来不能反向报错
        logger.warning("佣金结算用户通知线程启动失败：%s: %s", type(exc).__name__, exc)


def settle_due(engine: Any = None) -> Dict[str, Any]:
    """把到期的待解冻佣金结转入钱包，一笔一条 commission_in 流水；重复调用不会重复入账。"""
    stamp = now()
    rows = wallet_store.fetch_all(
        f"SELECT * FROM {TABLE} WHERE status = :status AND unlock_at IS NOT NULL AND unlock_at <= :now "
        "ORDER BY created_at",
        {"status": STATUS_PENDING, "now": stamp},
        engine=engine,
    )
    settled: List[str] = []
    notices: List[Dict[str, Any]] = []
    total = 0
    with wallet_store.ensure(engine).begin() as conn:
        for row in rows:
            if not _settle_one(conn, row, stamp):
                continue
            settled.append(str(row["id"]))
            total += int(row.get("amount_cents") or 0)
            notices.append(
                {
                    "user_id": str(row.get("inviter_user_id") or ""),
                    "amount_cents": int(row.get("amount_cents") or 0),
                    "ref_id": str(row["id"]),
                }
            )
    # 事务提交后再起线程：通知发出时这笔佣金一定已经是 settled，不会读到半截状态。
    payable = [item for item in notices if item["user_id"]]
    if payable:
        _notify_settled(payable)
    return {"settled": settled, "count": len(settled), "total_cents": total}


def revoke_for_order(order_id: str, *, connection: Any = None, engine: Any = None) -> Dict[str, Any]:
    """退款撤销佣金：已结算的从钱包扣回并留一条冲正流水，未结算的直接置撤销。"""
    if connection is not None:
        return _revoke(connection, str(order_id), now())
    with wallet_store.ensure(engine).begin() as conn:
        return _revoke(conn, str(order_id), now())


def _revoke(conn: Any, order_id: str, stamp: str) -> Dict[str, Any]:
    if not wallet_store.table_exists(conn, TABLE):
        return {"revoked": False, "reason": "佣金表尚未建立", "clawback_cents": 0, "record_id": None}
    row = conn.execute(text(f"SELECT * FROM {TABLE} WHERE order_id = :order_id"), {"order_id": order_id}).fetchone()
    if row is None:
        return {"revoked": False, "reason": "该订单没有佣金", "clawback_cents": 0, "record_id": None}
    record = dict(row._mapping)
    if str(record.get("status")) == STATUS_REVOKED:
        raise InvalidPayload(ALREADY_REVOKED)
    conn.execute(
        text(f"UPDATE {TABLE} SET status = :status WHERE id = :id"),
        {"status": STATUS_REVOKED, "id": str(record["id"])},
    )
    clawback = 0
    ledger_id = None
    if str(record.get("status")) == STATUS_SETTLED:
        amount = int(record.get("amount_cents") or 0)
        moved = wallet_store.debit_available(
            conn, user_id=str(record.get("inviter_user_id")), amount_cents=amount,
            kind=wallet_store.KIND_REFUND, ref_id=str(record["id"]),
            remark=f"订单退款撤销佣金：{order_id}", allow_negative=True, stamp=stamp,
        )
        clawback = amount
        ledger_id = moved["ledger_id"]
    return {
        "revoked": True,
        "reason": None,
        "record_id": str(record["id"]),
        "clawback_cents": clawback,
        "ledger_id": ledger_id,
        "was_settled": str(record.get("status")) == STATUS_SETTLED,
    }


__all__ = [
    "BAD_BOUNDS",
    "DEFAULT_UNLOCK_DAYS",
    "PROFILE_TABLE",
    "RATIO_MAX_BP",
    "RULES_KEY",
    "STATUSES",
    "STATUS_FROZEN",
    "STATUS_LABELS",
    "STATUS_PENDING",
    "STATUS_REVOKED",
    "STATUS_SETTLED",
    "TIER_DROP",
    "accrue_order",
    "accrue_paid_order",
    "accrue_pending",
    "bump_effective",
    "describe_rules",
    "get_record",
    "list_records",
    "lock_tier",
    "profile",
    "ratio_percent",
    "revoke_for_order",
    "save_rules",
    "settle_due",
    "stored_rules",
    "tier_for",
]
