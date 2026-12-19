"""候选池与选股运行记录的持久化。

两张表都由本模块按需建表，不触碰底座既有表；引擎默认取底座引擎，
测试可注入独立引擎。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import text

from fusion import db

from .base import SelectionResult

logger = logging.getLogger(__name__)

POOL_TABLE = "fusion_stock_pool"
RUN_TABLE = "fusion_picker_runs"

#: 清理边界的时间基准：``created_at`` 是 ``TIMESTAMP``（内部存 UTC，读出来是东八区墙上时间），
#: 边界要按北京时间的自然日算。
BJ_TZ = ZoneInfo("Asia/Shanghai")

#: 单条 DELETE 携带的 id 个数上限，避免一条语句的绑定变量数量过大。
_DELETE_CHUNK = 500

DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_stock_pool (
        id             INTEGER NOT NULL AUTO_INCREMENT,
        strategy_id    VARCHAR(191) NOT NULL,
        symbol         VARCHAR(191) NOT NULL,
        name           TEXT    NOT NULL,
        score          REAL,
        match_reason   TEXT,
        buy_condition  TEXT,
        sell_condition TEXT,
        trade_win_rate REAL,
        extra_json     TEXT,
        source         TEXT,
        snapshot_json  TEXT,
        report_id      TEXT,
        analyzed_at    TIMESTAMP(6),
        created_at     TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6),
        UNIQUE(strategy_id, symbol, created_at),
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE INDEX idx_fusion_pool_symbol ON fusion_stock_pool(symbol)
    """,
    """
    CREATE TABLE IF NOT EXISTS fusion_picker_runs (
        id           INTEGER NOT NULL AUTO_INCREMENT,
        strategy_id  VARCHAR(191) NOT NULL,
        status       TEXT    NOT NULL,
        result_count INTEGER,
        error_msg    TEXT,
        started_at   TIMESTAMP(6),
        finished_at  TIMESTAMP(6),
        PRIMARY KEY (id)
    )
    """,
)

def set_engine(engine: Any) -> None:
    """注入引擎（测试或独立进程使用）；传 None 回到底座引擎。"""
    db.set_engine(engine)


def get_engine() -> Any:
    return db.get_engine()


def ensure_schema(engine: Any = None) -> Any:
    return db.ensure_schema(DDL, engine)


def _now() -> str:
    return db.now_iso()


def start_run(strategy_id: str, engine: Any = None) -> int:
    target = ensure_schema(engine)
    with target.begin() as conn:
        result = conn.execute(
            text(
                "INSERT INTO fusion_picker_runs (strategy_id, status, result_count, started_at) "
                "VALUES (:strategy_id, :status, 0, :started_at)"
            ),
            {"strategy_id": strategy_id, "status": "running", "started_at": _now()},
        )
        return int(result.lastrowid or 0)


def finish_run(
    run_id: int,
    status: str,
    result_count: int = 0,
    error_msg: Optional[str] = None,
    engine: Any = None,
) -> None:
    if not run_id:
        return
    target = ensure_schema(engine)
    with target.begin() as conn:
        conn.execute(
            text(
                "UPDATE fusion_picker_runs SET status = :status, result_count = :count, "
                "error_msg = :error, finished_at = :finished_at WHERE id = :id"
            ),
            {
                "status": status,
                "count": int(result_count),
                "error": (error_msg or "")[:500] or None,
                "finished_at": _now(),
                "id": int(run_id),
            },
        )


def replace_pool(
    strategy_id: str,
    results: Iterable[SelectionResult],
    source: str = "wencai",
    engine: Any = None,
) -> int:
    """同策略同标的覆盖写：先删旧行再插入，保证候选池不因重复运行膨胀。"""
    target = ensure_schema(engine)
    rows = list(results)
    with target.begin() as conn:
        for item in rows:
            conn.execute(
                text(
                    "DELETE FROM fusion_stock_pool WHERE strategy_id = :strategy_id "
                    "AND symbol = :symbol"
                ),
                {"strategy_id": strategy_id, "symbol": item.symbol},
            )
            conn.execute(
                text(
                    "INSERT INTO fusion_stock_pool (strategy_id, symbol, name, score, "
                    "match_reason, buy_condition, sell_condition, trade_win_rate, extra_json, "
                    "source, snapshot_json, created_at) VALUES (:strategy_id, :symbol, :name, "
                    ":score, :match_reason, :buy_condition, :sell_condition, :trade_win_rate, "
                    ":extra_json, :source, :snapshot_json, :created_at)"
                ),
                {
                    "strategy_id": strategy_id,
                    "symbol": item.symbol,
                    "name": item.name,
                    "score": float(item.score),
                    "match_reason": item.match_reason,
                    "buy_condition": item.buy_condition,
                    "sell_condition": item.sell_condition,
                    "trade_win_rate": item.trade_win_rate,
                    "extra_json": _dump(item.extra),
                    "source": source,
                    "snapshot_json": _dump(item.extra),
                    "created_at": _now(),
                },
            )
    return len(rows)


