"""运营账号读写：口令散列、动态口令种子、失败计数与锁定状态都落在 ``admin_accounts``。

一行就是一个运营账号，运营端身份只认这张表；参数表里遗留的引导超管键由
``scripts.migrate_admin_super`` 搬进来后删除，代码里不再有第二处身份来源。
鉴权入口（口令校验、动态口令种子、会话版本、失败计数）一律按调用方给的标识定位，
邮箱与行标识两样都不给就停手报错，不静默落到主账号；确实要主账号语义的场合走
``primary_*`` 这些名字写明的入口。给了标识却定位不到同样停手报错。
锁号与失败计数按行累计，不跨账号共享；计数在库里加一格，阈值按落库后的值判。
行标识只接受数字，非数字在入口就拒绝，不交给方言做隐式转换。
"""

from __future__ import annotations

import threading
import weakref
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple

from sqlalchemy import text

from admin import accounts_schema
from admin import rbac
from admin.security import password as password_tool
from admin.security import totp as totp_tool
from api.services import auth_service
from fusion import db as fusion_db

ROLE_SUPER = "super_admin"
ALL_PERMISSIONS = ("*",)
MAX_FAILURES = 5
LOCK_MINUTES = 15

class AccountRowNotFound(RuntimeError):
    """给了行标识却定位不到那一行：停手报错，不改动任何一行。"""


class MissingAccountIdentity(ValueError):
    """没给标识就调鉴权入口：停手报错，不静默落到主账号。"""


class InvalidAccountIdentity(ValueError):
    """行标识不是数字：入口就停手报错，不把字符串塞进整数列当数字比。"""


REASON_BAD_CREDENTIAL = "bad_credential"
REASON_TOTP_DISABLE = "totp_disable"
REASON_LOCKED = "locked"

#: 已经搬过遗留键的引擎：按引擎对象弱引用记账，换库（新引擎）就重跑一次幂等迁移。
_migrated: "weakref.WeakSet[Any]" = weakref.WeakSet()
_migrate_lock = threading.Lock()


@dataclass
class AdminAccount:
    email: str
    role: str = rbac.ROLE_USER
    permissions: Tuple[str, ...] = ()
    must_change_password: bool = False
    totp_enabled: bool = False
    failed_count: int = 0
    locked_until: str = ""
    token_version: int = 0

    @property
    def active(self) -> bool:
        return bool(self.email)

    def can(self, permission: str) -> bool:
        return "*" in self.permissions or permission in self.permissions

    def as_public(self) -> dict:
        return {
            "email": self.email,
            "role": self.role,
            "permissions": list(self.permissions),
            "must_change_password": self.must_change_password,
            "totp_enabled": self.totp_enabled,
        }


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(raw: str) -> Optional[datetime]:
    if not raw:
        return None
    try:
        stamp = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _truthy(raw: Any) -> bool:
    return str(raw if raw is not None else "").strip().lower() in ("1", "true", "yes", "on")


def _as_int(raw: Any, default: int = 0) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _prepare(engine: Any = None) -> Any:
    """取引擎并保证身份表就绪；同一引擎只搬一次遗留键。"""
    target = accounts_schema.ensure_tables(engine)
    if target in _migrated:
        return target
    with _migrate_lock:
        if target in _migrated:
            return target
        # 延迟导入：迁移脚本要读参数表里的遗留键，与本模块互为上下游，不在导入期成环。
        from scripts import migrate_admin_super

        migrate_admin_super.migrate(target)
        _migrated.add(target)
    return target


def reset_migration_state() -> None:
    """清掉「已搬过遗留键」的记账：换过引擎或测试里重造库时用。"""
    with _migrate_lock:
        _migrated.clear()


def row_of(email: Optional[str] = None, engine: Any = None) -> Optional[Dict[str, Any]]:
    """取一行原始记录；传邮箱按邮箱取，不传取主账号那一行（引导期判断有没有账号）。"""
    target = _prepare(engine)
    if email:
        return accounts_schema.get(str(email), engine=target)
    return accounts_schema.primary(engine=target)


