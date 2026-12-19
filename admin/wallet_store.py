"""钱包与提现：账户余额、流水、银行卡与提现状态机。

金额一律以「分」存取；``balance_cents`` 是可用余额，``frozen_cents`` 是提现冻结中的部分。
冻结、解冻与打款都在同一个事务里改账户并补一条流水，任何一步失败整笔回滚。
银行卡号与户名加密入库，对外只给尾号。
"""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple

from sqlalchemy import text

from fusion import db as fusion_db

from admin import billing_store
from admin import store
from admin import wallet_schema
from admin.billing_store import InvalidPayload, NotFound

LOGGER = logging.getLogger(__name__)

TABLE_ACCOUNTS = "wallet_account"
TABLE_LEDGER = "wallet_ledger"
TABLE_CARDS = "withdraw_bank_card"
TABLE_WITHDRAW = "withdraw_request"
TABLE_INVITES = "invite_record"
TABLE_PROFILE = "commission_profile"
TABLE_COMMISSION = "commission_record"
TABLE_USERS = "users"
TABLE_REALNAME = "realname_verification"

STATUS_PENDING = "pending"
STATUS_REVIEWING = "reviewing"
STATUS_LARGE_REVIEW = "large_review"
STATUS_APPROVED = "approved"
STATUS_PAID = "paid"
STATUS_REJECTED = "rejected"
STATUSES: Tuple[str, ...] = (
    STATUS_PENDING,
    STATUS_REVIEWING,
    STATUS_LARGE_REVIEW,
    STATUS_APPROVED,
    STATUS_PAID,
    STATUS_REJECTED,
)
STATUS_LABELS = {
    STATUS_PENDING: "待审批",
    STATUS_REVIEWING: "审批中",
    STATUS_LARGE_REVIEW: "大额复审",
    STATUS_APPROVED: "已通过",
    STATUS_PAID: "已打款",
    STATUS_REJECTED: "已驳回",
}

#: 合法流转边；表外的跳转一律拒绝，避免出现「待审批直接打款」。
TRANSITIONS: Tuple[Tuple[str, str], ...] = (
    (STATUS_PENDING, STATUS_REVIEWING),
    (STATUS_PENDING, STATUS_APPROVED),
    (STATUS_PENDING, STATUS_LARGE_REVIEW),
    (STATUS_REVIEWING, STATUS_APPROVED),
    (STATUS_REVIEWING, STATUS_LARGE_REVIEW),
    (STATUS_LARGE_REVIEW, STATUS_APPROVED),
    (STATUS_APPROVED, STATUS_PAID),
)

OPEN_STATUSES: Tuple[str, ...] = (STATUS_PENDING, STATUS_REVIEWING, STATUS_LARGE_REVIEW, STATUS_APPROVED)

KIND_COMMISSION = "commission_in"
KIND_FREEZE = "withdraw_freeze"
KIND_PAID = "withdraw_paid"
KIND_REFUND = "withdraw_refund"
KIND_ADJUST = "adjust"
KINDS: Tuple[str, ...] = (KIND_COMMISSION, KIND_FREEZE, KIND_PAID, KIND_REFUND, KIND_ADJUST)

LARGE_THRESHOLD_KEY = "withdraw_large_threshold_cents"
DEFAULT_LARGE_THRESHOLD_CENTS = 50000
MIN_AMOUNT_KEY = "withdraw.min_cents"
DEFAULT_MIN_AMOUNT_CENTS = 10000
MAX_AMOUNT_KEY = "withdraw.max_cents"
DEFAULT_MAX_AMOUNT_CENTS = 500000

REALNAME_LABELS = {"approved": "已通过", "pending": "审核中", "rejected": "未通过", "none": "未提交"}
REALNAME_MISSING = "未提交"

UNKNOWN_STATUS = "提现状态不在允许的取值里"
BAD_AMOUNT = "提现金额必须是大于 0 的整数分"
NO_CARD = "银行卡不存在或不属于该用户"
BAD_CARD = "卡号必须是 12 到 19 位数字"
BAD_HOLDER = "户名不能为空"
BAD_HOLDER_LENGTH = "持卡人姓名长度需在 2~32 个字符之间"
HOLDER_MISMATCH = "持卡人姓名与实名信息不一致，请与实名认证的姓名保持一致"
REALNAME_UNREADABLE = "系统读不到你的实名资料，暂时无法核对持卡人姓名；请稍后重试或联系客服"
CARD_SECRET_UNREADABLE = "已绑定银行卡的密文解不开（密钥可能变过），为避免误覆盖旧卡已停止操作；请联系客服或重新绑定"
NOT_ENOUGH = "可用余额不足"
ILLEGAL_TRANSITION = "提现单当前状态不允许该操作"
SAME_REVIEWER = "复审人不得与一级审批人同一人"
REASON_REQUIRED = "请填写驳回原因"
VOUCHER_REQUIRED = "请填写打款凭证地址"

