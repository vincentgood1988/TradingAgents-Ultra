"""选股条件接线：营收/净利同比、主力净流入、区间涨幅、股息率与资产负债率真参与筛选。

全部用例注入数据，不触网：全市场快照直接替换成字典，五日涨幅替换成按代码返回的桩。
"""

from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from conftest import stub_financial_snapshot

from fusion.picker import sources
from fusion.picker.base import load_strategy_specs
from fusion.picker.registry import build_strategy

CONFIG_PATH = Path(__file__).resolve().parents[2] / "fusion/picker/strategies.yaml"


class DownSource:
    name = "wencai"
    available = False

    async def fetch(self, question, limit):
        raise AssertionError("不可用的通道不应被调用")


@pytest.fixture(autouse=True)
def clean_ratio_cache():
    sources._RATIO_CACHE.clear()
    yield
    sources._RATIO_CACHE.clear()


def _spot(*rows):
    return list(rows)


def _fetch(filters, rows, limit=50):
    return asyncio.run(sources.AkshareSource(loader=lambda: rows).fetch(filters, limit))


def _codes(rows):
    return [row["代码"] for row in rows]


def test_revenue_and_profit_growth_really_screen_the_candidates(monkeypatch):
    """营收增长≥10%、净利增长≥100%：一条只过营收、一条只过净利、一条全过。"""
    rows = _spot(
        {"代码": "600001", "名称": "双增长", "最新价": 10.0, "市盈率-动态": 12.0, "总市值": 1e9},
        {"代码": "600002", "名称": "净利够", "最新价": 11.0, "市盈率-动态": 15.0, "总市值": 2e9},
        {"代码": "600003", "名称": "营收够", "最新价": 9.0, "市盈率-动态": 8.0, "总市值": 3e9},
    )
    monkeypatch.setattr(
        sources,
        "fetch_performance_snapshot",
        lambda: {
            "600001": {"revenue_yoy": 15.0, "profit_yoy": 120.0},
            "600002": {"revenue_yoy": 5.0, "profit_yoy": 300.0},
            "600003": {"revenue_yoy": 20.0, "profit_yoy": 50.0},
        },
    )

    got = _fetch(
        {"max_market_cap": 5e9, "营收同比增长": 10, "净利润同比增长": 100, "exclude_st": True},
        rows,
    )

    assert _codes(got) == ["600001"]
    assert got[0]["营收同比增长"] == 15.0
    assert got[0]["净利润同比增长"] == 120.0


def test_negative_pe_is_rejected_even_when_the_upper_bound_is_huge():
    rows = _spot(
        {"代码": "600001", "名称": "亏损", "最新价": 10.0, "市盈率-动态": -595.7, "总市值": 1e9},
        {"代码": "600002", "名称": "盈利", "最新价": 10.0, "市盈率-动态": 8.0, "总市值": 1e9},
    )

    assert _codes(_fetch({"max_pe": 1e9}, rows)) == ["600002"]


def test_missing_actual_value_is_rejected_not_skipped():
    rows = _spot(
        {"代码": "600001", "名称": "缺市盈率", "最新价": 10.0, "总市值": 1e9},
        {"代码": "600002", "名称": "缺现价", "市盈率-动态": 10.0, "总市值": 1e9},
    )

    assert _codes(_fetch({"max_pe": 30}, rows)) == ["600002"]
    assert _codes(_fetch({"max_price": 20}, rows)) == ["600001"]


def test_dividend_yield_is_a_lower_bound_and_debt_ratio_an_upper_bound(monkeypatch):
    monkeypatch.setattr(
        sources,
        "fetch_ratio_snapshot",
        lambda: {
            "600001": {"dividend": 2.5, "debt_ratio": 20.0},
            "600002": {"dividend": 0.5, "debt_ratio": 20.0},
            "600003": {"dividend": 2.5, "debt_ratio": 40.0},
        },
    )
    rows = _spot(
        {"代码": "600001", "名称": "达标", "最新价": 10.0, "市盈率-动态": 10.0, "市净率": 1.0},
        {"代码": "600002", "名称": "股息低", "最新价": 10.0, "市盈率-动态": 10.0, "市净率": 1.0},
        {"代码": "600003", "名称": "负债高", "最新价": 10.0, "市盈率-动态": 10.0, "市净率": 1.0},
    )

    got = _fetch({"股息率": 1, "资产负债率": 30}, rows)

    assert _codes(got) == ["600001"]
    assert got[0]["股息率"] == 2.5
    assert got[0]["资产负债率"] == 20.0


