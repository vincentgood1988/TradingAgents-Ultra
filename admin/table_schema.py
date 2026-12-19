"""按建表语句建表与核对结构：各业务模块共用这一套实现。

语句由各模块以文本形式提供，列与索引由纯文本解析读出，不经过任何引擎；
迁移只建表与建索引，不删改任何数据行；既有表缺列时先留一份快照再报错停下。
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from admin import sqlfile
from fusion import db as fusion_db

BACKUP_SUFFIX = "_bak_"

#: 快照名被占用时最多往后换几个名字；同一天多次执行按这个上限逐个退让。
SNAPSHOT_ATTEMPTS = 16

#: 校验期中间表的名字里用这个标记：行数没对上的残表不叫备份，不会被当成证据。
CHECK_SUFFIX = "_check_"

LOGGER = logging.getLogger(__name__)

Shape = Tuple[Dict[str, List[str]], List[Tuple[str, str, List[str]]]]

_lock = threading.RLock()
_loaded: Dict[Any, Tuple[List[str], Shape]] = {}


class TableSchemaError(RuntimeError):
    """建表无法完成。"""


class ColumnsMissing(TableSchemaError):
    pass


class SnapshotRowsMismatch(TableSchemaError):
    """快照行数与源表对不上：这份证据不可信，不留。"""


def statements_of(ddl: Any) -> List[str]:
    """把建表语句切成可执行片段；也接受语句文件路径。"""
    if isinstance(ddl, Path):
        if not ddl.exists():
            raise TableSchemaError(f"建表语句缺失：{ddl}")
        return sqlfile.split_statements(ddl.read_text(encoding="utf-8"))
    return sqlfile.split_statements(str(ddl))


def load_shape(ddl: Any, tables: Sequence[str]) -> Tuple[List[str], Shape]:
    """读建表语句，一遍读出语句、列与索引；表存在性只在这里判一次。

    调用方要的每一张表都必须在语句里声明过，缺一张就停手。列与索引只从这一次解析里取，
    语句与列不会有第二条路径：一边按语句建、一边按另一份表名清单拼列的事情不会发生。
    """
    statements = statements_of(ddl)
    try:
        table_map, index_list, _clauses = sqlfile.shape(statements)
    except sqlfile.SqlTextError as exc:
        raise TableSchemaError(f"建表语句无法解析：{exc}") from exc
    absent = [table for table in tables if table not in table_map]
    if absent:
        raise TableSchemaError("建表语句缺少表：" + "、".join(absent))
    columns = {table: [name for name, _definition in table_map[table]] for table in tables}
    indexes = [
        (table, name, list(names)) for table, name, names, _unique in index_list if table in columns
    ]
    return statements, (columns, indexes)


def load_statements(ddl: Any, tables: Sequence[str]) -> List[str]:
    """只要语句清单时的入口：与列、索引共用同一遍解析与同一次存在性判定。"""
    return load_shape(ddl, tables)[0]


def columns_of(conn: Any, table: str) -> List[str]:
    return fusion_db.column_names(conn, table)


def index_names(conn: Any, table: str) -> List[str]:
    return fusion_db.index_names(conn, table)


def existing_tables(conn: Any) -> set:
    return fusion_db.table_names(conn)


def loaded(ddl: Any, tables: Sequence[str]) -> Tuple[List[str], Shape]:
    """语句与列、索引一起取，按（语句, 表）缓存复用：同一份 DDL 只解析一遍。"""
    key = (str(ddl), tuple(tables))
    with _lock:
        if key not in _loaded:
            _loaded[key] = load_shape(ddl, tables)
        return _loaded[key]


def declared(ddl: Any, tables: Sequence[str]) -> Shape:
    """读出语句声明的列与索引；走的是和语句清单同一份结果。"""
    return loaded(ddl, tables)[1]


def expected_columns(ddl: Any, tables: Sequence[str]) -> Dict[str, List[str]]:
    return {table: list(columns) for table, columns in declared(ddl, tables)[0].items()}


def expected_indexes(ddl: Any, tables: Sequence[str]) -> List[Tuple[str, str, List[str]]]:
    return [(table, name, list(columns)) for table, name, columns in declared(ddl, tables)[1]]


def missing_columns(engine: Any, ddl: Any, tables: Sequence[str]) -> Dict[str, List[str]]:
    """当前库还缺哪些列；整表不存在时返回该表的全部列名。"""
    report: Dict[str, List[str]] = {}
    expected = expected_columns(ddl, tables)
    with engine.begin() as conn:
        present_tables = existing_tables(conn)
        for table, columns in expected.items():
            if table not in present_tables:
                report[table] = list(columns)
                continue
            present = set(columns_of(conn, table))
            lacking = [name for name in columns if name not in present]
            if lacking:
                report[table] = lacking
    return report


def is_ready(engine: Any, ddl: Any, tables: Sequence[str]) -> bool:
    return not missing_columns(engine, ddl, tables)


def _stamp() -> str:
    """快照名里的时分秒：同一秒内多次执行靠名字后缀再区分。"""
    return datetime.now(timezone.utc).strftime("%H%M%S")


def snapshot_name(table: str, day: str, stamp: Optional[str] = None, attempt: int = 1) -> str:
    """快照表的候选名：``<表名>_bak_<日期>_<时分秒>``，撞名时按序号往后退。"""
    base = f"{table}{BACKUP_SUFFIX}{day}_{stamp or _stamp()}"
    return base if attempt <= 1 else f"{base}_{attempt}"


def _taken(conn: Any, name: str) -> bool:
    """这个名字是否已被占用：直接问库（information_schema），不信按连接缓存的反射结果。"""
    probe = (
        "SELECT COUNT(*) FROM information_schema.tables "
        "WHERE table_schema = DATABASE() AND table_name = :name"
    )
    return int(conn.execute(text(probe), {"name": name}).scalar() or 0) > 0


def _rows_in(conn: Any, table: str) -> int:
    return int(conn.execute(text(f"SELECT COUNT(*) FROM {fusion_db.quote_ident(table)}")).scalar() or 0)


def _copy_table(conn: Any, table: str, name: str) -> None:
    conn.execute(
        text(
            f"CREATE TABLE {fusion_db.quote_ident(name)} "
            f"AS SELECT * FROM {fusion_db.quote_ident(table)}"
        )
    )


def _is_name_taken(exc: Exception) -> bool:
    """建表失败是不是「这个名字已经有了」：两种方言的报错都认。"""
    message = str(getattr(exc, "orig", exc)).lower()
    if "already exists" in message:
        return True
    args = getattr(getattr(exc, "orig", None), "args", ())
    return bool(args) and str(args[0]) == "1050"


def _discard(conn: Any, name: str) -> None:
    """丢掉一张不可信的快照；删不掉也不改判，报错照上一条给。"""
    try:
        conn.execute(text(f"DROP TABLE {fusion_db.quote_ident(name)}"))
    except DBAPIError:  # noqa: BLE001 - 删不掉只影响清理，不改变已判定的结论
        LOGGER.warning("不可信的快照未能删除，请人工清理：%s", name)


def snapshot(conn: Any, table: str, day: str, *, stamp: Optional[str] = None) -> str:
    """动既有表之前先留一份整表快照，返回本次新建的快照表名。

    名字带当天日期与时分秒、撞名再带序号：同一天多跑几遍各留各的证据，不复用也不覆盖。
    名字已被占用就换下一个，建表本身失败且原因是撞名也换下一个——
    库里的建表错误不会被抛到启动路径上。数据先落在校验表里，行数对上了才改成快照名：
    行数对不上就报错，没通过校验的表不会顶着快照名留下。
    """
    stamp = stamp or _stamp()
    for attempt in range(1, SNAPSHOT_ATTEMPTS + 1):
        name = snapshot_name(table, day, stamp, attempt)
        # 校验表名带进程号与序号：别的进程留下的残表挤不掉这一遍的名字
        staging = f"{table}{CHECK_SUFFIX}{day}_{stamp}_{os.getpid()}_{attempt}"
        if _taken(conn, name):
            continue
        try:
            _copy_table(conn, table, staging)
        except DBAPIError as exc:
            if _is_name_taken(exc):
                continue
            raise
        try:
            copied = _rows_in(conn, staging)
            source = _rows_in(conn, table)
        except DBAPIError:
            _discard(conn, staging)
            raise
        if copied != source:
            _discard(conn, staging)
            raise SnapshotRowsMismatch(
                f"快照 {name} 行数 {copied} 与源表 {table} 行数 {source} 不一致，这张快照不留"
            )
        try:
            conn.execute(
                text(
                    f"ALTER TABLE {fusion_db.quote_ident(staging)} "
                    f"RENAME TO {fusion_db.quote_ident(name)}"
                )
            )
        except DBAPIError as exc:
            _discard(conn, staging)
            if _is_name_taken(exc):
                continue
            raise
        LOGGER.info("快照已留：%s（%s 行，源表 %s 行）", name, copied, source)
        return name
    raise TableSchemaError(f"快照名连续 {SNAPSHOT_ATTEMPTS} 个都被占用，没有留下快照：{table}")


def migrate(
    engine: Any,
    ddl: Any,
    tables: Sequence[str],
    *,
    today: Optional[str] = None,
) -> Dict[str, Any]:
    """建表 + 建索引；返回本次实际新建的表、索引与每张表的列读数。"""
    statements, (shape, _indexes) = loaded(ddl, tables)
    day = today or datetime.now(timezone.utc).strftime("%Y%m%d")
    with _lock:
        try:
            return _migrate_locked(engine, statements, shape, tables, day)
        except fusion_db.SchemaReflectionError as exc:
            raise TableSchemaError(f"读不到库结构，本迁移停手（不按「表不存在」继续建）：{exc}") from exc


def _migrate_locked(
    engine: Any,
    statements: Sequence[str],
    shape: Dict[str, List[str]],
    tables: Sequence[str],
    day: str,
) -> Dict[str, Any]:
    with engine.begin() as conn:
        present = existing_tables(conn)
        created_tables = [table for table in tables if table not in present]
        backups: List[str] = []
        lacking: Dict[str, List[str]] = {}
        for table in tables:
            if table in created_tables:
                continue
            absent = [name for name in shape[table] if name not in set(columns_of(conn, table))]
            if not absent:
                continue
            lacking[table] = absent
            backups.append(snapshot(conn, table, day))
        if lacking:
            detail = "；".join(f"{table}({','.join(names)})" for table, names in lacking.items())
            raise ColumnsMissing(
                f"既有表缺列，本迁移不自动改既有表：{detail}。快照已留：{'、'.join(backups)}"
            )
        before_indexes = {table: set(index_names(conn, table)) for table in present if table in tables}
        for statement in statements:
            fusion_db.apply_statement(conn, statement)
        created_indexes = [
            name
            for table in tables
            for name in index_names(conn, table)
            if name not in before_indexes.get(table, set())
        ]
        columns_snapshot = {table: columns_of(conn, table) for table in tables}
        index_snapshot = {table: index_names(conn, table) for table in tables}
    return {
        "tables": list(tables),
        "created_tables": created_tables,
        "backup_tables": backups,
        "indexes_created": created_indexes,
        "columns": columns_snapshot,
        "indexes": index_snapshot,
    }


def ensure_tables(engine: Any, ddl: Any, tables: Sequence[str]) -> Any:
    """读路径用的轻量入口：同一引擎只执行一次建表，不返回读数。"""
    return fusion_db.ensure_schema(load_statements(ddl, tables), engine)


__all__ = [
    "BACKUP_SUFFIX",
    "CHECK_SUFFIX",
    "ColumnsMissing",
    "Shape",
    "SNAPSHOT_ATTEMPTS",
    "SnapshotRowsMismatch",
    "TableSchemaError",
    "columns_of",
    "declared",
    "ensure_tables",
    "existing_tables",
    "expected_columns",
    "expected_indexes",
    "index_names",
    "is_ready",
    "load_shape",
    "load_statements",
    "loaded",
    "migrate",
    "missing_columns",
    "snapshot",
    "snapshot_name",
    "statements_of",
]
