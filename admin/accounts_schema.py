"""运营账号表：一行就是一个运营账号，运营端身份只认这张表。

建表语句由本模块的 ``DDL`` 声明，``sql/init.sql`` 也从这一份导出，代码里不留第二份列清单；
建表、缺列核对与幂等迁移都复用 ``admin.table_schema``，本模块只补取行、落行与改行。

列含义：``permissions`` 存权限点 JSON 数组（超管为空，权限点由角色隐含），
``password_hash`` 存口令散列，``totp_secret`` 存加密后的动态口令种子，
``failed_count`` / ``locked_until`` 是失败计数与锁定截止时刻，
``token_version`` 是会话版本（改密后递增，旧令牌随即失效）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.exc import IntegrityError

from admin import rbac
from admin import table_schema
from fusion import db as fusion_db

DDL = """
-- 运营账号表：运营端身份的唯一真源，一行一个账号。
-- 邮箱唯一；权限点存 JSON 数组，超管的权限点由角色隐含、这一列留空。
-- 时间列存 UTC ISO 串，与运营端参数表同一口径；重复执行不报错。

CREATE TABLE IF NOT EXISTS admin_accounts (
    id                   INTEGER NOT NULL AUTO_INCREMENT,
    email                VARCHAR(191) NOT NULL,
    role                 TEXT NOT NULL,
    permissions          JSON,
    password_hash        TEXT,
    totp_secret          TEXT,
    totp_enabled         INTEGER NOT NULL DEFAULT 0,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    failed_count         INTEGER NOT NULL DEFAULT 0,
    locked_until         TEXT,
    token_version        INTEGER NOT NULL DEFAULT 0,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    PRIMARY KEY (id)
);