def test_candidate_cap_truncation_is_announced_on_returned_rows(monkeypatch):
    monkeypatch.setattr(sources, "MAX_CANDIDATES", 2)
    monkeypatch.setattr(
        sources,
        "fetch_performance_snapshot",
        lambda: {
            "600001": {"revenue_yoy": 20.0, "profit_yoy": 200.0},
            "600002": {"revenue_yoy": 20.0, "profit_yoy": 200.0},
            "600003": {"revenue_yoy": 20.0, "profit_yoy": 200.0},
            "600004": {"revenue_yoy": 20.0, "profit_yoy": 200.0},
        },
    )
    monkeypatch.setattr(sources, "fetch_five_day_return", lambda code: 5.0)
    rows = _spot(
        *(
            {"代码": f"60000{index}", "名称": f"标的{index}", "最新价": 10.0, "总市值": 1e9}
            for index in range(1, 5)
        )
    )

    got = _fetch(
        {"营收同比增长": 10, "净利润同比增长": 100, "区间涨幅": 10},
        rows,
    )

    assert _codes(got) == ["600001", "600002"]
    for row in got:
        assert "按上限截断" in row["候选截断"]


def test_pre_sort_by_a_coarse_field_chooses_who_gets_the_five_day_slot(monkeypatch):
    """五日涨幅逐只取之前，先按排序字段选出 200 只名额；顺序不能是原表顺序。"""
    monkeypatch.setattr(sources, "MAX_CANDIDATES", 1)
    monkeypatch.setattr(
        sources,
        "fetch_fund_flow_snapshot",
        lambda: {"600001": 6e7, "600002": 6e7, "600003": 6e7},
    )
    calls = []

    def five_day(code):
        calls.append(code)
        return 5.0

    monkeypatch.setattr(sources, "fetch_five_day_return", five_day)
    rows = _spot(
        {"代码": "600001", "名称": "甲", "最新价": 10.0, "涨跌幅": 1.0, "市盈率-动态": 10.0, "总市值": 1e9},
        {"代码": "600002", "名称": "乙", "最新价": 10.0, "涨跌幅": 2.0, "市盈率-动态": 10.0, "总市值": 1e9},
        {"代码": "600003", "名称": "丙", "最新价": 10.0, "涨跌幅": 3.0, "市盈率-动态": 10.0, "总市值": 1e9},
    )

    got = asyncio.run(
        sources.AkshareSource(loader=lambda: rows).fetch(
            {"max_pe": 30, "主力净流入": 5e7, "区间涨幅": 10},
            5,
            order_by={"field": "涨跌幅", "desc": True},
        )
    )

    assert calls == ["600003"]
    assert _codes(got) == ["600003"]


def test_snapshot_missing_entry_fails_the_candidate(monkeypatch):
    # 600002 在快照里缺读数，东财数据中心兜底也查不到它：这一只按缺值判不通过。
    stub_financial_snapshot(monkeypatch, {"600001": {"revenue_yoy": 12.0, "profit_yoy": 200.0}})
    rows = _spot(
        {"代码": "600001", "名称": "有业绩", "最新价": 10.0, "总市值": 1e9},
        {"代码": "600002", "名称": "无业绩", "最新价": 10.0, "总市值": 1e9},
    )

    assert _codes(_fetch({"营收同比增长": 10, "净利润同比增长": 100}, rows)) == ["600001"]


def test_five_day_is_requested_only_for_rows_that_pass_snapshot_filters(monkeypatch):
    calls = []

    def five_day(code):
        calls.append(code)
        return 5.0 if code == "600001" else 20.0

    monkeypatch.setattr(
        sources,
        "fetch_performance_snapshot",
        lambda: {
            "600001": {"revenue_yoy": 20.0, "profit_yoy": 200.0},
            "600002": {"revenue_yoy": 1.0, "profit_yoy": 200.0},
        },
    )
    monkeypatch.setattr(sources, "fetch_five_day_return", five_day)
    rows = _spot(
        {"代码": "600001", "名称": "五日温和", "最新价": 10.0, "总市值": 1e9},
        {"代码": "600002", "名称": "营收不够", "最新价": 10.0, "总市值": 1e9},
    )

    got = _fetch({"营收同比增长": 10, "区间涨幅": 10}, rows)

    assert calls == ["600001"]
    assert _codes(got) == ["600001"]
    assert got[0]["区间涨幅"] == 5.0