def _to_account(row: Dict[str, Any]) -> AdminAccount:
    """一行原始记录 → 账号对象；角色只认 :func:`rbac.normalize_role` 的结果。

    缺值与脏值一律落 ``rbac.ROLE_USER``，与授权判定同一个归一函数：同一行 ``role=""``
    不会一处给超管（还带 ``('*',)``）、一处给普通用户。超管那 ``('*',)`` 只由归一结果
    恰为 ``super_admin`` 时给出，认不出的角色连权限点也不放宽。
    """
    role = rbac.normalize_role(row.get("role"))
    if role == rbac.ROLE_SUPER:
        permissions: Tuple[str, ...] = ALL_PERMISSIONS
    else:
        permissions = rbac.parse_permissions(row.get("permissions"))
    return AdminAccount(
        email=str(row.get("email") or "").strip().lower(),
        role=role,
        permissions=permissions,
        must_change_password=_truthy(row.get("must_change_password")),
        totp_enabled=_truthy(row.get("totp_enabled")),
        failed_count=_as_int(row.get("failed_count")),
        locked_until=str(row.get("locked_until") or ""),
        token_version=_as_int(row.get("token_version")),
    )


def load(email: Optional[str] = None, engine: Any = None) -> Optional[AdminAccount]:
    """读一个运营账号；表里一行都没有时返回 ``None``（视为尚未引导）。"""
    row = row_of(email, engine=engine)
    if row is None or not str(row.get("email") or "").strip():
        return None
    return _to_account(row)


def primary_account(engine: Any = None) -> Optional[AdminAccount]:
    """主账号（最早建的超管）：名字写明作用对象，不靠省略标识达成。"""
    row = _primary_row(engine)
    if row is None or not str(row.get("email") or "").strip():
        return None
    return _to_account(row)


def create(
    email: str,
    plain_password: str,
    *,
    role: str = rbac.ROLE_USER,
    engine: Any = None,
    actor: str = "bootstrap",
) -> bool:
    """落一行运营账号并置 ``must_change_password=1``；同邮箱已有行时返回 ``False``。

    「已有行」由唯一键在写入那一刻判定，这里不再先查一遍：查与插之间的并发窗口
    会把本该返回 ``False`` 的重复建号变成抛异常。

    角色必须由调用方写明：不给就是最低权限 ``rbac.ROLE_USER``，与
    ``accounts_schema.new_row`` 同一个缺省；唯一需要超管的 ``bootstrap.seed_from_env``
    自己显式传 ``ROLE_SUPER``，通用建号入口不替任何调用方提权。

    动态验证器一律按「未启用」落库：种子只由运营端生成并加密存库，
    「配了种子」不等于「已生效」，启用与否只由超管的启用/关闭动作决定。
    """
    normalized = (email or "").strip().lower()
    if not normalized:
        raise ValueError("运营账号邮箱不能为空")
    target = _prepare(engine)
    row = accounts_schema.new_row(
        normalized,
        role=rbac.normalize_role(role),
        permissions=None,
        password_hash=password_tool.hash_password(plain_password),
        must_change_password=1,
        totp_enabled=0,
        failed_count=0,
        locked_until=None,
        token_version=0,
    )
    return accounts_schema.insert(row, engine=target)


def _as_row_id(account_id: Any) -> int:
    """行标识规范化：``id`` 是整数列，只接受整数或数字串，其余入口就拒绝。

    非数字原样进 SQL 时 MySQL 会把 ``'abc'`` 隐式转成 0，于是 ``WHERE id = 'abc'``
    可能命中 ``id = 0`` 那一行，改动落到别人头上。落哪一行不许由隐式转换决定，
    所以这里直接抛 :class:`InvalidAccountIdentity`。
    """
    raw = str(account_id).strip()
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise InvalidAccountIdentity(
            f"运营账号行标识 {raw!r} 不是数字：不按数字比，也不让方言做隐式转换"
        ) from exc


def _row_by_id(account_id: Any, engine: Any = None) -> Optional[Dict[str, Any]]:
    """按行标识取一行原始记录；表里没有这一行答 ``None``。"""
    row = fusion_db.fetch_one(
        f"SELECT {accounts_schema.SELECT_COLUMNS} FROM {accounts_schema.TABLE} WHERE id = :id",
        {"id": _as_row_id(account_id)},
        engine=accounts_schema.ensure_tables(engine),
    )
    return row


def _locate(
    email: Optional[str],
    account_id: Any = None,
    engine: Any = None,
) -> Optional[Dict[str, Any]]:
    """定位要改的那一行：有邮箱按邮箱，有行标识按行标识，两者都没有才回落到主账号。

    邮箱与行标识是这张表上的两条唯一键，先给哪个就按哪个定位，不互相顶替：
    只给行标识时不能再落到主账号，那样改的是另一行。定位不到答 ``None``，
    是否停手由调用方定（:func:`_patch` 给了行标识就报错）。
    """
    if email:
        return accounts_schema.get(str(email), engine=_prepare(engine))
    if account_id is not None:
        return _row_by_id(account_id, engine=_prepare(engine))
    return accounts_schema.primary(engine=_prepare(engine))


