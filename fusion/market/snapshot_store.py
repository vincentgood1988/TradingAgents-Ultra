"""字段快照存储：资金流、业绩、比率三张本地表。

降级链第 0 级要「默认先走本地」，先得有四类字段的本地表可查。三张表按字段语义归并：

- :data:`FUND_FLOW_TABLE`：资金流按交易日一行，主力净流入；
- :data:`PERFORMANCE_TABLE`：业绩按报告期一行，营收与净利润同比；
- :data:`RATIO_TABLE`：股息率与资产负债率同属报告期比率，合并一张。

每张表都带 ``source`` 列，落库时由调用方写明是哪个源取到的——本地层只能返回「新鲜」的
数据，来源必须可查。写入只接收行，不取数：源头由统一执行器取回后再交给本模块落库，
存储层不自己打接口。

写入按唯一键 upsert，同一分片重复执行行数不变。``updated_at`` 参与写入：每次 upsert
显式写本次时间，不靠建表默认值——默认值只回答「第一次写入」，判不了新鲜度。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from sqlalchemy import text

from fusion import db

# ── 资金流快照 ──────────────────────────────────────────────

FUND_FLOW_TABLE = "fusion_fund_flow_snapshot"

#: 写入列（顺序固定）：唯一键两列在前，其余为字段与来源。
FUND_FLOW_COLUMNS: Sequence[str] = (
    "symbol",
    "trade_date",
    "net_inflow",
    "source",
    "updated_at",
)

#: 唯一键：代码 + 交易日期。
FUND_FLOW_UNIQUE_COLUMNS: Sequence[str] = ("symbol", "trade_date")

#: 建表语句：与 ``sql/init.sql`` 同一定义，测试与首次运行都按这里建。
FUND_FLOW_DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_fund_flow_snapshot (
        symbol      VARCHAR(10) NOT NULL,
        trade_date  VARCHAR(10) NOT NULL,
        net_inflow  REAL,
        source      VARCHAR(32),
        updated_at  TIMESTAMP(6) DEFAULT (CURRENT_TIMESTAMP),
        CONSTRAINT uq_fusion_fund_flow_symbol_day UNIQUE (symbol, trade_date)
    )
    """,
)

# ── 业绩快照 ────────────────────────────────────────────────

PERFORMANCE_TABLE = "fusion_performance_snapshot"

#: 写入列：报告期在前，两个同比为百分数。
PERFORMANCE_COLUMNS: Sequence[str] = (
    "symbol",
    "report_period",
    "revenue_yoy",
    "profit_yoy",
    "source",
    "updated_at",
)

#: 唯一键：代码 + 报告期。
PERFORMANCE_UNIQUE_COLUMNS: Sequence[str] = ("symbol", "report_period")

PERFORMANCE_DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_performance_snapshot (
        symbol         VARCHAR(10) NOT NULL,
        report_period  VARCHAR(8) NOT NULL,
        revenue_yoy    REAL,
        profit_yoy     REAL,
        source         VARCHAR(32),
        updated_at     TIMESTAMP(6) DEFAULT (CURRENT_TIMESTAMP),
        CONSTRAINT uq_fusion_performance_symbol_period UNIQUE (symbol, report_period)
    )
    """,
)

# ── 比率快照 ────────────────────────────────────────────────

RATIO_TABLE = "fusion_ratio_snapshot"

#: 写入列：股息率与资产负债率都是百分数。
RATIO_COLUMNS: Sequence[str] = (
    "symbol",
    "report_period",
    "dividend",
    "debt_ratio",
    "source",
    "updated_at",
)

#: 唯一键：代码 + 报告期。
RATIO_UNIQUE_COLUMNS: Sequence[str] = ("symbol", "report_period")

RATIO_DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_ratio_snapshot (
        symbol         VARCHAR(10) NOT NULL,
        report_period  VARCHAR(8) NOT NULL,
        dividend       REAL,
        debt_ratio     REAL,
        source         VARCHAR(32),
        updated_at     TIMESTAMP(6) DEFAULT (CURRENT_TIMESTAMP),
        CONSTRAINT uq_fusion_ratio_symbol_period UNIQUE (symbol, report_period)
    )
    """,
)

#: 全部建表语句（下划线开头：生成器只导出公开 DDL 常量，合成一份不重复导出）。
_ALL_DDL: Sequence[str] = tuple(FUND_FLOW_DDL) + tuple(PERFORMANCE_DDL) + tuple(RATIO_DDL)


def ensure_schema(engine: Any = None) -> Any:
    """建三张快照表。表的最终形态由建表语句决定，不再为已存在的旧表补列。"""
    return db.ensure_schema(_ALL_DDL, engine=engine)


