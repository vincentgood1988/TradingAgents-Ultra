"""用户与运营账号的读写：筛选分页、三态处置、角色权限、钱包与推广关系读数。

底座 ``users`` 表与全部列由底座模型建出（建库脚本 ``sql/init.sql`` 同源），``admin/users_schema.py`` 只做事后只读检查；
本模块只用 SQL 读写，不碰 ORM 会话，写入时间戳沿用底座那一列的格式。

钱包、订阅、佣金、提现、实名五类读数依赖各自的业务表。表或列还没建时不编造数字，
返回 ``available=False`` 与原因，由接口原样带给页面。
"""

from __future__ import annotations

import logging
import secrets
import string
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from fusion import db as fusion_db

from admin import rbac
from admin import store
from admin.billing_store import InvalidPayload

LOGGER = logging.getLogger(__name__)

TABLE = "users"

STATUS_NORMAL = "normal"
STATUS_DISABLED = "disabled"
STATUS_DELETED = "deleted"
STATUS_LABELS = {
    STATUS_NORMAL: "正常",
    STATUS_DISABLED: "已禁用",
    STATUS_DELETED: "已删除",
}
STATUS_FILTERS = {
    STATUS_NORMAL: ("is_active = 1 AND is_deleted = 0"),
    STATUS_DISABLED: ("is_active = 0 AND is_deleted = 0"),
    STATUS_DELETED: ("is_deleted = 1"),
}

MAX_PAGE_SIZE = 200
DEFAULT_PAGE_SIZE = 20

#: 用户级佣金比例：输入按百分比，落库按万分点（与佣金记录的 ratio_bp 同刻度）。
COMMISSION_RATIO_MAX_PERCENT = 50
RATIO_BP_PER_PERCENT = 100
BAD_COMMISSION_RATIO = "佣金比例必须是 0 到 50 之间的数字"

READ_COLUMNS: Tuple[str, ...] = (
    "id",
    "email",
    "phone",
    "nickname",
    "role",
    "permissions",
    "is_active",
    "is_deleted",
    "created_at",
    "updated_at",
    "last_login_at",
    "last_login_ip",
    "invite_code",
    "inviter_user_id",
    "registered_at",
    "register_channel",
    "must_change_password",
    "totp_enabled",
    "token_version",
    "failed_login_count",
    "locked_until",
    "commission_ratio_bp_override",
)

#: 业务表就绪判据：表在且这些列齐全才读数，否则整段返回未接入。
SECTIONS: Dict[str, Dict[str, Any]] = {
    "wallet": {"table": "wallet_account", "columns": ("user_id", "balance_cents", "frozen_cents")},
    "ledger": {"table": "wallet_ledger", "columns": ("user_id", "amount_cents", "entry_type")},
    "subscription": {
        "table": "user_subscription",
        "columns": ("user_id", "plan_id", "status"),
        "column_aliases": {"started_at": ("started_at", "start_at"), "expires_at": ("expires_at", "end_at")},
    },
    "commission": {
        "table": "commission_record",
        "columns": ("inviter_user_id", "amount_cents", "status"),
        "user_column": "inviter_user_id",
    },
    "withdraw": {
        "table": "withdraw_request",
        "columns": ("user_id", "amount_cents", "status", "created_at"),
    },
    "realname": {
        "table": "realname_verification",
        "columns": ("user_id", "status", "reviewed_at"),
    },
}

ABSENT_REASON = "该业务表尚未建立，读数暂不可用"
INCOMPLETE_REASON = "该业务表列不完整，读数暂不可用"
READ_FAILED = "读数失败，请稍后重试"


class DuplicateEmail(ValueError):
    """邮箱已被占用：交给接口转成带说明的冲突响应。"""


MESSAGE_DISABLED = "账号已禁用"
MESSAGE_ENABLED = "账号已启用"
MESSAGE_DELETED = "账号已删除"
MESSAGE_LOGGED_OUT = "该账号的登录状态已全部失效"
MESSAGE_OPERATOR_DISABLED = "运营账号已禁用"
MESSAGE_PASSWORD_RESET = "口令已重置，请把临时口令交给本人"
MESSAGE_TOTP_RESET = "动态验证器已重置，下次登录需重新绑定"


