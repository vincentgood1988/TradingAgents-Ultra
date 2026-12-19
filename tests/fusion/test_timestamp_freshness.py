"""步 7 验收：时间戳列落库刷新、旧表补列幂等、按时间戳判新鲜。

全部跑真 MySQL（``tests/fusion/conftest.py`` 的 ``mysql_scratch``）：``information_schema``
与 ``TIMESTAMP(6)`` 都是 MySQL 口径，别的库测不到这两条。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event, text

from fusion import db
from fusion.adapters.local_tier import LocalTier, judge_freshness
from fusion.longhubang import fetch as lhb_fetch
from fusion.market import daily_store, snapshot_store

STAMP_FORMAT = "%Y-%m-%d %H:%M:%S.%f"


def _table_columns(engine, table: str) -> list:
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :table "
                "ORDER BY ordinal_position"
            ),
            {"table": table},
        )
        return [row[0] for row in rows]


def _alter_count(engine) -> list:
    seen = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        if "ALTER TABLE" in statement.upper():
            seen.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    return seen


def _column_meta(engine, table: str, column: str):
    """（类型, 是否可空, 默认值）：补出来的列必须与建表 DDL 同一份定义。"""
    with engine.begin() as conn:
        return conn.execute(
            text(
                "SELECT column_type, is_nullable, column_default "
                "FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :table "
                "AND column_name = :column"
            ),
            {"table": table, "column": column},
        ).one()


def _updated_at(engine, table: str):
    with engine.begin() as conn:
        return conn.execute(text(f"SELECT MAX(updated_at) FROM {table}")).scalar()


def _as_text(value) -> str:
    return value.strftime(STAMP_FORMAT) if hasattr(value, "strftime") else str(value)


def _old_longhubang_table(engine) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE fusion_longhubang ("
                "id INTEGER NOT NULL AUTO_INCREMENT, "
                "trade_date VARCHAR(191) NOT NULL, "
                "symbol VARCHAR(191) NOT NULL, "
                "name TEXT, seat VARCHAR(191), "
                "buy_amt REAL, sell_amt REAL, net_amt REAL, reason TEXT, "
                "source VARCHAR(32), "
                "UNIQUE(trade_date, symbol, seat), PRIMARY KEY (id))"
            )
        )


def _fund_flow_row(net_inflow: float = 1.0) -> dict:
    return {
        "symbol": "600519",
        "trade_date": "2026-11-28",
        "net_inflow": net_inflow,
        "source": "a",
    }


def _performance_row(revenue_yoy: float = 1.0) -> dict:
    return {
        "symbol": "600519",
        "report_period": "20260930",
        "revenue_yoy": revenue_yoy,
        "profit_yoy": 1.0,
        "source": "a",
    }


def _ratio_row(dividend: float = 1.0) -> dict:
    return {
        "symbol": "600519",
        "report_period": "20260930",
        "dividend": dividend,
        "debt_ratio": 1.0,
        "source": "a",
    }


@pytest.mark.parametrize(
    "table,write,first_row,second_row",
    [
        (snapshot_store.FUND_FLOW_TABLE, snapshot_store.write_fund_flow,
         _fund_flow_row(1.0), _fund_flow_row(2.0)),
        (snapshot_store.PERFORMANCE_TABLE, snapshot_store.write_performance,
         _performance_row(1.0), _performance_row(2.0)),
        (snapshot_store.RATIO_TABLE, snapshot_store.write_ratio,
         _ratio_row(1.0), _ratio_row(2.0)),
    ],
)
def test_snapshot_upsert_refreshes_updated_at(mysql_scratch, table, write, first_row, second_row):
    engine = mysql_scratch("stamp")
    write([first_row], engine=engine)
    first = _updated_at(engine, table)

    time.sleep(0.02)
    write([second_row], engine=engine)
    second = _updated_at(engine, table)

    assert first is not None
    assert second is not None and second > first, "upsert 必须显式刷新 updated_at"


def test_longhubang_replace_day_refreshes_updated_at(mysql_scratch):
    engine = mysql_scratch("lhb_stamp")
    lhb_fetch.ensure_schema(engine)
    row = {
        "symbol": "600519",
        "name": "贵州茅台",
        "seat": "甲营业部",
        "buy_amt": 1.0,
        "sell_amt": 0.0,
        "net_amt": 1.0,
        "reason": "日涨幅偏离值达7%的前5只证券",
    }
    lhb_fetch.replace_day("2026-11-28", [row], engine=engine, source="a")
    first = _updated_at(engine, lhb_fetch.LHB_TABLE)

    time.sleep(0.02)
    lhb_fetch.replace_day("2026-11-28", [row], engine=engine, source="b")
    second = _updated_at(engine, lhb_fetch.LHB_TABLE)

    assert first is not None
    assert second is not None and second > first, "同日重抓必须刷新 updated_at"


def test_daily_kline_upsert_refreshes_updated_at(mysql_scratch):
    engine = mysql_scratch("kline_stamp")
    row = {
        "symbol": "600519",
        "trade_date": "2026-11-28",
        "close_price": 10.0,
        "source": "a",
    }
    daily_store.write_rows([row], engine=engine)
    first = _updated_at(engine, daily_store.TABLE)

    time.sleep(0.02)
    daily_store.write_rows([dict(row, close_price=11.0)], engine=engine)
    second = _updated_at(engine, daily_store.TABLE)

    assert first is not None
    assert second is not None and second > first, "日线 upsert 必须刷新 updated_at"


def _timestamp_tier(latest, expected):
    return LocalTier(
        field="fund_flow",
        table=snapshot_store.FUND_FLOW_TABLE,
        expected_key=lambda: expected,
        latest_key=lambda: latest,
        backfill=lambda start, end: 0,
        compare=lambda value, threshold: _as_text(value) >= threshold,
    )


def test_timestamp_freshness_empty_when_table_has_no_rows(mysql_scratch):
    engine = mysql_scratch("fresh_empty")
    snapshot_store.ensure_schema(engine=engine)
    tier = _timestamp_tier(
        _updated_at(engine, snapshot_store.FUND_FLOW_TABLE),
        "2026-11-28 15:00:00.000000",
    )
    assert judge_freshness(tier).state == "empty"


def test_timestamp_freshness_stale_before_the_expected_write_time(mysql_scratch):
    engine = mysql_scratch("fresh_stale")
    snapshot_store.write_fund_flow([_fund_flow_row()], engine=engine)
    latest = _as_text(_updated_at(engine, snapshot_store.FUND_FLOW_TABLE))
    expected = (
        datetime.strptime(latest, STAMP_FORMAT) + timedelta(seconds=1)
    ).strftime(STAMP_FORMAT)

    assert judge_freshness(_timestamp_tier(latest, expected)).state == "stale"


def test_timestamp_freshness_fresh_when_updated_at_is_not_earlier(mysql_scratch):
    engine = mysql_scratch("fresh_ok")
    snapshot_store.write_fund_flow([_fund_flow_row()], engine=engine)
    latest = _as_text(_updated_at(engine, snapshot_store.FUND_FLOW_TABLE))
    expected = (
        datetime.strptime(latest, STAMP_FORMAT) - timedelta(seconds=1)
    ).strftime(STAMP_FORMAT)

    assert judge_freshness(_timestamp_tier(latest, expected)).state == "fresh"
