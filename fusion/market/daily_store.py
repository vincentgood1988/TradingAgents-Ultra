"""日线行情存储（``fusion_daily_kline``）。

一张表按「代码 + 交易日期」唯一，写入走 upsert：同一分片重复执行，行数不变。

字段口径：

- 价格一律不复权，与数据源 ``stock_zh_a_hist(adjust="")`` 同口径；
- ``pct_chg`` 单独成列，取前复权序列（``stock_zh_a_hist(adjust="qfq")``）的「涨跌幅」：
  它包含分红送转的真实日收益率，区间涨幅靠它连乘；前复权价本身不入库，也不用不复权
  收盘价自行反推；
- ``prev_close`` 取「收盘 - 涨跌额」，涨跌额缺失时留空，不拿涨跌幅倒推；
- ``volume`` 沿用数据源口径（手），``amount`` 为元，``turnover_rate`` 为百分数；
- ``source`` 是本次落库的来源标识，调用方没给就留空，不编造来源名。

读侧只提供本卡需要的统计与按标的计数；区间涨幅怎么算由调用方用 ``pct_chg`` 连乘，
本模块不提供第二个口径。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Mapping, Sequence

from sqlalchemy import text

from fusion import db

TABLE = "fusion_daily_kline"

#: 写入列（顺序固定）：唯一键两列在前，其余为行情字段与本次写入时间。
COLUMNS: Sequence[str] = (
    "symbol",
    "trade_date",
    "open_price",
    "high_price",
    "low_price",
    "close_price",
    "prev_close",
    "pct_chg",
    "volume",
    "amount",
    "turnover_rate",
    "source",
    "updated_at",
)

#: 唯一键：代码 + 交易日期。
UNIQUE_COLUMNS: Sequence[str] = ("symbol", "trade_date")

#: 建表语句：与 ``sql/init.sql`` 同一定义，测试与首次运行都按这里建。
DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_daily_kline (
        id             INTEGER NOT NULL AUTO_INCREMENT,
        symbol         VARCHAR(10) NOT NULL,
        trade_date     VARCHAR(10) NOT NULL,
        open_price     REAL,
        high_price     REAL,
        low_price      REAL,
        close_price    REAL,
        prev_close     REAL,
        pct_chg        REAL,
        volume         REAL,
        amount         REAL,
        turnover_rate  REAL,
        source         VARCHAR(32),
        updated_at     TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        PRIMARY KEY (id),
        UNIQUE KEY `uq_fusion_daily_kline_symbol_day` (`symbol`, `trade_date`)
    )
    """,
    """
    CREATE INDEX idx_fusion_daily_kline_day ON fusion_daily_kline(trade_date)
    """,
)


def ensure_schema(engine: Any = None) -> Any:
    """建表 + 建日期索引。表的最终形态由建表语句决定，不再为已存在的旧表补列。"""
    return db.ensure_schema(DDL, engine=engine)


def write_rows(rows: Iterable[Mapping[str, Any]], engine: Any = None) -> int:
    """把一批日线按「代码 + 交易日期」upsert，返回本次提交的行数。

    已存在的行会被整行覆盖——涨跌幅也以本次取到的为准，不存在「只插不更」。
    行里没有 ``source`` 键就落 ``NULL``，不按别的字段倒推来源。
    ``updated_at`` 由本函数统一写本次时间：upsert 不更新它的话，时间戳只能回答
    「第一次写入」，判不了新鲜度。
    一批就是一片：整片一条事务，片内失败整片回滚，由调用方重跑该片；不跨片开事务。
    """
    # 写中国市场墙钟（UTC+8）：新鲜度阈值来自交易日/收盘后的中国市场时点，同一口径比较。
    stamp = db.china_now_stamp()
    items = []
    for row in rows:
        item = {name: row.get(name) for name in COLUMNS}
        item["updated_at"] = stamp
        items.append(item)
    if not items:
        return 0
    target = ensure_schema(engine=engine)
    statement = db.upsert_sql(
        TABLE, COLUMNS, conflict_columns=UNIQUE_COLUMNS
    )
    with target.begin() as conn:
        conn.execute(text(statement), items)
    return len(items)


def count_for_symbols(symbols: Sequence[str], engine: Any = None) -> int:
    """这些代码在表里一共多少行；空入参答 0。"""
    codes = [str(code) for code in symbols]
    if not codes:
        return 0
    target = ensure_schema(engine=engine)
    names = ", ".join(f":s{index}" for index in range(len(codes)))
    params = {f"s{index}": code for index, code in enumerate(codes)}
    row = db.fetch_one(
        f"SELECT COUNT(*) AS total FROM {TABLE} WHERE symbol IN ({names})",
        params,
        engine=target,
    )
    return int((row or {}).get("total") or 0)


def table_stats(engine: Any = None) -> Dict[str, Any]:
    """全表读数：总行数、最早/最晚交易日期、涉及标的数。"""
    target = ensure_schema(engine=engine)
    row = db.fetch_one(
        "SELECT COUNT(*) AS total, MIN(trade_date) AS first_date, "
        "MAX(trade_date) AS last_date, COUNT(DISTINCT symbol) AS symbols "
        f"FROM {TABLE}",
        engine=target,
    ) or {}
    return {
        "rows": int(row.get("total") or 0),
        "first_date": row.get("first_date"),
        "last_date": row.get("last_date"),
        "symbols": int(row.get("symbols") or 0),
    }