CREATE UNIQUE INDEX uk_admin_accounts_email ON admin_accounts(email);
"""

TABLE = "admin_accounts"

TABLES: Tuple[str, ...] = (TABLE,)

COLUMNS: Tuple[str, ...] = (
    "id",
    "email",
    "role",
    "permissions",
    "password_hash",
    "totp_secret",
    "totp_enabled",
    "must_change_password",
    "failed_count",
    "locked_until",
    "token_version",
    "created_at",
    "updated_at",
)

SELECT_COLUMNS = ", ".join(COLUMNS)

BACKUP_SUFFIX = table_schema.BACKUP_SUFFIX

AccountsSchemaError = table_schema.TableSchemaError
ColumnsMissing = table_schema.ColumnsMissing


def match_search(table: str, statement: str) -> bool:
    return f"CREATE TABLE IF NOT EXISTS {table} " in statement


def declared() -> Tuple[Dict[str, List[str]], List[Tuple[str, str, List[str]]]]:
    return table_schema.declared(DDL, TABLES)


def expected_columns() -> Dict[str, List[str]]:
    return table_schema.expected_columns(DDL, TABLES)


def expected_indexes() -> List[Tuple[str, str, List[str]]]:
    return table_schema.expected_indexes(DDL, TABLES)


def missing_columns(engine: Any) -> Dict[str, List[str]]:
    return table_schema.missing_columns(engine, DDL, TABLES)


def is_ready(engine: Any) -> bool:
    return table_schema.is_ready(engine, DDL, TABLES)


def migrate(engine: Any, *, today: Optional[str] = None) -> Dict[str, Any]:
    """建表 + 建索引；返回本次实际新建的表、索引与列读数。"""
    return table_schema.migrate(engine, DDL, TABLES, today=today)


def default_engine() -> Any:
    from admin import store

    return store.get_engine()


def ensure_tables(engine: Any = None) -> Any:
    """读路径用的建表入口：同一引擎只跑一次，返回可继续使用的引擎。"""
    target = engine if engine is not None else default_engine()
    return table_schema.ensure_tables(target, DDL, TABLES)


def new_row(email: str, **values: Any) -> Dict[str, Any]:
    """一行账号的初始形态：调用方给哪几列就覆盖哪几列，其余取默认值。

    没给 ``role`` 就是最低权限：要超管的那两处（引导超管、遗留键迁移）都写明角色，
    不靠缺省值拿到最高权限。
    """
    now = fusion_db.now_iso()
    row: Dict[str, Any] = {
        "email": str(email or "").strip().lower(),
        "role": rbac.ROLE_USER,
        "permissions": None,
        "password_hash": None,
        "totp_secret": None,
        "totp_enabled": 0,
        "must_change_password": 0,
        "failed_count": 0,
        "locked_until": None,
        "token_version": 0,
        "created_at": now,
        "updated_at": now,
    }
    row.update(values)
    row["email"] = str(row["email"]).strip().lower()
    return row


def get(email: str, engine: Any = None) -> Optional[Dict[str, Any]]:
    """按邮箱取一行；邮箱一律按小写比对，表里存的也是小写。"""
    normalized = str(email or "").strip().lower()
    if not normalized:
        return None
    target = ensure_tables(engine)
    return fusion_db.fetch_one(
        f"SELECT {SELECT_COLUMNS} FROM {TABLE} WHERE email = :email",
        {"email": normalized},
        engine=target,
    )


def primary(engine: Any = None) -> Optional[Dict[str, Any]]:
    """没有指定邮箱时的取行口径：最早建的超级管理员，没有就取最早建的那一行。"""
    target = ensure_tables(engine)
    return fusion_db.fetch_one(
        f"SELECT {SELECT_COLUMNS} FROM {TABLE} "
        f"ORDER BY CASE WHEN role = :super THEN 0 ELSE 1 END, id LIMIT 1",
        {"super": "super_admin"},
        engine=target,
    )


#: 撞唯一键的 MySQL / MariaDB 错误码。
UNIQUE_VIOLATION_CODES = (1062, 1555, 2067)

#: 驱动不给错误码时靠正文认：pymysql 的两种写法都收在这里。
UNIQUE_VIOLATION_MARKERS = ("duplicate entry", "duplicate key")


def _error_code(exc: Any) -> Optional[int]:
    """取方言错误码：先看驱动挂在异常上的几个属性，再退回 ``args[0]``（pymysql 只给这个）。"""
    orig = getattr(exc, "orig", None)
    for name in ("errno",):
        raw = getattr(orig, name, None)
        if isinstance(raw, int):
            return raw
    args = getattr(orig, "args", ())
    if args and isinstance(args[0], int):
        return args[0]
    return None


def _is_unique_violation(exc: Any) -> bool:
    """这次完整性错误是唯一键冲突吗；错误码优先，驱动不给码再看正文。"""
    code = _error_code(exc)
    if code is not None:
        return code in UNIQUE_VIOLATION_CODES
    message = str(getattr(exc, "orig", None) or exc).lower()
    return any(marker in message for marker in UNIQUE_VIOLATION_MARKERS)


def _conflicts_on_email(exc: Any, email: str, engine: Any) -> bool:
    """撞的是邮箱那一行吗：唯一键冲突且这一行确实已在库里，两样都成立才算。"""
    if not _is_unique_violation(exc):
        return False
    return get(email, engine=engine) is not None


def insert(row: Dict[str, Any], engine: Any = None) -> bool:
    """插入一行；邮箱已存在时不插，返回 ``False``（唯一索引是最后一道闸）。

    判定这张闸的就是写入本身：一条 ``INSERT`` 撞上邮箱唯一键，就在这条语句里回滚并交回
    ``False``，先查后插的窗口不存在，两个并发调用只会有一个拿到 ``True``。
    「邮箱已存在」以外的失败照原样抛出——非唯一键的完整性错误、显式重复的行标识、
    连接错误都不在这一处吞掉。
    """
    target = ensure_tables(engine)
    normalized = str(row.get("email") or "").strip().lower()
    if not normalized:
        raise ValueError("运营账号邮箱不能为空")
    payload = {name: row.get(name) for name in COLUMNS if name in row}
    payload["email"] = normalized
    payload.setdefault("created_at", fusion_db.now_iso())
    payload["updated_at"] = fusion_db.now_iso()
    try:
        fusion_db.insert_row(TABLE, payload, [name for name in COLUMNS if name in payload], engine=target)
    except IntegrityError as exc:
        if _conflicts_on_email(exc, normalized, target):
            return False
        raise
    return True


def update(email: str, values: Dict[str, Any], engine: Any = None) -> int:
    """按邮箱改一行；``updated_at`` 由这里补，调用方不必每次自己写。"""
    normalized = str(email or "").strip().lower()
    if not normalized:
        return 0
    patch = {name: value for name, value in values.items() if name in COLUMNS}
    if not patch:
        return 0
    patch["updated_at"] = fusion_db.now_iso()
    target = ensure_tables(engine)
    return fusion_db.update_row(TABLE, patch, {"email": normalized}, engine=target)


def count(engine: Any = None) -> int:
    target = ensure_tables(engine)
    row = fusion_db.fetch_one(f"SELECT COUNT(*) AS total FROM {TABLE}", engine=target) or {}
    return int(row.get("total") or 0)


__all__ = [
    "AccountsSchemaError",
    "BACKUP_SUFFIX",
    "COLUMNS",
    "ColumnsMissing",
    "DDL",
    "SELECT_COLUMNS",
    "TABLE",
    "TABLES",
    "count",
    "declared",
    "default_engine",
    "ensure_tables",
    "expected_columns",
    "expected_indexes",
    "get",
    "insert",
    "is_ready",
    "match_search",
    "migrate",
    "missing_columns",
    "new_row",
    "primary",
    "update",
]
