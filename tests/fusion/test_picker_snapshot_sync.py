"""选股快照同步：整日替换、重跑幂等、缺列点名与非交易日跳过。"""

from __future__ import annotations

import pytest
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError

from fusion.market import picker_snapshot_backfill as sync
from fusion.picker import fin_snapshot, industry_map_store


SPOT = [
    {
        "代码": "600519",
        "名称": "贵州茅台",
        "最新价": 1500.0,
        "市盈率-动态": 30.0,
        "市净率": 8.0,
        "总市值": 1_900_000_000_000.0,
        "成交额": 3_000_000_000.0,
    },
    {
        "代码": "688001",
        "名称": "*ST测试",
        "最新价": 10.0,
        "市盈率-动态": 20.0,
        "市净率": 2.0,
        "总市值": 5_000_000_000.0,
        "成交额": 100_000_000.0,
    },
    {
        "代码": "830799",
        "名称": "北交所测试",
        "最新价": 5.0,
        "市盈率-动态": 15.0,
        "市净率": 1.5,
        "总市值": 1_000_000_000.0,
        "成交额": 10_000_000.0,
    },
]

PERFORMANCE = {
    "600519": {"revenue_yoy": 10.5, "profit_yoy": 12.3},
    "688001": {"revenue_yoy": -5.0, "profit_yoy": -8.0},
    "830799": {"revenue_yoy": 3.0, "profit_yoy": 4.0},
}
FUND_FLOW = {"600519": 123_456.0, "688001": -20_000.0, "830799": 8_000.0}
RATIO = {
    "600519": {"dividend": 2.5, "debt_ratio": 15.0},
    "688001": {"dividend": 0.0, "debt_ratio": 40.0},
    "830799": {"dividend": 1.2, "debt_ratio": 60.0},
}
FIVE_DAY = {"600519": 3.2, "688001": -1.1, "830799": 0.5}
INDUSTRY = {
    "白酒": {"600519"},
    "食品饮料": {"600519"},
    "半导体": {"688001"},
    "通用设备": {"830799"},
}

#: 新浪现价表的真实列集：没有市盈率 / 市净率 / 总市值三列。
SPOT_SINA = [
    {"代码": "600519", "名称": "贵州茅台", "最新价": 1500.0, "成交额": 3_000_000_000.0},
    {"代码": "688001", "名称": "*ST测试", "最新价": 10.0, "成交额": 100_000_000.0},
    {"代码": "830799", "名称": "北交所测试", "最新价": 5.0, "成交额": 10_000_000.0},
]

VALUATION = {
    "600519": {"pe": 22.5, "pb": 6.8, "market_cap": 1_900_000_000_000.0},
    "688001": {"pe": 20.0, "pb": 2.0, "market_cap": 5_000_000_000.0},
    "830799": {"pe": 15.0, "pb": 1.5, "market_cap": 1_000_000_000.0},
}


def _sync(engine, **overrides):
    params = {
        "spot_rows": SPOT,
        "performance": PERFORMANCE,
        "fund_flow": FUND_FLOW,
        "ratio": RATIO,
        "five_day": FIVE_DAY,
        "industry_map": INDUSTRY,
    }
    params.update(overrides)
    return sync.sync_day("2026-12-03", engine=engine, **params)


def _count(engine, day="2026-12-03"):
    return sync.column_counts(day, engine=engine)["rows"]


def test_daily_rows_match_snapshot_rows(mysql_scratch):
    engine = mysql_scratch("picker-snapshot")
    result = _sync(engine)

    assert result["status"] == "success"
    assert result["snapshot_rows"] == len(SPOT)
    assert result["written_rows"] == len(SPOT)
    assert _count(engine) == len(SPOT)
    assert result["missing_columns"] == []


def test_every_filter_key_has_a_count(mysql_scratch):
    engine = mysql_scratch("picker-snapshot-filters")
    result = _sync(engine)

    assert set(result["filter_counts"]) == set(sync.FILTER_COLUMNS)
    assert len(result["filter_counts"]) == 17
    assert all(value == len(SPOT) for value in result["filter_counts"].values()), result["filter_counts"]