def test_five_day_is_an_upper_bound(monkeypatch):
    """main_force 的条件是「近5日涨幅小于10%」：5% 通过，20% 剔除。"""
    monkeypatch.setattr(
        sources,
        "fetch_five_day_return",
        lambda code: {"600001": 5.0, "600002": 20.0}[code],
    )
    rows = _spot(
        {"代码": "600001", "名称": "温和", "最新价": 10.0, "市盈率-动态": 10.0, "总市值": 1e9},
        {"代码": "600002", "名称": "过热", "最新价": 10.0, "市盈率-动态": 10.0, "总市值": 1e9},
    )

    got = _fetch({"区间涨幅": 10}, rows)

    assert _codes(got) == ["600001"]


def test_five_day_missing_value_is_rejected(monkeypatch):
    monkeypatch.setattr(sources, "fetch_five_day_return", lambda code: None)
    rows = _spot({"代码": "600001", "名称": "取不到五日", "最新价": 10.0, "总市值": 1e9})

    assert _fetch({"区间涨幅": 10}, rows) == []


def test_refined_screening_does_not_reenable_exclude_st(monkeypatch):
    """配置明确放行 ST 时，精算阶段不能因为子集里没有 exclude_st 而按默认值再剔一次。"""
    monkeypatch.setattr(
        sources,
        "fetch_performance_snapshot",
        lambda: {"600001": {"revenue_yoy": 20.0, "profit_yoy": 200.0}},
    )
    rows = _spot(
        {"代码": "600001", "名称": "ST测试", "最新价": 10.0, "市盈率-动态": 9.0, "总市值": 1e9}
    )

    got = _fetch({"exclude_st": False, "营收同比增长": 10, "净利润同比增长": 100}, rows)

    assert _codes(got) == ["600001"]


def test_sort_field_is_attached_even_when_not_a_filter(monkeypatch):
    """配置只按股息率排序、不拿它做条件时，也要补这一列，否则排序退化为原顺序。"""
    monkeypatch.setattr(
        sources,
        "fetch_ratio_snapshot",
        lambda: {
            "600001": {"dividend": 2.0, "debt_ratio": 20.0},
            "600002": {"dividend": 5.0, "debt_ratio": 20.0},
        },
    )
    rows = _spot(
        {"代码": "600001", "名称": "低股息", "最新价": 10.0, "市盈率-动态": 10.0, "市净率": 1.0},
        {"代码": "600002", "名称": "高股息", "最新价": 10.0, "市盈率-动态": 10.0, "市净率": 1.0},
    )

    got = asyncio.run(
        sources.AkshareSource(loader=lambda: rows).fetch(
            {"max_pe": 20, "资产负债率": 30},
            5,
            order_by={"field": "股息率", "desc": True},
        )
    )

    assert _codes(got) == ["600002", "600001"]


def test_snapshot_loader_exception_is_reported_as_data_unavailable(monkeypatch):
    """精算快照抛异常时明确报错，不按空表降级成「没有标的」。"""

    def boom(*args, **kwargs):
        raise RuntimeError("快照源炸了")

    monkeypatch.setattr(sources, "fetch_fund_flow_snapshot", boom)
    rows = _spot({"代码": "600001", "名称": "甲", "最新价": 10.0, "市盈率-动态": 10.0, "总市值": 1e9})

    with pytest.raises(sources.PickerDataUnavailable, match="资金流快照"):
        _fetch({"主力净流入": 5e7}, rows)


def test_five_day_failure_stays_a_missing_value(monkeypatch):
    """五日涨幅逐只取数：单只失败仍按缺值处理，由判据判不通过。"""

    def boom(*args, **kwargs):
        raise RuntimeError("日线源炸了")

    monkeypatch.setattr(sources, "fetch_five_day_return", boom)
    rows = _spot({"代码": "600001", "名称": "甲", "最新价": 10.0, "市盈率-动态": 10.0, "总市值": 1e9})

    assert _fetch({"区间涨幅": 10}, rows) == []


