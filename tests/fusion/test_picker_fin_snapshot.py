"""选股基本面数据层：按交易日缓存、异常收敛、缺列为 None、代码归一。"""

from __future__ import annotations

import threading
import time
from datetime import date

import pandas as pd
import pytest

from fusion.picker import fin_snapshot, ths_fund_flow


class FakeAk:
    """替身 akshare 模块：只暴露业绩与历史日线两个函数，并记录调用与参数。"""

    def __init__(
        self,
        *,
        performance=None,
        history=None,
        performance_error=None,
        history_error=None,
    ):
        self._performance = performance
        self._history = history
        self._performance_error = performance_error
        self._history_error = history_error
        self.performance_calls = []
        self.history_calls = []

    def stock_yjbb_em(self, date):
        self.performance_calls.append(date)
        if self._performance_error is not None:
            raise self._performance_error
        return self._performance

    def stock_zh_a_hist(self, **kwargs):
        self.history_calls.append(kwargs)
        if self._history_error is not None:
            raise self._history_error
        return self._history


@pytest.fixture(autouse=True)
def clean_cache():
    fin_snapshot._CACHE.clear()
    yield
    fin_snapshot._CACHE.clear()


@pytest.fixture
def fixed_day(monkeypatch):
    day = date(2026, 11, 27)
    monkeypatch.setattr(fin_snapshot._TradeDay, "today", lambda: day)
    return day


@pytest.fixture
def install_ak(monkeypatch):
    def install(fake):
        monkeypatch.setattr(fin_snapshot._Gateway, "_module", fake)
        return fake

    return install


@pytest.fixture
def install_fund_flow(monkeypatch):
    """替身自建取数模块：资金流用例不触网、也不经过 akshare。"""

    def install(table=None, error=None):
        calls = []

        def fake():
            calls.append(True)
            if error is not None:
                raise error
            return table

        fake.calls = calls
        monkeypatch.setattr(ths_fund_flow, "fetch_fund_flow_table", fake)
        return fake

    return install


def performance_frame():
    return pd.DataFrame(
        {
            "股票代码": ["600000", "sh000001", "300750"],
            "营业总收入-同比增长": [12.5, -3.2, "—"],
            "净利润-同比增长": [3.0, 8.8, 15.1],
        }
    )


def test_performance_snapshot_normalizes_codes_and_fields(fixed_day, install_ak):
    fake = install_ak(FakeAk(performance=performance_frame()))

    snapshot = fin_snapshot.fetch_performance_snapshot()

    assert set(snapshot) == {"600000", "000001", "300750"}
    assert snapshot["600000"] == {"revenue_yoy": 12.5, "profit_yoy": 3.0}
    assert snapshot["000001"] == {"revenue_yoy": -3.2, "profit_yoy": 8.8}
    # 转换不了的营收值只影响这一格，净利润照常保留。
    assert snapshot["300750"] == {"revenue_yoy": None, "profit_yoy": 15.1}
    assert fake.performance_calls == ["20260930"]


def test_performance_missing_column_is_none(fixed_day, install_ak):
    frame = pd.DataFrame(
        {"股票代码": ["600000"], "净利润-同比增长": [5.5]}
    )
    install_ak(FakeAk(performance=frame))

    snapshot = fin_snapshot.fetch_performance_snapshot()

    assert snapshot == {"600000": {"revenue_yoy": None, "profit_yoy": 5.5}}


def test_performance_bad_row_does_not_empty_table(fixed_day, install_ak):
    frame = pd.DataFrame(
        {
            "股票代码": ["600000", None, "bad"],
            "营业总收入-同比增长": [1.0, 2.0, 3.0],
            "净利润-同比增长": [4.0, 5.0, 6.0],
        }
    )
    install_ak(FakeAk(performance=frame))

    snapshot = fin_snapshot.fetch_performance_snapshot()

    assert snapshot == {"600000": {"revenue_yoy": 1.0, "profit_yoy": 4.0}}


def test_performance_error_returns_empty(fixed_day, install_ak):
    install_ak(FakeAk(performance_error=RuntimeError("boom")))

    assert fin_snapshot.fetch_performance_snapshot() == {}


