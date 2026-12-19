"""资金活跃度融资融券：两档通道、单位归一、披露滞后与接口缺失的降级路径。"""

from __future__ import annotations

import json

import pandas as pd
import pytest

from fusion.activity import snapshot


class FakeAkshare:
    """按方法名提供假返回的 akshare 替身；没登记的方法等同于当前版本不存在。"""

    def __init__(self, frames):
        for name, frame in frames.items():
            setattr(self, name, lambda _frame=frame, **_: _frame)


def _aggregate_frames():
    return {
        "macro_china_market_margin_sh": pd.DataFrame(
            [
                {"日期": "2026-10-26", "融资余额": 1.00e12, "融券余额": 1.5e10},
                {"日期": "2026-10-27", "融资余额": 1.10e12, "融券余额": 1.6e10},
            ]
        ),
        "macro_china_market_margin_sz": pd.DataFrame(
            [
                {"日期": "2026-10-26", "融资余额": 9.00e11, "融券余额": 1.0e10},
                {"日期": "2026-10-27", "融资余额": 9.50e11, "融券余额": 1.2e10},
            ]
        ),
    }


#: 明细档实盘量级（元）：沪市两只标的、深市一只标的，深市带融券余额列。
DETAIL_YUAN_ROWS = {
    "stock_margin_detail_sse": [(5.24e10, None), (3.12e10, None)],
    "stock_margin_detail_szse": [(4.167e10, 1.87e9)],
}


def _detail_frames(unit: float = 1.0):
    """明细帧；``unit=1e8`` 时给出「亿元」形态，``unit=1.0`` 时给出「元」形态。"""
    frames = {}
    for method, rows in DETAIL_YUAN_ROWS.items():
        records = [{"融资余额": balance / unit} for balance, _ in rows]
        for record, (_, short) in zip(records, rows):
            if short is not None:
                record["融券余额"] = short / unit
        frames[method] = pd.DataFrame(records)
    return frames


def test_margin_sums_two_markets_and_reports_change(monkeypatch):
    monkeypatch.setattr(snapshot, "_akshare", lambda: FakeAkshare(_aggregate_frames()))
    values = snapshot.fetch_margin("2026-10-27", previous={"margin_balance": 2.00e12})
    assert values["margin_balance"] == pytest.approx(2.05e12)
    assert values["short_balance"] == pytest.approx(2.8e10)
    assert values["margin_change_pct"] == pytest.approx(2.5)
    assert values[snapshot.MISSING_KEY] == []


def test_margin_uses_detail_when_aggregate_interfaces_are_gone(monkeypatch):
    """汇总档接口不存在时退到明细档，并把「这是降级通道给的数」一起点名。"""
    monkeypatch.setattr(snapshot, "_akshare", lambda: FakeAkshare(_detail_frames()))
    values = snapshot.fetch_margin("2026-10-27")
    assert values["margin_balance"] == pytest.approx(1.2527e11)
    assert values["short_balance"] is None
    assert [item["item"] for item in values[snapshot.MISSING_KEY]] == ["融资融券汇总通道", "融券余额"]


def test_detail_amounts_follow_the_declared_caliber(monkeypatch):
    """口径靠声明：声明成亿元就乘 1e8，声明成元就原样，两种形态给出同一个元口径结果。"""
    monkeypatch.setitem(snapshot.DETAIL_UNIT_FACTORS, "沪市", 1e8)
    monkeypatch.setitem(snapshot.DETAIL_UNIT_FACTORS, "深市", 1e8)
    monkeypatch.setattr(snapshot, "_akshare", lambda: FakeAkshare(_detail_frames(unit=1e8)))
    declared_yi = snapshot.fetch_margin("2026-10-27")
    monkeypatch.setitem(snapshot.DETAIL_UNIT_FACTORS, "沪市", 1.0)
    monkeypatch.setitem(snapshot.DETAIL_UNIT_FACTORS, "深市", 1.0)
    monkeypatch.setattr(snapshot, "_akshare", lambda: FakeAkshare(_detail_frames()))
    declared_yuan = snapshot.fetch_margin("2026-10-27")
    assert declared_yi["margin_balance"] == pytest.approx(1.2527e11)
    assert declared_yuan["margin_balance"] == pytest.approx(1.2527e11)