def _write(
    table: str,
    columns: Sequence[str],
    unique_columns: Sequence[str],
    rows: Iterable[Mapping[str, Any]],
    engine: Any = None,
) -> int:
    """按唯一键 upsert 一批行，返回本次提交的行数。

    行里缺的列一律落 ``NULL``：没有来源就写空，不编造来源名。
    ``updated_at`` 由本函数统一写本次时间（一批一个时点），不采用行里带来的旧值。
    """
    # 写中国市场墙钟（UTC+8）：新鲜度阈值来自交易日/收盘后的中国市场时点，同一口径比较。
    stamp = db.china_now_stamp()
    items: List[Dict[str, Any]] = []
    for row in rows:
        item = {name: row.get(name) for name in columns}
        if "updated_at" in columns:
            item["updated_at"] = stamp
        items.append(item)
    if not items:
        return 0
    target = ensure_schema(engine=engine)
    statement = db.upsert_sql(
        table, columns, conflict_columns=unique_columns
    )
    with target.begin() as conn:
        conn.execute(text(statement), items)
    return len(items)


def write_fund_flow(rows: Iterable[Mapping[str, Any]], engine: Any = None) -> int:
    """写入资金流快照：按「代码 + 交易日」upsert。"""
    return _write(FUND_FLOW_TABLE, FUND_FLOW_COLUMNS, FUND_FLOW_UNIQUE_COLUMNS, rows, engine=engine)


def write_performance(rows: Iterable[Mapping[str, Any]], engine: Any = None) -> int:
    """写入业绩快照：按「代码 + 报告期」upsert。"""
    return _write(
        PERFORMANCE_TABLE, PERFORMANCE_COLUMNS, PERFORMANCE_UNIQUE_COLUMNS, rows, engine=engine
    )


def write_ratio(rows: Iterable[Mapping[str, Any]], engine: Any = None) -> int:
    """写入比率快照：按「代码 + 报告期」upsert。"""
    return _write(RATIO_TABLE, RATIO_COLUMNS, RATIO_UNIQUE_COLUMNS, rows, engine=engine)


def latest_trade_date(engine: Any = None) -> Optional[str]:
    """资金流表里最大的交易日；空表答 ``None``。"""
    target = ensure_schema(engine=engine)
    row = db.fetch_one(
        f"SELECT MAX(trade_date) AS latest FROM {FUND_FLOW_TABLE}", engine=target
    ) or {}
    value = row.get("latest")
    return str(value) if value is not None else None


def latest_report_period(engine: Any = None) -> Optional[str]:
    """业绩表里最大的报告期；空表答 ``None``。"""
    target = ensure_schema(engine=engine)
    row = db.fetch_one(
        f"SELECT MAX(report_period) AS latest FROM {PERFORMANCE_TABLE}", engine=target
    ) or {}
    value = row.get("latest")
    return str(value) if value is not None else None


def _read(
    table: str,
    period_column: str,
    symbols: Sequence[str],
    period: str,
    engine: Any = None,
) -> List[Dict[str, Any]]:
    """按代码集合与一个报告期/交易日做等值读取；代码集合为空时不发 SQL。"""
    codes = [str(code) for code in symbols]
    if not codes:
        return []
    target = ensure_schema(engine=engine)
    names = ", ".join(f":s{index}" for index in range(len(codes)))
    params: Dict[str, Any] = {f"s{index}": code for index, code in enumerate(codes)}
    params["period"] = str(period)
    return db.fetch_all(
        f"SELECT * FROM {table} "
        f"WHERE symbol IN ({names}) AND {period_column} = :period ORDER BY symbol",
        params,
        engine=target,
    )


def read_fund_flow(
    symbols: Sequence[str], trade_date: str, engine: Any = None
) -> List[Dict[str, Any]]:
    """读某交易日的资金流快照；代码集合为空答空列表。"""
    return _read(FUND_FLOW_TABLE, "trade_date", symbols, trade_date, engine=engine)


def read_performance(
    symbols: Sequence[str], report_period: str, engine: Any = None
) -> List[Dict[str, Any]]:
    """读某报告期的业绩快照；代码集合为空答空列表。"""
    return _read(PERFORMANCE_TABLE, "report_period", symbols, report_period, engine=engine)


def read_ratio(
    symbols: Sequence[str], report_period: str, engine: Any = None
) -> List[Dict[str, Any]]:
    """读某报告期的比率快照；代码集合为空答空列表。"""
    return _read(RATIO_TABLE, "report_period", symbols, report_period, engine=engine)