def test_markers_and_multi_industry_are_filled(mysql_scratch):
    from sqlalchemy import text

    engine = mysql_scratch("picker-snapshot-marker")
    _sync(engine)
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT symbol, industry, is_st, is_star, is_bse "
                "FROM fusion_picker_snapshot ORDER BY symbol"
            )
        ).mappings().all()

    by_symbol = {row["symbol"]: dict(row) for row in rows}
    assert by_symbol["600519"]["industry"] == "白酒、食品饮料"
    assert bool(by_symbol["600519"]["is_st"]) is False
    assert bool(by_symbol["688001"]["is_st"]) is True
    assert bool(by_symbol["688001"]["is_star"]) is True
    assert bool(by_symbol["830799"]["is_bse"]) is True


def test_rerunning_the_same_day_keeps_row_count(mysql_scratch):
    engine = mysql_scratch("picker-snapshot-idempotent")
    first = _sync(engine)
    second = _sync(engine)

    assert first["written_rows"] == second["written_rows"] == len(SPOT)
    assert _count(engine) == len(SPOT)


def test_all_empty_column_is_named_and_rows_still_written(mysql_scratch):
    engine = mysql_scratch("picker-snapshot-missing")
    result = _sync(
        engine,
        performance={},
        fund_flow={},
        ratio={},
        five_day={},
        five_day_tencent={},
        industry_map={},
    )

    assert result["status"] == "partial"
    assert result["written_rows"] == len(SPOT)
    assert _count(engine) == len(SPOT)
    for column in (
        "industry",
        "pct_chg_5d",
        "revenue_yoy",
        "profit_yoy",
        "debt_ratio",
        "dividend_yield",
        "fund_flow",
    ):
        assert column in result["missing_columns"], result["missing_columns"]
    assert "整列为空" in result["message"]


def test_empty_spot_table_keeps_existing_rows(mysql_scratch):
    engine = mysql_scratch("picker-snapshot-empty")
    _sync(engine)
    result = _sync(engine, spot_rows=[])

    assert result["status"] == "empty"
    assert _count(engine) == len(SPOT)


def test_non_trading_day_is_skipped(monkeypatch, mysql_scratch):
    engine = mysql_scratch("picker-snapshot-skip")
    monkeypatch.setattr(sync, "is_trade_day", lambda day: False)

    result = sync.run_daily("2026-12-05", engine=engine, spot_rows=SPOT)

    assert result["status"] == "skipped"
    assert result["trade_date"] == "2026-12-05"
    assert "非交易日" in result["message"]


def test_valuation_columns_are_filled_from_datacenter(mysql_scratch):
    engine = mysql_scratch("picker-snapshot-valuation")
    result = _sync(engine, spot_rows=SPOT_SINA, valuation=VALUATION)

    assert result["status"] == "success"
    for column in ("pe", "pb", "market_cap"):
        assert result["columns"][column] == len(SPOT_SINA), result["columns"]
        assert result["column_sources"][column] == "datacenter"
    assert "估值补源：东财数据中心" in result["message"]


def test_valuation_fallback_failure_is_named(mysql_scratch):
    engine = mysql_scratch("picker-snapshot-valuation-empty")
    result = _sync(engine, spot_rows=SPOT_SINA, valuation={})

    assert result["status"] == "partial"
    for column in ("pe", "pb", "market_cap"):
        assert column in result["missing_columns"], result["missing_columns"]
        assert result["column_sources"][column] == "none"
    assert "整列为空" in result["message"]


def test_five_day_falls_back_to_tencent_when_local_empty(mysql_scratch):
    engine = mysql_scratch("picker-snapshot-five-day-tencent")
    result = _sync(engine, five_day={}, five_day_tencent=FIVE_DAY)

    assert result["columns"]["pct_chg_5d"] == len(SPOT)
    assert result["column_sources"]["pct_chg_5d"] == "tencent_kline"
    assert "五日涨幅补源：腾讯日K" in result["message"]


def test_five_day_mixes_local_and_tencent(mysql_scratch):
    engine = mysql_scratch("picker-snapshot-five-day-mix")
    result = _sync(
        engine,
        five_day={"600519": 3.2},
        five_day_tencent=FIVE_DAY,
    )

    assert result["columns"]["pct_chg_5d"] == len(SPOT)
    assert result["column_sources"]["pct_chg_5d"] == "local+tencent_kline"