def test_margin_never_borrows_a_later_day(monkeypatch):
    frames = {
        "macro_china_market_margin_sh": pd.DataFrame([{"日期": "2026-10-28", "融资余额": 1.1e12, "融券余额": 1.6e10}]),
        "macro_china_market_margin_sz": pd.DataFrame([{"日期": "2026-10-28", "融资余额": 9.5e11, "融券余额": 1.2e10}]),
    }
    monkeypatch.setattr(snapshot, "_akshare", lambda: FakeAkshare(frames))
    values = snapshot.fetch_margin("2026-10-27")
    assert "margin_balance" not in values
    assert len(values[snapshot.MISSING_KEY]) == 2


def test_aggregate_lag_keeps_the_reading_and_names_the_lag(monkeypatch):
    """最新一期比目标日早（T+1 披露 + 数据源滞后）：照用最近一期，标出滞后自然日数。"""
    frames = {
        "macro_china_market_margin_sh": pd.DataFrame([{"日期": "2026-10-23", "融资余额": 1.23e12, "融券余额": 1.85e10}]),
        "macro_china_market_margin_sz": pd.DataFrame([{"日期": "2026-10-23", "融资余额": 1.15e12, "融券余额": 1.05e10}]),
    }
    monkeypatch.setattr(snapshot, "_akshare", lambda: FakeAkshare(frames))
    values = snapshot.fetch_margin("2026-10-27", previous={"margin_balance": 2.30e12})
    assert values["margin_balance"] == pytest.approx(2.38e12)
    assert values["margin_change_pct"] == pytest.approx(3.48)
    lag_items = [item for item in values[snapshot.MISSING_KEY] if item["item"] == "融资余额披露"]
    assert lag_items and "落后目标日 4 个自然日" in lag_items[0]["error"]


def test_aggregate_lag_is_zero_when_the_day_is_disclosed(monkeypatch):
    monkeypatch.setattr(snapshot, "_akshare", lambda: FakeAkshare(_aggregate_frames()))
    values = snapshot.fetch_margin("2026-10-27")
    assert values[snapshot.MISSING_KEY] == []


def test_missing_margin_interfaces_do_not_fail_the_step(monkeypatch):
    monkeypatch.setattr(snapshot, "_akshare", lambda: FakeAkshare({}))
    outcome = snapshot.collect(trade_date="2026-10-27", fetchers={"margin": snapshot.fetch_margin})
    assert outcome["errors"] == []
    assert outcome["values"] == {}
    assert [item["step"] for item in outcome["missing"]] == ["margin", "margin"]


def test_programming_error_in_margin_channel_is_not_swallowed(monkeypatch):
    """列名 / 属性改名造成的 AttributeError 必须冒泡，不能被压成一条软缺失。"""

    class BreakingAkshare(FakeAkshare):
        def macro_china_market_margin_sh(self, **_):
            raise AttributeError("'DataFrame' object has no attribute '融资余额'")

    monkeypatch.setattr(snapshot, "_akshare", lambda: BreakingAkshare({}))
    with pytest.raises(AttributeError):
        snapshot.fetch_margin("2026-10-27")
    outcome = snapshot.collect(trade_date="2026-10-27", fetchers={"margin": snapshot.fetch_margin})
    assert outcome["values"] == {}
    assert outcome["missing"] == []
    assert outcome["errors"] == [{"step": "margin", "error": "AttributeError"}]


def test_network_error_still_degrades_to_the_next_tier(monkeypatch):
    class FlakyAkshare(FakeAkshare):
        def __init__(self, frames):
            super().__init__(frames)
            self.failed = False

        def macro_china_market_margin_sh(self, **_):
            if not self.failed:
                self.failed = True
                raise ConnectionError("connection reset")
            return pd.DataFrame([{"日期": "2026-10-27", "融资余额": 1.1e12, "融券余额": 1.6e10}])

    monkeypatch.setattr(snapshot, "_akshare", lambda: FlakyAkshare(_detail_frames()))
    values = snapshot.fetch_margin("2026-10-27")
    assert values["margin_balance"] == pytest.approx(1.2527e11)
    assert "融资融券汇总通道" in [item["item"] for item in values[snapshot.MISSING_KEY]]


def test_record_writes_turnover_average_back_into_values(activity_engine):
    """record 现算的 turnover_ma5 要回写到同一份读数，避免库里有值、响应里没值。"""
    values = {"turnover_rate": 2.2, "limit_up_count": 41}
    snapshot.record(trade_date="2026-10-27", values=values, engine=activity_engine)
    assert values["turnover_ma5"] == 2.2


