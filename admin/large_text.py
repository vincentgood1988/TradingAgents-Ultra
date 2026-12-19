"""把「存第三方原始响应」的文本列从有上限的 TEXT 放宽到 LONGTEXT。

MySQL 的 TEXT 上限是 64KB：写超长正文就是 1406（Data too long），整行插不进去，而写端
多半只把它当一次普通异常跳过——进程活着、健康检查绿、数据却永远不更新。

放宽只认调用方点名的列：业务列跟着变成大对象只会多占行外存储，查询跟着变慢。
建表语句改了不等于老库会变宽（`CREATE TABLE IF NOT EXISTS` 对已有表是空操作），
所以这里在 MySQL 上查一遍现有类型，仍然是窄 TEXT 的才下发 MODIFY，已经是 LONGTEXT 就跳过，
整段可以反复执行。
"""

from __future__ import annotations

import logging
import threading
import weakref
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from fusion import db as fusion_db

LOGGER = logging.getLogger(__name__)

#: 放宽后的目标类型：MySQL 上限 4GB。
LARGE_TEXT = "LONGTEXT"

#: 有宽度上限、需要放宽的那几档文本类型；``longtext`` 不在其中（已经是目标类型）。
#: 其余类型一律不动也不猜：类型不是预期的那几档时说到底是哪一档，让人先核对。
NARROW_TEXT_TYPES = ("tinytext", "text", "mediumtext")

#: 一次放宽的两种动作，落进返回值供调用方与用例读。
ACTION_WIDENED = "widened"
ACTION_LONG_TEXT = "longtext"

#: 读现有列的那条查询：MySQL 系才有 information_schema，``DATABASE()`` 即当前库。
COLUMNS_SQL = (
    "SELECT column_name AS column_name, data_type AS data_type, is_nullable AS is_nullable, "
    "column_default AS column_default, extra AS extra, column_comment AS column_comment, "
    "character_set_name AS character_set_name, collation_name AS collation_name "
    "FROM information_schema.columns "
    "WHERE table_schema = DATABASE() AND table_name = :table"
)


class LargeTextError(RuntimeError):
    """这次不放宽：点名的列读不到，或它根本不是有上限的文本列。停手，不猜。"""


#: 同一引擎同一批列只查一次库：读端每次请求都会走建表入口，每请求一条 information_schema
#: 查询是白花的。键是引擎对象本身（弱引用），引擎没了记账跟着消失。
_done: "weakref.WeakKeyDictionary[Any, Dict[Tuple[str, Tuple[str, ...]], Dict[str, str]]]" = (
    weakref.WeakKeyDictionary()
)
_lock = threading.Lock()


def reset_cache() -> None:
    """清掉「同一引擎同一批列只查一次库」的记账；用例要真跑第二遍时用。"""
    with _lock:
        _done.clear()


@contextmanager
def _connection(target: Any) -> Iterator[Any]:
    """引擎开一段事务，连接直接用；引擎与连接两种入参走同一条实现。"""
    if isinstance(target, Connection):
        yield target
        return
    with target.begin() as conn:
        yield conn


def widen(
    target: Any,
    table: str,
    columns: Sequence[str],
    *,
    logger: Optional[Any] = None,
) -> Dict[str, str]:
    """把 ``columns`` 里仍是窄 TEXT 的列改成 LONGTEXT，返回「列名 → 本次动作」。

    动作两种：``widened`` 这次真改了、``longtext`` 本来就是（跳过）。
    """
    wanted = tuple(dict.fromkeys(str(name) for name in columns))
    if not wanted:
        raise LargeTextError(f"{table} 没点名要放宽哪几列：没有列名就不动库")
    # 记账只按引擎做：连接是一次事务的临时对象，挂在它身上的记账谁也复用不到。
    cacheable = isinstance(target, Engine)
    if cacheable:
        known = _cached(target, table, wanted)
        if known is not None:
            return dict(known)
    result = _widen_mysql(target, table, wanted, logger=logger)
    if cacheable:
        _remember(target, table, wanted, result)
    return dict(result)