@dataclass(frozen=True)
class Action:
    """一次写操作的完整描述：审计动作名、结果文案、写入动作与两侧快照。

    端点只负责取参并转交，守卫组合与审计留痕在这里声明一次，避免各写一份。
    """

    name: str
    message: str
    apply: Callable[[Mapping[str, Any]], Dict[str, Any]]
    before: Optional[Callable[[Mapping[str, Any]], Mapping[str, Any]]] = None
    after: Optional[Callable[[Mapping[str, Any], Dict[str, Any]], Mapping[str, Any]]] = None
    self_guard: bool = False
    super_guard: bool = False
    wallet_guard: bool = False
    operator_only: bool = False


def _active_pair(row: Mapping[str, Any]) -> Dict[str, Any]:
    return {"is_active": int(row.get("is_active") or 0), "is_deleted": int(row.get("is_deleted") or 0)}


def _disabled_after(row: Mapping[str, Any], extra: Mapping[str, Any]) -> Dict[str, Any]:
    return {"is_active": 0}


def _enabled_after(row: Mapping[str, Any], extra: Mapping[str, Any]) -> Dict[str, Any]:
    return {"is_active": 1, "is_deleted": 0}


def _deleted_after(row: Mapping[str, Any], extra: Mapping[str, Any]) -> Dict[str, Any]:
    return {"is_active": 0, "is_deleted": 1}


def _version_after(row: Mapping[str, Any], extra: Mapping[str, Any]) -> Dict[str, Any]:
    return {"token_version": int(extra.get("token_version") or 0)}


def _id_of(row: Mapping[str, Any]) -> str:
    return str(row.get("id") or "")


def _rotate_session(row: Mapping[str, Any]) -> Dict[str, Any]:
    user_id = _id_of(row)
    bump_token_version(user_id)
    # 强制下线同时停用该用户的 API 令牌（ta-sk-）：token_version 只对 JWT 生效，
    # 令牌校验读的是 user_tokens.is_active，不一起置 0 的话令牌仍可用。
    revoke_user_tokens(user_id)
    refreshed = get_user(user_id) or {}
    return {"token_version": int(refreshed.get("token_version") or 0), "status": status_of(refreshed)}


def _apply_disable(row: Mapping[str, Any]) -> Dict[str, Any]:
    set_active(_id_of(row), False)
    return {"status": STATUS_DISABLED}


def _apply_enable(row: Mapping[str, Any]) -> Dict[str, Any]:
    set_active(_id_of(row), True)
    return {"status": STATUS_NORMAL}


def _apply_delete(row: Mapping[str, Any]) -> Dict[str, Any]:
    soft_delete(_id_of(row))
    return {"status": STATUS_DELETED}


def _apply_operator_disable(row: Mapping[str, Any]) -> Dict[str, Any]:
    user_id = _id_of(row)
    set_active(user_id, False)
    bump_token_version(user_id)
    return {"status": STATUS_DISABLED}


def _apply_password_reset(row: Mapping[str, Any]) -> Dict[str, Any]:
    from admin.security import password as password_tool

    user_id = _id_of(row)
    plain = new_temp_password()
    set_password(user_id, password_tool.hash_password(plain), must_change_password=True)
    bump_token_version(user_id)
    refreshed = get_user(user_id) or {}
    return {
        "temp_password": plain,
        "must_change_password": True,
        "token_version": int(refreshed.get("token_version") or 0),
    }


def _apply_totp_reset(row: Mapping[str, Any]) -> Dict[str, Any]:
    clear_totp(_id_of(row))
    return {"totp_enabled": False}


def _target(engine: Any = None) -> Any:
    return engine if engine is not None else store.get_engine()