_ready: set = set()
_ready_lock = threading.Lock()


def target(engine: Any = None) -> Any:
    return engine if engine is not None else store.get_engine()


def ensure(engine: Any = None) -> Any:
    """同一个引擎只建一次表；注入新引擎后自动重来。"""
    engine = target(engine)
    key = id(engine)
    with _ready_lock:
        if key in _ready:
            return engine
    wallet_schema.migrate(engine)
    billing_store.ensure(engine)
    with _ready_lock:
        _ready.add(key)
    return engine


def reset_ready() -> None:
    with _ready_lock:
        _ready.clear()


def fetch_all(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> List[Dict[str, Any]]:
    return billing_store.fetch_all(sql, params, engine=ensure(engine))


def fetch_one(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> Optional[Dict[str, Any]]:
    return billing_store.fetch_one(sql, params, engine=ensure(engine))


def execute(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> int:
    return billing_store.execute(sql, params, engine=ensure(engine))


def paged(*, table: str, condition: str, params: Mapping[str, Any], order_by: str,
          page: Any, page_size: Any, engine: Any = None) -> Dict[str, Any]:
    return billing_store.paged(
        table=table, condition=condition, params=params, order_by=order_by,
        page=page, page_size=page_size, engine=ensure(engine),
    )


def table_exists(conn: Any, name: str) -> bool:
    return fusion_db.table_exists(conn, name)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"


def cents(value: Any, field_name: str = "金额") -> int:
    try:
        amount = int(value)
    except (TypeError, ValueError) as exc:
        raise InvalidPayload(f"{field_name}必须是整数分") from exc
    if amount <= 0:
        raise InvalidPayload(BAD_AMOUNT)
    return amount


def threshold_cents(engine: Any = None) -> int:
    """大额阈值取运营参数，未配置时按默认值处理。"""
    raw = store.config_get(LARGE_THRESHOLD_KEY, engine=target(engine))
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_LARGE_THRESHOLD_CENTS
    return value if value > 0 else DEFAULT_LARGE_THRESHOLD_CENTS


def _config_cents(key: str, fallback: int, engine: Any = None) -> int:
    raw = store.config_get(key, engine=target(engine))
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return fallback
    return value if value > 0 else fallback


def amount_limits(engine: Any = None) -> Dict[str, int]:
    return {
        "min_cents": _config_cents(MIN_AMOUNT_KEY, DEFAULT_MIN_AMOUNT_CENTS, engine=engine),
        "max_cents": _config_cents(MAX_AMOUNT_KEY, DEFAULT_MAX_AMOUNT_CENTS, engine=engine),
        "large_threshold_cents": threshold_cents(engine=engine),
    }


def _ensure_account(conn: Any, user_id: str, stamp: str) -> None:
    """只保证账户行存在；已经存在就直接返回，不读余额、不参与任何判断。

    这里必须先做一次不加锁的存在性判断：账户行已在时若还发 ``INSERT IGNORE``，
    重复键检查会给该行加共享锁；两条并发事务各拿一把共享锁、再各自升级成写锁，
    InnoDB 会互等成死锁（实测 1213）。普通 ``SELECT`` 在 RR 下是一致性读，不加锁。
    """
    exists = conn.execute(
        text(f"SELECT 1 FROM {TABLE_ACCOUNTS} WHERE user_id = :user_id"), {"user_id": str(user_id)}
    ).fetchone()
    if exists is not None:
        return
    statement = fusion_db.insert_ignore_sql(
        TABLE_ACCOUNTS, ("user_id", "balance_cents", "frozen_cents", "updated_at")
    )
    conn.execute(
        text(statement),
        {"user_id": str(user_id), "balance_cents": 0, "frozen_cents": 0, "updated_at": stamp},
    )


def account_row(conn: Any, user_id: str, stamp: str) -> Dict[str, Any]:
    """读账户行（没有就先补一条零余额行）；供 ``account()`` 等只需要读的调用点用。"""
    _ensure_account(conn, user_id, stamp)
    row = conn.execute(
        text(f"SELECT * FROM {TABLE_ACCOUNTS} WHERE user_id = :user_id"), {"user_id": str(user_id)}
    ).fetchone()
    return dict(row._mapping) if row is not None else {"user_id": str(user_id), "balance_cents": 0, "frozen_cents": 0}


def _balance_after(conn: Any, user_id: str) -> Tuple[int, int]:
    """本事务写完之后回读一次余额与冻结：这是已经落库的值，不是「旧值 + delta」。"""
    row = conn.execute(
        text(f"SELECT balance_cents, frozen_cents FROM {TABLE_ACCOUNTS} WHERE user_id = :user_id"),
        {"user_id": str(user_id)},
    ).fetchone()
    return int(row[0] or 0), int(row[1] or 0)


def _move(conn: Any, user_id: str, *, balance_delta: int, frozen_delta: int, stamp: str,
          guard: bool = True) -> Tuple[int, int, int]:
    """一条 UPDATE 完成账户加减与「减完不为负」的判定，返回（受影响行数, 余额, 冻结）。

    两个字段都由库在语句内增量，WHERE 里带 ``balance_cents + :delta >= 0`` 这类守卫；
    守卫不通过时受影响行数为 0，调用方据此拒绝，不再先读余额再判断。减出来的值可能为负
    却仍要落账的冲正（``guard=False``）才去掉守卫。余额与冻结的最后取值是本事务写入后
    回读的，绝不是「读到的旧值 + delta」。
    """
    balance_delta = int(balance_delta)
    frozen_delta = int(frozen_delta)
    _ensure_account(conn, user_id, stamp)
    clauses = ["user_id = :user_id"]
    if guard and balance_delta < 0:
        clauses.append("balance_cents + :balance_delta >= 0")
    if guard and frozen_delta < 0:
        clauses.append("frozen_cents + :frozen_delta >= 0")
    result = conn.execute(
        text(
            f"UPDATE {TABLE_ACCOUNTS} SET balance_cents = balance_cents + :balance_delta, "
            "frozen_cents = frozen_cents + :frozen_delta, updated_at = :stamp "
            f"WHERE {' AND '.join(clauses)}"
        ),
        {
            "balance_delta": balance_delta,
            "frozen_delta": frozen_delta,
            "stamp": stamp,
            "user_id": str(user_id),
        },
    )
    updated = result.rowcount
    if updated is None or updated < 0:
        raise RuntimeError(f"钱包更新未返回有效 rowcount，无法判定用户 {user_id} 的余额是否已变动")
    if updated == 0:
        # 判据只看这句 UPDATE 有没有命中：守卫不成立时行数为 0。
        # 不回读旧余额来猜原因——事务快照可能停在并发提交之前，据此判断会误判。
        if guard and balance_delta < 0:
            raise InvalidPayload(NOT_ENOUGH)
        if guard and frozen_delta < 0:
            raise InvalidPayload(ILLEGAL_TRANSITION)
    balance, frozen = _balance_after(conn, user_id)
    return updated, balance, frozen


def bump(conn: Any, user_id: str, *, balance_delta: int = 0, frozen_delta: int = 0, stamp: str) -> Dict[str, Any]:
    """账户增量：加减由库在同一条 SQL 里完成，余额不够就整条不生效并按余额不足拒绝。"""
    _updated, balance, frozen = _move(
        conn, user_id, balance_delta=balance_delta, frozen_delta=frozen_delta, stamp=stamp
    )
    return {"user_id": str(user_id), "balance_cents": balance, "frozen_cents": frozen}


def write_ledger(conn: Any, *, user_id: str, kind: str, amount_cents: int, balance_after: int,
            ref_id: Optional[str], remark: Optional[str], stamp: str) -> str:
    ledger_id = new_id("LDG")
    conn.execute(
        text(
            f"INSERT INTO {TABLE_LEDGER} (id, user_id, kind, amount_cents, balance_after_cents, ref_id, remark, created_at) "
            "VALUES (:id, :user_id, :kind, :amount, :after, :ref_id, :remark, :created_at)"
        ),
        {
            "id": ledger_id,
            "user_id": str(user_id),
            "kind": kind,
            "amount": int(amount_cents),
            "after": int(balance_after),
            "ref_id": ref_id,
            "remark": remark,
            "created_at": stamp,
        },
    )
    return ledger_id


def account(user_id: str, engine: Any = None) -> Dict[str, Any]:
    """读账户；没有账户时补一条零余额行，页面不显示「查不到」。"""
    stamp = now()
    with ensure(engine).begin() as conn:
        row = account_row(conn, user_id, stamp)
    row["balance_cents"] = int(row.get("balance_cents") or 0)
    row["frozen_cents"] = int(row.get("frozen_cents") or 0)
    row["total_cents"] = row["balance_cents"] + row["frozen_cents"]
    return row


def ledger_entries(user_id: str, limit: int = 20, engine: Any = None) -> List[Dict[str, Any]]:
    return fetch_all(
        f"SELECT * FROM {TABLE_LEDGER} WHERE user_id = :user_id ORDER BY created_at DESC, id DESC LIMIT :limit",
        {"user_id": str(user_id), "limit": max(1, int(limit))},
        engine=engine,
    )


def credit(conn: Any, *, user_id: str, amount_cents: int, kind: str, ref_id: Optional[str] = None,
           remark: Optional[str] = None, stamp: Optional[str] = None) -> Dict[str, Any]:
    """入账：可用余额增加并补一条流水；退款冲正也走这里（金额传负数）。"""
    stamp = stamp or now()
    moved = bump(conn, user_id, balance_delta=int(amount_cents), stamp=stamp)
    ledger_id = write_ledger(
        conn, user_id=user_id, kind=kind, amount_cents=int(amount_cents),
        balance_after=moved["balance_cents"], ref_id=ref_id, remark=remark, stamp=stamp,
    )
    return {**moved, "ledger_id": ledger_id}


def freeze_for_withdraw(conn: Any, *, user_id: str, amount_cents: int, ref_id: Optional[str] = None,
                        remark: Optional[str] = None, stamp: Optional[str] = None) -> Dict[str, Any]:
    """提现冻结：可用余额挪到冻结，两者之和不变。"""
    stamp = stamp or now()
    moved = bump(conn, user_id, balance_delta=-int(amount_cents), frozen_delta=int(amount_cents), stamp=stamp)
    ledger_id = write_ledger(
        conn, user_id=user_id, kind=KIND_FREEZE, amount_cents=-int(amount_cents),
        balance_after=moved["balance_cents"], ref_id=ref_id, remark=remark or "提现申请冻结", stamp=stamp,
    )
    return {**moved, "ledger_id": ledger_id}


def debit_available(conn: Any, *, user_id: str, amount_cents: int, kind: str, ref_id: Optional[str] = None,
                    remark: Optional[str] = None, allow_negative: bool = False,
                    stamp: Optional[str] = None) -> Dict[str, Any]:
    """从可用余额扣款并补流水；``allow_negative`` 用于退款冲正（钱已提走也要记清）。

    扣款只发一条原子增量：余额不够时 SQL 的 ``balance_cents + :delta >= 0`` 条件不成立、
    受影响行数为 0，直接按余额不足拒绝；不再「先 SELECT 余额、判断够不够、再 UPDATE」。
    """
    stamp = stamp or now()
    _updated, balance, frozen = _move(
        conn, user_id, balance_delta=-int(amount_cents), frozen_delta=0, stamp=stamp,
        guard=not allow_negative,
    )
    ledger_id = write_ledger(
        conn, user_id=user_id, kind=kind, amount_cents=-int(amount_cents),
        balance_after=balance, ref_id=ref_id, remark=remark, stamp=stamp,
    )
    return {"user_id": str(user_id), "balance_cents": balance,
            "frozen_cents": frozen, "ledger_id": ledger_id}


def realname_name(user_id: str, engine: Any = None) -> Optional[str]:
    """取该用户实名认证里的姓名明文，只在本进程内比对，不落库、不进任何响应。

    没提交过实名答 ``None``（照旧不参与比对）；实名行在、姓名却解不出来（密文坏、存量空值）
    抛 :data:`REALNAME_UNREADABLE`——那是系统侧读不到，不能等同「用户把名字填错了」。
    """
    from admin import realname_store

    row = realname_store.get_by_user(str(user_id), engine=target(engine))
    if row is None:
        return None
    plain = str(realname_store.with_plain(row).get("real_name_plain") or "").strip()
    if not plain:
        raise InvalidPayload(REALNAME_UNREADABLE)
    return plain


def holder_matches(holder: str, real_name: str) -> bool:
    """户名与实名是否同一个名字：两边都过 ``realname_store.normalize_name``（去掉所有空白）。

    实名落库时就是按这个归一化存进去的，比较也必须用同一份口径——否则用户填「张 三丰」、
    实名存「张三丰」，明明是同一个人也会被判成不一致。
    归一化对长度有要求（2~32 个字符），那是实名模块自己的入参规则：户名不合规时报持卡人姓名
    自己的错；库里的实名姓名不合规是系统侧资料不可用，报「读不到实名资料」，两边都不把实名
    「姓名长度需在 2~32 个字符之间」这句原文漏给用户。
    """
    from admin import realname_store

    try:
        wanted = realname_store.normalize_name(holder)
    except InvalidPayload as exc:
        raise InvalidPayload(BAD_HOLDER_LENGTH) from exc
    try:
        known = realname_store.normalize_name(real_name)
    except InvalidPayload as exc:
        raise InvalidPayload(REALNAME_UNREADABLE) from exc
    return wanted == known


def user_card(user_id: str, engine: Any = None) -> Optional[Dict[str, Any]]:
    """该用户当前那张卡的原始行（含密文列）：一人一卡，按唯一索引至多一行。"""
    return fetch_one(
        f"SELECT * FROM {TABLE_CARDS} WHERE user_id = :user_id", {"user_id": str(user_id)}, engine=engine
    )


def _write_card(user_id: str, *, holder: str, card_no: str, tail: str, bank_name: Optional[str],
                stamp: str, engine: Any = None) -> str:
    """写卡密文与尾号：有卡就整行覆盖，没卡就新增；返回该用户那张卡的 id。"""
    from api.services import auth_service
    from sqlalchemy.exc import IntegrityError

    values = {
        "holder": auth_service.encrypt_secret(holder),
        "card_no": auth_service.encrypt_secret(card_no),
        "tail": tail,
        "bank_name": bank_name,
    }
    held = user_card(user_id, engine=engine)
    if held is not None:
        execute(
            f"UPDATE {TABLE_CARDS} SET holder_name_enc = :holder, card_no_enc = :card_no, card_tail = :tail, "
            "bank_name = :bank_name, created_at = :created_at WHERE id = :id",
            {**values, "created_at": stamp, "id": str(held["id"])},
            engine=engine,
        )
        return str(held["id"])
    card_id = new_id("CARD")
    try:
        execute(
            f"INSERT INTO {TABLE_CARDS} (id, user_id, holder_name_enc, card_no_enc, card_tail, bank_name, created_at) "
            "VALUES (:id, :user_id, :holder, :card_no, :tail, :bank_name, :created_at)",
            {"id": card_id, "user_id": str(user_id), **values, "created_at": stamp},
            engine=engine,
        )
    except IntegrityError:
        # 并发首绑：唯一索引兜底拦下第二行，改走覆盖，行数仍是 1。
        held = user_card(user_id, engine=engine)
        if held is None:
            raise
        execute(
            f"UPDATE {TABLE_CARDS} SET holder_name_enc = :holder, card_no_enc = :card_no, card_tail = :tail, "
            "bank_name = :bank_name, created_at = :created_at WHERE id = :id",
            {**values, "created_at": stamp, "id": str(held["id"])},
            engine=engine,
        )
        return str(held["id"])
    return card_id


def add_card(*, user_id: str, holder_name: str, card_no: str,
             bank_name: Optional[str] = None, engine: Any = None) -> Dict[str, Any]:
    """绑卡：一人只留一张；卡号相同直接丢弃并返回原卡，卡号不同用新卡覆盖。

    卡号相同这条捷径一行都不写，也就不核对户名：早先绑过卡、实名姓名之后又改过的用户再提交
    同一张卡，照旧拿回原卡。只有真要写一张新卡时才核对户名与实名是否一致，不一致不写库；
    户名与卡号加密入库，只把尾号留成明文供展示。
    """
    from api.services import auth_service

    cleaned_no = "".join(str(card_no or "").split())
    if not cleaned_no.isdigit() or not 12 <= len(cleaned_no) <= 19:
        raise InvalidPayload(BAD_CARD)
    holder = str(holder_name or "").strip()
    if not holder:
        raise InvalidPayload(BAD_HOLDER)
    held = user_card(user_id, engine=engine)
    if held is not None:
        stored = auth_service.decrypt_secret(held.get("card_no_enc"))
        if stored is None:
            # 解不开不等于「换了张卡」：按换卡往下走会把解不开的旧卡整行覆盖掉，静默丢证据。
            LOGGER.warning(
                "银行卡密文解不开，拒绝按换卡处理：user_id=%s card_id=%s", user_id, held.get("id")
            )
            raise InvalidPayload(CARD_SECRET_UNREADABLE)
        if "".join(stored.split()) == cleaned_no:
            return card(str(held["id"]), engine=engine)
    expected = realname_name(user_id, engine=engine)
    if expected is not None and not holder_matches(holder, expected):
        raise InvalidPayload(HOLDER_MISMATCH)
    card_id = _write_card(
        str(user_id),
        holder=holder,
        card_no=cleaned_no,
        tail=cleaned_no[-4:],
        bank_name=(str(bank_name).strip() or None) if bank_name else None,
        stamp=now(),
        engine=engine,
    )
    return card(card_id, engine=engine)


def card(card_id: str, engine: Any = None) -> Dict[str, Any]:
    """银行卡的对外结构：只有尾号与脱敏户名，两列密文一个字都不带出。"""
    from admin import realname_store
    from api.services import auth_service

    row = fetch_one(f"SELECT * FROM {TABLE_CARDS} WHERE id = :id", {"id": str(card_id)}, engine=engine)
    if row is None:
        raise NotFound(NO_CARD)
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "card_tail": row["card_tail"],
        "card_display": f"**** {row['card_tail']}",
        "holder_masked": realname_store.mask_name(auth_service.decrypt_secret(row.get("holder_name_enc"))),
        "bank_name": row.get("bank_name"),
        "created_at": row.get("created_at"),
    }


def card_secret(card_id: str, engine: Any = None) -> Dict[str, Optional[str]]:
    """解密后的户名与卡号：只给核对用，任何接口响应都不得带出这两个值。"""
    from api.services import auth_service

    row = fetch_one(f"SELECT * FROM {TABLE_CARDS} WHERE id = :id", {"id": str(card_id)}, engine=engine)
    if row is None:
        raise NotFound(NO_CARD)
    return {
        "holder_name": auth_service.decrypt_secret(row.get("holder_name_enc")),
        "card_no": auth_service.decrypt_secret(row.get("card_no_enc")),
    }


__all__ = [
    "BAD_AMOUNT",
    "BAD_CARD",
    "BAD_HOLDER",
    "BAD_HOLDER_LENGTH",
    "CARD_SECRET_UNREADABLE",
    "DEFAULT_LARGE_THRESHOLD_CENTS",
    "HOLDER_MISMATCH",
    "ILLEGAL_TRANSITION",
    "KINDS",
    "KIND_ADJUST",
    "KIND_COMMISSION",
    "KIND_FREEZE",
    "KIND_PAID",
    "KIND_REFUND",
    "LARGE_THRESHOLD_KEY",
    "NOT_ENOUGH",
    "OPEN_STATUSES",
    "REALNAME_UNREADABLE",
    "REASON_REQUIRED",
    "SAME_REVIEWER",
    "STATUSES",
    "STATUS_APPROVED",
    "STATUS_LABELS",
    "STATUS_LARGE_REVIEW",
    "STATUS_PAID",
    "STATUS_PENDING",
    "STATUS_REJECTED",
    "STATUS_REVIEWING",
    "TABLE_ACCOUNTS",
    "TABLE_CARDS",
    "TABLE_COMMISSION",
    "TABLE_INVITES",
    "TABLE_LEDGER",
    "TABLE_PROFILE",
    "TABLE_WITHDRAW",
    "TRANSITIONS",
    "UNKNOWN_STATUS",
    "VOUCHER_REQUIRED",
    "account",
    "account_row",
    "add_card",
    "amount_limits",
    "bump",
    "card",
    "card_secret",
    "cents",
    "credit",
    "debit_available",
    "ensure",
    "execute",
    "fetch_all",
    "freeze_for_withdraw",
    "holder_matches",
    "fetch_one",
    "ledger_entries",
    "new_id",
    "now",
    "paged",
    "reset_ready",
    "realname_name",
    "table_exists",
    "target",
    "threshold_cents",
    "user_card",
    "write_ledger",
]