def test_build_names_the_turnover_gap_when_the_channel_returns_no_reading(activity_engine):
    """换手率通道悄悄返回空读数时，missing 必须点名 turnover，不能只说 partial。"""
    body = snapshot.build(
        trade_date="2026-10-27",
        engine=activity_engine,
        fetchers={
            "limit_up_down": lambda day, **_: {"limit_up_count": 41, "limit_down_count": 22, "lianban_dist": {"1": 29}},
            "margin": lambda day, **_: {"margin_balance": 2.3e12, "short_balance": 1.0e10, "margin_change_pct": 0.2},
            "turnover": lambda day, **_: {},
        },
    )
    assert body["partial"] is True
    gap_steps = {item["step"] for item in body["missing"]}
    assert gap_steps == {"turnover"}
    turnover_gap = [item for item in body["missing"] if item["step"] == "turnover"][0]
    assert turnover_gap["item"] == "读数缺失"
    assert body["turnover"]["current"] is None


def test_build_names_the_margin_gap_when_the_channel_returns_no_reading(activity_engine):
    """融资融券整组取不到数时，missing 必须点名 margin，不能只显示 partial。"""
    body = snapshot.build(
        trade_date="2026-10-27",
        engine=activity_engine,
        fetchers={
            "limit_up_down": lambda day, **_: {"limit_up_count": 41, "limit_down_count": 22, "lianban_dist": {"1": 29}},
            "margin": lambda day, **_: {},
            "turnover": lambda day, **_: {"turnover_rate": 2.05},
        },
    )
    assert body["partial"] is True
    margin_gaps = [item for item in body["missing"] if item["step"] == "margin"]
    assert margin_gaps == [{"step": "margin", "item": "读数缺失", "error": "empty"}]
    assert body["margin"]["balance"] is None
    assert "读数缺失" in body["message"]


def test_build_names_the_missing_margin_field_instead_of_the_whole_group(activity_engine):
    """只缺融券余额时逐字段点名，不许报整组缺失。"""
    body = snapshot.build(
        trade_date="2026-10-27",
        engine=activity_engine,
        fetchers={
            "limit_up_down": lambda day, **_: {"limit_up_count": 41, "limit_down_count": 22, "lianban_dist": {"1": 29}},
            "margin": lambda day, **_: {"margin_balance": 2.3e12, "margin_change_pct": 0.2},
            "turnover": lambda day, **_: {"turnover_rate": 2.05},
        },
    )
    margin_gaps = [item for item in body["missing"] if item["step"] == "margin"]
    assert margin_gaps == [{"step": "margin", "item": "融券余额缺失", "error": "empty"}]
    assert body["margin"]["balance"] == pytest.approx(2.3e12)
    assert body["margin"]["short_balance"] is None


def test_build_does_not_repeat_the_margin_gap_the_channel_already_named(activity_engine, monkeypatch):
    """明细档没有融券列时通道自报「融券余额」，缺项补偿不得重复补一条。"""
    frames = {
        "stock_margin_detail_sse": pd.DataFrame([{"融资余额": 5.24e10}, {"融资余额": 3.12e10}]),
        "stock_margin_detail_szse": pd.DataFrame([{"融资余额": 1.64e10}]),
    }
    monkeypatch.setattr(snapshot, "_akshare", lambda: FakeAkshare(frames))
    body = snapshot.build(
        trade_date="2026-10-27",
        engine=activity_engine,
        fetchers={
            "limit_up_down": lambda day, **_: {"limit_up_count": 41, "limit_down_count": 22, "lianban_dist": {"1": 29}},
            "margin": snapshot.fetch_margin,
            "turnover": lambda day, **_: {"turnover_rate": 2.05},
        },
    )
    margin_gaps = [item for item in body["missing"] if item["step"] == "margin"]
    assert [item["item"] for item in margin_gaps].count("融券余额") == 1
    assert not [item for item in margin_gaps if item["item"] == "读数缺失"]
    assert body["margin"]["short_balance"] is None


