"""运营端四张表的读写骨架：引擎注入、按需建表、配置键与两类日志写入。

表由本模块的 ``DDL`` 一次性声明，这里只负责执行与读写，
不再维护第二份 DDL。引擎默认取底座引擎，测试可注入独立引擎。
"""

from __future__ import annotations

import threading
from typing import Any, Dict, List, Mapping, Optional

from admin import sqlfile
from fusion import db as fusion_db

DDL = """
-- 运营端基础四表（MySQL 8 口径）。
-- 时间列一律存 UTC 的 ISO 串，与 fusion/db.py 的 now_iso() 同一口径；
-- 建表全部带 IF NOT EXISTS，可重复执行，本目录不落列迁移。

CREATE TABLE IF NOT EXISTS admin_config (
    `key`      VARCHAR(191) NOT NULL,
    `value`    TEXT,
    is_secret  INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    updated_by TEXT,
    PRIMARY KEY (`key`)
);

CREATE TABLE IF NOT EXISTS admin_audit_log (
    id          INTEGER NOT NULL AUTO_INCREMENT,
    actor       TEXT,
    action      TEXT NOT NULL,
    target      TEXT,
    before_json TEXT,
    after_json  TEXT,
    ip          TEXT,
    created_at  VARCHAR(191) NOT NULL,
    PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS admin_login_log (
    id         INTEGER NOT NULL AUTO_INCREMENT,
    email      VARCHAR(191),
    ip         TEXT,
    ua         TEXT,
    result     TEXT NOT NULL,
    reason     TEXT,
    created_at VARCHAR(191) NOT NULL,
    PRIMARY KEY (id)
);

CREATE TABLE IF NOT EXISTS admin_captcha (
    id         VARCHAR(191) NOT NULL,
    answer     TEXT NOT NULL,
    expires_at VARCHAR(191) NOT NULL,
    used       INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX idx_admin_login_log_email ON admin_login_log (email, created_at);
CREATE INDEX idx_admin_captcha_expires ON admin_captcha (expires_at);
CREATE INDEX idx_admin_audit_log_created ON admin_audit_log (created_at);
"""

CONFIG_TABLE = "admin_config"

#: ``admin_config`` 的键列与值列：``key`` 是 MySQL 的保留字、``value`` 是它的关键字，
#: 裸写进语句就是 1064。拼 SQL 时一律用这三个常量，不再手打列名：
#: 列清单用 ``CONFIG_KEY, CONFIG_VALUE``（各自是单列标识符），列表形态才用 ``CONFIG_COLUMNS``。
CONFIG_KEY = fusion_db.quote_ident("key")
CONFIG_VALUE = fusion_db.quote_ident("value")
CONFIG_COLUMNS = fusion_db.quote_columns(("key", "value"))

AUDIT_TABLE = "admin_audit_log"
LOGIN_TABLE = "admin_login_log"
CAPTCHA_TABLE = "admin_captcha"

_engine_override: Any = None
_statements: Optional[List[str]] = None
_statements_lock = threading.Lock()


def set_engine(engine: Any) -> None:
    """注入引擎（测试或独立进程使用）；传 None 回到底座引擎。"""
    global _engine_override
    _engine_override = engine


def engine_override() -> Any:
    """只回注入的引擎；没注入返回 ``None``，让调用方自己决定回落口径。"""
    return _engine_override


def get_engine() -> Any:
    if _engine_override is not None:
        return _engine_override
    from api.database import engine

    return engine


def schema_statements() -> List[str]:
    """切开本模块声明的建表语句，去掉空段与纯注释段；结果缓存复用。"""
    global _statements
    with _statements_lock:
        if _statements is None:
            _statements = sqlfile.split_statements(DDL)
        return _statements


def ensure_schema(engine: Any = None) -> Any:
    """建表；同一引擎只执行一次，重复调用不报错。"""
    return fusion_db.ensure_schema(schema_statements(), engine if engine is not None else get_engine())


