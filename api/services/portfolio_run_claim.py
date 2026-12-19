"""两条定时分析路径的当日认领台账（去重的唯一判据）。

底座定时任务与 fusion 持仓任务都会分析「同一用户、同一标的、同一交易日」这份持仓。
两条路径在执行前都到这里认领同一行：

- ``(user_id, symbol, trade_date)`` 有唯一键，谁先插入谁执行；
- 后来者读到已有行，拿到 ``claimed=False`` 与覆盖方 / 报告号，由调用点记「已被覆盖」；
- 上一次执行为 ``failed`` 时允许另一条路径接管，避免失败把当天的分析吞掉。

本模块只做认领与结果回写，不跑分析、不扣配额、不碰报告表。
"""

from __future__ import annotations

import threading
import weakref
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, Optional
from uuid import uuid4

from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

SOURCE_SCHEDULED = "scheduled"
SOURCE_FUSION = "fusion"

STATUS_CLAIMED = "claimed"
STATUS_SUBMITTED = "submitted"
STATUS_SUCCESS = "success"
STATUS_FAILED = "failed"

SOURCE_LABELS = {
    SOURCE_SCHEDULED: "底座定时任务",
    SOURCE_FUSION: "持仓定时任务",
}

#: 已确认建过表的引擎：弱引用记账，换引擎（新临时库）自动重来一次。
_ready: "weakref.WeakKeyDictionary[Any, bool]" = weakref.WeakKeyDictionary()
_lock = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _engine_of(target: Any) -> Any:
    """Session → 它绑定的引擎；引擎原样返回。"""
    if isinstance(target, Session):
        return target.get_bind()
    bind = getattr(target, "get_bind", None)
    return bind() if callable(bind) else target


def ensure_schema(engine: Any) -> Any:
    """按需建台账表；同一引擎只执行一次。"""
    if engine is None:
        return engine
    bind = getattr(engine, "engine", None) or engine
    try:
        with _lock:
            if _ready.get(bind):
                return engine
    except TypeError:  # 少数连接对象不可弱引用：退化成每次都执行幂等建表
        bind = None
    from api.database import PortfolioAnalysisRunDB

    PortfolioAnalysisRunDB.__table__.create(bind=engine, checkfirst=True)
    if bind is not None:
        with _lock:
            _ready[bind] = True
    return engine


@contextmanager
def _connection(target: Any) -> Iterator[Any]:
    """Session 用它的连接（事务归调用方），引擎自己开一段事务。"""
    ensure_schema(_engine_of(target))
    if isinstance(target, Session):
        yield target.connection()
        return
    with target.begin() as conn:
        yield conn


def _table():
    from api.database import PortfolioAnalysisRunDB

    return PortfolioAnalysisRunDB.__table__


def _key(user_id: str, symbol: str, trade_date: str):
    table = _table()
    return (
        (table.c.user_id == str(user_id))
        & (table.c.symbol == str(symbol))
        & (table.c.trade_date == str(trade_date))
    )


def _row_of(conn: Any, user_id: str, symbol: str, trade_date: str) -> Optional[Dict[str, Any]]:
    table = _table()
    row = conn.execute(select(table).where(_key(user_id, symbol, trade_date))).mappings().first()
    return dict(row) if row is not None else None


def _result(claimed: bool, row: Optional[Dict[str, Any]], source: str) -> Dict[str, Any]:
    return {
        "claimed": claimed,
        "source": (row or {}).get("source") or source,
        "status": (row or {}).get("status") or "",
        "job_id": (row or {}).get("job_id"),
    }


def claim(
    target: Any,
    *,
    user_id: str,
    symbol: str,
    trade_date: str,
    source: str,
    job_id: Optional[str] = None,
) -> Dict[str, Any]:
    """认领一次当日分析。

    返回 ``{"claimed": bool, "source", "status", "job_id"}``；``claimed=False`` 时
    ``source`` / ``job_id`` 是覆盖这条认领的那条路径与它的报告号。上一次状态为
    ``failed`` 时允许接管（条件更新，按 ``rowcount`` 判），并发下仍只有一个赢家。
    """
    table = _table()
    now = _now()
    with _connection(target) as conn:
        row = _row_of(conn, user_id, symbol, trade_date)
        if row is None:
            try:
                conn.execute(
                    insert(table).values(
                        id=str(uuid4()),
                        user_id=str(user_id),
                        symbol=str(symbol),
                        trade_date=str(trade_date),
                        source=str(source),
                        status=STATUS_CLAIMED,
                        job_id=job_id,
                        created_at=now,
                        updated_at=now,
                    )
                )
                return _result(True, None, source)
            except IntegrityError:
                # 并发插入：唯一键已经替我们判过输赢，回读赢家那一行。
                row = _row_of(conn, user_id, symbol, trade_date)
                if row is None:
                    raise
        if row.get("status") == STATUS_FAILED:
            taken = conn.execute(
                update(table)
                .where(table.c.id == row["id"], table.c.status == STATUS_FAILED)
                .values(
                    source=str(source),
                    status=STATUS_CLAIMED,
                    job_id=job_id,
                    updated_at=now,
                )
            )
            if taken.rowcount == 1:
                return _result(True, None, source)
            row = _row_of(conn, user_id, symbol, trade_date)
        return _result(False, row, source)


def finish(
    target: Any,
    *,
    user_id: str,
    symbol: str,
    trade_date: str,
    source: str,
    status: str,
    job_id: Optional[str] = None,
) -> bool:
    """回写认领结果；只改当前认领方那一行，被接管后旧路径回写不生效。"""
    table = _table()
    with _connection(target) as conn:
        values: Dict[str, Any] = {
            "status": str(status),
            "updated_at": _now(),
        }
        if job_id:
            values["job_id"] = str(job_id)
        result = conn.execute(
            update(table)
            .where(_key(user_id, symbol, trade_date), table.c.source == str(source))
            .values(**values)
        )
        return result.rowcount == 1


def get(target: Any, *, user_id: str, symbol: str, trade_date: str) -> Optional[Dict[str, Any]]:
    """读一行认领记录；没有返回 ``None``（查询面主要给验收与排查用）。"""
    with _connection(target) as conn:
        return _row_of(conn, user_id, symbol, trade_date)


def describe(row: Optional[Dict[str, Any]]) -> str:
    """一行认领记录的中文说明，给「已被覆盖」提示复用。"""
    if not row:
        return ""
    label = SOURCE_LABELS.get(str(row.get("source") or ""), str(row.get("source") or "另一条路径"))
    return f"已被{label}覆盖"


__all__ = [
    "SOURCE_FUSION",
    "SOURCE_LABELS",
    "SOURCE_SCHEDULED",
    "STATUS_CLAIMED",
    "STATUS_FAILED",
    "STATUS_SUBMITTED",
    "STATUS_SUCCESS",
    "claim",
    "describe",
    "ensure_schema",
    "finish",
    "get",
]