def test_build_does_not_repeat_the_whole_group_gap_when_margin_fails(activity_engine, monkeypatch):
    """通道整组硬失败已经点名该步时，缺项补偿不再补第二条「读数缺失」。"""
    monkeypatch.setattr(snapshot, "_akshare", lambda: FakeAkshare({}))
    body = snapshot.build(
        trade_date="2026-10-27",
        engine=activity_engine,
        fetchers={
            "limit_up_down": lambda day, **_: {"limit_up_count": 41, "limit_down_count": 22, "lianban_dist": {"1": 29}},
            "margin": lambda day, **_: (_ for _ in ()).throw(ConnectionError("connection reset")),
            "turnover": lambda day, **_: {"turnover_rate": 2.05},
        },
    )
    margin_gaps = [item for item in body["missing"] if item["step"] == "margin"]
    assert [item["item"] for item in margin_gaps] == ["取数失败"]
    assert body["partial"] is True


def test_partial_snapshot_is_persisted_with_missing_items(activity_engine, monkeypatch):
    monkeypatch.setattr(snapshot, "_akshare", lambda: FakeAkshare({}))
    fetchers = {
        "limit_up_down": lambda day, **_: {"limit_up_count": 41, "limit_down_count": 22, "lianban_dist": {"1": 29}},
        "margin": snapshot.fetch_margin,
        "turnover": lambda day, **_: {"turnover_rate": 2.2},
    }
    body = snapshot.build(trade_date="2026-10-27", engine=activity_engine, fetchers=fetchers)
    assert body["status"] == "ok"
    assert body["stale"] is False
    assert body["partial"] is True
    assert body["limit_up"]["count"] == 41
    assert body["margin"]["balance"] is None
    assert "margin" in {item["step"] for item in body["missing"]}
    stored = snapshot.load("2026-10-27", engine=activity_engine)
    assert stored["limit_up_count"] == 41
    assert stored["turnover_rate"] == 2.2
    assert stored["margin_balance"] is None
    assert stored["turnover_ma5"] == 2.2


def test_stored_row_exposes_gaps_on_read_path(activity_engine):
    snapshot.save(
        {"trade_date": "2026-10-27", "limit_up_count": 41, "lianban_dist": {"1": 29}},
        engine=activity_engine,
    )
    body = snapshot.view_for(snapshot.load("2026-10-27", engine=activity_engine))
    assert body["partial"] is True
    assert {item["step"] for item in body["missing"]} == {"margin", "turnover"}


def test_lagged_margin_still_lands_in_the_snapshot(activity_engine, monkeypatch):
    """滞后不是失败：余额照常落库，下一份快照仍能拿它当环比基线。"""
    frames = {
        "macro_china_market_margin_sh": pd.DataFrame([{"日期": "2026-10-23", "融资余额": 1.23e12, "融券余额": 1.85e10}]),
        "macro_china_market_margin_sz": pd.DataFrame([{"日期": "2026-10-23", "融资余额": 1.15e12, "融券余额": 1.05e10}]),
    }
    monkeypatch.setattr(snapshot, "_akshare", lambda: FakeAkshare(frames))
    body = snapshot.build(
        trade_date="2026-10-27",
        engine=activity_engine,
        fetchers={"margin": snapshot.fetch_margin},
    )
    assert body["margin"]["balance"] == pytest.approx(2.38e12)
    assert body["partial"] is True
    stored = snapshot.load("2026-10-27", engine=activity_engine)
    assert stored["margin_balance"] == pytest.approx(2.38e12)


def test_json_decode_error_still_degrades_to_the_next_tier(monkeypatch):
    """接口返回 HTML 错误页被当 JSON 解析时报 JSONDecodeError：仍属可降级异常，不冒泡。"""

    class HtmlAkshare(FakeAkshare):
        def macro_china_market_margin_sh(self, **_):
            raise json.JSONDecodeError("Expecting value", "<html>502 Bad Gateway", 0)

    monkeypatch.setattr(snapshot, "_akshare", lambda: HtmlAkshare(_detail_frames()))
    values = snapshot.fetch_margin("2026-10-27")
    assert values["margin_balance"] == pytest.approx(1.2527e11)
    assert "融资融券汇总通道" in [item["item"] for item in values[snapshot.MISSING_KEY]]


def test_detail_total_below_the_market_floor_is_refused(monkeypatch):
    """归元后合计低于 10 亿元说明声明与实际出数不符：判该档不可用，不把可疑数字照收。"""
    with pytest.raises(snapshot.DataUnavailable):
        snapshot._detail_amount_to_yuan(pd.Series([4.0e5, 6.0e5]), "沪市")
    monkeypatch.setitem(snapshot.DETAIL_UNIT_FACTORS, "沪市", 1e8)
    assert snapshot._detail_amount_to_yuan(pd.Series([900.0]), "沪市") == pytest.approx(9.0e10)