def test_performance_cached_within_trading_day(fixed_day, install_ak):
    fake = install_ak(FakeAk(performance=performance_frame()))

    first = fin_snapshot.fetch_performance_snapshot()
    second = fin_snapshot.fetch_performance_snapshot()

    assert first == second
    assert fake.performance_calls == ["20260930"]


def test_performance_refetches_on_next_trading_day(install_ak, monkeypatch):
    fake = install_ak(FakeAk(performance=performance_frame()))
    monkeypatch.setattr(fin_snapshot._TradeDay, "today", lambda: date(2026, 11, 27))
    fin_snapshot.fetch_performance_snapshot()
    monkeypatch.setattr(fin_snapshot._TradeDay, "today", lambda: date(2026, 11, 30))

    fin_snapshot.fetch_performance_snapshot()

    assert len(fake.performance_calls) == 2


def fund_flow_frame():
    return pd.DataFrame(
        {
            "股票代码": ["600000", "SZ000001"],
            "净额": ["5011.25万", "-3.43亿"],
        }
    )


def test_fund_flow_snapshot_reads_self_built_table_and_normalizes_codes(
    fixed_day, install_fund_flow
):
    fake = install_fund_flow(fund_flow_frame())

    snapshot = fin_snapshot.fetch_fund_flow_snapshot()

    assert snapshot == {"600000": 50112500.0, "000001": -343000000.0}
    # 调用点必须走自建取数模块，不再经过 akshare 的同花顺分页实现。
    assert fake.calls == [True]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("5011.25万", 50112500.0),
        ("3.43亿", 343000000.0),
        ("1234.5", 1234.5),
        ("", None),
        ("--", None),
    ],
)
def test_fund_flow_amount_units_are_parsed_into_yuan(
    fixed_day, install_fund_flow, raw, expected
):
    frame = pd.DataFrame({"股票代码": ["600000"], "净额": [raw]})
    install_fund_flow(frame)

    snapshot = fin_snapshot.fetch_fund_flow_snapshot()

    assert snapshot == ({} if expected is None else {"600000": expected})


def test_fund_flow_unparsable_row_is_skipped_not_fatal(fixed_day, install_fund_flow):
    frame = pd.DataFrame(
        {
            "股票代码": ["600000", "600001", "600002"],
            "净额": ["1.5亿", "abc", "—"],
        }
    )
    install_fund_flow(frame)

    assert fin_snapshot.fetch_fund_flow_snapshot() == {"600000": 150000000.0}


def test_fund_flow_missing_amount_column_is_empty(fixed_day, install_fund_flow):
    frame = pd.DataFrame({"股票代码": ["600000"]})
    install_fund_flow(frame)

    assert fin_snapshot.fetch_fund_flow_snapshot() == {}


def test_fund_flow_error_returns_empty(fixed_day, install_fund_flow):
    install_fund_flow(error=RuntimeError("boom"))

    assert fin_snapshot.fetch_fund_flow_snapshot() == {}


def history_frame():
    # 故意倒序给：取数侧要按日期排好，再用最后 6 个收盘价算 5 个交易日区间。
    closes = [10.73, 10.3, 10.2, 10.05, 10.1, 10.0, 9.9]
    dates = [
        "2026-11-27",
        "2026-11-26",
        "2026-11-25",
        "2026-11-24",
        "2026-11-23",
        "2026-11-20",
        "2026-11-19",
    ]
    return pd.DataFrame({"日期": dates, "收盘": closes})


def test_five_day_return_uses_last_six_closes(fixed_day, install_ak):
    fake = install_ak(FakeAk(history=history_frame()))

    value = fin_snapshot.fetch_five_day_return("sh600000")

    assert value == pytest.approx(7.3)
    assert fake.history_calls == [
        {
            "symbol": "600000",
            "period": "daily",
            "start_date": "20261018",
            "end_date": "20261127",
            "adjust": "qfq",
        }
    ]


def test_five_day_return_cached_per_code(fixed_day, install_ak):
    fake = install_ak(FakeAk(history=history_frame()))

    fin_snapshot.fetch_five_day_return("600000")
    fin_snapshot.fetch_five_day_return("600000")

    assert len(fake.history_calls) == 1


