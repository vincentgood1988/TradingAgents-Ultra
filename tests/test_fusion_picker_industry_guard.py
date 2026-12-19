"""行业条件硬约束：问财返回非目标行业股票时按本地白名单二次过滤，全剔后走兜底。"""

from __future__ import annotations

import asyncio

import pytest

from fusion.picker import repository, sources
from fusion.picker.base import (
    SelectionStrategy,
    StrategyError,
    StrategySpec,
)
from fusion.picker.service import StockPickerService
from fusion.picker.strategies.main_force import MainForceStrategy


class _Source:
    name = "wencai"
    available = True

    def __init__(self, rows):
        self.rows = [dict(row) for row in rows]
        self.calls = 0

    async def fetch(self, question, limit):
        self.calls += 1
        return [dict(row) for row in self.rows]


class _Fallback:
    name = "akshare"
    available = True

    def __init__(self, rows):
        self.rows = [dict(row) for row in rows]
        self.calls = 0

    async def fetch(self, filters, limit, order_by=None):
        self.calls += 1
        return [dict(row) for row in self.rows]


class _Strategy(SelectionStrategy):
    def reason(self, row):
        return "命中"

    def score(self, row):
        return 1.0


def _strategy(filters=None, source=None, fallback=None):
    spec = StrategySpec(strategy_id="t", name="测试策略", query="q", filters=dict(filters or {}))
    return _Strategy(spec, source=source, fallback=fallback)


def _rows(*codes):
    return [{"代码": code, "名称": code} for code in codes]


def test_industry_whitelist_filters_wencai_rows(monkeypatch):
    """本地缺这条通路时（这里不提供兜底源），问财行仍按本地白名单二次过滤。"""
    monkeypatch.setattr(
        sources, "industry_code_whitelist", lambda names: {"600000"}
    )
    source = _Source(_rows("600000", "000001"))

    rows, channel = asyncio.run(
        _strategy({"industries": ["半导体"]}, source, fallback=None).fetch_rows(10)
    )

    assert [row["代码"] for row in rows] == ["600000"]
    assert channel == "wencai"


def test_local_filters_run_before_wencai(monkeypatch):
    """本地兜底覆盖全部条件时先跑本地，不再先问财。"""
    monkeypatch.setattr(
        sources, "industry_code_whitelist", lambda names: {"600000"}
    )
    source = _Source(_rows("000001"))
    fallback = _Fallback(_rows("600000"))

    rows, channel = asyncio.run(
        _strategy({"industries": ["半导体"]}, source, fallback).fetch_rows(10)
    )

    assert [row["代码"] for row in rows] == ["600000"]
    assert channel == "akshare"
    assert source.calls == 0 and fallback.calls == 1


def test_without_industry_the_rows_are_not_filtered(monkeypatch):
    def unexpected(names):
        raise AssertionError("未指定行业时不应解析白名单")

    monkeypatch.setattr(sources, "industry_code_whitelist", unexpected)
    source = _Source(_rows("600000", "000001"))

    rows, channel = asyncio.run(
        _strategy({}, source, fallback=None).fetch_rows(10)
    )

    assert [row["代码"] for row in rows] == ["600000", "000001"]
    assert channel == "wencai"


def test_industry_from_call_params_is_a_hard_filter_too(monkeypatch):
    monkeypatch.setattr(
        sources, "industry_code_whitelist", lambda names: {"000001"}
    )
    source = _Source(_rows("600000", "000001"))

    rows, _ = asyncio.run(
        _strategy({}, source, fallback=None).fetch_rows(10, params={"industry": "银行"})
    )

    assert [row["代码"] for row in rows] == ["000001"]


def test_unknown_industry_name_raises_strategy_error(monkeypatch):
    def reject(names):
        raise StrategyError("行业「金融」不在东财行业板块列表中，无法解析")

    monkeypatch.setattr(sources, "industry_code_whitelist", reject)

    with pytest.raises(StrategyError, match="金融"):
        asyncio.run(
            _strategy({"industries": ["金融"]}, _Source(_rows("600000")), fallback=None)
            .fetch_rows(10)
        )


def test_empty_from_wencai_reports_wencai():
    rows, channel = asyncio.run(
        _strategy({}, _Source([]), fallback=None).fetch_rows(10)
    )

    assert (rows, channel) == ([], "wencai")


def test_empty_from_fallback_reports_akshare():
    rows, channel = asyncio.run(
        _strategy({}, _Source([]), _Fallback([])).fetch_rows(10)
    )

    assert (rows, channel) == ([], "akshare")