def test_snapshot_filters_run_before_the_per_stock_cap(monkeypatch):
    """快照条件对全部粗筛结果先判，200 只上限只兜逐只取数的五日涨幅。"""
    monkeypatch.setattr(sources, "MAX_CANDIDATES", 1)
    monkeypatch.setattr(
        sources,
        "fetch_performance_snapshot",
        lambda: {
            "600001": {"revenue_yoy": 1.0, "profit_yoy": 200.0},
            "600002": {"revenue_yoy": 20.0, "profit_yoy": 200.0},
            "600003": {"revenue_yoy": 30.0, "profit_yoy": 200.0},
        },
    )
    monkeypatch.setattr(sources, "fetch_five_day_return", lambda code: 5.0)
    rows = _spot(
        {"代码": "600001", "名称": "营收不够", "最新价": 10.0, "市盈率-动态": 10.0, "总市值": 1e9},
        {"代码": "600002", "名称": "甲", "最新价": 10.0, "市盈率-动态": 10.0, "总市值": 1e9},
        {"代码": "600003", "名称": "乙", "最新价": 10.0, "市盈率-动态": 10.0, "总市值": 1e9},
    )

    got = _fetch({"营收同比增长": 10, "净利润同比增长": 100, "区间涨幅": 10}, rows)

    assert _codes(got) == ["600002"]
    assert "按上限截断" in got[0]["候选截断"]


def test_truncation_marker_survives_column_trimming(monkeypatch):
    """截断说明要留在最终 item 的 extra 里，不能被 trim_columns 的 12 列上限挤掉。"""
    monkeypatch.setattr(sources, "MAX_CANDIDATES", 1)
    monkeypatch.setattr(
        sources,
        "fetch_fund_flow_snapshot",
        lambda: {"600001": 6e7, "600002": 6e7},
    )
    monkeypatch.setattr(sources, "fetch_five_day_return", lambda code: 2.0)

    def wide(code, name, change):
        return {
            "代码": code,
            "名称": name,
            "最新价": 10.0,
            "昨收": 9.9,
            "今开": 9.9,
            "涨跌幅": change,
            "涨跌额": 0.1,
            "成交量": 1e6,
            "成交额": 1e8,
            "振幅": 2.0,
            "最高": 10.1,
            "最低": 9.8,
            "量比": 1.0,
            "换手率": 1.0,
            "市盈率-动态": 10.0,
            "市净率": 1.0,
            "总市值": 1e9,
            "流通市值": 8e8,
            "涨速": 0.1,
            "5分钟涨跌": 0.2,
            "60日涨跌幅": 5.0,
            "年初至今涨跌幅": 8.0,
        }

    rows = _spot(wide("600001", "甲", 3.0), wide("600002", "乙", 1.0))
    strategy = build_strategy(
        "main_force",
        source=DownSource(),
        fallback=sources.AkshareSource(loader=lambda: rows),
    )

    results = asyncio.run(strategy.run(top_n=5))

    assert [item.symbol for item in results] == ["600001"]
    assert "按上限截断" in results[0].extra["候选截断"]


def test_fallback_sorts_legacy_order_field_by_the_canonical_column(monkeypatch):
    """配置里的排序列名是 净利润增长率，兜底行只有规范列，仍要按规范列真排序。"""
    monkeypatch.setattr(
        sources,
        "fetch_performance_snapshot",
        lambda: {
            "600001": {"revenue_yoy": 20.0, "profit_yoy": 150.0},
            "600002": {"revenue_yoy": 20.0, "profit_yoy": 500.0},
        },
    )
    rows = _spot(
        {"代码": "600001", "名称": "低增", "最新价": 8.0, "市盈率-动态": 10.0, "总市值": 1e9},
        {"代码": "600002", "名称": "高增", "最新价": 8.0, "市盈率-动态": 10.0, "总市值": 1e9},
    )
    strategy = build_strategy(
        "low_price_bull",
        source=DownSource(),
        fallback=sources.AkshareSource(loader=lambda: rows),
    )

    results = asyncio.run(strategy.run(top_n=5))

    assert [item.symbol for item in results] == ["600002", "600001"]