def _cached(engine: Any, table: str, columns: Tuple[str, ...]) -> Optional[Dict[str, str]]:
    with _lock:
        known = _done.get(engine)
        return None if known is None else known.get((table, columns))


def _remember(engine: Any, table: str, columns: Tuple[str, ...], result: Dict[str, str]) -> None:
    with _lock:
        _done.setdefault(engine, {})[(table, columns)] = dict(result)


def _widen_mysql(
    target: Any,
    table: str,
    columns: Tuple[str, ...],
    *,
    logger: Optional[Any] = None,
) -> Dict[str, str]:
    """真下发的那一段：先读现有类型，窄 TEXT 才 MODIFY，其余按实情回报。"""
    log = logger if logger is not None else LOGGER
    result: Dict[str, str] = {}
    with _connection(target) as conn:
        rows = conn.execute(text(COLUMNS_SQL), {"table": table}).mappings().all()
        state = {str(row["column_name"]): row for row in rows}
        if not state:
            raise LargeTextError(f"{table} 的列读不到（表还没建出来？）：放宽无从下手")
        for name in columns:
            row = state.get(name)
            if row is None:
                raise LargeTextError(f"{table} 上没有 {name} 这一列：放宽无从下手，先核对库与语句是否一致")
            data_type = str(row["data_type"] or "").lower()
            if data_type == LARGE_TEXT.lower():
                result[name] = ACTION_LONG_TEXT
                continue
            if data_type not in NARROW_TEXT_TYPES:
                raise LargeTextError(
                    f"{table}.{name} 现在的类型是 {data_type}，不是有上限的文本列："
                    "本次不按猜测改它，先核对库里的实际情况"
                )
            conn.execute(text(_modify_sql(table, name, row)))
            result[name] = ACTION_WIDENED
            log.warning(
                "%s.%s 从 %s 放宽到 %s：原来的宽度装不下第三方原文时，整行会写不进去（1406）",
                table,
                name,
                data_type,
                LARGE_TEXT,
            )
    return result


def _quote_table(table: str) -> str:
    """表名与列名同一口径加反引号：``schema.table`` 拆成两段各加一次。

    表名也可能撞上 MySQL 8 的保留字（``rank``、``key``、``groups``），不加引号整条 ``ALTER``
    报 1064；它跑在建表与迁移路径上，错在这里整个启动流程就失败。``information_schema`` 那句查询的
    ``table`` 仍是裸名：那里是绑定的参数值，不是标识符位。
    """
    segments: List[str] = []
    for part in str(table).split("."):
        name = part.strip()
        if len(name) > 1 and name.startswith("`") and name.endswith("`"):
            name = name[1:-1]
        segments.append(fusion_db.quote_ident(name))
    return ".".join(segments)


def _modify_sql(table: str, name: str, row: Any) -> str:
    """按原列的可空性、字符集、排序规则、默认值、注释重写一句 MODIFY：放宽类型不许顺手改掉别的属性。

    顺序照 MySQL 的列定义语法：字符集与排序规则紧跟类型，可空性、默认值、注释排在它们之后。
    """
    parts = [f"ALTER TABLE {_quote_table(table)} MODIFY {fusion_db.quote_ident(name)} {LARGE_TEXT}"]
    charset = str(row["character_set_name"] or "")
    collation = str(row["collation_name"] or "")
    if charset:
        parts.append(f"CHARACTER SET {charset}")
    if collation:
        parts.append(f"COLLATE {collation}")
    parts.append("NULL" if str(row["is_nullable"] or "").upper() == "YES" else "NOT NULL")
    default = row["column_default"]
    if default is not None:
        if "DEFAULT_GENERATED" not in str(row["extra"] or "").upper():
            raise LargeTextError(
                f"{table}.{name} 带字面量默认值 {default!r}，文本列不该有它："
                "重写这句话会丢掉或写坏它，先人工核对再放宽"
            )
        parts.append(f"DEFAULT ({default})")
    comment = str(row["column_comment"] or "")
    if comment:
        parts.append("COMMENT '" + comment.replace("'", "''") + "'")
    return " ".join(parts)
