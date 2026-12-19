"""日线建表与三年回补的验收用例：唯一键、两路口径、覆盖写、幂等、版本失效、单片隔离。

跑法（真库；不注入 ``MYSQL_TEST_URL`` 会整批 skip，不算通过）::

    MYSQL_TEST_URL='mysql+pymysql://root:***@127.0.0.1:3307/mysql' \
        .venv/bin/python -m pytest tests/fusion/test_daily_backfill.py -q
"""

from __future__ import annotations

import logging

import pytest
from sqlalchemy import text

from fusion.market import backfill, daily_store

#: 固定结束日，避免用例依赖运行当天是不是交易日。
END = "2026-11-27"


def _row(
    day: str,
    *,
    close: float = 10.0,
    pct: float = 1.0,
    change: float = 0.1,
    symbol: str = "600519",
) -> dict:
    """一行 akshare 真实列名形态的历史日线。"""
    return {
        "日期": day,
        "股票代码": symbol,
        "开盘": close - 0.2,
        "最高": close + 0.3,
        "最低": close - 0.4,
        "收盘": close,
        "成交量": 1000.0,
        "成交额": 1.0e7,
        "振幅": 1.0,
        "涨跌幅": pct,
        "涨跌额": change,
        "换手率": 0.5,
    }


class _StubGateway:
    """两路固定返回历史行；``calls`` 记录真取过哪些代码、走的哪一路。

    ``failing`` / ``pct_failing`` 里的代码在对应那一路抛异常，用来验证单路失败时的
    写库行为与失败清单。
    """

    def __init__(self, tables, failing=(), pct_tables=None, pct_failing=()):
        self.tables = tables
        self.pct_tables = tables if pct_tables is None else pct_tables
        self.failing = set(failing)
        self.pct_failing = set(pct_failing)
        self.calls = []

    def market_symbols(self):
        return list(self.tables)

    def price_table(self, symbol, start, end):
        self.calls.append(("price", symbol, start, end))
        if symbol in self.failing:
            raise RuntimeError("模拟价格取数失败")
        return self.tables[symbol]

    def pct_table(self, symbol, start, end):
        self.calls.append(("pct", symbol, start, end))
        if symbol in self.pct_failing:
            raise RuntimeError("模拟前复权取数失败")
        return self.pct_tables[symbol]


def _gateway(tables=None, failing=(), pct_tables=None, pct_failing=()):
    return _StubGateway(
        tables or {}, failing=failing, pct_tables=pct_tables, pct_failing=pct_failing
    )


def test_unique_key_is_symbol_and_trade_date(mysql_scratch):
    """唯一键必须是（代码, 交易日期）两列；主键 id 不算业务唯一键。"""
    engine = mysql_scratch("daily-key")
    daily_store.ensure_schema(engine=engine)

    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT index_name, column_name, seq_in_index "
                "FROM information_schema.statistics "
                "WHERE table_schema = DATABASE() AND table_name = :table "
                "AND non_unique = 0 AND index_name <> 'PRIMARY' "
                "ORDER BY index_name, seq_in_index"
            ),
            {"table": daily_store.TABLE},
        ).all()

    grouped = {}
    for index_name, column_name, seq in rows:
        grouped.setdefault(index_name, []).append((seq, column_name))

    unique_indexes = [tuple(name for _, name in sorted(cols)) for cols in grouped.values()]
    assert ("symbol", "trade_date") in unique_indexes


def test_rows_take_prices_from_raw_and_pct_from_forward_adjusted():
    """价格/昨收取不复权那一路，涨跌幅只认前复权那一路的「涨跌幅」。"""
    prices = [_row("2026-11-26", close=10.5, pct=9.9, change=0.1)]
    pcts = [_row("2026-11-26", close=9.0, pct=-2.5, change=-0.2)]

    rows = backfill.daily_rows(prices, pcts, "600519")

    assert rows[0]["close_price"] == 10.5
    assert rows[0]["pct_chg"] == -2.5
    assert rows[0]["prev_close"] == pytest.approx(10.4)
    assert rows[0]["trade_date"] == "2026-11-26"
    assert rows[0]["symbol"] == "600519"


def test_missing_pct_day_is_blanked_not_inferred_from_price():
    """前复权缺某天：该天涨跌幅置空；已有的那天按前复权值，价格仍来自不复权。"""
    prices = [
        _row("2026-11-25", close=10.0, pct=1.1),
        _row("2026-11-26", close=11.0, pct=10.0, change=1.0),
    ]
    pcts = [_row("2026-11-25", close=9.0, pct=2.0)]

    rows = backfill.daily_rows(prices, pcts, "600519")
    by_day = {row["trade_date"]: row for row in rows}

    assert by_day["2026-11-25"]["pct_chg"] == 2.0
    assert by_day["2026-11-26"]["pct_chg"] is None
    assert by_day["2026-11-26"]["close_price"] == 11.0