def test_sina_prefixed_code_joins_snapshot_data(monkeypatch):
    """新浪现价表代码带 sh 前缀：快照按六位键查，仍要能补上并参与判据。"""
    monkeypatch.setattr(
        sources,
        "fetch_performance_snapshot",
        lambda: {"600519": {"revenue_yoy": 20.0, "profit_yoy": 200.0}},
    )
    rows = _spot(
        {"代码": "sh600519", "名称": "贵州茅台", "最新价": 10.0, "市盈率-动态": 10.0, "总市值": 1e9}
    )

    got = _fetch({"营收同比增长": 10, "净利润同比增长": 100}, rows)

    assert _codes(got) == ["sh600519"]
    assert got[0]["营收同比增长"] == 20.0
    assert got[0]["净利润同比增长"] == 200.0


def test_all_degraded_declarations_are_cleared():
    text = CONFIG_PATH.read_text(encoding="utf-8")
    assert "degraded_filters" not in text
    specs = load_strategy_specs()
    assert len(specs) == 5


class RecordingFallback:
    """兜底通道替身：只记收到的条件集，返回空表（数据完整但无标的）。"""

    name = "akshare"

    def __init__(self):
        self.seen = None

    async def fetch(self, filters, limit, order_by=None):
        self.seen = dict(filters)
        return []


@pytest.mark.parametrize(
    "strategy_id",
    ["main_force", "low_price_bull", "small_cap", "value_low_pe", "profit_growth"],
)
def test_each_builtin_strategy_sends_its_config_filters_to_the_local_fallback(strategy_id):
    """五个策略一律先走本地兜底筛法，下发的过滤器键集合与配置里的 filters 一致。"""
    spec = load_strategy_specs()[strategy_id]
    fallback = RecordingFallback()
    strategy = build_strategy(strategy_id, source=DownSource(), fallback=fallback)

    assert asyncio.run(strategy.run(top_n=5)) == []
    assert fallback.seen is not None
    assert set(fallback.seen) == set(spec.filters)


def test_every_condition_group_is_wired_into_filters():
    specs = load_strategy_specs()

    assert specs["main_force"].filters["区间涨幅"] == 10
    assert specs["main_force"].filters["主力净流入"] == 50_000_000
    assert specs["small_cap"].filters["营收同比增长"] == 10
    assert specs["small_cap"].filters["净利润同比增长"] == 100
    assert specs["low_price_bull"].filters["净利润同比增长"] == 100
    assert specs["profit_growth"].filters["净利润同比增长"] == 10
    assert specs["value_low_pe"].filters["股息率"] == 1
    assert specs["value_low_pe"].filters["资产负债率"] == 30
    # 配置保留问财口径的排序列名，兜底排序由 sources.ORDER_FIELD_ALIASES 映射到规范列。
    assert specs["low_price_bull"].order_by["field"] == "净利润增长率"
    assert sources.ORDER_FIELD_ALIASES["净利润增长率"] == "净利润同比增长"
    assert specs["value_low_pe"].order_by["field"] == "股息率"


def test_small_cap_results_carry_revenue_and_profit_growth_values(monkeypatch):
    monkeypatch.setattr(
        sources,
        "fetch_performance_snapshot",
        lambda: {
            "600001": {"revenue_yoy": 18.0, "profit_yoy": 220.0},
            "600002": {"revenue_yoy": 3.0, "profit_yoy": 260.0},
        },
    )
    rows = _spot(
        {"代码": "600001", "名称": "双增长", "最新价": 10.0, "市盈率-动态": 12.0, "总市值": 1e9},
        {"代码": "600002", "名称": "营收低", "最新价": 10.0, "市盈率-动态": 10.0, "总市值": 2e9},
        {"代码": "600003", "名称": "无业绩", "最新价": 10.0, "市盈率-动态": 9.0, "总市值": 3e9},
    )
    strategy = build_strategy(
        "small_cap",
        source=DownSource(),
        fallback=sources.AkshareSource(loader=lambda: rows),
    )

    results = asyncio.run(strategy.run(top_n=5))

    assert [item.symbol for item in results] == ["600001"]
    assert results[0].extra["营收同比增长"] == 18.0
    assert results[0].extra["净利润同比增长"] == 220.0


