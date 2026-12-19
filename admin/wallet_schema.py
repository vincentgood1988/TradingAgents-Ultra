"""邀请、佣金、钱包与提现七张表的建表：语句由本模块的 ``DDL`` 声明。

建表、索引与缺列核对的实现落在 ``admin.table_schema``，这里只声明本模块的建表语句与表清单。
迁移只建表与建索引，不删改任何数据行；既有表缺列时先留快照再报错停下。
``wallet_ledger`` 的 ``(kind, ref_id)`` 是唯一键：两列按 MySQL 的键列口径写 ``VARCHAR(191)``，
不靠前缀索引；流水类型与 ``ref_id``（提现单号 / 佣金编号）都在这个宽度内。
银行卡是唯一例外：老部署里那张表带的是非唯一的 ``idx_card_user`` 和一人多卡的行，
不先把它们折掉，唯一索引根本建不出来。折行与换索引由 :func:`migrate` 收在同一个事务里：
核对 → 快照 → 收敛 → 删旧索引 → 建唯一索引 → 提交，任一步失败整体回滚，卡行一行不动。
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

from admin import table_schema
from fusion import db as fusion_db

LOGGER = logging.getLogger(__name__)

DDL = """
-- 邀请关系、佣金、钱包与提现七张表
-- 金额一律 INTEGER 存「分」，时间一律 TEXT 存 UTC ISO，重复执行不报错

CREATE TABLE IF NOT EXISTS invite_record (
  id              VARCHAR(191) NOT NULL,
  inviter_user_id VARCHAR(191) NOT NULL,
  invitee_user_id VARCHAR(191) NOT NULL,
  bound_at        TEXT NOT NULL,
  first_paid_at   TEXT,
  is_effective    INTEGER NOT NULL DEFAULT 0,
  created_at      TEXT NOT NULL,
  PRIMARY KEY (id)
);

CREATE UNIQUE INDEX uk_invitee ON invite_record(invitee_user_id);

CREATE INDEX idx_inviter ON invite_record(inviter_user_id);

CREATE TABLE IF NOT EXISTS commission_profile (
  user_id           VARCHAR(191) NOT NULL,
  locked_tier       INTEGER NOT NULL DEFAULT 0,
  effective_invitee INTEGER NOT NULL DEFAULT 0,
  updated_at        TEXT NOT NULL,
  PRIMARY KEY (user_id)
);

CREATE TABLE IF NOT EXISTS commission_record (
  id              VARCHAR(191) NOT NULL,
  inviter_user_id VARCHAR(191) NOT NULL,
  invitee_user_id TEXT NOT NULL,
  order_id        VARCHAR(191) NOT NULL,
  order_amount_cents INTEGER NOT NULL,
  ratio_bp        INTEGER NOT NULL,
  amount_cents    INTEGER NOT NULL,
  status          VARCHAR(191) NOT NULL,
  unlock_at       TEXT,
  settled_at      TEXT,
  created_at      TEXT NOT NULL,
  PRIMARY KEY (id)
);

CREATE INDEX idx_comm_inviter ON commission_record(inviter_user_id, status);

CREATE UNIQUE INDEX uk_comm_order ON commission_record(order_id);

CREATE TABLE IF NOT EXISTS wallet_account (
  user_id        VARCHAR(191) NOT NULL,
  balance_cents  INTEGER NOT NULL DEFAULT 0,
  frozen_cents   INTEGER NOT NULL DEFAULT 0,
  updated_at     TEXT NOT NULL,
  PRIMARY KEY (user_id)
);

CREATE TABLE IF NOT EXISTS wallet_ledger (
  id           VARCHAR(191) NOT NULL,
  user_id      VARCHAR(191) NOT NULL,
  kind         VARCHAR(191) NOT NULL,
  amount_cents INTEGER NOT NULL,
  balance_after_cents INTEGER NOT NULL,
  ref_id       VARCHAR(191),
  remark       TEXT,
  created_at   VARCHAR(191) NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_ledger_kind_ref (kind, ref_id)
);

CREATE INDEX idx_ledger_user ON wallet_ledger(user_id, created_at);

CREATE TABLE IF NOT EXISTS withdraw_bank_card (
  id              VARCHAR(191) NOT NULL,
  user_id         VARCHAR(191) NOT NULL,
  holder_name_enc TEXT NOT NULL,
  card_no_enc     TEXT NOT NULL,
  card_tail       TEXT NOT NULL,
  bank_name       TEXT,
  created_at      TEXT NOT NULL,
  PRIMARY KEY (id)
);

CREATE UNIQUE INDEX uk_card_user ON withdraw_bank_card(user_id);