def _main_force(filters=None, source=None, fallback=None):
    spec = StrategySpec(
        strategy_id="main_force",
        name="主力选股",
        query="近5日涨幅小于10%，资金净流入大于5000万，非ST{industry_clause}",
        filters=dict(filters or {}),
        order_by={"field": "区间涨跌幅", "desc": True},
    )
    return MainForceStrategy(spec, source=source, fallback=fallback)


def test_main_force_filters_wencai_rows_by_industry(monkeypatch):
    monkeypatch.setattr(sources, "industry_code_whitelist", lambda names: {"600000"})
    source = _Source(_rows("600000", "000001"))

    rows, channel = asyncio.run(
        _main_force({}, source, None).fetch_rows(10, params={"industry": "半导体"})
    )

    assert [row["代码"] for row in rows] == ["600000"]
    assert channel == "wencai"


def test_main_force_industry_is_executed_by_the_local_fallback(monkeypatch):
    """行业条件已并入本地 filters：兜底源拿到 industries 键并真正过滤，不再先问财。"""
    monkeypatch.setattr(sources, "industry_code_whitelist", lambda names: {"600000"})
    source = _Source(_rows("000001"))
    fallback = _Fallback(_rows("600000"))

    rows, channel = asyncio.run(
        _main_force({}, source, fallback).fetch_rows(10, params={"industry": "半导体"})
    )

    assert [row["代码"] for row in rows] == ["600000"]
    assert channel == "akshare"
    assert source.calls == 0 and fallback.calls == 1


def test_main_force_without_industry_filters_nothing(monkeypatch):
    def unexpected(names):
        raise AssertionError("未指定行业时不应解析白名单")

    monkeypatch.setattr(sources, "industry_code_whitelist", unexpected)
    source = _Source(_rows("600000", "000001"))

    rows, channel = asyncio.run(_main_force({}, source, None).fetch_rows(10))

    assert [row["代码"] for row in rows] == ["600000", "000001"]
    assert channel == "wencai"


def test_main_force_unknown_industry_raises_strategy_error(monkeypatch):
    def reject(names):
        raise StrategyError("行业「金融」不在东财行业板块列表中，无法解析")

    monkeypatch.setattr(sources, "industry_code_whitelist", reject)

    with pytest.raises(StrategyError, match="金融"):
        asyncio.run(
            _main_force({}, _Source(_rows("600000")), None).fetch_rows(
                10, params={"industry": "金融"}
            )
        )


def test_service_payload_source_is_the_channel_that_actually_ran(monkeypatch):
    monkeypatch.setattr(repository, "start_run", lambda *args, **kwargs: 0)
    monkeypatch.setattr(repository, "finish_run", lambda *args, **kwargs: 0)

    service = StockPickerService(source=_Source([]), fallback=_Fallback([]))
    payload = asyncio.run(
        service.run(strategy_id="main_force", top_n=10, persist=False)
    )

    assert payload["count"] == 0
    assert payload["source"] == "akshare"


def _fallback_items(filters, rows):
    """按兜底通道跑一次：主通道返回空表，结果走 akshare 替身。"""
    strategy = _main_force(filters, source=_Source([]), fallback=_Fallback(rows))
    return asyncio.run(strategy.run(top_n=10))


def test_executed_five_day_filter_is_reported_as_done():
    """区间涨幅真下发了：理由写读数与本地日线精算，不再说「未做」，降级清单也不许矛盾。"""
    row = {
        "代码": "600001",
        "名称": "甲",
        "区间涨幅": 3.0,
        "主力净流入": 8e7,
        "最新价": 10.0,
        "昨收": 9.9,
        "市盈率-动态": 10.0,
    }
    item = _fallback_items({"区间涨幅": 10, "主力净流入": 5e7}, [row])[0]
    assert "本次未做" not in item.match_reason
    assert "近5日涨幅 +3.00%" in item.match_reason
    assert "已按本地日线精算" in item.match_reason
    assert "degraded_filters" not in item.extra


def test_missing_five_day_filter_is_not_mentioned_at_all():
    """区间涨幅没下发：理由里不写这条，也不写「本次未做」。"""
    row = {
        "代码": "600001",
        "名称": "甲",
        "主力净流入": 8e7,
        "最新价": 10.0,
        "昨收": 9.9,
        "市盈率-动态": 10.0,
    }
    item = _fallback_items({"主力净流入": 5e7}, [row])[0]
    assert "近5日涨幅" not in item.match_reason
    assert "本次未做" not in item.match_reason
    assert "degraded_filters" not in item.extra