def test_dated_refine_column_is_not_used_as_the_exact_reading(monkeypatch):
    """``主力净流入[今日]`` 是另一种口径，不能顶替快照写的同名精算列。"""
    # 快照取到数但里面没有这一只：日期后缀的列不能顶替快照写的同名精算列。
    monkeypatch.setattr(sources, "fetch_fund_flow_snapshot", lambda: {"600099": 1e8})
    rows = _spot(
        {
            "代码": "600001",
            "名称": "甲",
            "最新价": 10.0,
            "市盈率-动态": 10.0,
            "总市值": 1e9,
            "主力净流入[今日]": 6e7,
        }
    )

    assert _fetch({"主力净流入": 5e7}, rows) == []


class FakeRatioAk:
    """只暴露两张比率表的替身 akshare 模块。"""

    def __init__(self):
        self.dividend_dates = []
        self.debt_dates = []

    def stock_fhps_em(self, date):
        self.dividend_dates.append(date)
        return pd.DataFrame(
            {
                "代码": ["600001", "600002"],
                "现金分红-股息率": [0.0213, None],
            }
        )

    def stock_zcfz_em(self, date):
        self.debt_dates.append(date)
        return pd.DataFrame(
            {
                "股票代码": ["600001", "600002"],
                "资产负债率": [20.0, 45.5],
            }
        )


class FlakyRatioAk(FakeRatioAk):
    """第一次负债表失败、第二次成功的替身：用来验证只重试失败的那一张表。"""

    def __init__(self):
        super().__init__()
        self.debt_calls = 0

    def stock_zcfz_em(self, date):
        self.debt_calls += 1
        if self.debt_calls == 1:
            raise RuntimeError("负债表第一次失败")
        return super().stock_zcfz_em(date)


def test_ratio_snapshot_retries_only_the_failed_source(monkeypatch):
    fake = FlakyRatioAk()
    monkeypatch.setattr(sources._RatioGateway, "_module", fake)
    monkeypatch.setattr(sources._ReportDay, "today", lambda: date(2026, 11, 27))

    first = sources.fetch_ratio_snapshot()
    second = sources.fetch_ratio_snapshot()

    assert first["600001"]["dividend"] == pytest.approx(2.13)
    assert "debt_ratio" not in first["600001"]
    assert second["600001"]["debt_ratio"] == pytest.approx(20.0)
    assert fake.dividend_dates == ["20251231"]
    assert fake.debt_calls == 2
    assert fake.debt_dates == ["20260930"]


class UnevenRatioAk:
    """两张表都有个别行缺目标列：不能因为第一行缺列就整表作废。"""

    def stock_fhps_em(self, date):
        return [
            {"代码": "600001"},
            {"代码": "600002", "现金分红-股息率": 0.02},
        ]

    def stock_zcfz_em(self, date):
        return [
            {"股票代码": "600001", "资产负债率": 20.0},
            {"股票代码": "600002"},
        ]


def test_ratio_tables_tolerate_rows_without_the_optional_column(monkeypatch):
    monkeypatch.setattr(sources._RatioGateway, "_module", UnevenRatioAk())
    monkeypatch.setattr(sources._ReportDay, "today", lambda: date(2026, 11, 27))

    snapshot = sources.fetch_ratio_snapshot()

    assert snapshot["600001"]["debt_ratio"] == pytest.approx(20.0)
    assert "dividend" not in snapshot["600001"]
    assert snapshot["600002"]["dividend"] == pytest.approx(2.0)
    assert "debt_ratio" not in snapshot["600002"]


class MultiPlanDividendAk(FakeRatioAk):
    """同一代码多行分红计划：取最大一条，空值不能把有效读数顶掉。"""

    def stock_fhps_em(self, date):
        self.dividend_dates.append(date)
        return pd.DataFrame(
            {
                "代码": ["600001", "600001", "600001"],
                "现金分红-股息率": [0.01, 0.03, None],
            }
        )


def test_dividend_keeps_the_highest_plan_when_a_code_has_multiple_rows(monkeypatch):
    monkeypatch.setattr(sources._RatioGateway, "_module", MultiPlanDividendAk())
    monkeypatch.setattr(sources._ReportDay, "today", lambda: date(2026, 11, 27))

    assert sources.fetch_ratio_snapshot()["600001"]["dividend"] == pytest.approx(3.0)


