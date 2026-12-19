"""字段快照表（资金流 / 业绩 / 比率）与日线来源列的单测。

全部跑在真 MySQL 临时库上：三张新表的 DDL 由模块自己的 ``ensure_schema`` 建。
日线表的 DDL 里有 ``AUTO_INCREMENT`` 这类 MySQL 专有语法，那条用例只验写入列与
「缺来源落 NULL」，表由用例按 ``COLUMNS`` 自己建。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
from sqlalchemy import inspect, text

from admin import sqlfile
from fusion.market import daily_store, snapshot_store

ROOT = Path(__file__).resolve().parents[1]
INIT_SQL = ROOT / "sql" / "init.sql"


@pytest.fixture
def engine(mysql_scratch):
    """一次用例一个临时 MySQL 库，用完丢掉。"""
    return mysql_scratch("snapshot-store")


def _count(engine: Any, table: str) -> int:
    with engine.begin() as conn:
        return int(conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar() or 0)


def test_ensure_schema_builds_three_tables_and_can_run_twice(engine):
    snapshot_store.ensure_schema(engine=engine)
    snapshot_store.ensure_schema(engine=engine)

    assert set(inspect(engine).get_table_names()) == {
        snapshot_store.FUND_FLOW_TABLE,
        snapshot_store.PERFORMANCE_TABLE,
        snapshot_store.RATIO_TABLE,
    }


def test_fund_flow_upsert_is_idempotent_and_keeps_the_last_value(engine):
    first = [
        {"symbol": "600519", "trade_date": "2026-11-28", "net_inflow": 1.5, "source": "eastmoney"}
    ]
    assert snapshot_store.write_fund_flow(first, engine=engine) == 1
    assert snapshot_store.write_fund_flow(first, engine=engine) == 1
    assert _count(engine, snapshot_store.FUND_FLOW_TABLE) == 1

    second = [dict(first[0], net_inflow=2.5, source="tencent")]
    assert snapshot_store.write_fund_flow(second, engine=engine) == 1
    rows = snapshot_store.read_fund_flow(["600519"], "2026-11-28", engine=engine)
    assert len(rows) == 1
    assert float(rows[0]["net_inflow"]) == 2.5
    assert rows[0]["source"] == "tencent"


def test_performance_upsert_is_idempotent_and_keeps_the_last_value(engine):
    first = [
        {
            "symbol": "600519",
            "report_period": "20260930",
            "revenue_yoy": 10.0,
            "profit_yoy": 12.0,
            "source": "eastmoney",
        }
    ]
    assert snapshot_store.write_performance(first, engine=engine) == 1
    assert snapshot_store.write_performance(first, engine=engine) == 1
    assert _count(engine, snapshot_store.PERFORMANCE_TABLE) == 1

    second = [dict(first[0], revenue_yoy=15.0, source="sina")]
    assert snapshot_store.write_performance(second, engine=engine) == 1
    rows = snapshot_store.read_performance(["600519"], "20260930", engine=engine)
    assert len(rows) == 1
    assert float(rows[0]["revenue_yoy"]) == 15.0
    assert rows[0]["source"] == "sina"


def test_ratio_upsert_is_idempotent_and_keeps_the_last_value(engine):
    first = [
        {
            "symbol": "600519",
            "report_period": "20260930",
            "dividend": 2.4,
            "debt_ratio": 21.0,
            "source": "eastmoney",
        }
    ]
    assert snapshot_store.write_ratio(first, engine=engine) == 1
    assert snapshot_store.write_ratio(first, engine=engine) == 1
    assert _count(engine, snapshot_store.RATIO_TABLE) == 1

    second = [dict(first[0], dividend=2.8, source="xueqiu")]
    assert snapshot_store.write_ratio(second, engine=engine) == 1
    rows = snapshot_store.read_ratio(["600519"], "20260930", engine=engine)
    assert len(rows) == 1
    assert float(rows[0]["dividend"]) == 2.8
    assert rows[0]["source"] == "xueqiu"


def test_latest_keys_are_none_on_empty_tables_then_the_max_value(engine):
    assert snapshot_store.latest_trade_date(engine=engine) is None
    assert snapshot_store.latest_report_period(engine=engine) is None

    snapshot_store.write_fund_flow(
        [
            {"symbol": "600519", "trade_date": "2026-11-27", "net_inflow": 1.0, "source": "a"},
            {"symbol": "000001", "trade_date": "2026-11-28", "net_inflow": 2.0, "source": "a"},
        ],
        engine=engine,
    )
    snapshot_store.write_performance(
        [
            {"symbol": "600519", "report_period": "20251231", "revenue_yoy": 1.0,
             "profit_yoy": 1.0, "source": "a"},
            {"symbol": "600519", "report_period": "20260930", "revenue_yoy": 2.0,
             "profit_yoy": 2.0, "source": "a"},
        ],
        engine=engine,
    )

    assert snapshot_store.latest_trade_date(engine=engine) == "2026-11-28"
    assert snapshot_store.latest_report_period(engine=engine) == "20260930"


def test_reads_filter_by_symbols_and_period(engine):
    snapshot_store.write_fund_flow(
        [
            {"symbol": "600519", "trade_date": "2026-11-28", "net_inflow": 1.0, "source": "a"},
            {"symbol": "000001", "trade_date": "2026-11-28", "net_inflow": 2.0, "source": "a"},
            {"symbol": "600519", "trade_date": "2026-11-27", "net_inflow": 3.0, "source": "a"},
        ],
        engine=engine,
    )
    snapshot_store.write_performance(
        [
            {"symbol": "600519", "report_period": "20260930", "revenue_yoy": 1.0,
             "profit_yoy": 1.0, "source": "a"},
            {"symbol": "000001", "report_period": "20260930", "revenue_yoy": 2.0,
             "profit_yoy": 2.0, "source": "a"},
        ],
        engine=engine,
    )
    snapshot_store.write_ratio(
        [
            {"symbol": "600519", "report_period": "20260930", "dividend": 1.0,
             "debt_ratio": 1.0, "source": "a"},
            {"symbol": "000001", "report_period": "20260930", "dividend": 2.0,
             "debt_ratio": 2.0, "source": "a"},
        ],
        engine=engine,
    )

    flow = snapshot_store.read_fund_flow(["600519"], "2026-11-28", engine=engine)
    assert [row["symbol"] for row in flow] == ["600519"]
    assert float(flow[0]["net_inflow"]) == 1.0
    assert len(snapshot_store.read_fund_flow(["600519", "000001"], "2026-11-28", engine=engine)) == 2

    performance = snapshot_store.read_performance(["000001"], "20260930", engine=engine)
    assert [row["symbol"] for row in performance] == ["000001"]
    assert float(performance[0]["revenue_yoy"]) == 2.0

    ratio = snapshot_store.read_ratio(["600519"], "20260930", engine=engine)
    assert [row["symbol"] for row in ratio] == ["600519"]
    assert float(ratio[0]["dividend"]) == 1.0


@pytest.mark.parametrize(
    "reader,period",
    [
        (snapshot_store.read_fund_flow, "2026-11-28"),
        (snapshot_store.read_performance, "20260930"),
        (snapshot_store.read_ratio, "20260930"),
    ],
)
def test_empty_symbols_returns_before_any_sql(reader, period, monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("代码集合为空时不许发 SQL")

    monkeypatch.setattr(snapshot_store, "ensure_schema", boom)
    monkeypatch.setattr(snapshot_store.db, "fetch_all", boom)

    assert reader([], period) == []


def test_daily_columns_include_source_and_missing_source_stays_null(engine, monkeypatch):
    assert "source" in daily_store.COLUMNS

    assert "updated_at" in daily_store.COLUMNS

    definitions: List[str] = []
    for name in daily_store.COLUMNS:
        if name in ("symbol", "trade_date"):
            type_name = "VARCHAR(10) NOT NULL"
        elif name == "source":
            type_name = "VARCHAR(32)"
        elif name == "updated_at":
            type_name = "TEXT"
        else:
            type_name = "REAL"
        definitions.append(f"{name} {type_name}")
    with engine.begin() as conn:
        conn.execute(
            text(
                f"CREATE TABLE {daily_store.TABLE} ("
                + ", ".join(definitions)
                + ", UNIQUE (symbol, trade_date))"
            )
        )

    # 日线 DDL 里有 MySQL 专有语法；本用例只验写入列的形状与缺省值，按 COLUMNS 自己建表。
    monkeypatch.setattr(daily_store, "ensure_schema", lambda engine=None: engine)
    row: Dict[str, Any] = {
        "symbol": "600519",
        "trade_date": "2026-11-28",
        "open_price": 10.0,
        "high_price": 11.0,
        "low_price": 9.0,
        "close_price": 10.5,
        "prev_close": 10.0,
        "pct_chg": 5.0,
        "volume": 1000.0,
        "amount": 10000.0,
        "turnover_rate": 1.0,
    }
    assert daily_store.write_rows([row], engine=engine) == 1

    with engine.begin() as conn:
        value = conn.execute(
            text(f"SELECT source FROM {daily_store.TABLE} WHERE symbol = '600519'")
        ).scalar()
    assert value is None


def test_init_sql_tables_match_the_module_ddl():
    script = INIT_SQL.read_text(encoding="utf-8")
    file_statements = [
        statement
        for statement in sqlfile.split_statements(script)
        if statement.upper().startswith("CREATE TABLE")
    ]
    file_tables, _indexes, file_clauses = sqlfile.shape(file_statements)

    for table, ddl in (
        (snapshot_store.FUND_FLOW_TABLE, snapshot_store.FUND_FLOW_DDL),
        (snapshot_store.PERFORMANCE_TABLE, snapshot_store.PERFORMANCE_DDL),
        (snapshot_store.RATIO_TABLE, snapshot_store.RATIO_DDL),
    ):
        code_statements = [
            statement
            for statement in sqlfile.split_statements("\n".join(ddl))
            if statement.upper().startswith("CREATE TABLE")
        ]
        code_tables, _code_indexes, code_clauses = sqlfile.shape(code_statements)

        assert code_tables[table] == file_tables[table], f"{table} 的列或类型与代码 DDL 不一致"
        assert sorted(code_clauses[table]) == sorted(file_clauses[table]), (
            f"{table} 的唯一键与代码 DDL 不一致"
        )
