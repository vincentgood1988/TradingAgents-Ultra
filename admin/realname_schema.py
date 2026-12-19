"""实名认证表的建表：语句由本模块的 ``DDL`` 声明。

建表、索引与缺列核对的实现落在 ``admin.table_schema``，这里只声明本模块的建表语句与表清单。
迁移只建表与建索引，不删改任何数据行。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from admin import table_schema

DDL = """
-- 实名认证审核：一条用户只有一条实名记录，同一个身份证号不能绑两个账号。
-- 姓名与身份证号 Fernet 加密，另存 HMAC 索引做去重（不可逆），明文只留身份证尾号 4 位。
-- 时间一律 TEXT 存 UTC ISO，重复执行不报错。

CREATE TABLE IF NOT EXISTS realname_verification (
  id                 VARCHAR(191) NOT NULL,
  user_id            VARCHAR(191) NOT NULL,
  real_name_enc      TEXT NOT NULL,
  id_card_no_enc     TEXT NOT NULL,
  id_card_no_hmac    VARCHAR(191) NOT NULL,
  id_card_tail       TEXT NOT NULL,
  status             VARCHAR(191) NOT NULL,
  reject_reason      TEXT,
  reviewer_id        TEXT,
  reviewed_at        TEXT,
  created_at         VARCHAR(191) NOT NULL,
  PRIMARY KEY (id)
);

CREATE UNIQUE INDEX uk_realname_user    ON realname_verification(user_id);

CREATE UNIQUE INDEX uk_realname_hmac    ON realname_verification(id_card_no_hmac);

CREATE INDEX idx_realname_status ON realname_verification(status, created_at);
"""

TABLE = "realname_verification"
TABLES: Tuple[str, ...] = (TABLE,)

BACKUP_SUFFIX = table_schema.BACKUP_SUFFIX

RealnameSchemaError = table_schema.TableSchemaError
ColumnsMissing = table_schema.ColumnsMissing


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


def ensure_tables(engine: Any = None) -> Any:
    """读路径用的轻量入口：同一引擎只执行一次建表。"""
    if engine is None:
        engine = _store_engine()
    return table_schema.ensure_tables(engine, DDL, TABLES)


def migrate(engine: Any, *, today: Optional[str] = None) -> Dict[str, Any]:
    """建表 + 建索引；返回本次实际新建的表、索引与每张表的列读数。"""
    return table_schema.migrate(engine, DDL, TABLES, today=today)


def _store_engine() -> Any:
    from admin import store

    return store.get_engine()


def ensure_realname_schema(engine: Any = None) -> Dict[str, Any]:
    """服务启动路径上的入口：默认落在运营端引擎。"""
    if engine is None:
        engine = _store_engine()
    return migrate(engine)


__all__ = [
    "BACKUP_SUFFIX",
    "ColumnsMissing",
    "DDL",
    "RealnameSchemaError",
    "TABLE",
    "TABLES",
    "declared",
    "ensure_realname_schema",
    "ensure_tables",
    "expected_columns",
    "expected_indexes",
    "is_ready",
    "migrate",
    "missing_columns",
]