class FlakyDividendYearAk(FakeRatioAk):
    """上一年年报第一次取数失败：不能退到更旧年度，下一次要重试同一年。"""

    def __init__(self):
        super().__init__()
        self.dividend_calls = 0

    def stock_fhps_em(self, date):
        self.dividend_dates.append(date)
        self.dividend_calls += 1
        if date == "20251231" and self.dividend_calls == 1:
            raise RuntimeError("上一年年报取数失败")
        return pd.DataFrame({"代码": ["600001"], "现金分红-股息率": [0.0213]})


def test_dividend_failure_does_not_fall_back_to_a_stale_year(monkeypatch):
    fake = FlakyDividendYearAk()
    monkeypatch.setattr(sources._RatioGateway, "_module", fake)
    monkeypatch.setattr(sources._ReportDay, "today", lambda: date(2026, 11, 27))

    first = sources.fetch_ratio_snapshot()
    assert "dividend" not in first["600001"]
    assert fake.dividend_dates == ["20251231"]

    second = sources.fetch_ratio_snapshot()
    assert second["600001"]["dividend"] == pytest.approx(2.13)
    assert fake.dividend_dates == ["20251231", "20251231"]


class EmptyDividendAk(FakeRatioAk):
    """两年年报都正常但都没有分红数据：应缓存这份“空”，不要每次选股重拉两遍。"""

    def stock_fhps_em(self, date):
        self.dividend_dates.append(date)
        return pd.DataFrame()


def test_empty_annual_dividend_tables_are_cached_for_the_day(monkeypatch):
    fake = EmptyDividendAk()
    monkeypatch.setattr(sources._RatioGateway, "_module", fake)
    monkeypatch.setattr(sources._ReportDay, "today", lambda: date(2026, 11, 27))

    first = sources.fetch_ratio_snapshot()
    second = sources.fetch_ratio_snapshot()

    assert fake.dividend_dates == ["20251231", "20241231"]
    assert "dividend" not in first["600001"]
    assert second == first


class LateDividendAk(FakeRatioAk):
    """上一年年报的分红表还是空表：应退到再上一年，而不是把全部标的判掉。"""

    def stock_fhps_em(self, date):
        self.dividend_dates.append(date)
        if date == "20251231":
            return pd.DataFrame()
        return pd.DataFrame({"代码": ["600001"], "现金分红-股息率": [0.0213]})


def test_dividend_falls_back_to_the_previous_annual_table(monkeypatch):
    fake = LateDividendAk()
    monkeypatch.setattr(sources._RatioGateway, "_module", fake)
    monkeypatch.setattr(sources._ReportDay, "today", lambda: date(2026, 11, 27))

    snapshot = sources.fetch_ratio_snapshot()

    assert snapshot["600001"]["dividend"] == pytest.approx(2.13)
    assert fake.dividend_dates == ["20251231", "20241231"]


def test_ratio_snapshot_uses_annual_dividend_and_quarterly_debt(monkeypatch):
    fake = FakeRatioAk()
    monkeypatch.setattr(sources._RatioGateway, "_module", fake)
    monkeypatch.setattr(sources._ReportDay, "today", lambda: date(2026, 11, 27))

    snapshot = sources.fetch_ratio_snapshot()

    assert snapshot["600001"]["dividend"] == pytest.approx(2.13)
    assert snapshot["600001"]["debt_ratio"] == pytest.approx(20.0)
    assert snapshot["600002"]["debt_ratio"] == pytest.approx(45.5)
    assert "dividend" not in snapshot["600002"]
    assert fake.dividend_dates == ["20251231"]
    assert fake.debt_dates == ["20260930"]


def test_ratio_snapshot_is_cached_within_the_trading_day(monkeypatch):
    fake = FakeRatioAk()
    monkeypatch.setattr(sources._RatioGateway, "_module", fake)
    monkeypatch.setattr(sources._ReportDay, "today", lambda: date(2026, 11, 27))

    first = sources.fetch_ratio_snapshot()
    second = sources.fetch_ratio_snapshot()

    assert first == second
    assert fake.dividend_dates == ["20251231"]
    assert fake.debt_dates == ["20260930"]