def _given_identity(email: Optional[str], account_id: Any, entry: str) -> Tuple[str, Any]:
    """鉴权入口的前置条件：邮箱与行标识必须给一个，缺了就停手报错。"""
    if email is not None and str(email).strip():
        return str(email).strip(), None
    if account_id is not None and str(account_id).strip():
        return None, account_id
    raise MissingAccountIdentity(f"{entry} 缺少账号标识：要 email 或 account_id，不回落到主账号")


def _locate_by_identity(
    email: Optional[str],
    account_id: Any,
    engine: Any = None,
    entry: str = "",
) -> Optional[Dict[str, Any]]:
    """按调用方给的标识定位一行；缺标识抛 :class:`MissingAccountIdentity`，定位不到答 ``None``。"""
    guarded_email, guarded_id = _given_identity(email, account_id, entry)
    return _locate(guarded_email, guarded_id, engine=engine)


def _primary_row(engine: Any = None) -> Optional[Dict[str, Any]]:
    """主账号那一行：只给 ``primary_*`` 入口用。"""
    return accounts_schema.primary(engine=_prepare(engine))


def _patch(
    email: Optional[str],
    values: Dict[str, Any],
    engine: Any = None,
    account_id: Any = None,
) -> bool:
    """改一行：先定位再按定位到的邮箱改，给了标识却定位不到就停手报错。

    邮箱与行标识都是调用方点名的目标：给了哪一个却定位不到，说明那一行已经不存在，
    这时静默回落（或不报错地返回 ``False``）会让「改密、关验证器」这类安全动作被丢掉，
    前台还以为成功了，所以一律抛 :class:`AccountRowNotFound`。
    两个标识都没给且表里一行都没有，是「尚未引导」，保持原有的「什么都没发生」语义。
    """
    row = _locate(email, account_id, engine=engine)
    if row is None:
        if email is not None and str(email).strip():
            raise AccountRowNotFound(
                f"运营账号 {str(email).strip()} 定位不到：不改动任何一行（不回落到主账号）"
            )
        if account_id is not None and str(account_id).strip():
            raise AccountRowNotFound(
                f"运营账号行 {account_id} 定位不到：不改动任何一行（不回落到主账号）"
            )
        return False
    target_email = str(row.get("email") or "").strip().lower()
    if not target_email:
        return False
    return accounts_schema.update(target_email, values, engine=engine) > 0


def _password_matches(row: Optional[Dict[str, Any]], plain: str) -> bool:
    return password_tool.verify_password(plain, str((row or {}).get("password_hash") or ""))


def verify_password(
    plain: str,
    engine: Any = None,
    email: Optional[str] = None,
    account_id: Any = None,
) -> bool:
    """按标识校验一个账号的口令；缺标识即报错。定位不到这一行时按「口令不对」答否。"""
    return _password_matches(
        _locate_by_identity(email, account_id, engine=engine, entry="verify_password"), plain
    )


def primary_verify_password(plain: str, engine: Any = None) -> bool:
    """主账号的口令校验：名字写明作用对象，不靠省略参数达成。"""
    return _password_matches(_primary_row(engine), plain)


def set_password(
    plain: str,
    *,
    must_change_password: bool,
    engine: Any = None,
    actor: Optional[str] = None,
    email: Optional[str] = None,
    account_id: Any = None,
) -> None:
    _patch(
        email,
        {
            "password_hash": password_tool.hash_password(plain),
            "must_change_password": 1 if must_change_password else 0,
        },
        engine=engine,
        account_id=account_id,
    )


def set_must_change(
    flag: bool,
    engine: Any = None,
    actor: Optional[str] = None,
    email: Optional[str] = None,
    account_id: Any = None,
) -> None:
    _patch(email, {"must_change_password": 1 if flag else 0}, engine=engine, account_id=account_id)


def _secret_of(row: Optional[Dict[str, Any]]) -> Optional[str]:
    return auth_service.decrypt_secret(str((row or {}).get("totp_secret") or "")) or None


def totp_secret(
    engine: Any = None,
    email: Optional[str] = None,
    account_id: Any = None,
) -> Optional[str]:
    """按标识取动态口令种子；缺标识即报错。"""
    return _secret_of(_locate_by_identity(email, account_id, engine=engine, entry="totp_secret"))


def primary_totp_secret(engine: Any = None) -> Optional[str]:
    """主账号的动态口令种子：名字写明作用对象。"""
    return _secret_of(_primary_row(engine))