def test_five_day_return_invalid_code_skips_request(fixed_day, install_ak):
    fake = install_ak(FakeAk(history=history_frame()))

    assert fin_snapshot.fetch_five_day_return("股票") is None
    assert fake.history_calls == []


def test_five_day_return_insufficient_closes_is_none(fixed_day, install_ak):
    frame = pd.DataFrame(
        {
            "日期": ["2026-11-25", "2026-11-26", "2026-11-27"],
            "收盘": [10.0, 10.2, 10.4],
        }
    )
    install_ak(FakeAk(history=frame))

    assert fin_snapshot.fetch_five_day_return("600000") is None


def test_five_day_return_error_is_none(fixed_day, install_ak):
    install_ak(FakeAk(history_error=RuntimeError("boom")))

    assert fin_snapshot.fetch_five_day_return("600000") is None


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        (date(2026, 1, 15), "20251231"),
        (date(2026, 4, 1), "20260331"),
        (date(2026, 7, 1), "20260630"),
        (date(2026, 11, 27), "20260930"),
    ],
)
def test_report_period_uses_latest_finished_quarter(day, expected):
    assert fin_snapshot._TradeDay.report_period(day) == expected


def tencent_rows(closes, dates=None):
    """腾讯日K行：``[日期, 开, 收, 高, 低, 量]``，收盘价放在第 3 位。"""
    dates = dates or [
        "2026-11-26",
        "2026-11-27",
        "2026-11-30",
        "2026-12-01",
        "2026-12-02",
        "2026-12-03",
    ]
    return [
        [day, "0", str(close), "0", "0", "0"]
        for day, close in zip(dates, closes)
    ]


def install_tencent(monkeypatch, rows=None, error_codes=()):
    calls = []

    def fake(cls, code):
        calls.append(code)
        if code in error_codes:
            raise RuntimeError("boom")
        return rows or []

    monkeypatch.setattr(fin_snapshot._TencentGateway, "rows", classmethod(fake))
    return calls


def test_tencent_five_day_uses_last_six_closes(monkeypatch):
    calls = install_tencent(monkeypatch, tencent_rows([100.0, 101.0, 102.0, 103.0, 104.0, 107.3]))

    got = fin_snapshot.fetch_five_day_returns_tencent(["sh600519"], "2026-12-03")

    assert got == {"600519": pytest.approx(7.3)}
    assert calls == ["600519"]


def test_tencent_five_day_insufficient_bars_is_none(monkeypatch):
    install_tencent(monkeypatch, tencent_rows([100.0, 101.0, 102.0, 103.0, 104.0]))

    assert fin_snapshot.fetch_five_day_returns_tencent(["600519"], "2026-12-03") == {}


def test_tencent_five_day_suspended_last_bar_before_day_is_none(monkeypatch):
    rows = tencent_rows(
        [100.0, 101.0, 102.0, 103.0, 104.0, 105.0],
        ["2026-11-25", "2026-11-26", "2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02"],
    )
    install_tencent(monkeypatch, rows)

    assert fin_snapshot.fetch_five_day_returns_tencent(["600519"], "2026-12-03") == {}


def test_tencent_five_day_single_failure_does_not_break_batch(monkeypatch):
    calls = install_tencent(
        monkeypatch,
        tencent_rows([100.0, 101.0, 102.0, 103.0, 104.0, 107.3]),
        error_codes={"600001"},
    )

    got = fin_snapshot.fetch_five_day_returns_tencent(
        ["600519", "600001"], "2026-12-03"
    )

    assert got == {"600519": pytest.approx(7.3)}
    # 失败重试 1 次，成功那只只请求一次。
    assert calls.count("600001") == 2
    assert calls.count("600519") == 1


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("600519", "sh600519"),
        ("000001", "sz000001"),
        ("300750", "sz300750"),
        ("830799", "bj830799"),
        ("920002", "bj920002"),
    ],
)
def test_tencent_symbol_uses_exchange_prefix(code, expected):
    assert fin_snapshot._tencent_symbol(code) == expected

def test_tencent_kline_url_keeps_raw_commas():
    assert (
        fin_snapshot._tencent_kline_url("sh600519")
        == "https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get?param=sh600519,day,,,6,qfq"
    )


