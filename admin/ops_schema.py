"""运维四张表的建表与单行初始化。

语句由本模块的 ``DDL`` 声明；建表与缺列核对的实现落在 ``admin.table_schema``，
这里只声明建表语句、表清单与维护模式那一条初始行。
"""

from __future__ import annotations

import threading
from typing import Any, Dict, List, Optional, Tuple

from fusion import db as fusion_db
from sqlalchemy import text

from admin import table_schema

DDL = """
-- 运维四表：平台任务时间表与执行记录、系统日志、维护模式单行状态。
-- 时间一律 TEXT 存 UTC ISO；建表与建索引全部 IF NOT EXISTS，可重复执行。
-- 执行记录与系统日志只追加，不改不删。

CREATE TABLE IF NOT EXISTS platform_task_schedule (
  task_type   VARCHAR(191) NOT NULL,
  enabled     INTEGER NOT NULL DEFAULT 1,
  time_window TEXT,
  interval_sec INTEGER,
  trading_day_only INTEGER NOT NULL DEFAULT 1,
  updated_at  TEXT NOT NULL,
  updated_by  TEXT,
  PRIMARY KEY (task_type)
);

CREATE TABLE IF NOT EXISTS platform_task_run (
  id          VARCHAR(191) NOT NULL,
  task_type   VARCHAR(191) NOT NULL,
  status      VARCHAR(191) NOT NULL,
  started_at  VARCHAR(191) NOT NULL,
  finished_at TEXT,
  duration_ms INTEGER,
  message     TEXT,
  PRIMARY KEY (id)
);

CREATE INDEX idx_run_type ON platform_task_run(task_type, started_at);

CREATE INDEX idx_run_status ON platform_task_run(status, started_at);

CREATE TABLE IF NOT EXISTS system_log (
  id         VARCHAR(191) NOT NULL,
  level      VARCHAR(191) NOT NULL,
  source     VARCHAR(191) NOT NULL,
  message    TEXT NOT NULL,
  detail     TEXT,
  created_at VARCHAR(191) NOT NULL,
  PRIMARY KEY (id)
);

CREATE INDEX idx_syslog_level ON system_log(level, created_at);

CREATE INDEX idx_syslog_source ON system_log(source, created_at);

CREATE TABLE IF NOT EXISTS maintenance_state (
  id            INTEGER NOT NULL CHECK (id = 1),
  enabled       INTEGER NOT NULL DEFAULT 0,
  started_at    TEXT,
  expected_end  TEXT,
  scope         TEXT,
  allow_list    TEXT,
  notice        TEXT,
  updated_at    TEXT NOT NULL,
  updated_by    TEXT,
  PRIMARY KEY (id)
);
"""

SCHEDULE_TABLE = "platform_task_schedule"
RUN_TABLE = "platform_task_run"
LOG_TABLE = "system_log"
MAINTENANCE_TABLE = "maintenance_state"

TABLES: Tuple[str, ...] = (SCHEDULE_TABLE, RUN_TABLE, LOG_TABLE, MAINTENANCE_TABLE)

MAINTENANCE_ROW_ID = 1

_seeded: Dict[int, Any] = {}
_seed_lock = threading.Lock()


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
    """建表 + 建索引；返回本次实际新建的表、索引与每张表的列读数。"""
    return table_schema.migrate(engine, DDL, TABLES, today=today)


def seed_maintenance_row(engine: Any) -> None:
    """保证维护模式那条固定行存在；已有行时原样保留，不覆盖任何取值。"""
    columns = ("id", "enabled", "updated_at")
    statement = fusion_db.insert_ignore_sql(MAINTENANCE_TABLE, columns)
    with engine.begin() as conn:
        conn.execute(
            text(statement),
            {"id": MAINTENANCE_ROW_ID, "enabled": 0, "updated_at": fusion_db.now_iso()},
        )


def ensure_tables(engine: Any = None) -> Any:
    """读路径用的轻量入口：同一引擎只执行一次建表与初始行。"""
    target = engine if engine is not None else store_engine()
    table_schema.ensure_tables(target, DDL, TABLES)
    with _seed_lock:
        if _seeded.get(id(target)) is target:
            return target
    seed_maintenance_row(target)
    with _seed_lock:
        _seeded[id(target)] = target
    return target


def ensure_ops_schema(engine: Any = None) -> Dict[str, Any]:
    """服务启动路径上的入口：建四张表并补初始行。"""
    target = engine if engine is not None else store_engine()
    result = migrate(target)
    seed_maintenance_row(target)
    return result


def store_engine() -> Any:
    from admin import store

    return store.get_engine()


__all__ = [
    "LOG_TABLE",
    "MAINTENANCE_ROW_ID",
    "MAINTENANCE_TABLE",
    "DDL",
    "RUN_TABLE",
    "SCHEDULE_TABLE",
    "TABLES",
    "declared",
    "ensure_ops_schema",
    "ensure_tables",
    "expected_columns",
    "expected_indexes",
    "is_ready",
    "migrate",
    "missing_columns",
    "seed_maintenance_row",
]