def purge_old_pool(keep_days: int = 1, engine: Any = None) -> Dict[str, int]:
    """删除早于「北京时间今天减 keep_days 天 00:00」的候选池行。

    keep_days=1 时保留今天与昨天，前天及更早的全部删除。边界按自然日算，
    不做 ``-24h`` 平移：03:00 执行时昨天整天仍在，前天 23:59 已走。
    ``created_at`` 为空或解析不出的行判不出日期，一律保留。
    返回 ``{"deleted": N, "kept": M}``，两个数字都是本次在库里实际查得的。
    """
    target = ensure_schema(engine)
    cutoff = _cleanup_cutoff(keep_days)
    with target.begin() as conn:
        rows = conn.execute(text("SELECT id, created_at FROM fusion_stock_pool")).fetchall()
        stale = [int(row[0]) for row in rows if _is_before(row[1], cutoff)]
        deleted = 0
        for start in range(0, len(stale), _DELETE_CHUNK):
            chunk = stale[start:start + _DELETE_CHUNK]
            placeholders = ", ".join(str(value) for value in chunk)
            result = conn.execute(text(f"DELETE FROM fusion_stock_pool WHERE id IN ({placeholders})"))
            deleted += int(result.rowcount or 0)
        kept = int(conn.execute(text("SELECT COUNT(*) FROM fusion_stock_pool")).scalar() or 0)
    return {"deleted": deleted, "kept": kept}


def _cleanup_cutoff(keep_days: int) -> datetime:
    """保留窗口的起点：北京时间「今天减 keep_days 天」的 00:00。"""
    today = _now_beijing().date()
    start = datetime(today.year, today.month, today.day, tzinfo=BJ_TZ)
    return start - timedelta(days=max(0, int(keep_days)))


def _is_before(raw: Any, cutoff: datetime) -> bool:
    """该行是否早于边界；空值与坏值返回 ``False``，即保留。"""
    stamp = _parse_created_at(raw)
    return stamp is not None and stamp.astimezone(BJ_TZ) < cutoff


def _parse_created_at(raw: Any) -> Optional[datetime]:
    """把落库的 ISO 时间串还原成带时区时间；无时区的按北京时间解释。

    ``created_at`` 是 ``TIMESTAMP``：写进去的带偏移串存成 UTC，读出来按**会话时区**
    换算，而会话时区是 CST，所以驱动拿到的无时区值本来就是东八区墙上时间。按 UTC
    解释会整体早 8 小时，``_is_before`` 拿它跟北京时间的边界比时，过期行会多留 8 小时。
    带显式偏移的串（``Z`` / ``+00:00``）自带时区，按自带时区解释，不受这里影响。
    """
    value = str(raw or "").strip()
    if not value:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=BJ_TZ)


def _now_beijing() -> datetime:
    """当前北京时间：清理边界只走这一个入口，便于固定时间复核边界。"""
    return datetime.now(BJ_TZ)


def list_pool(
    strategy_id: Optional[str] = None,
    limit: int = 50,
    engine: Any = None,
) -> List[Dict[str, Any]]:
    target = ensure_schema(engine)
    sql = (
        "SELECT id, strategy_id, symbol, name, score, match_reason, buy_condition, "
        "sell_condition, trade_win_rate, extra_json, source, report_id, analyzed_at, created_at "
        "FROM fusion_stock_pool"
    )
    params: Dict[str, Any] = {"limit": max(1, int(limit))}
    if strategy_id:
        sql += " WHERE strategy_id = :strategy_id"
        params["strategy_id"] = strategy_id
    sql += " ORDER BY id DESC LIMIT :limit"
    with target.connect() as conn:
        rows = conn.execute(text(sql), params).fetchall()
    return [_pool_row(dict(row._mapping)) for row in rows]


def pool_symbols(strategy_id: Optional[str] = None, limit: int = 10, engine: Any = None) -> List[str]:
    return [row["symbol"] for row in list_pool(strategy_id=strategy_id, limit=limit, engine=engine)]


def attach_report(
    symbol: str,
    report_id: str,
    strategy_id: Optional[str] = None,
    engine: Any = None,
) -> int:
    target = ensure_schema(engine)
    sql = (
        "UPDATE fusion_stock_pool SET report_id = :report_id, analyzed_at = :analyzed_at "
        "WHERE symbol = :symbol"
    )
    params: Dict[str, Any] = {
        "report_id": report_id,
        "analyzed_at": _now(),
        "symbol": symbol,
    }
    if strategy_id:
        sql += " AND strategy_id = :strategy_id"
        params["strategy_id"] = strategy_id
    with target.begin() as conn:
        result = conn.execute(text(sql), params)
        return int(result.rowcount or 0)


def latest_run(strategy_id: Optional[str] = None, engine: Any = None) -> Optional[Dict[str, Any]]:
    target = ensure_schema(engine)
    sql = "SELECT * FROM fusion_picker_runs"
    params: Dict[str, Any] = {}
    if strategy_id:
        sql += " WHERE strategy_id = :strategy_id"
        params["strategy_id"] = strategy_id
    sql += " ORDER BY id DESC LIMIT 1"
    with target.connect() as conn:
        row = conn.execute(text(sql), params).fetchone()
    return dict(row._mapping) if row else None


def _pool_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    extra = _load(row.get("extra_json"))
    payload = {
        "id": row.get("id"),
        "strategy_id": row.get("strategy_id"),
        "symbol": row.get("symbol"),
        "name": row.get("name"),
        "score": row.get("score"),
        "match_reason": row.get("match_reason"),
        "buy_condition": row.get("buy_condition"),
        "sell_condition": row.get("sell_condition"),
        "trade_win_rate": row.get("trade_win_rate"),
        "source": row.get("source"),
        "report_id": row.get("report_id"),
        "analyzed_at": row.get("analyzed_at"),
        "created_at": row.get("created_at"),
    }
    payload.update({k: v for k, v in extra.items() if not k.startswith("_")})
    return payload


def _dump(value: Any) -> str:
    return db.dump_json(value)


def _load(raw: Any) -> Dict[str, Any]:
    return db.load_json(raw)