def test_tencent_five_day_is_not_used_for_historical_day(monkeypatch, mysql_scratch):
    engine = mysql_scratch("picker-snapshot-five-day-history")
    monkeypatch.setattr(sync, "resolve_trade_date", lambda value=None: "2026-12-03")

    result = sync.sync_day(
        "2026-12-01",
        engine=engine,
        spot_rows=SPOT,
        performance=PERFORMANCE,
        fund_flow=FUND_FLOW,
        ratio=RATIO,
        five_day={},
        industry_map=INDUSTRY,
    )

    assert result["columns"]["pct_chg_5d"] == 0
    assert "只提供 2026-12-03 最近交易日，2026-12-01 不回填" in result["message"]


def test_local_five_day_does_not_call_tencent(monkeypatch, mysql_scratch):
    engine = mysql_scratch("picker-snapshot-five-day-local-only")

    def boom(codes, trade_date):
        raise AssertionError("本地已覆盖时不应出网")

    monkeypatch.setattr(sync, "fetch_five_day_returns_tencent", boom)
    result = _sync(engine, five_day=FIVE_DAY)

    assert result["columns"]["pct_chg_5d"] == len(SPOT)
    assert result["column_sources"]["pct_chg_5d"] == "local"


def test_tencent_is_the_default_gap_filler(monkeypatch, mysql_scratch):
    engine = mysql_scratch("picker-snapshot-five-day-default")
    monkeypatch.setattr(sync, "resolve_trade_date", lambda value=None: "2026-12-03")
    monkeypatch.setattr(
        sync,
        "fetch_five_day_returns_tencent",
        lambda codes, trade_date: {
            code: FIVE_DAY.get(code) for code in codes if code in FIVE_DAY
        },
    )

    result = _sync(engine, five_day={})

    assert result["columns"]["pct_chg_5d"] == len(SPOT)
    assert result["column_sources"]["pct_chg_5d"] == "tencent_kline"


def test_industry_table_missing_is_named_missing(mysql_scratch):
    engine = mysql_scratch("picker-snapshot-industry-missing")
    result = _sync(engine, industry_map=None)

    assert result["industry_status"] == "missing"
    assert "industry" in result["missing_columns"]
    assert "表缺失" in result["message"]
    assert "表为空" not in result["message"]


def test_industry_table_empty_is_named_empty(mysql_scratch):
    engine = mysql_scratch("picker-snapshot-industry-empty")
    industry_map_store.ensure_schema(engine)
    result = _sync(engine, industry_map=None)

    assert result["industry_status"] == "empty"
    assert "industry" in result["missing_columns"]
    assert "表为空" in result["message"]
    assert "表缺失" not in result["message"]


def test_valuation_snapshot_parses_datacenter_rows(monkeypatch):
    fin_snapshot._CACHE.clear()

    def rows(day):
        assert day == "2026-12-03"
        return [
            {
                "SECURITY_CODE": "600519",
                "PE_TTM": 22.5,
                "PB_MRQ": 6.8,
                "TOTAL_MARKET_CAP": 1_900_000_000_000.0,
            },
            {
                "SECURITY_CODE": "000001",
                "PE_TTM": None,
                "PB_MRQ": 0.5,
                "TOTAL_MARKET_CAP": 230_000_000_000.0,
            },
        ]

    monkeypatch.setattr(fin_snapshot._ValuationGateway, "rows", classmethod(lambda cls, day: rows(day)))
    snapshot = fin_snapshot.fetch_valuation_snapshot("2026-12-03")

    assert snapshot["600519"] == {
        "pe": 22.5,
        "pb": 6.8,
        "market_cap": 1_900_000_000_000.0,
    }
    assert snapshot["000001"]["pe"] is None
    assert snapshot["000001"]["market_cap"] == 230_000_000_000.0


def test_five_day_network_reads_fund_flow_rank(monkeypatch):
    fin_snapshot._CACHE.clear()
    rows = [
        {"代码": "600519", "5日涨跌幅": 3.2},
        {"代码": "000001", "5日涨跌幅": None},
    ]
    monkeypatch.setattr(
        fin_snapshot._Gateway,
        "five_day_network_table",
        classmethod(lambda cls: rows),
    )

    snapshot = fin_snapshot.fetch_five_day_returns_network(["600519", "000001"])

    assert snapshot == {"600519": 3.2}