def stamp() -> str:
    """底座 users 表的时间列写入格式：UTC、无时区后缀、微秒补齐。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def status_of(row: Mapping[str, Any]) -> str:
    if int(row.get("is_deleted") or 0):
        return STATUS_DELETED
    if not int(row.get("is_active") or 0):
        return STATUS_DISABLED
    return STATUS_NORMAL


def status_label(code: str) -> str:
    return STATUS_LABELS.get(code, STATUS_LABELS[STATUS_NORMAL])


def public_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """把一行原始记录转成对外结构；口令哈希与 TOTP 种子一律不出库。"""
    role = rbac.normalize_role(row.get("role"))
    code = status_of(row)
    return {
        "id": row.get("id"),
        "email": row.get("email"),
        "phone": row.get("phone"),
        "nickname": row.get("nickname"),
        "role": role,
        "role_label": rbac.role_label(role),
        "permissions": list(rbac.parse_permissions(row.get("permissions"))),
        "status": code,
        "status_label": status_label(code),
        "is_active": bool(int(row.get("is_active") or 0)),
        "is_deleted": bool(int(row.get("is_deleted") or 0)),
        "registered_at": row.get("registered_at") or row.get("created_at"),
        "created_at": row.get("created_at"),
        "last_login_at": row.get("last_login_at"),
        "last_login_ip": row.get("last_login_ip"),
        "invite_code": row.get("invite_code"),
        "inviter_user_id": row.get("inviter_user_id"),
        "must_change_password": bool(int(row.get("must_change_password") or 0)),
        "totp_enabled": bool(int(row.get("totp_enabled") or 0)),
        "token_version": int(row.get("token_version") or 0),
    }


def _select(columns: Iterable[str] = READ_COLUMNS) -> str:
    return ", ".join(columns)


def _clauses(
    *,
    keyword: Optional[str] = None,
    email: Optional[str] = None,
    phone: Optional[str] = None,
    nickname: Optional[str] = None,
    role: Optional[str] = None,
    roles: Optional[Sequence[str]] = None,
    status: Optional[str] = None,
) -> Tuple[List[str], Dict[str, Any]]:
    where: List[str] = []
    params: Dict[str, Any] = {}
    text_keyword = (keyword or "").strip()
    if text_keyword:
        where.append("(email LIKE :keyword OR phone LIKE :keyword OR nickname LIKE :keyword)")
        params["keyword"] = f"%{text_keyword}%"
    for name, value in (("email", email), ("phone", phone), ("nickname", nickname)):
        cleaned = (value or "").strip()
        if cleaned:
            where.append(f"{name} LIKE :{name}")
            params[name] = f"%{cleaned}%"
    if role:
        where.append("role = :role")
        params["role"] = rbac.normalize_role(role)
    if roles:
        picked = [rbac.normalize_role(item) for item in roles]
        where.append("role IN (" + ", ".join(f":role_{index}" for index in range(len(picked))) + ")")
        params.update({f"role_{index}": value for index, value in enumerate(picked)})
    if status:
        condition = STATUS_FILTERS.get(str(status).strip())
        if condition is None:
            raise ValueError(f"未知状态：{status}")
        where.append(condition)
    else:
        # 默认口径（未指定状态）只列未软删的账号；显式筛「已删除」走上面的 STATUS_FILTERS。
        where.append("COALESCE(is_deleted, 0) = 0")
    return where, params


def _where(where: Sequence[str]) -> str:
    return (" WHERE " + " AND ".join(where)) if where else ""


def list_users(
    *,
    keyword: Optional[str] = None,
    email: Optional[str] = None,
    phone: Optional[str] = None,
    nickname: Optional[str] = None,
    role: Optional[str] = None,
    roles: Optional[Sequence[str]] = None,
    status: Optional[str] = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    engine: Any = None,
) -> Dict[str, Any]:
    target = _target(engine)
    where, params = _clauses(
        keyword=keyword,
        email=email,
        phone=phone,
        nickname=nickname,
        role=role,
        roles=roles,
        status=status,
    )
    size = max(1, min(MAX_PAGE_SIZE, int(page_size or DEFAULT_PAGE_SIZE)))
    current = max(1, int(page or 1))
    total_row = fusion_db.fetch_one(
        f"SELECT COUNT(*) AS total FROM {TABLE}{_where(where)}", params, engine=target
    )
    total = int((total_row or {}).get("total") or 0)
    rows = fusion_db.fetch_all(
        f"SELECT {_select()} FROM {TABLE}{_where(where)} "
        "ORDER BY created_at DESC, id DESC LIMIT :limit OFFSET :offset",
        {**params, "limit": size, "offset": (current - 1) * size},
        engine=target,
    )
    pages = (total + size - 1) // size if total else 0
    items = [public_row(row) for row in rows]
    available, reason, states = subscription_states([item["id"] for item in items], engine=target)
    for item in items:
        item["subscription_status"] = states.get(str(item["id"]))
    return {
        "items": items,
        "total": total,
        "page": current,
        "page_size": size,
        "pages": pages,
        "subscription": {"available": available, "reason": reason},
    }


def get_user(user_id: str, engine: Any = None) -> Optional[Dict[str, Any]]:
    row = fusion_db.fetch_one(
        f"SELECT {_select()} FROM {TABLE} WHERE id = :id", {"id": user_id}, engine=_target(engine)
    )
    return row or None


def find_by_email(email: str, engine: Any = None) -> Optional[Dict[str, Any]]:
    """按邮箱找账号；扩展列缺失时返回 ``None`` 并留一条告警，不抛库异常。"""
    cleaned = (email or "").strip().lower()
    if not cleaned:
        return None
    try:
        row = fusion_db.fetch_one(
            f"SELECT {_select()} FROM {TABLE} WHERE lower(email) = :email",
            {"email": cleaned},
            engine=_target(engine),
        )
    except Exception as exc:  # noqa: BLE001 - 读不到就按「没有该账号」处理
        LOGGER.warning("按邮箱读取账号失败（扩展列可能尚未补齐）：%s", type(exc).__name__)
        return None
    return row or None


TEMP_PASSWORD_LENGTH = 16
_PASSWORD_POOL = string.ascii_letters + string.digits + "!@#%^*-_=+"


def new_temp_password(length: int = TEMP_PASSWORD_LENGTH) -> str:
    """临时口令：四类字符各一个，其余随机打散，交给本人首次登录后立即更换。"""
    required = [
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.digits),
        secrets.choice("!@#%^*-_=+"),
    ]
    rest = [secrets.choice(_PASSWORD_POOL) for _ in range(max(4, length) - len(required))]
    chars = required + rest
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def credential_row(user_id: str, engine: Any = None) -> Optional[Dict[str, Any]]:
    """只在服务端内部使用的凭据列，绝不进入接口响应。"""
    return fusion_db.fetch_one(
        "SELECT id, password_hash, totp_secret_encrypted, totp_enabled, token_version, must_change_password "
        f"FROM {TABLE} WHERE id = :id",
        {"id": user_id},
        engine=_target(engine),
    )


def count_super_admins(exclude_user_id: Optional[str] = None, engine: Any = None) -> int:
    conditions = ["role = :role", "is_active = 1", "is_deleted = 0"]
    params: Dict[str, Any] = {"role": rbac.ROLE_SUPER}
    if exclude_user_id:
        conditions.append("id <> :exclude")
        params["exclude"] = exclude_user_id
    row = fusion_db.fetch_one(
        f"SELECT COUNT(*) AS total FROM {TABLE} WHERE {' AND '.join(conditions)}",
        params,
        engine=_target(engine),
    )
    return int((row or {}).get("total") or 0)


def update_user(user_id: str, values: Mapping[str, Any], engine: Any = None) -> int:
    """按列更新一行；软删除必然同时把账号置为禁用，保证两条状态不会互相矛盾。"""
    payload = dict(values)
    if "is_deleted" in payload and int(payload["is_deleted"] or 0) == 1:
        payload["is_active"] = 0
    payload["updated_at"] = stamp()
    assignments = ", ".join(f"{name} = :set_{name}" for name in payload)
    params: Dict[str, Any] = {f"set_{name}": value for name, value in payload.items()}
    params["where_id"] = user_id
    return fusion_db.execute(
        f"UPDATE {TABLE} SET {assignments} WHERE id = :where_id", params, engine=_target(engine)
    )


def commission_ratio_bp(ratio_percent: Any) -> Optional[int]:
    """百分比转万分点：None 表示恢复分档；超过 50% 按 50% 存；负数与非数字报错。"""
    if ratio_percent is None:
        return None
    if isinstance(ratio_percent, bool) or not isinstance(ratio_percent, (int, float)):
        raise InvalidPayload(BAD_COMMISSION_RATIO)
    value = float(ratio_percent)
    if value != value or value in (float("inf"), float("-inf")):
        raise InvalidPayload(BAD_COMMISSION_RATIO)
    if value < 0:
        raise InvalidPayload(BAD_COMMISSION_RATIO)
    capped = min(value, COMMISSION_RATIO_MAX_PERCENT)
    return int(round(capped * RATIO_BP_PER_PERCENT))


def commission_ratio_percent(row: Mapping[str, Any]) -> Optional[float]:
    """用户行里的覆盖值按百分比返回；未设置时返回 None。"""
    raw = row.get("commission_ratio_bp_override")
    if raw is None:
        return None
    value = int(raw) / RATIO_BP_PER_PERCENT
    return int(value) if value == int(value) else value


def set_commission_ratio(user_id: str, ratio_percent: Any, engine: Any = None) -> Optional[float]:
    """保存用户级佣金比例；返回落库后的百分比，None 表示已恢复分档。"""
    bp = commission_ratio_bp(ratio_percent)
    update_user(user_id, {"commission_ratio_bp_override": bp}, engine=engine)
    return None if bp is None else commission_ratio_percent({"commission_ratio_bp_override": bp})


def set_active(user_id: str, active: bool, engine: Any = None) -> int:
    values: Dict[str, Any] = {"is_active": 1 if active else 0}
    if active:
        values["is_deleted"] = 0
    return update_user(user_id, values, engine=engine)


def soft_delete(user_id: str, engine: Any = None) -> int:
    return update_user(user_id, {"is_deleted": 1}, engine=engine)


def bump_token_version(user_id: str, engine: Any = None) -> int:
    """递增会话版本：已签发的令牌一并失效。"""
    return fusion_db.execute(
        f"UPDATE {TABLE} SET token_version = COALESCE(token_version, 0) + 1, updated_at = :stamp "
        "WHERE id = :id",
        {"stamp": stamp(), "id": user_id},
        engine=_target(engine),
    )


def revoke_user_tokens(user_id: str, engine: Any = None) -> int:
    """停用某用户的全部 API 令牌（user_tokens.is_active 置 0），返回影响行数。

    强制下线时与 ``bump_token_version`` 一同调用：JWT 靠会话版本失效，
    API 令牌靠这一列失效，两条路都断了才算真的下线。
    """
    return fusion_db.execute(
        "UPDATE user_tokens SET is_active = 0 WHERE user_id = :id",
        {"id": user_id},
        engine=_target(engine),
    )


def create_account(
    *,
    email: str,
    role: str = rbac.ROLE_OPERATOR,
    permissions: Optional[str] = None,
    password_hash: Optional[str] = None,
    must_change_password: bool = True,
    engine: Any = None,
) -> str:
    """新建一个运营账号行：口令哈希由调用方生成，这里只落库。"""
    cleaned = (email or "").strip().lower()
    if not cleaned:
        raise ValueError("邮箱不能为空")
    if find_by_email(cleaned, engine=engine) is not None:
        raise DuplicateEmail(cleaned)
    target = _target(engine)
    user_id = str(uuid.uuid4())
    now = stamp()
    fusion_db.execute(
        f"INSERT INTO {TABLE} (id, email, is_active, is_deleted, role, permissions, password_hash, "
        "password_updated_at, must_change_password, failed_login_count, totp_enabled, token_version, "
        "created_at, updated_at, registered_at, register_channel) VALUES (:id, :email, 1, 0, :role, "
        ":permissions, :password_hash, :password_updated_at, :must_change, 0, 0, 0, :now, :now, :now, 'admin')",
        {
            "id": user_id,
            "email": cleaned,
            "role": rbac.normalize_role(role),
            "permissions": permissions,
            "password_hash": password_hash,
            "password_updated_at": fusion_db.now_iso() if password_hash else None,
            "must_change": 1 if must_change_password else 0,
            "now": now,
        },
        engine=target,
    )
    return user_id


def set_password(user_id: str, password_hash: str, *, must_change_password: bool, engine: Any = None) -> int:
    return update_user(
        user_id,
        {
            "password_hash": password_hash,
            "password_updated_at": fusion_db.now_iso(),
            "must_change_password": 1 if must_change_password else 0,
            "failed_login_count": 0,
            "locked_until": None,
        },
        engine=engine,
    )


def clear_totp(user_id: str, engine: Any = None) -> int:
    return update_user(user_id, {"totp_secret_encrypted": None, "totp_enabled": 0}, engine=engine)


def users_ready(engine: Any = None) -> bool:
    """扩展列是否齐备：读端据此给出「尚未升级」的明确错误态。"""
    try:
        from admin import users_schema

        return users_schema.is_ready(_target(engine))
    except Exception as exc:  # noqa: BLE001 - 判定本身失败按未就绪处理
        LOGGER.warning("判定扩展列是否齐备失败：%s", type(exc).__name__)
        return False


def section_state(key: str, engine: Any = None) -> Tuple[bool, Optional[str]]:
    """业务表是否可读：缺表或缺列都返回不可读并给出原因。"""
    spec = SECTIONS[key]
    target = _target(engine)
    try:
        with target.begin() as conn:
            tables = fusion_db.table_names(conn)
    except Exception as exc:  # noqa: BLE001 - 库读不到就当作业务表缺失
        LOGGER.warning("业务表探测失败（%s）：%s", key, type(exc).__name__)
        return False, READ_FAILED
    if spec["table"] not in tables:
        return False, ABSENT_REASON
    columns = _table_columns(spec["table"], target)
    if columns is None:
        return False, READ_FAILED
    if not set(spec["columns"]) <= columns:
        return False, INCOMPLETE_REASON
    for candidates in spec.get("column_aliases", {}).values():
        if not set(candidates) & columns:
            return False, INCOMPLETE_REASON
    return True, None


def _table_columns(table: str, engine: Any) -> Optional[set]:
    try:
        with engine.begin() as conn:
            return set(fusion_db.column_names(conn, table))
    except Exception as exc:  # noqa: BLE001 - 探测失败按不可读处理
        LOGGER.warning("读取 %s 的列失败：%s", table, type(exc).__name__)
        return None


def section_rows(key: str, user_id: str, engine: Any = None, limit: int = 20) -> List[Dict[str, Any]]:
    spec = SECTIONS[key]
    column = spec.get("user_column", "user_id")
    order = "user_id" if spec["table"] == "wallet_account" else "id DESC"
    return fusion_db.fetch_all(
        f"SELECT * FROM {spec['table']} WHERE {column} = :user_id "
        f"ORDER BY {order} LIMIT :limit",
        {"user_id": user_id, "limit": limit},
        engine=_target(engine),
    )


def _cents(row: Mapping[str, Any], column: str) -> int:
    try:
        return int(row.get(column) or 0)
    except (TypeError, ValueError):
        return 0


def wallet_summary(user_id: str, engine: Any = None) -> Dict[str, Any]:
    available, reason = section_state("wallet", engine)
    if not available:
        return {"available": False, "reason": reason, "balance_cents": None, "frozen_cents": None}
    rows = section_rows("wallet", user_id, engine, limit=1)
    row = rows[0] if rows else {}
    ledger_ok, ledger_reason = section_state("ledger", engine)
    totals = _ledger_totals(user_id, engine) if ledger_ok else {}
    return {
        "available": True,
        "reason": None,
        "balance_cents": _cents(row, "balance_cents"),
        "frozen_cents": _cents(row, "frozen_cents"),
        "ledger_available": ledger_ok,
        "ledger_reason": ledger_reason,
        "total_recharge_cents": totals.get("recharge", 0) if ledger_ok else None,
        "total_spend_cents": totals.get("consume", 0) if ledger_ok else None,
    }


def _ledger_totals(user_id: str, engine: Any = None) -> Dict[str, int]:
    """流水口径：recharge 为充值、consume 为消费，金额都按分累加。"""
    rows = fusion_db.fetch_all(
        f"SELECT entry_type, SUM(amount_cents) AS total FROM {SECTIONS['ledger']['table']} "
        "WHERE user_id = :user_id GROUP BY entry_type",
        {"user_id": user_id},
        engine=_target(engine),
    )
    return {str(row.get("entry_type")): int(row.get("total") or 0) for row in rows}


def wallet_total_cents(user_id: str, engine: Any = None) -> int:
    """删除前结清判据：可用与冻结都算余额，读不到就按 0 处理。"""
    summary = wallet_summary(user_id, engine=engine)
    if not summary["available"]:
        return 0
    return int(summary["balance_cents"] or 0) + int(summary["frozen_cents"] or 0)


def subscription_summary(user_id: str, engine: Any = None) -> Dict[str, Any]:
    available, reason = section_state("subscription", engine)
    if not available:
        return {"available": False, "reason": reason, "status": None, "status_label": None}
    rows = section_rows("subscription", user_id, engine, limit=1)
    row = rows[0] if rows else {}
    aliases = SECTIONS["subscription"]["column_aliases"]

    def pick(logical: str) -> Any:
        for candidate in aliases[logical]:
            if row.get(candidate) not in (None, ""):
                return row.get(candidate)
        return None

    return {
        "available": True,
        "reason": None,
        "plan_id": row.get("plan_id"),
        "status": row.get("status"),
        "status_label": row.get("status_label") or row.get("status"),
        "start_at": pick("started_at"),
        "end_at": pick("expires_at"),
        "source": row.get("source"),
    }


def subscription_states(user_ids: Sequence[str], engine: Any = None) -> Tuple[bool, Optional[str], Dict[str, str]]:
    """整页用户的订阅状态：一次查完，避免逐行打库；表不存在时整列留空。"""
    available, reason = section_state("subscription", engine)
    identifiers = [str(item) for item in user_ids if item]
    if not available or not identifiers:
        return available, reason, {}
    placeholders = ", ".join(f":id_{index}" for index in range(len(identifiers)))
    rows = fusion_db.fetch_all(
        f"SELECT user_id, status FROM {SECTIONS['subscription']['table']} "
        f"WHERE user_id IN ({placeholders}) ORDER BY id ASC",
        {f"id_{index}": value for index, value in enumerate(identifiers)},
        engine=_target(engine),
    )
    states: Dict[str, str] = {}
    for row in rows:
        states[str(row.get("user_id"))] = str(row.get("status") or "")
    return True, None, states


def commission_summary(user_id: str, engine: Any = None) -> Dict[str, Any]:
    available, reason = section_state("commission", engine)
    if not available:
        return {"available": False, "reason": reason, "settled_cents": None, "frozen_cents": None}
    rows = section_rows("commission", user_id, engine, limit=500)
    settled = sum(_cents(row, "amount_cents") for row in rows if str(row.get("status")) == "settled")
    pending = sum(_cents(row, "amount_cents") for row in rows if str(row.get("status")) == "frozen")
    return {
        "available": True,
        "reason": None,
        "settled_cents": settled,
        "frozen_cents": pending,
        "records": len(rows),
    }


def withdraw_summary(user_id: str, engine: Any = None) -> Dict[str, Any]:
    available, reason = section_state("withdraw", engine)
    if not available:
        return {"available": False, "reason": reason, "items": []}
    rows = section_rows("withdraw", user_id, engine, limit=10)
    items = [
        {
            "id": row.get("id"),
            "amount_cents": _cents(row, "amount_cents"),
            "status": row.get("status"),
            "status_label": row.get("status_label") or row.get("status"),
            "created_at": row.get("created_at"),
        }
        for row in rows
    ]
    return {"available": True, "reason": None, "items": items}


def realname_summary(user_id: str, engine: Any = None) -> Dict[str, Any]:
    available, reason = section_state("realname", engine)
    if not available:
        return {"available": False, "reason": reason, "status": None, "status_label": None}
    rows = section_rows("realname", user_id, engine, limit=1)
    row = rows[0] if rows else {}
    return {
        "available": True,
        "reason": None,
        "status": row.get("status"),
        "status_label": row.get("status_label") or row.get("status"),
        "reviewed_at": row.get("reviewed_at"),
        "name_masked": row.get("name_masked"),
        "id_card_masked": row.get("id_card_masked"),
    }


def invite_summary(row: Mapping[str, Any], engine: Any = None) -> Dict[str, Any]:
    """推广关系：邀请码、上级、已绑定人数，全部来自账号表自身。"""
    user_id = str(row.get("id") or "")
    target = _target(engine)
    invitee_row = fusion_db.fetch_one(
        f"SELECT COUNT(*) AS total FROM {TABLE} WHERE inviter_user_id = :id AND is_deleted = 0",
        {"id": user_id},
        engine=target,
    )
    inviter = None
    inviter_id = str(row.get("inviter_user_id") or "")
    if inviter_id:
        upper = get_user(inviter_id, engine=target)
        if upper:
            inviter = {
                "id": upper.get("id"),
                "email": upper.get("email"),
                "nickname": upper.get("nickname"),
                "status": status_of(upper),
                "status_label": status_label(status_of(upper)),
            }
    return {
        "available": True,
        "reason": None,
        "invite_code": row.get("invite_code"),
        "inviter": inviter,
        "invitee_count": int((invitee_row or {}).get("total") or 0),
    }


USER_ACTIONS: Dict[str, Action] = {
    "disable": Action(
        name="admin.users.disable",
        message=MESSAGE_DISABLED,
        apply=_apply_disable,
        before=_active_pair,
        after=_disabled_after,
        self_guard=True,
        super_guard=True,
    ),
    "enable": Action(
        name="admin.users.enable",
        message=MESSAGE_ENABLED,
        apply=_apply_enable,
        before=_active_pair,
        after=_enabled_after,
    ),
    "delete": Action(
        name="admin.users.delete",
        message=MESSAGE_DELETED,
        apply=_apply_delete,
        before=_active_pair,
        after=_deleted_after,
        self_guard=True,
        super_guard=True,
        wallet_guard=True,
    ),
    "force_logout": Action(
        name="admin.users.force_logout",
        message=MESSAGE_LOGGED_OUT,
        apply=_rotate_session,
        before=lambda row: {"token_version": int(row.get("token_version") or 0)},
        after=_version_after,
    ),
}

OPERATOR_ACTIONS: Dict[str, Action] = {
    "disable": Action(
        name="admin.operators.disable",
        message=MESSAGE_OPERATOR_DISABLED,
        apply=_apply_operator_disable,
        before=_active_pair,
        after=_disabled_after,
        self_guard=True,
        super_guard=True,
        operator_only=True,
    ),
    "reset_password": Action(
        name="admin.operators.reset_password",
        message=MESSAGE_PASSWORD_RESET,
        apply=_apply_password_reset,
        before=lambda row: {"token_version": int(row.get("token_version") or 0)},
        after=lambda row, extra: {
            "token_version": int(extra.get("token_version") or 0),
            "must_change_password": True,
        },
        operator_only=True,
    ),
    "reset_totp": Action(
        name="admin.operators.reset_totp",
        message=MESSAGE_TOTP_RESET,
        apply=_apply_totp_reset,
        before=lambda row: {"totp_enabled": int(row.get("totp_enabled") or 0)},
        after=lambda row, extra: {"totp_enabled": 0, "totp_secret_encrypted": None},
        operator_only=True,
    ),
}


__all__ = [
    "ABSENT_REASON",
    "DEFAULT_PAGE_SIZE",
    "DuplicateEmail",
    "INCOMPLETE_REASON",
    "MAX_PAGE_SIZE",
    "OPERATOR_ACTIONS",
    "READ_COLUMNS",
    "SECTIONS",
    "STATUS_DELETED",
    "STATUS_DISABLED",
    "STATUS_FILTERS",
    "STATUS_LABELS",
    "STATUS_NORMAL",
    "TABLE",
    "USER_ACTIONS",
    "Action",
    "BAD_COMMISSION_RATIO",
    "COMMISSION_RATIO_MAX_PERCENT",
    "bump_token_version",
    "clear_totp",
    "commission_ratio_bp",
    "commission_ratio_percent",
    "commission_summary",
    "count_super_admins",
    "create_account",
    "credential_row",
    "find_by_email",
    "get_user",
    "invite_summary",
    "list_users",
    "new_temp_password",
    "public_row",
    "realname_summary",
    "revoke_user_tokens",
    "section_rows",
    "section_state",
    "set_active",
    "set_commission_ratio",
    "set_password",
    "soft_delete",
    "stamp",
    "status_label",
    "status_of",
    "subscription_states",
    "subscription_summary",
    "update_user",
    "users_ready",
    "wallet_summary",
    "wallet_total_cents",
    "withdraw_summary",
]