def test_executed_five_day_filter_without_reading_is_reported_explicitly():
    """条件已执行但这一行没有五日涨幅读数：写明无读数，不许静默省略或说「未做」。"""
    row = {
        "代码": "600001",
        "名称": "甲",
        "主力净流入": 8e7,
        "最新价": 10.0,
        "昨收": 9.9,
        "市盈率-动态": 10.0,
    }
    reason = _fallback_items({"区间涨幅": 10, "主力净流入": 5e7}, [row])[0].match_reason
    assert "近5日涨幅无读数" in reason
    assert "本次未做" not in reason


def test_executed_inflow_filter_is_not_reported_as_missing():
    """兜底通道执行了净流入条件但这一行没有读数：不许写「本次未做资金流筛选」。"""
    row = {
        "代码": "600001",
        "名称": "甲",
        "区间涨幅": 3.0,
        "最新价": 10.0,
        "昨收": 9.9,
        "市盈率-动态": 10.0,
    }
    reason = _fallback_items({"区间涨幅": 10, "主力净流入": 5e7}, [row])[0].match_reason
    assert "本次未做" not in reason
    assert "主力净流入无读数" in reason


FINANCE_MAP = {
    "银行": {"600001"},
    "银行Ⅱ": {"600001", "600002"},
    "证券Ⅱ": {"600003"},
    "证券Ⅲ": {"600003", "600004"},
    "保险Ⅱ": {"600005"},
    "保险Ⅲ": {"600005", "600006"},
    "多元金融": {"600007"},
    "半导体": {"000001"},
    "白酒": {"000002"},
}


def test_finance_category_expands_to_its_sub_industries(monkeypatch):
    """「金融」不是板块名：展开成银行 / 证券 / 保险 / 多元金融（含 Ⅱ / Ⅲ 级板块）后取并集。"""
    monkeypatch.setattr(sources, "load_industry_map", lambda: dict(FINANCE_MAP))

    whitelist = sources.industry_code_whitelist(["金融"])

    assert whitelist == {
        "600001",
        "600002",
        "600003",
        "600004",
        "600005",
        "600006",
        "600007",
    }
    # 抽检：结果里不许混进非金融板块的票
    assert "000001" not in whitelist and "000002" not in whitelist


def test_category_expansion_ignores_same_prefix_boards_outside_the_hierarchy(monkeypatch):
    """只展开同名与 Ⅱ / Ⅲ 级板块：同前缀但不同语义的板块不得被带进大类。"""
    monkeypatch.setattr(
        sources,
        "load_industry_map",
        lambda: {
            "证券Ⅱ": {"600003"},
            "证券投资咨询": {"600011"},
            "保险Ⅱ": {"600005"},
            "保险经纪": {"600012"},
            "多元金融": {"600007"},
            "多元金融服务": {"600013"},
        },
    )

    assert sources.industry_code_whitelist(["金融"]) == {"600003", "600005", "600007"}


def test_exact_board_name_still_wins_without_expansion(monkeypatch):
    """「半导体」是板块名：走精确匹配，行为与改动前一致。"""
    monkeypatch.setattr(sources, "load_industry_map", lambda: dict(FINANCE_MAP))

    assert sources.industry_code_whitelist(["半导体"]) == {"000001"}


def test_unknown_industry_error_names_the_usable_category(monkeypatch):
    """既不是大类也不在表里：仍是用户参数错，但文案要点名可用值。"""
    monkeypatch.setattr(sources, "load_industry_map", lambda: dict(FINANCE_MAP))

    with pytest.raises(StrategyError) as excinfo:
        sources.industry_code_whitelist(["医药"])
    message = str(excinfo.value)
    assert "医药" in message
    assert "不在" in message
    assert "可用大类" in message
    assert "金融" in message


def test_category_without_any_local_board_is_still_a_parameter_error(monkeypatch):
    """大类的子行业在本地表里一个都没有：按参数错报错，不静默返回空集。"""
    monkeypatch.setattr(sources, "load_industry_map", lambda: {"半导体": {"000001"}})

    with pytest.raises(StrategyError, match="金融") as excinfo:
        sources.industry_code_whitelist(["金融"])
    assert "可用大类" in str(excinfo.value)