def test_rows_without_pct_column_fail_loudly():
    """前复权那一路缺「涨跌幅」列，整只标的上报为失败，不许写出只有价格的行。"""
    prices = [_row("2026-11-26")]
    pcts = [{key: value for key, value in _row("2026-11-26").items() if key != "涨跌幅"}]

    with pytest.raises(ValueError, match="涨跌幅"):
        backfill.daily_rows(prices, pcts, "600519")


def test_price_rows_without_required_column_fail_loudly():
    """不复权价格缺列同样整只失败，不许写出残缺行。"""
    prices = [{key: value for key, value in _row("2026-11-26").items() if key != "成交量"}]

    with pytest.raises(ValueError, match="成交量"):
        backfill.daily_rows(prices, [_row("2026-11-26")], "600519")


def test_write_is_idempotent_and_overwrites_pct(mysql_scratch):
    """同一批行写两遍行数不变；再写一次同键行，价格与涨跌幅都被覆盖。"""
    engine = mysql_scratch("daily-idem")
    prices = [
        _row("2026-11-25", close=10.0, pct=1.0),
        _row("2026-11-26", close=10.5, pct=5.0),
    ]
    pcts = [_row("2026-11-25", pct=1.2), _row("2026-11-26", pct=4.8)]
    rows = backfill.daily_rows(prices, pcts, "600519")

    first = daily_store.write_rows(rows, engine=engine)
    second = daily_store.write_rows(rows, engine=engine)

    assert (first, second) == (2, 2)
    assert daily_store.count_for_symbols(["600519"], engine=engine) == 2

    updated = [dict(rows[0], close_price=11.0, pct_chg=-3.5)]
    daily_store.write_rows(updated, engine=engine)
    with engine.begin() as conn:
        close, pct = conn.execute(
            text(
                f"SELECT close_price, pct_chg FROM {daily_store.TABLE} "
                "WHERE symbol = :symbol AND trade_date = :day"
            ),
            {"symbol": "600519", "day": "2026-11-25"},
        ).one()
    assert float(close) == 11.0
    assert float(pct) == -3.5
    assert daily_store.count_for_symbols(["600519"], engine=engine) == 2


def test_run_writes_shard_then_resume_skips_it(mysql_scratch, caplog):
    """一片跑完落盘；重跑跳过该片，不再取数，行数不变。"""
    engine = mysql_scratch("daily-resume")
    gateway = _gateway(
        {
            "600519": [_row("2026-11-25"), _row("2026-11-26")],
            "000858": [_row("2026-11-25", symbol="000858"), _row("2026-11-26", symbol="000858")],
        }
    )
    service = backfill.BackfillService(gateway=gateway, engine=engine)

    with caplog.at_level(logging.INFO, logger=backfill.__name__):
        first = service.run(shard_size=2, end_date=END)
        calls_after_first = list(gateway.calls)
        second = service.run(shard_size=2, end_date=END)

    assert first["ran"] == 1 and first["skipped"] == 0
    assert first["rows_written"] == 4
    assert first["table_rows"] == 4 and first["table_symbols"] == 2
    assert (first["first_date"], first["last_date"]) == ("2026-11-25", "2026-11-26")
    assert first["failed_symbols"] == []

    assert second["ran"] == 0 and second["skipped"] == 1
    assert second["table_rows"] == 4
    assert gateway.calls == calls_after_first
    assert "已完成，跳过" in caplog.text


def test_increment_fetches_only_the_requested_window(mysql_scratch):
    """窗口补数只取给定区间，不按三年窗口切片，也不写分片进度。"""
    engine = mysql_scratch("daily-increment")
    gateway = _gateway({"600519": [_row("2026-11-27")]})
    service = backfill.BackfillService(gateway=gateway, engine=engine)

    written = service.increment("2026-11-27", "2026-11-27")

    assert written == 1
    assert gateway.calls == [
        ("price", "600519", "2026-11-27", "2026-11-27"),
        ("pct", "600519", "2026-11-27", "2026-11-27"),
    ]
    assert daily_store.table_stats(engine=engine)["last_date"] == "2026-11-27"


def test_fetch_version_bump_reruns_done_shards(mysql_scratch, monkeypatch):
    """取数版本一变，旧版本写着 done 的片不再被跳过，自动重跑且行数不变。"""
    engine = mysql_scratch("daily-version")
    gateway = _gateway({"600519": [_row("2026-11-25")]})
    service = backfill.BackfillService(gateway=gateway, engine=engine)

    first = service.run(shard_size=2, end_date=END)
    assert first["ran"] == 1
    calls_after_first = len(gateway.calls)

    second = service.run(shard_size=2, end_date=END)
    assert second["skipped"] == 1
    assert len(gateway.calls) == calls_after_first

    monkeypatch.setattr(backfill, "FETCH_VERSION", backfill.FETCH_VERSION + 1)
    third = service.run(shard_size=2, end_date=END)

    assert third["ran"] == 1 and third["skipped"] == 0
    assert third["table_rows"] == 1
    assert len(gateway.calls) == calls_after_first + 2  # 价格 + 前复权各再取一次

    with engine.begin() as conn:
        keys = [
            row[0]
            for row in conn.execute(text(f"SELECT shard_key FROM {backfill.STATE_TABLE}"))
        ]
    assert sorted(keys) == sorted(
        [f"v{backfill.FETCH_VERSION - 1}|600519:600519", f"v{backfill.FETCH_VERSION}|600519:600519"]
    )