def test_partial_margin_fields_are_named_one_by_one(activity_engine):
    """一组只回来部分字段时，缺的是哪几个字段要逐个点名（环比的空值不算缺项）。"""
    body = snapshot.build(
        trade_date="2026-10-27",
        engine=activity_engine,
        fetchers={"margin": lambda day, **_: {"margin_balance": 2.3e12}},
    )
    named = {item["item"] for item in body["missing"] if item["step"] == "margin"}
    assert named == {"融券余额缺失"}


def test_first_snapshot_does_not_report_the_change_ratio_as_missing(activity_engine):
    """首次同步没有上一份快照：环比为空是正常状态，不能被当成取数缺项打成 partial。"""
    body = snapshot.build(
        trade_date="2026-10-27",
        engine=activity_engine,
        fetchers={"margin": lambda day, **_: {"margin_balance": 2.3e12, "short_balance": 1.0e10}},
    )
    assert body["margin"]["change_pct"] is None
    assert body["missing"] == []
    assert body["partial"] is False


def test_groups_that_were_not_requested_are_not_reported_as_missing(activity_engine):
    """没被要求取数的组不算缺口：本次只跑 margin，就别报涨跌停 / 换手率缺失。"""
    body = snapshot.build(
        trade_date="2026-10-27",
        engine=activity_engine,
        fetchers={"margin": lambda day, **_: {"margin_balance": 2.3e12, "short_balance": 1.0e10}},
    )
    assert {item["step"] for item in body["missing"]} == set()


def test_degraded_margin_tier_still_names_partial_fields(activity_engine, monkeypatch):
    """降级到明细档本身已点名，但缺的字段仍要能看见，且通道自报的融券项不重复点名。"""
    monkeypatch.setattr(snapshot, "_akshare", lambda: FakeAkshare(_detail_frames()))
    body = snapshot.build(
        trade_date="2026-10-27",
        engine=activity_engine,
        fetchers={"margin": snapshot.fetch_margin},
    )
    margin_items = {item["item"] for item in body["missing"] if item["step"] == "margin"}
    assert "融资融券汇总通道" in margin_items
    assert body["margin"]["short_balance"] is None
    assert "融券余额" in margin_items
    assert "融券余额缺失" not in margin_items


def test_record_keeps_channel_average_when_it_cannot_compute_one(activity_engine):
    """现算不出均值（没有当日换手率、也没有历史）时，用通道直接给的均值，不把它清成 None。"""
    row = snapshot.record(
        trade_date="2026-10-27",
        values={"turnover_ma5": 1.5, "limit_up_count": 41},
        engine=activity_engine,
    )
    assert row["turnover_ma5"] == 1.5


def test_margin_row_reports_the_last_parsable_disclosure_day():
    """目标日归一化不出来时，披露日取最后一行**可解析**的日期，不拿空串当「当日披露」。"""
    frame = pd.DataFrame([{"日期": "2026-10-23", "融资余额": 1.0e12}, {"日期": "坏值", "融资余额": 1.1e12}])
    record, day = snapshot._margin_row(frame, "坏日期")
    # 行与披露日必须同源：取最后一个可解析日期的**那一行**，不是「最后一行 + 最后一个日期」
    assert record["融资余额"] == 1.0e12
    assert day == "2026-10-23"


def test_detail_amount_warns_with_raw_and_converted_totals(monkeypatch, caplog):
    """量级校验失败时把原始合计与换算后合计都写进日志，便于区分「口径不符」与「小页」。"""
    with caplog.at_level("WARNING"):
        with pytest.raises(snapshot.DataUnavailable):
            snapshot._detail_amount_to_yuan(pd.Series([4.0e5, 6.0e5]), "沪市")
    assert "1e+06" in caplog.text or "1000000" in caplog.text


def test_lag_is_natural_days_and_unknown_when_dates_are_unparsable():
    """滞后按自然日算；日期读不出来时是 None（未知），绝不返回 0 冒充当日披露。"""
    assert snapshot._lag_days("2026-10-23", "2026-10-27") == 4
    assert snapshot._lag_days("2026-10-27", "2026-10-27") == 0
    assert snapshot._lag_days("2026-10-28", "2026-10-27") == 0  # 不借用未来数据，负差按 0
    assert snapshot._lag_days("坏值", "2026-10-27") is None
    assert snapshot._lag_days("00000000", "2026-10-27") is None