def set_totp_secret(
    secret: str,
    *,
    enabled: bool,
    engine: Any = None,
    actor: Optional[str] = None,
    email: Optional[str] = None,
    account_id: Any = None,
) -> None:
    _patch(
        email,
        {
            "totp_secret": auth_service.encrypt_secret(totp_tool.normalize_secret(secret)),
            "totp_enabled": 1 if enabled else 0,
        },
        engine=engine,
        account_id=account_id,
    )


def clear_totp_secret(
    *,
    engine: Any = None,
    actor: Optional[str] = None,
    email: Optional[str] = None,
    account_id: Any = None,
) -> None:
    """关闭动态验证器：种子一并清掉，行里只剩「未启用」。

    留着种子等于在库里长期保留一份能直接生效的第二因素，重新启用本就要重新扫码，
    因此这里连种子一起清空；再开启必须走一次完整绑定。
    """
    _patch(email, {"totp_secret": "", "totp_enabled": 0}, engine=engine, account_id=account_id)


def _version_of(row: Optional[Dict[str, Any]]) -> int:
    return _as_int((row or {}).get("token_version"))


def session_version(
    engine: Any = None,
    email: Optional[str] = None,
    account_id: Any = None,
) -> int:
    """按标识读会话版本：改密后递增，已签发的令牌按版本比对失效；缺标识即报错。"""
    return _version_of(_locate_by_identity(email, account_id, engine=engine, entry="session_version"))


def primary_session_version(engine: Any = None) -> int:
    """主账号的会话版本：名字写明作用对象。"""
    return _version_of(_primary_row(engine))


