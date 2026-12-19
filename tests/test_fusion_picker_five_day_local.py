"""五日涨幅本地优先：本地日线齐备直接算，缺数或落后才走网络。"""

from __future__ import annotations

import asyncio
import logging

import pytest
from sqlalchemy import text

from fusion.picker import sources
from fusion.picker.sources import AkshareSource

DAY = "2026-11-27"
PREV_DAYS = [
    "2026-11-20",
    "2026-11-23",
    "2026-11-24",
    "2026-11-25",
    "2026-11-26",
    DAY,
]
PCT = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]


@pytest.fixture
def engine(mysql_scratch):
    """最小日线表：本用例只读 symbol / trade_date / pct_chg 三列。

    用真 MySQL 临时库：``_with_five_day`` 会把读库放进工作线程，连接池跨线程共享。
    """
    target = mysql_scratch("kline-five-day")
    with target.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE fusion_daily_kline "
                "(symbol TEXT, trade_date TEXT, pct_chg REAL)"
            )
        )
        rows = [(day, 2.0) for day in PREV_DAYS]
        for day, pct in zip(PREV_DAYS, PCT):
            conn.execute(
                text(
                    "INSERT INTO fusion_daily_kline (symbol, trade_date, pct_chg) "
                    "VALUES (:symbol, :day, :pct)"
                ),
                {"symbol": "600000", "day": day, "pct": pct},
            )
        # 落后一天：最后一条不在最近已收盘交易日。
        for day, pct in zip(PREV_DAYS[:-1], PCT[:-1]):
            conn.execute(
                text(
                    "INSERT INTO fusion_daily_kline (symbol, trade_date, pct_chg) "
                    "VALUES (:symbol, :day, :pct)"
                ),
                {"symbol": "600001", "day": day, "pct": pct},
            )
        # 窗口里有一条涨跌幅为空：整只按本地缺失处理。
        for day, pct in rows:
            conn.execute(
                text(
                    "INSERT INTO fusion_daily_kline (symbol, trade_date, pct_chg) "
                    "VALUES (:symbol, :day, :pct)"
                ),
                {"symbol": "600002", "day": day, "pct": None if day == PREV_DAYS[2] else pct},
            )
    try:
        yield target
    finally:
        target.dispose()


def test_local_reader_multiplies_pct_chg_and_rejects_stale_or_incomplete(engine):
    got = sources.fetch_five_day_returns_local(["sh600000", "600001", "600002"], DAY, engine=engine)

    expected = 1.0
    for pct in PCT[1:]:
        expected *= 1.0 + pct / 100.0
    assert got.keys() == {"600000"}
    assert got["600000"] == pytest.approx((expected - 1.0) * 100.0)
    assert "600001" not in got
    assert "600002" not in got


def test_local_reader_accepts_exactly_five_daily_returns(engine):
    """pct_chg 是日收益率，5 条就够算 5 个交易日，不需要第六条基准。"""
    with engine.begin() as conn:
        for day, pct in zip(PREV_DAYS[1:], PCT[1:]):
            conn.execute(
                text(
                    "INSERT INTO fusion_daily_kline (symbol, trade_date, pct_chg) "
                    "VALUES (:symbol, :day, :pct)"
                ),
                {"symbol": "600004", "day": day, "pct": pct},
            )

    got = sources.fetch_five_day_returns_local(["600004"], DAY, engine=engine)

    expected = 1.0
    for pct in PCT[1:]:
        expected *= 1.0 + pct / 100.0
    assert got["600004"] == pytest.approx((expected - 1.0) * 100.0)


def test_local_reader_keeps_a_real_zero_return(engine):
    with engine.begin() as conn:
        for day in PREV_DAYS:
            conn.execute(
                text(
                    "INSERT INTO fusion_daily_kline (symbol, trade_date, pct_chg) "
                    "VALUES (:symbol, :day, :pct)"
                ),
                {"symbol": "600003", "day": day, "pct": 0.0},
            )

    got = sources.fetch_five_day_returns_local(["600003"], DAY, engine=engine)

    assert got == {"600003": 0.0}


def test_local_reader_returns_empty_when_database_is_unavailable(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("连接被拒绝")

    monkeypatch.setattr(sources.db, "fetch_all", boom)

    assert sources.fetch_five_day_returns_local(["600000"], DAY) == {}


def test_with_five_day_uses_local_and_never_calls_network(monkeypatch, engine):
    monkeypatch.setattr(sources, "resolve_trade_date", lambda _=None: DAY)
    real = sources.fetch_five_day_returns_local
    monkeypatch.setattr(
        sources,
        "fetch_five_day_returns_local",
        lambda codes, day: real(codes, day, engine=engine),
    )

    def network(code):
        raise AssertionError(f"本地已命中，不应发起网络请求：{code}")

    monkeypatch.setattr(sources, "fetch_five_day_return", network)

    rows = [{"代码": "600000", "名称": "浦发银行"}]
    got = asyncio.run(AkshareSource(loader=lambda: [])._with_five_day(rows))

    expected = 1.0
    for pct in PCT[1:]:
        expected *= 1.0 + pct / 100.0
    assert got[0]["区间涨幅"] == pytest.approx((expected - 1.0) * 100.0)


def test_with_five_day_requests_network_only_for_local_misses(monkeypatch, engine):
    monkeypatch.setattr(sources, "resolve_trade_date", lambda _=None: DAY)
    real = sources.fetch_five_day_returns_local
    monkeypatch.setattr(
        sources,
        "fetch_five_day_returns_local",
        lambda codes, day: real(codes, day, engine=engine),
    )
    seen = []

    def network(code):
        seen.append(code)
        return 7.0

    monkeypatch.setattr(sources, "fetch_five_day_return", network)

    rows = [{"代码": "600000"}, {"代码": "000001"}]
    got = asyncio.run(AkshareSource(loader=lambda: [])._with_five_day(rows))

    expected = 1.0
    for pct in PCT[1:]:
        expected *= 1.0 + pct / 100.0
    assert seen == ["000001"]
    assert got[0]["区间涨幅"] == pytest.approx((expected - 1.0) * 100.0)
    assert got[1]["区间涨幅"] == 7.0


def test_with_five_day_keeps_both_misses_as_none(monkeypatch):
    monkeypatch.setattr(sources, "resolve_trade_date", lambda _=None: DAY)
    monkeypatch.setattr(sources, "fetch_five_day_returns_local", lambda codes, day: {})
    monkeypatch.setattr(sources, "fetch_five_day_return", lambda code: None)

    got = asyncio.run(AkshareSource(loader=lambda: [])._with_five_day([{"代码": "600000"}]))

    assert got[0]["区间涨幅"] is None


def test_with_five_day_logs_local_and_network_hits(monkeypatch, caplog):
    monkeypatch.setattr(sources, "resolve_trade_date", lambda _=None: DAY)
    monkeypatch.setattr(
        sources, "fetch_five_day_returns_local", lambda codes, day: {"600000": 1.0}
    )
    monkeypatch.setattr(sources, "fetch_five_day_return", lambda code: 2.0)

    with caplog.at_level(logging.INFO, logger="fusion.picker.sources"):
        asyncio.run(
            AkshareSource(loader=lambda: [])._with_five_day(
                [{"代码": "600000"}, {"代码": "000001"}]
            )
        )

    message = "".join(record.getMessage() for record in caplog.records)
    assert "本地命中 1 只" in message
    assert "网络命中 1 只" in message
    assert "000001" in message
