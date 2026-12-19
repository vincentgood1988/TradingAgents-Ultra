"""订阅与支付三张表的建表与补列。

语句由本模块声明，列与索引从语句文本解析，不经过任何引擎；
建表执行语句原句，缺列按反射读回的列名判断后补齐，索引按**定义**比对后再落库。
重复执行不报错，整个过程不删任何数据行。
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError

from admin import large_text, sqlfile
from fusion import db as fusion_db

LOGGER = logging.getLogger(__name__)

TABLES: Tuple[str, ...] = ("subscription_plan", "user_subscription", "payment_order")

#: 存渠道回执原文的表与列：正文会超过 MySQL 的 TEXT 上限，列要放宽到 LONGTEXT。
PAYMENT_TABLE = "payment_order"
LARGE_TEXT_COLUMNS: Tuple[str, ...] = ("raw_payload",)

DDL = """
-- 订阅与支付三张表（MySQL 8 口径）。
-- 金额列一律整数存「分」，时间列一律 TEXT 存 UTC 的 ISO 串。
-- 全部语句可重复执行；套餐下架用 enabled=0，任何数据行都不做物理删除。

CREATE TABLE IF NOT EXISTS subscription_plan (
  id            VARCHAR(191) NOT NULL,
  name          TEXT    NOT NULL,
  period_unit   TEXT    NOT NULL,
  period_count  INTEGER NOT NULL DEFAULT 1,
  price_cents   INTEGER NOT NULL,
  sort_order    INTEGER NOT NULL DEFAULT 0,
  enabled       INTEGER NOT NULL DEFAULT 1,
  description   TEXT,
  created_at    TEXT    NOT NULL,
  updated_at    TEXT    NOT NULL,
  PRIMARY KEY (id)
);
CREATE INDEX idx_plan_enabled_sort ON subscription_plan(enabled, sort_order);

CREATE TABLE IF NOT EXISTS user_subscription (
  id          VARCHAR(191) NOT NULL,
  user_id     VARCHAR(191) NOT NULL,
  plan_id     TEXT    NOT NULL,
  status      VARCHAR(191) NOT NULL,
  source      TEXT    NOT NULL,
  started_at  TEXT    NOT NULL,
  expires_at  VARCHAR(191) NOT NULL,
  revoked_at  TEXT,
  created_at  TEXT    NOT NULL,
  PRIMARY KEY (id)
);
CREATE INDEX idx_sub_user   ON user_subscription(user_id);
CREATE INDEX idx_sub_status ON user_subscription(status, expires_at);