def test_tencent_rows_requests_exact_url(monkeypatch):
    requested = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": {"sh600519": {"qfqday": tencent_rows([100.0] * 6)}}}

    class FakeSession:
        def get(self, url, **kwargs):
            requested.append((url, kwargs))
            return FakeResponse()

    monkeypatch.setattr(
        fin_snapshot._TencentGateway,
        "session",
        classmethod(lambda cls: FakeSession()),
    )

    fin_snapshot._TencentGateway.rows("600519")

    assert requested[0][0] == (
        "https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get?param=sh600519,day,,,6,qfq"
    )
    assert "params" not in requested[0][1]


def test_tencent_session_sets_browser_user_agent(monkeypatch):
    monkeypatch.setattr(fin_snapshot._TencentGateway, "_local", threading.local())

    session = fin_snapshot._TencentGateway.session()

    assert session.headers["User-Agent"] == fin_snapshot.TENCENT_KLINE_HEADERS["User-Agent"]
    assert "Mozilla" in session.headers["User-Agent"]


def test_tencent_rows_waits_on_shared_throttle(monkeypatch):
    waits = []

    class FakeResponse:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": {"sh600519": {"qfqday": []}}}

    class FakeSession:
        def get(self, url, **kwargs):
            return FakeResponse()

    monkeypatch.setattr(
        fin_snapshot._TENCENT_THROTTLE, "wait", lambda: waits.append(True)
    )
    monkeypatch.setattr(
        fin_snapshot._TencentGateway,
        "session",
        classmethod(lambda cls: FakeSession()),
    )

    fin_snapshot._TencentGateway.rows("600519")

    assert waits == [True]


def test_tencent_throttle_spaces_consecutive_requests(monkeypatch):
    clock = {"now": 100.0}
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        clock["now"] += seconds

    monkeypatch.setattr(fin_snapshot.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(fin_snapshot.time, "sleep", fake_sleep)
    gate = fin_snapshot._RequestThrottle(0.2)

    gate.wait()
    gate.wait()
    gate.wait()

    assert sleeps == [pytest.approx(0.2), pytest.approx(0.2)]


def test_tencent_throttle_is_shared_by_threads_not_per_thread():
    interval = 0.08
    gate = fin_snapshot._RequestThrottle(interval)
    ready = threading.Barrier(4)

    def call():
        ready.wait()
        gate.wait()

    threads = [threading.Thread(target=call) for _ in range(4)]
    begin = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    elapsed = time.monotonic() - begin

    # 共用同一个间隔时 4 个线程排队要占 3 个间隔；各自 sleep 只需 1 个间隔。
    assert elapsed >= interval * 3 * 0.75


def test_tencent_request_constants_are_conservative():
    assert fin_snapshot.TENCENT_KLINE_WORKERS == 4
    assert fin_snapshot.TENCENT_KLINE_MIN_INTERVAL == pytest.approx(0.2)
    assert fin_snapshot.TENCENT_KLINE_RETRIES == 1
    assert fin_snapshot.TENCENT_KLINE_BACKOFF == pytest.approx(0.2)


def test_tencent_real_qfqday_rows_compute_five_day_return():
    """2026-12-03 实抓的 6 根前复权K线：首根收盘 1469.000、末根 1485.000。"""
    rows = [
        ["2026-11-26", "1470.000", "1469.000", "1473.000", "1456.000", "32408.000"],
        ["2026-11-27", "1469.990", "1472.360", "1481.410", "1452.990", "39808.000"],
        ["2026-11-30", "1465.000", "1465.500", "1490.000", "1456.360", "47754.000"],
        ["2026-12-01", "1464.330", "1481.060", "1486.430", "1450.100", "38560.000"],
        ["2026-12-02", "1470.580", "1481.780", "1494.740", "1462.000", "39828.000"],
        ["2026-12-03", "1477.020", "1485.000", "1485.000", "1466.000", "29834.000"],
    ]

    got = fin_snapshot._five_day_from_tencent_rows(rows, "2026-12-03")

    assert got == pytest.approx((1485.000 / 1469.000 - 1.0) * 100.0)
    assert got == pytest.approx(1.0892, abs=1e-4)