def _bump_predicate(
    email: Optional[str],
    account_id: Any,
    engine: Any = None,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """要自增的那一行：给了邮箱按邮箱，给了行标识按行标识，都没给按主账号。

    答（谓词, 报错时点名用的那一行标识）；表里一行都没有时谓词答 ``None``。
    这里只定「改哪一行」，版本算成多少一律交给库。
    """
    if email:
        return {"email": str(email).strip().lower()}, str(email).strip()
    if account_id is not None:
        return {"id": _as_row_id(account_id)}, str(account_id).strip()
    primary = accounts_schema.primary(engine=engine)
    if primary is None:
        return None, ""
    return {"id": primary.get("id")}, str(primary.get("email") or "")


def _bump_atomic(
    where: Dict[str, Any],
    label: str,
    engine: Any = None,
) -> Optional[int]:
    """自增与回读落在同一段事务里：一条语句算完，再把落库后的那一版读回来。

    列自己加一（``token_version = token_version + 1``），读与写之间没有可插入的窗口，
    两个请求同时进来就是两次自增、拿到两个不同的版本。返回值取事务内回读的结果，
    不用「读到的值加一」充数。谓词命不中任何一行答 ``None``。
    """
    target = accounts_schema.ensure_tables(engine)
    conditions = " AND ".join(f"`{name}` = :where_{name}" for name in where)
    params = {f"where_{name}": value for name, value in where.items()}
    statement = (
        f"UPDATE {accounts_schema.TABLE} "
        f"SET `token_version` = `token_version` + 1, `updated_at` = :updated_at "
        f"WHERE {conditions}"
    )
    read_back = f"SELECT `token_version` FROM {accounts_schema.TABLE} WHERE {conditions}"
    with target.begin() as conn:
        changed = int(conn.execute(text(statement), dict(params, updated_at=fusion_db.now_iso())).rowcount or 0)
        if changed <= 0:
            return None
        row = conn.execute(text(read_back), params).first()
        if row is None:
            raise AccountRowNotFound(f"运营账号 {label} 自增后读不回版本：本次递增作废")
        return _as_int(row[0])


def bump_session_version(
    actor: Optional[str] = None,
    engine: Any = None,
    email: Optional[str] = None,
    account_id: Any = None,
) -> int:
    """递增一次会话版本，返回落库后的新版本；递增由库一次算完，不读出来再加。

    带上标识却一行都命不中时停手报错，不写别的行。没给标识时按主账号递增，
    表里一行都没有答 0（尚未引导）。返回值是回读的落库结果，不是算出来的数。
    """
    target = _prepare(engine)
    where, label = _bump_predicate(email, account_id, engine=target)
    if where is None:
        return 0
    version = _bump_atomic(where, label, engine=target)
    if version is None:
        raise AccountRowNotFound(f"运营账号 {label} 定位不到：会话版本不递增，也不写别的行")
    return version


def lock_seconds_left(account: Optional[AdminAccount] = None, engine: Any = None) -> int:
    current = account if account is not None else load(engine=engine)
    if current is None:
        return 0
    until = _parse_iso(current.locked_until)
    if until is None:
        return 0
    left = (until - _now()).total_seconds()
    return max(0, int(round(left)))


def _count_failure(row: Optional[Dict[str, Any]], engine: Any = None) -> Tuple[int, str]:
    """把一次失败记到定位到的这一行：库里加一格，阈值按落库后的值判。

    计数由库端一条语句算完（``failed_count = failed_count + 1``），回读与锁定判定都在
    同一段事务里，没有「先读 N、再写 N+1」的窗口：两条并发失败登录各加一格，
    不会同时读到 N 又都写回 N+1 而少计一次，锁号阈值也就不会永远够不到。
    行里没有邮箱时什么都不写（那行本来就不是运营账号）。
    """
    target_email = str((row or {}).get("email") or "").strip().lower()
    if not target_email:
        return 0, ""
    target = accounts_schema.ensure_tables(engine)
    table = accounts_schema.TABLE
    bump = (
        f"UPDATE {table} SET `failed_count` = `failed_count` + 1, `updated_at` = :updated_at "
        f"WHERE `email` = :email"
    )
    read_back = f"SELECT `failed_count`, `locked_until` FROM {table} WHERE `email` = :email"
    lock = (
        f"UPDATE {table} SET `locked_until` = :locked_until, `updated_at` = :updated_at "
        f"WHERE `email` = :email"
    )
    with target.begin() as conn:
        changed = int(
            conn.execute(
                text(bump), {"email": target_email, "updated_at": fusion_db.now_iso()}
            ).rowcount
            or 0
        )
        if changed <= 0:
            raise AccountRowNotFound(f"运营账号 {target_email} 失败计数定位不到：本次不计入")
        after = conn.execute(text(read_back), {"email": target_email}).first()
        if after is None:
            raise AccountRowNotFound(f"运营账号 {target_email} 计数后读不回这一行：本次不计入")
        count = _as_int(after[0])
        locked_until = str(after[1] or "")
        if count >= MAX_FAILURES:
            locked_until = (_now() + timedelta(minutes=LOCK_MINUTES)).isoformat()
            conn.execute(
                text(lock),
                {
                    "email": target_email,
                    "locked_until": locked_until,
                    "updated_at": fusion_db.now_iso(),
                },
            )
        return count, locked_until


def register_failure(
    engine: Any = None,
    email: Optional[str] = None,
    account_id: Any = None,
) -> Tuple[int, str]:
    """按标识累计一次失败；达到阈值时写入锁定截止时间并返回当时的时间串。

    缺标识即报错；标识指向的那一行不存在时（例如拿不存在的邮箱试登录）不写任何一行。
    """
    row = _locate_by_identity(email, account_id, engine=engine, entry="register_failure")
    if row is None:
        if account_id is not None and not email:
            raise AccountRowNotFound(
                f"运营账号行 {account_id} 定位不到：失败计数不累加，也不落到主账号"
            )
        return 0, ""
    return _count_failure(row, engine=engine)


def primary_register_failure(engine: Any = None) -> Tuple[int, str]:
    """主账号累计一次失败：名字写明作用对象。"""
    return _count_failure(_primary_row(engine), engine=engine)


def reset_failures(
    engine: Any = None,
    email: Optional[str] = None,
    account_id: Any = None,
) -> None:
    """按标识清零失败计数并解除锁定；缺标识即报错。"""
    _given_identity(email, account_id, "reset_failures")
    _patch(email, {"failed_count": 0, "locked_until": ""}, engine=engine, account_id=account_id)


def primary_reset_failures(engine: Any = None) -> None:
    """主账号清零失败计数并解除锁定：名字写明作用对象。"""
    _patch(None, {"failed_count": 0, "locked_until": ""}, engine=engine)


__all__ = [
    "ALL_PERMISSIONS",
    "AccountRowNotFound",
    "AdminAccount",
    "InvalidAccountIdentity",
    "LOCK_MINUTES",
    "MAX_FAILURES",
    "MissingAccountIdentity",
    "REASON_BAD_CREDENTIAL",
    "REASON_LOCKED",
    "REASON_TOTP_DISABLE",
    "ROLE_SUPER",
    "bump_session_version",
    "clear_totp_secret",
    "create",
    "load",
    "lock_seconds_left",
    "primary_account",
    "primary_register_failure",
    "primary_reset_failures",
    "primary_session_version",
    "primary_totp_secret",
    "primary_verify_password",
    "register_failure",
    "reset_failures",
    "reset_migration_state",
    "row_of",
    "session_version",
    "set_must_change",
    "set_password",
    "set_totp_secret",
    "totp_secret",
    "verify_password",
]