CREATE TABLE IF NOT EXISTS payment_order (
  id             VARCHAR(191) NOT NULL,
  trade_id       VARCHAR(191) NOT NULL,
  user_id        VARCHAR(191) NOT NULL,
  plan_id        TEXT,
  channel_code   TEXT    NOT NULL,
  channel_txn_id TEXT,
  amount_cents   INTEGER NOT NULL,
  currency       VARCHAR(191) NOT NULL DEFAULT 'CNY',
  status         VARCHAR(191) NOT NULL,
  -- 待支付有效期：下单时写入「下单时刻 + 30 分钟」，调度关单按这一列判定。
  -- 默认值取纪元时刻：任何没写下单窗口的行都按「已过期」处理，不留 NULL 语义歧义。
  -- 本项目无老库，这里不写迁移脚本，直接改建表语句。
  expires_at     VARCHAR(191) NOT NULL DEFAULT '1970-01-01T00:00:00.000000+00:00',
  paid_at        TEXT,
  refunded_at    TEXT,
  -- 渠道回执原文会超过 64KB：TEXT 在 MySQL 上装不下，放宽到 LONGTEXT（4GB）。
  raw_payload    LONGTEXT,
  created_at     VARCHAR(191) NOT NULL,
  PRIMARY KEY (id)
);
-- 幂等键只取 NOT NULL 列：下单未收到渠道回执时 channel_txn_id 为空，
-- 唯一索引里的空值互不相等，带上它等于在订单刚创建那一刻把幂等关掉。
-- 这条索引按「定义」判存在：旧库里 4 列的 uk_order_idem 会被删掉按新定义重建。
-- 名字没变不等于定义没变，只按名字判会让旧库静默沿用那条坏索引。
CREATE UNIQUE INDEX uk_order_idem ON payment_order(trade_id, user_id, amount_cents);
CREATE INDEX idx_order_user   ON payment_order(user_id);
CREATE INDEX idx_order_status ON payment_order(status, created_at);
-- 关单扫描按 (status, expires_at) 取到期行：只有 status 前缀那条索引仍要把全部待支付扫一遍。
CREATE INDEX idx_order_expiry ON payment_order(status, expires_at);
"""

_lock = threading.RLock()
_cached: Tuple[List[str], "sqlfile.Shape"] | None = None


class BillingSchemaError(RuntimeError):
    """建表或补列无法完成。"""


def _parse():
    global _cached
    with _lock:
        if _cached is not None:
            return _cached
        statements = sqlfile.split_statements(DDL)
        try:
            shape = sqlfile.parse(statements)
        except sqlfile.SqlTextError as exc:
            raise BillingSchemaError(str(exc)) from exc
        missing = [name for name in TABLES if name not in shape[0]]
        if missing:
            raise BillingSchemaError("建表语句缺少表：" + "、".join(missing))
        _cached = (statements, shape)
    return _cached


def expected_columns() -> Dict[str, List[str]]:
    return {name: [column for column, _definition in columns] for name, columns in _parse()[1][0].items()}


def expected_indexes() -> List[Tuple[str, str, List[str]]]:
    """语句里声明的索引：表名、索引名、列名。"""
    return [(table, name, list(names)) for table, name, names, _unique in _parse()[1][1]]


def _existing_tables(conn: Any) -> set:
    return fusion_db.table_names(conn)


def _columns(conn: Any, table: str) -> List[str]:
    return fusion_db.column_names(conn, table)


IndexDefinition = Tuple[Tuple[str, ...], bool]


def _row_definition(row: Any, unique: bool) -> Optional[IndexDefinition]:
    """反射回来的一行写成本模块的定义；``column_names`` 读不到时答 ``None``。"""
    columns = row.get("column_names")
    if columns is None:
        return None
    return (tuple(str(item) for item in columns), unique)


def _index_state(conn: Any, table: str) -> Dict[str, Optional[IndexDefinition]]:
    """库里已建索引的定义：名字 → （列名序列, 是否唯一）；定义读不到时值为 ``None``。

    只按名字判存在会把旧定义当成已建：索引名没变、列集变了，建索引语句里的
    ``IF NOT EXISTS`` 就成了静默空操作，坏索引一直坏着，谁也不会收到提示。
    列集读不到的索引仍留在状态里（值为 ``None``）：名字在、定义不明，比对必然判成不一致，
    于是走「删掉按新定义重建」。既不拿读不到的定义当成「已一致」，也不会拿一条裸
    ``CREATE INDEX`` 去撞一个同名旧索引（那会直接报「已存在」）。

    唯一索引在库里是索引，反射却分两条路给：MySQL 8.4 上 ``get_indexes()`` 与
    ``get_unique_constraints()`` 都会给同一个名字。只读一条路就等于「库里有、这里看不见」，
    于是照着「没有」去建，撞上同名对象直接报 1061。
    两条路都读、按名字合并：唯一约束一路读到的等价于（列集, ``unique=True``）。
    两路都读不到才算「没有」；同名两路都有时，定义一致才算同一个对象，不一致就停手，
    不拿其中一条去蒙另一条；任一路读不到列集（``None``）时结果就是定义不明（``None``），
    走「删掉按新定义重建」，不拿另一条路读到的列集替它圆场。
    """
    indexes = fusion_db.read_structure(
        lambda: inspect(conn).get_indexes(table), f"{table} 的索引定义", absent=[]
    )
    uniques = fusion_db.read_structure(
        lambda: inspect(conn).get_unique_constraints(table), f"{table} 的唯一约束定义", absent=[]
    )
    state: Dict[str, Optional[IndexDefinition]] = {}
    for row in indexes:
        name = str(row.get("name") or "")
        if not name:
            continue
        state[name] = _row_definition(row, bool(row.get("unique")))
    for row in uniques:
        name = str(row.get("name") or "")
        if not name:
            continue
        found = _row_definition(row, True)
        if name not in state:
            state[name] = found
            continue
        known = state[name]
        if known is not None and found is not None and known != found:
            raise BillingSchemaError(
                f"{table} 的 {name} 两条反射路线读到的定义不一致"
                f"（索引 {_describe(known)}，唯一约束 {_describe(found)}），"
                "本迁移停手：先人工核对库里到底是哪一个，不按其中一条继续建"
            )
        if known is None or found is None:
            state[name] = None
    return state


def _describe(definition: Optional[IndexDefinition]) -> str:
    """索引定义写成人看得懂的一句，用于「库内是什么、应为是什么」的提示。"""
    if definition is None:
        return "列集读不到"
    columns, unique = definition
    return ("唯一索引" if unique else "普通索引") + "（" + "、".join(columns) + "）"


def _create_index_sql(name: str, table: str, definition: IndexDefinition) -> str:
    """按解析出的定义拼建索引语句：拼法与其余模块共用 ``fusion.db.create_index_sql``。

    ``IF NOT EXISTS`` 由 ``_reconcile_index`` 的存在性判断替代，不再交给库去判：
    MySQL 8 不认这个子句（error 1064），而那句「建了就当成功」正是静默空操作的来源。
    列名一律加反引号（``key``、``rank`` 这类保留字裸写会被 MySQL 当关键字），这一点也在
    共用拼法里，本模块不另留一份。
    """
    columns, unique = definition
    return fusion_db.create_index_sql(table, name, columns, unique=unique)


def _is_already_exists(exc: Exception) -> bool:
    """库在说「这个索引已经有了」：反射漏读时，只有这个错误能把「漏读」与真失败分开。"""
    message = str(exc).lower()
    return "already exists" in message or "duplicate key name" in message


def _drop_index_sql(conn: Any, table: str, name: str) -> str:
    """删索引：方言差异（MySQL 要带表名且不认 ``IF EXISTS``）共用 ``fusion.db`` 那一种写法。"""
    return fusion_db.drop_index_sql(table, name)


def _reconcile_index(conn: Any, statement: str) -> Optional[Tuple[str, str]]:
    """把一条建索引语句落到库上，返回（索引名, 做了什么）；不是建索引语句返回 ``None``。

    比对的是定义而不是名字：列集或唯一性任一处不同，就先把旧索引删掉再按新定义建。
    定义已经一致时一条语句都不发，所以第二遍执行不会重建、也不会报错。
    """
    match = sqlfile.INDEX_RE.match(statement.strip())
    if match is None:
        return None
    name = match.group(2)
    table = match.group(3)
    wanted: IndexDefinition = (
        tuple(part.strip().strip("`") for part in match.group(4).split(",") if part.strip()),
        bool(match.group(1)),
    )
    try:
        present = _index_state(conn, table)
    except fusion_db.SchemaReflectionError as exc:
        raise BillingSchemaError(
            f"索引 {name}（{table}）的现有定义读不到，本迁移停手"
            f"（不按「没有这个索引」继续建）：{exc}"
        ) from exc
    if present.get(name) == wanted:
        return (name, "present")
    if name in present:
        conn.execute(text(_drop_index_sql(conn, table, name)))
        try:
            conn.execute(text(_create_index_sql(name, table, wanted)))
        except SQLAlchemyError as exc:
            # MySQL 的 DDL 自带提交，删掉那句不在事务里回滚得回来：这里必须炸得很响，
            # 把「唯一约束当前不存在」写进错误信息，别让日志停在「已删掉重建」上。
            raise BillingSchemaError(
                f"{table} 的索引 {name} 已按旧定义删除，但按新定义重建失败"
                f"（{type(exc).__name__}）：该唯一约束当前不存在，请立即人工重建"
                f"（{_describe(wanted)}）"
            ) from exc
        LOGGER.warning(
            "%s 上的索引 %s 与本次迁移的定义不一致（库内 %s，应为 %s），已删掉并按新定义重建成功",
            table,
            name,
            _describe(present.get(name)),
            _describe(wanted),
        )
        return (name, "rebuilt")
    try:
        conn.execute(text(_create_index_sql(name, table, wanted)))
    except SQLAlchemyError as exc:
        if not _is_already_exists(exc):
            raise
        # 反射没读到、库里却有同名索引：旧实现靠 IF NOT EXISTS 容忍这一种，这里同样不把
        # 启动打崩，但要把「没法核对定义」写在日志里，别当成建成功。
        LOGGER.warning(
            "%s 上的索引 %s 反射读不到，但库里已有同名索引（%s）：本次跳过，"
            "请核对它的定义是否与 %s 一致",
            table,
            name,
            type(exc).__name__,
            _describe(wanted),
        )
        return (name, "unverified")
    return (name, "created")


def missing_columns(engine: Any) -> Dict[str, List[str]]:
    """当前库还缺哪些列；整表不存在时返回该表的全部列名。"""
    expected = expected_columns()
    with engine.begin() as conn:
        existing = _existing_tables(conn)
        report: Dict[str, List[str]] = {}
        for table, columns in expected.items():
            if table not in existing:
                report[table] = list(columns)
                continue
            present = set(_columns(conn, table))
            lacking = [name for name in columns if name not in present]
            if lacking:
                report[table] = lacking
    return report


def is_ready(engine: Any) -> bool:
    return not missing_columns(engine)


def migrate(engine: Any) -> Dict[str, Any]:
    """建表 + 补列 + 建索引 + 放宽大文本列；返回本次实际新增的对象与三张表的列读数。"""
    statements, shape = _parse()
    with _lock:
        try:
            return _migrate_locked(engine, statements, shape)
        except fusion_db.SchemaReflectionError as exc:
            raise BillingSchemaError(f"读不到库结构，本迁移停手（不按「表不存在」继续建）：{exc}") from exc


def _migrate_locked(engine: Any, statements: List[str], shape: Any) -> Dict[str, Any]:
    tables = shape[0]
    created_tables: List[str] = []
    added_columns: Dict[str, List[str]] = {}
    created_indexes: List[str] = []
    rebuilt_indexes: List[str] = []
    with engine.begin() as conn:
        existing = _existing_tables(conn)
        for table in TABLES:
            if table not in existing:
                created_tables.append(table)
        present_columns = {table: set(_columns(conn, table)) for table in existing if table in TABLES}

        for statement in statements:
            if statement.upper().startswith("CREATE TABLE"):
                conn.execute(text(statement))

        for table in TABLES:
            for name, definition in tables[table]:
                if name in present_columns.get(table, set()):
                    continue
                if table in created_tables:
                    continue
                try:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {definition}"))
                except Exception as exc:  # noqa: BLE001 - 补列失败要说清是哪张表哪一列
                    raise BillingSchemaError(
                        f"{table}.{name} 补列失败（{type(exc).__name__}），请人工核对该表结构"
                    ) from exc
                added_columns.setdefault(table, []).append(name)

        for statement in statements:
            if statement.upper().startswith("CREATE TABLE"):
                continue
            outcome = _reconcile_index(conn, statement)
            if outcome is None:
                conn.execute(text(statement))
                continue
            name, action = outcome
            if action == "created":
                created_indexes.append(name)
            elif action == "rebuilt":
                rebuilt_indexes.append(name)

        snapshot = {table: _columns(conn, table) for table in TABLES}
        index_snapshot = {table: list(_index_state(conn, table)) for table in TABLES}

    widened = large_text.widen(engine, PAYMENT_TABLE, LARGE_TEXT_COLUMNS, logger=LOGGER)

    result = {
        "tables": list(TABLES),
        "created_tables": created_tables,
        "columns_added": added_columns,
        "indexes_created": created_indexes,
        "indexes_rebuilt": rebuilt_indexes,
        "columns_widened": widened,
        "columns": snapshot,
        "indexes": index_snapshot,
    }
    LOGGER.info(
        "订阅与支付建表完成：新建 %s 张表、补 %s 列、建 %s 个索引、按新定义重建 %s 个索引",
        len(created_tables),
        sum(len(value) for value in added_columns.values()),
        len(created_indexes),
        len(rebuilt_indexes),
    )
    return result


def ensure_billing_schema(engine: Any = None) -> Dict[str, Any]:
    """服务启动路径上的入口：默认落在运营端引擎。"""
    if engine is None:
        from admin import store

        engine = store.get_engine()
    return migrate(engine)


__all__ = [
    "BillingSchemaError",
    "DDL",
    "TABLES",
    "ensure_billing_schema",
    "expected_columns",
    "expected_indexes",
    "is_ready",
    "migrate",
    "missing_columns",
]