def fetch_all(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> List[Dict[str, Any]]:
    target = engine if engine is not None else get_engine()
    ensure_schema(target)
    return fusion_db.fetch_all(sql, params=params, engine=target)


def fetch_one(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> Optional[Dict[str, Any]]:
    rows = fetch_all(sql, params=params, engine=engine)
    return rows[0] if rows else None


def execute(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> int:
    target = engine if engine is not None else get_engine()
    ensure_schema(target)
    return fusion_db.execute(sql, params, engine=target)


def config_get(key: str, engine: Any = None) -> Optional[str]:
    row = fetch_one(
        f"SELECT {CONFIG_VALUE} FROM {CONFIG_TABLE} WHERE {CONFIG_KEY} = :key",
        {"key": key},
        engine=engine,
    )
    if not row:
        return None
    return "" if row.get("value") is None else str(row.get("value"))


def config_get_many(prefix: str, engine: Any = None) -> Dict[str, str]:
    rows = fetch_all(
        f"SELECT {CONFIG_COLUMNS} FROM {CONFIG_TABLE} WHERE {CONFIG_KEY} LIKE :prefix",
        {"prefix": f"{prefix}%"},
        engine=engine,
    )
    return {str(row["key"]): "" if row.get("value") is None else str(row.get("value")) for row in rows}


def config_set(
    key: str,
    value: Any,
    *,
    secret: bool = False,
    actor: Optional[str] = None,
    engine: Any = None,
) -> None:
    """按键 upsert 一个参数项；``is_secret`` 标记密文项，供后续读取侧掩码。"""
    target = engine if engine is not None else get_engine()
    execute(
        fusion_db.upsert_sql(
            CONFIG_TABLE,
            ("key", "value", "is_secret", "updated_at", "updated_by"),
            conflict_columns=("key",),
            update_columns=("value", "is_secret", "updated_at", "updated_by"),
        ),
        {
            "key": key,
            "value": "" if value is None else str(value),
            "is_secret": 1 if secret else 0,
            "updated_at": fusion_db.now_iso(),
            "updated_by": actor,
        },
        engine=engine,
    )


def config_delete(key: str, engine: Any = None) -> int:
    return execute(f"DELETE FROM {CONFIG_TABLE} WHERE {CONFIG_KEY} = :key", {"key": key}, engine=engine)


def write_login_log(
    email: Optional[str],
    result: str,
    reason: Optional[str],
    *,
    ip: Optional[str] = None,
    ua: Optional[str] = None,
    engine: Any = None,
) -> None:
    execute(
        f"INSERT INTO {LOGIN_TABLE} (email, ip, ua, result, reason, created_at) "
        "VALUES (:email, :ip, :ua, :result, :reason, :created_at)",
        {
            "email": email,
            "ip": ip,
            "ua": ua,
            "result": result,
            "reason": reason or "",
            "created_at": fusion_db.now_iso(),
        },
        engine=engine,
    )


def write_audit(
    actor: Optional[str],
    action: str,
    target: Optional[str] = None,
    *,
    before: Any = None,
    after: Any = None,
    ip: Optional[str] = None,
    engine: Any = None,
) -> None:
    execute(
        f"INSERT INTO {AUDIT_TABLE} (actor, action, target, before_json, after_json, ip, created_at) "
        "VALUES (:actor, :action, :target, :before_json, :after_json, :ip, :created_at)",
        {
            "actor": actor,
            "action": action,
            "target": target,
            "before_json": None if before is None else fusion_db.dump_json(before),
            "after_json": None if after is None else fusion_db.dump_json(after),
            "ip": ip,
            "created_at": fusion_db.now_iso(),
        },
        engine=engine,
    )


def create_captcha(captcha_id: str, answer_hash: str, expires_at: str, engine: Any = None) -> None:
    execute(
        f"INSERT INTO {CAPTCHA_TABLE} (id, answer, expires_at, used, created_at) "
        "VALUES (:id, :answer, :expires_at, 0, :created_at)",
        {
            "id": captcha_id,
            "answer": answer_hash,
            "expires_at": expires_at,
            "created_at": fusion_db.now_iso(),
        },
        engine=engine,
    )


def get_captcha(captcha_id: str, engine: Any = None) -> Optional[Dict[str, Any]]:
    return fetch_one(f"SELECT * FROM {CAPTCHA_TABLE} WHERE id = :id", {"id": captcha_id}, engine=engine)


def mark_captcha_used(captcha_id: str, engine: Any = None) -> int:
    """一次性消费：只对未用过的行生效，重复调用第二次影响 0 行。"""
    return execute(
        f"UPDATE {CAPTCHA_TABLE} SET used = 1 WHERE id = :id AND used = 0",
        {"id": captcha_id},
        engine=engine,
    )


def purge_expired_captcha(before_iso: str, engine: Any = None) -> int:
    return execute(
        f"DELETE FROM {CAPTCHA_TABLE} WHERE expires_at < :before",
        {"before": before_iso},
        engine=engine,
    )


__all__ = [
    "CAPTCHA_TABLE",
    "CONFIG_TABLE",
    "LOGIN_TABLE",
    "AUDIT_TABLE",
    "DDL",
    "config_delete",
    "config_get",
    "config_get_many",
    "config_set",
    "create_captcha",
    "engine_override",
    "ensure_schema",
    "execute",
    "fetch_all",
    "fetch_one",
    "get_captcha",
    "get_engine",
    "mark_captcha_used",
    "purge_expired_captcha",
    "schema_statements",
    "set_engine",
    "write_audit",
    "write_login_log",
]