CREATE TABLE IF NOT EXISTS withdraw_request (
  id             VARCHAR(191) NOT NULL,
  user_id        VARCHAR(191) NOT NULL,
  amount_cents   INTEGER NOT NULL,
  card_id        TEXT NOT NULL,
  status         VARCHAR(191) NOT NULL,
  reviewer_id    TEXT,
  large_reviewer_id TEXT,
  reject_reason  TEXT,
  voucher_path   TEXT,
  created_at     VARCHAR(191) NOT NULL,
  reviewed_at    TEXT,
  paid_at        TEXT,
  PRIMARY KEY (id)
);

CREATE INDEX idx_withdraw_status ON withdraw_request(status, created_at);

CREATE INDEX idx_withdraw_user ON withdraw_request(user_id);
"""

TABLES: Tuple[str, ...] = (
    "invite_record",
    "commission_profile",
    "commission_record",
    "wallet_account",
    "wallet_ledger",
    "withdraw_bank_card",
    "withdraw_request",
)

BACKUP_SUFFIX = table_schema.BACKUP_SUFFIX

#: 银行卡表与它在新老两版里的索引名：``uk_card_user`` 是声明的那条，``idx_card_user`` 是老部署留下的。
CARD_TABLE = "withdraw_bank_card"
CARD_UNIQUE_INDEX = "uk_card_user"
LEGACY_CARD_INDEX = "idx_card_user"

WalletSchemaError = table_schema.TableSchemaError
ColumnsMissing = table_schema.ColumnsMissing

_lock = threading.RLock()


def match_search(table: str, statement: str) -> bool:
    return f"CREATE TABLE IF NOT EXISTS {table} " in statement


def declared() -> Tuple[Dict[str, List[str]], List[Tuple[str, str, List[str]]]]:
    return table_schema.declared(DDL, TABLES)


def expected_columns() -> Dict[str, List[str]]:
    return table_schema.expected_columns(DDL, TABLES)


def expected_indexes() -> List[Tuple[str, str, List[str]]]:
    return table_schema.expected_indexes(DDL, TABLES)


def existing_tables(conn: Any) -> set:
    return table_schema.existing_tables(conn)


def missing_columns(engine: Any) -> Dict[str, List[str]]:
    return table_schema.missing_columns(engine, DDL, TABLES)


def is_ready(engine: Any) -> bool:
    return table_schema.is_ready(engine, DDL, TABLES)


def _drop_index_sql(name: str) -> str:
    """删老索引：MySQL 的 ``DROP INDEX`` 要带表名（语句拼法与 ``fusion.db`` 那份同一口径）。"""
    return fusion_db.drop_index_sql(CARD_TABLE, f"`{name}`")


def _duplicated_rows(conn: Any) -> List[Any]:
    """同一 user 有多行的那些 user：核对阶段拿它判要不要留快照，收敛阶段按它逐个数删。"""
    return conn.execute(
        text(f"SELECT user_id FROM {CARD_TABLE} GROUP BY user_id HAVING COUNT(*) > 1")
    ).fetchall()


def _collapse_duplicates(conn: Any) -> Dict[str, int]:
    """同一 user 只留最新一行：老部署里一人多卡的那些行，除最新一行外全删掉。"""
    duplicated = _duplicated_rows(conn)
    users = 0
    rows = 0
    for found in duplicated:
        ids = [
            str(row[0])
            for row in conn.execute(
                text(
                    f"SELECT id FROM {CARD_TABLE} WHERE user_id = :user_id "
                    "ORDER BY created_at DESC, id DESC"
                ),
                {"user_id": found[0]},
            ).fetchall()
        ]
        stale = ids[1:]
        if not stale:
            continue
        params = {f"id{index}": value for index, value in enumerate(stale)}
        marks = ", ".join(f":{name}" for name in params)
        conn.execute(text(f"DELETE FROM {CARD_TABLE} WHERE id IN ({marks})"), params)
        users += 1
        rows += len(stale)
    return {"users": users, "rows": rows}


def _drop_legacy_index(conn: Any) -> bool:
    """删掉老部署那条非唯一索引；返回本次是否真删了。"""
    if LEGACY_CARD_INDEX not in fusion_db.index_names(conn, CARD_TABLE):
        return False
    conn.execute(text(_drop_index_sql(LEGACY_CARD_INDEX)))
    return True


def _leave_snapshots(engine: Any, tables: List[str], day: str) -> List[str]:
    """先留整表快照并单独提交：后面哪一步硬停，这份证据都留得下。

    每张表各建一张带时分秒的新快照表：同一天再跑一遍也各留一张新的，不复用也不覆盖旧的。
    """
    with engine.begin() as conn:
        return [table_schema.snapshot(conn, table, day) for table in tables]


def migrate(engine: Any, *, today: Optional[str] = None) -> Dict[str, Any]:
    """建表 + 建索引；返回本次实际新建的表、索引与每张表的列读数。

    顺序固定：核对 → 快照 → 收敛 → 删旧索引 → 建唯一索引 → 提交。核对与提交之间任何一步失败，
    卡行整体回滚、一行不动；被收敛掉的行留有快照，快照表名同时写进 ``card_index`` 与日志。
    没东西可收敛、也没有老索引的那一遍不留快照，各计数都归零；真要动行的那一遍留一张新快照，
    既有表缺列而停手的那一路同样逐表各留一张。MySQL 的 DDL 会隐式提交，那一库上失败时以快照为复原依据。
    """
    statements, (shape, _indexes) = table_schema.loaded(DDL, TABLES)
    day = today or datetime.now(timezone.utc).strftime("%Y%m%d")
    with _lock:
        try:
            return _migrate_locked(engine, statements, shape, day)
        except fusion_db.SchemaReflectionError as exc:
            raise table_schema.TableSchemaError(
                f"读不到库结构，本迁移停手（不按「表不存在」继续建）：{exc}"
            ) from exc


def _migrate_locked(engine: Any, statements: List[str], shape: Dict[str, List[str]], day: str) -> Dict[str, Any]:
    with engine.connect() as conn:
        present = table_schema.existing_tables(conn)
        created_tables = [table for table in TABLES if table not in present]
        lacking: Dict[str, List[str]] = {}
        for table in TABLES:
            if table in created_tables:
                continue
            absent = [name for name in shape[table] if name not in set(table_schema.columns_of(conn, table))]
            if absent:
                lacking[table] = absent
        card_here = CARD_TABLE in present
        duplicated = len(_duplicated_rows(conn)) if card_here else 0
        legacy = card_here and LEGACY_CARD_INDEX in fusion_db.index_names(conn, CARD_TABLE)
    if lacking:
        detail = "；".join(f"{table}({','.join(names)})" for table, names in lacking.items())
        backups = _leave_snapshots(engine, list(lacking), day)
        raise ColumnsMissing(
            f"既有表缺列，本迁移不自动改既有表：{detail}。快照已留：{'、'.join(backups)}"
        )
    backup = _leave_snapshots(engine, [CARD_TABLE], day)[0] if duplicated or legacy else None
    with engine.begin() as conn:
        if card_here and backup is None:
            if _duplicated_rows(conn) or LEGACY_CARD_INDEX in fusion_db.index_names(conn, CARD_TABLE):
                raise WalletSchemaError(
                    "银行卡表在核对与收敛之间出现了多行或老索引，本次一行不动；重跑一次即可补上快照再收敛"
                )
        folded = _collapse_duplicates(conn) if card_here else {"users": 0, "rows": 0}
        dropped = _drop_legacy_index(conn) if card_here else False
        indexes_before_unique = fusion_db.index_names(conn, CARD_TABLE) if card_here else []
        before_indexes = {table: set(table_schema.index_names(conn, table)) for table in present if table in TABLES}
        fusion_db.apply_statements(conn, statements)
        created_indexes = [
            name
            for table in TABLES
            for name in table_schema.index_names(conn, table)
            if name not in before_indexes.get(table, set())
        ]
        columns_snapshot = {table: table_schema.columns_of(conn, table) for table in TABLES}
        index_snapshot = {table: table_schema.index_names(conn, table) for table in TABLES}
    if folded["rows"] or dropped:
        LOGGER.info(
            "银行卡索引收敛完成：删老索引=%s，收敛 %s 个用户 %s 行，快照表=%s",
            dropped,
            folded["users"],
            folded["rows"],
            backup,
        )
    return {
        "tables": list(TABLES),
        "created_tables": created_tables,
        "backup_tables": [backup] if backup else [],
        "indexes_created": created_indexes,
        "columns": columns_snapshot,
        "indexes": index_snapshot,
        "card_index": {
            "dropped": dropped,
            "deduped_users": folded["users"],
            "deduped_rows": folded["rows"],
            "indexes_before_unique": indexes_before_unique,
            "snapshot": backup,
        },
    }


def ensure_wallet_schema(engine: Any = None) -> Dict[str, Any]:
    """服务启动路径上的入口：默认落在运营端引擎。"""
    if engine is None:
        from admin import store

        engine = store.get_engine()
    return migrate(engine)


__all__ = [
    "BACKUP_SUFFIX",
    "CARD_TABLE",
    "CARD_UNIQUE_INDEX",
    "ColumnsMissing",
    "DDL",
    "TABLES",
    "WalletSchemaError",
    "declared",
    "ensure_wallet_schema",
    "expected_columns",
    "expected_indexes",
    "existing_tables",
    "is_ready",
    "LEGACY_CARD_INDEX",
    "match_search",
    "migrate",
    "missing_columns",
]