def test_valuation_snapshot_failure_returns_empty(monkeypatch):
    fin_snapshot._CACHE.clear()

    def boom(cls, day):
        raise RuntimeError("network down")

    monkeypatch.setattr(fin_snapshot._ValuationGateway, "rows", classmethod(boom))

    assert fin_snapshot.fetch_valuation_snapshot("2026-12-03") == {}


def test_five_day_network_failure_returns_empty(monkeypatch):
    fin_snapshot._CACHE.clear()

    def boom(cls):
        raise RuntimeError("network down")

    monkeypatch.setattr(
        fin_snapshot._Gateway, "five_day_network_table", classmethod(boom)
    )

    assert fin_snapshot.fetch_five_day_returns_network(["600519"]) == {}


# ── 分批写入：批大小、事务边界与失败语义 ──────────────────────────────


def _day_rows(count: int, *, symbols=None) -> list:
    """直接喂 ``replace_day`` 的行：``trade_date`` 必填，其余列给非空值便于计数。"""
    return [
        {
            "trade_date": "2026-12-03",
            "symbol": symbols[index] if symbols else f"{index:06d}",
            "name": f"股票{index}",
            "industry": "测试行业",
            "price": 10.0,
            "pe": 10.0,
            "pb": 1.0,
            "market_cap": 1_000_000.0,
            "amount": 1_000.0,
            "pct_chg_5d": 1.0,
            "is_st": False,
            "is_star": False,
            "is_bse": False,
            "revenue_yoy": 1.0,
            "profit_yoy": 1.0,
            "debt_ratio": 10.0,
            "dividend_yield": 1.0,
            "fund_flow": 1.0,
        }
        for index in range(count)
    ]


def test_replace_day_writes_thousand_rows_in_batches(mysql_scratch):
    engine = mysql_scratch("picker-snapshot-batch")
    batches = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith("INSERT INTO fusion_picker_snapshot"):
            batches.append(len(parameters) if executemany else 1)

    event.listen(engine, "before_cursor_execute", _record)
    try:
        written = sync.replace_day("2026-12-03", _day_rows(1000), engine=engine)
    finally:
        event.remove(engine, "before_cursor_execute", _record)

    assert sync.BATCH_SIZE == 500
    assert written == 1000
    assert len(batches) == 2, batches
    assert sum(batches) == 1000
    assert _count(engine) == 1000


def test_second_batch_failure_raises_after_first_batch_commits(mysql_scratch):
    engine = mysql_scratch("picker-snapshot-batch-fail")
    symbols = [f"{index:06d}" for index in range(1000)]
    symbols[500] = symbols[501]

    with pytest.raises(IntegrityError):
        sync.replace_day("2026-12-03", _day_rows(1000, symbols=symbols), engine=engine)

    assert _count(engine) == 500


def test_first_batch_failure_keeps_previous_day(mysql_scratch):
    engine = mysql_scratch("picker-snapshot-first-batch-fail")
    assert sync.replace_day("2026-12-03", _day_rows(3), engine=engine) == 3

    symbols = ["000000", "000001", "000001"] + [f"{index:06d}" for index in range(3, 600)]
    with pytest.raises(IntegrityError):
        sync.replace_day("2026-12-03", _day_rows(600, symbols=symbols), engine=engine)

    assert _count(engine) == 3


def test_empty_rows_delete_only_and_return_zero(mysql_scratch):
    engine = mysql_scratch("picker-snapshot-empty-replace")
    sync.replace_day("2026-12-03", _day_rows(3), engine=engine)

    assert sync.replace_day("2026-12-03", [], engine=engine) == 0
    assert _count(engine) == 0


def test_replace_day_is_idempotent(mysql_scratch):
    engine = mysql_scratch("picker-snapshot-replace-idempotent")
    rows = _day_rows(1000)

    assert sync.replace_day("2026-12-03", rows, engine=engine) == 1000
    assert sync.replace_day("2026-12-03", rows, engine=engine) == 1000
    assert _count(engine) == 1000