def test_missing_forward_pct_day_is_reported_and_only_that_day_is_null(mysql_scratch):
    """前复权缺一天：该天涨跌幅落空、标的进失败清单，另一天照写前复权值。"""
    engine = mysql_scratch("daily-pct-missing")
    gateway = _gateway(
        {"600519": [_row("2026-11-25", pct=1.1), _row("2026-11-26", pct=9.9)]},
        pct_tables={"600519": [_row("2026-11-25", pct=1.2)]},
    )
    service = backfill.BackfillService(gateway=gateway, engine=engine)

    summary = service.run(shard_size=2, end_date=END)

    assert summary["failed_symbols"] == ["600519"]
    assert summary["table_rows"] == 2
    with engine.begin() as conn:
        stored = dict(
            conn.execute(
                text(
                    f"SELECT trade_date, pct_chg FROM {daily_store.TABLE} "
                    "WHERE symbol = :symbol"
                ),
                {"symbol": "600519"},
            ).all()
        )
    assert float(stored["2026-11-25"]) == 1.2
    assert stored["2026-11-26"] is None


def test_pct_route_failure_keeps_price_rows_with_null_pct(mysql_scratch):
    """前复权整条取不到：价格行照写、涨跌幅置空，标的进失败清单等下次重试。"""
    engine = mysql_scratch("daily-pct-fail")
    gateway = _gateway({"600519": [_row("2026-11-25", pct=9.9)]}, pct_failing={"600519"})
    service = backfill.BackfillService(gateway=gateway, engine=engine)

    summary = service.run(shard_size=2, end_date=END)

    assert summary["failed_symbols"] == ["600519"]
    assert summary["table_rows"] == 1
    with engine.begin() as conn:
        pct = conn.execute(
            text(f"SELECT pct_chg FROM {daily_store.TABLE} WHERE symbol = :symbol"),
            {"symbol": "600519"},
        ).scalar()
    assert pct is None


def test_one_failed_shard_does_not_stop_the_next(mysql_scratch):
    """第一片单只失败只记清单，第二片照常跑完；``partial`` 的片下次不会被跳过。"""
    engine = mysql_scratch("daily-fail")
    gateway = _gateway(
        {
            "000002": [_row("2026-11-25", symbol="000002")],
            "600519": [_row("2026-11-25")],
        },
        failing={"000002"},
    )
    service = backfill.BackfillService(gateway=gateway, engine=engine)

    first = service.run(shard_size=1, end_date=END)

    assert first["failed_symbols"] == ["000002"]
    assert first["rows_written"] == 1
    assert first["table_rows"] == 1
    assert first["ran"] == 2

    # 失败不是 done：下一次重跑会重试这一片，成功的片仍被跳过。
    calls_after_first = len(gateway.calls)
    second = service.run(shard_size=1, end_date=END)
    assert len(gateway.calls) == calls_after_first + 1
    assert second["skipped"] == 1
    assert second["failed_symbols"] == ["000002"]


def test_empty_symbol_list_runs_nothing(mysql_scratch):
    """空清单就是「什么都不跑」，不许回退成全市场。"""
    engine = mysql_scratch("daily-empty")
    gateway = _gateway({"600519": [_row("2026-11-25")]})
    service = backfill.BackfillService(gateway=gateway, engine=engine)

    summary = service.run([], shard_size=2, end_date=END)

    assert summary["shards"] == 0
    assert summary["ran"] == 0
    assert summary["table_rows"] == 0
    assert gateway.calls == []


def test_a_failed_write_rolls_back_only_that_shard(mysql_scratch, monkeypatch):
    """一片写库异常只回滚该片，后面的片照跑；重跑会重试失败的片。"""
    engine = mysql_scratch("daily-write-fail")
    gateway = _gateway(
        {
            "000002": [_row("2026-11-25", symbol="000002")],
            "600519": [_row("2026-11-25")],
        }
    )
    service = backfill.BackfillService(gateway=gateway, engine=engine)
    real_write = daily_store.write_rows
    state = {"fail": True}

    def flaky(rows, engine=None):
        if state["fail"]:
            state["fail"] = False
            raise RuntimeError("模拟写库失败")
        return real_write(rows, engine=engine)

    monkeypatch.setattr(daily_store, "write_rows", flaky)
    first = service.run(shard_size=1, end_date=END)

    assert first["failed_shards"] == [backfill._shard_key(["000002"])]
    assert first["ran"] == 1
    assert first["table_rows"] == 1

    second = service.run(shard_size=1, end_date=END)

    assert second["failed_shards"] == []
    assert second["skipped"] == 1
    assert second["table_rows"] == 2


def test_window_is_three_years_and_constant_is_three():
    """跨度常量与区间端点：结束日到三年前同日。"""
    assert backfill.YEARS == 3
    assert backfill._three_year_window(END) == ("2023-11-27", "2026-11-27")
