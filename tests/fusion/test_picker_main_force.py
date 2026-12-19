"""主力选股：命中理由只写真实生效的条件，兜底通道按市值区间真筛。"""

from __future__ import annotations

import asyncio

import pytest

from fusion.picker import sources
from fusion.picker.base import (
    PickerUnavailable,
    StrategyError,
    StrategySpec,
    load_strategy_specs,
    strategy_badges,
)
from fusion.picker.registry import build_strategy
from fusion.picker.service import StockPickerService
from fusion.picker.sources import AkshareSource

INFLOW_TEXT = "资金净流入"


class DownSource:
    name = "wencai"
    available = False

    async def fetch(self, question, limit):
        raise AssertionError("不可用的通道不应被调用")


class EmptyFallback:
    """兜底通道取数成功但整表没有一行：数据完整，只是没有标的。"""

    name = "akshare"

    async def fetch(self, filters, limit, order_by=None):
        return []


class FailingFallback:
    """兜底通道取数直接失败：管道断了，必须报错。"""

    name = "akshare"

    async def fetch(self, filters, limit, order_by=None):
        raise RuntimeError("东财现价表 500")


def _spot():
    """现价表样例：列名照腾讯那档实测结果（没有「涨跌幅」，只有最新价与昨收）。

    实测数据：腾讯现价表列 = 代码 / 名称 / 最新价 / 昨收 / 今开 / 成交额 / 换手率 /
    市盈率-动态 / 总市值 / 市净率；东财与新浪多一列当日「涨跌幅」；三档都没有区间涨跌幅，
    也没有 5 日涨幅、净流入与行业这三列。
    """
    return [
        {"代码": "000001", "名称": "平安银行", "最新价": 11.31, "昨收": 11.47, "今开": 11.43,
         "成交额": 1.91155e9, "换手率": 0.87, "市盈率-动态": 5.05, "总市值": 2.19481e11, "市净率": 0.46},
        {"代码": "600000", "名称": "浦发银行", "最新价": 10.3, "昨收": 10.2, "今开": 10.21,
         "成交额": 9.0e8, "换手率": 0.65, "市盈率-动态": 6.1, "总市值": 1.0e10, "市净率": 0.55},
        {"代码": "300750", "名称": "宁德时代", "最新价": 268.0, "昨收": 264.0, "今开": 265.0,
         "成交额": 2.0e9, "换手率": 1.1, "市盈率-动态": 21.0, "总市值": 4.0e9, "市净率": 3.2},
    ]


class YieldingSpot:
    """兜底现价表替身：取数时让出事件循环，制造两个并发调用真正交错的时机。

    现价表没有行业字段，这里按代码映射模拟「行业筛选真能执行」的那一侧，只用来验证
    调用级参数在并发 / 连续调用之间不串；真实兜底通道的行业项由本地成分股白名单执行。
    """

    name = "akshare"
    available = True

    def __init__(self, rows, industry_codes=None):
        self.rows = rows
        self.seen_filters = []
        self.industry_codes = dict(industry_codes or {})

    async def fetch(self, filters, limit, order_by=None):
        self.seen_filters.append(dict(filters))
        await asyncio.sleep(0)
        names = filters.get("industries") or ()
        industry = "、".join(str(item) for item in names)
        rows = list(self.rows)
        if industry:
            codes = set(self.industry_codes.get(industry, ()))
            rows = [row for row in rows if row["代码"] in codes]
        await asyncio.sleep(0)
        return rows[:limit]


def _strategy():
    return build_strategy("main_force", specs=load_strategy_specs())


def _run(params=None):
    service = StockPickerService(source=DownSource(), fallback=AkshareSource(loader=_spot))
    return asyncio.run(service.run(strategy_id="main_force", top_n=10, params=params, persist=False))


#: 精算快照替身：本文件用到的代码都有真实读数，条件真正执行而不是靠「来源取不到数」走空。
FUND_FLOW = {
    "000001": 2.0e8,
    "600000": 1.5e8,
    "300750": 3.0e8,
    "600001": 1.0e8,
    "600002": 1.0e8,
    "600003": 1.0e8,
}


@pytest.fixture
def refined(monkeypatch):
    """主力净流入与五日涨幅都取到数：兜底通道的精算条件有输入，不再判成整表缺值。"""
    monkeypatch.setattr(sources, "fetch_fund_flow_snapshot", lambda: dict(FUND_FLOW))
    monkeypatch.setattr(sources, "fetch_five_day_return", lambda code: 3.0)


def test_reason_without_inflow_does_not_claim_inflow_screen():
    """没有净流入读数、本次也没执行这条：理由不写净流入，更不写「本次未做」。"""
    text = _strategy().reason({"区间涨跌幅": 3.1})
    assert INFLOW_TEXT not in text
    assert "本次未做" not in text


def test_reason_reports_the_inflow_number_it_actually_has():
    text = _strategy().reason({"主力资金净流入": 2.8e8, "区间涨跌幅": 6.5})
    assert "区间主力净流入 2.80 亿" in text
    assert "本次未做资金流筛选" not in text


def test_strategy_config_declares_boss_conditions():
    spec = load_strategy_specs()["main_force"]
    for token in ("近5日涨幅小于10%", "资金净流入大于5000万", "市盈率低于30", "非ST"):
        assert token in spec.query
    # 四条硬条件全部落到兜底筛选项上：涨幅与净流入不再只写在请求串里。
    assert spec.filters == {
        "max_pe": 30,
        "区间涨幅": 10,
        "主力净流入": 50000000,
        "exclude_st": True,
    }
    # 旧口径的隐藏筛选不得留在兜底条件里冒充新条件（成交额不是净流入，市值 / 科创板不在新条件里）
    for legacy in ("min_market_cap", "max_market_cap", "min_turnover", "exclude_star"):
        assert legacy not in spec.filters


def test_min_amount_filters_on_turnover_amount_not_turnover_rate():
    """``min_amount`` 是成交额门槛：同一行的换手率不参与这条判据。"""
    row = {
        "代码": "600000",
        "名称": "浦发银行",
        "成交额": 9.0e8,
        "换手率": 0.65,
        "总市值": 1.0e10,
    }

    assert sources._passes(row, {"min_amount": 5.0e8}) is True
    assert sources._passes(row, {"min_amount": 1.0e9}) is False


def test_min_amount_badge_reads_the_amount_threshold():
    spec = load_strategy_specs()["main_force"]

    assert "资金面：成交额 > 0.5 亿" in strategy_badges(spec, {"min_amount": 5.0e7})


def test_renamed_min_turnover_key_is_rejected_not_silently_ignored():
    """旧键不静默失效：配置里出现 ``min_turnover`` 时直接报错并指向新键。"""
    with pytest.raises(StrategyError) as excinfo:
        StrategySpec.from_mapping("legacy", {"query": "测试", "filters": {"min_turnover": 5.0e7}})

    assert "min_amount" in str(excinfo.value)


def test_fallback_applies_all_conditions_and_carries_real_values(refined):
    spot = [
        {"代码": "600001", "名称": "低估值", "最新价": 10.0, "昨收": 9.9, "市盈率-动态": 8.0, "总市值": 1e10},
        {"代码": "600002", "名称": "高估值", "最新价": 10.0, "昨收": 9.9, "市盈率-动态": 35.0, "总市值": 1e10},
        {"代码": "600003", "名称": "ST风险", "最新价": 10.0, "昨收": 9.9, "市盈率-动态": 9.0, "总市值": 1e10},
    ]
    service = StockPickerService(source=DownSource(), fallback=AkshareSource(loader=lambda: spot))
    payload = asyncio.run(service.run(strategy_id="main_force", top_n=10, persist=False))
    assert payload["source"] == "akshare"
    assert [item["symbol"] for item in payload["items"]] == ["600001"]
    # 四项条件都真正执行：返回体不再有降级清单字段，结果行带着净流入与五日涨幅的真实读数。
    assert "degraded_filters" not in payload
    item = payload["items"][0]
    assert item["主力净流入"] == 1.0e8
    assert item["区间涨幅"] == 3.0


def test_fallback_reason_names_conditions_instead_of_ranking_claim(refined):
    reason = _run()["items"][0]["match_reason"]
    assert INFLOW_TEXT not in reason
    assert "市盈率 < 30" in reason
    assert "剔除 ST" in reason
    # 腾讯那档没有「涨跌幅」列，理由里的涨跌幅由最新价与昨收真读出来折算：(268-264)/264
    assert "当日涨跌幅 +1.52%" in reason
    # 行业与 5 日涨幅 / 净流入在兜底通道没有执行，理由里不许写成已过滤
    assert "行业" not in reason


def test_industry_parameter_is_executed_by_local_filters(refined, monkeypatch):
    """行业参数现在由本地白名单真正执行，不再只写进请求串当作未生效项。"""
    monkeypatch.setattr(sources, "industry_code_whitelist", lambda names: {"600000"})
    payload = _run(params={"industry": "半导体"})
    assert payload["query"].endswith("，行业为半导体")
    assert "***" not in payload["query"]
    assert "degraded_filters" not in payload
    assert [item["symbol"] for item in payload["items"]] == ["600000"]


def test_list_industry_is_joined_not_python_repr():
    """客户端 params 可能是列表：条件串要拼成「半导体、消费」，不能漏出 repr。"""
    strategy = _strategy()
    assert strategy.build_query({"industry": ["半导体", "消费"]}).endswith("，行业为半导体、消费")
    assert strategy.industry_of({"industry": [" 半导体 ", ""]}) == "半导体"


def test_fallback_reason_reports_the_refined_condition_it_applied(refined):
    payload = _run()
    reason = payload["items"][0]["match_reason"]
    # 净流入取到了真实读数，理由里给数字，不再写「本次未做资金流筛选」。
    assert "区间主力净流入 3.00 亿" in reason
    assert "本次未做资金流筛选" not in reason
    assert "degraded_filters" not in payload


def test_without_industry_the_clause_and_degraded_entry_stay_out(refined):
    payload = _run()
    assert "行业为" not in payload["query"]
    assert "degraded_filters" not in payload


BANK_CODES = {"银行": {"000001", "600000"}}


def test_industry_parameter_does_not_leak_into_the_next_call():
    """同一实例先带行业调一次、再不带参数调一次，第二次不得继承上一次的行业。"""
    strategy = build_strategy("main_force", source=DownSource(), fallback=YieldingSpot(_spot(), BANK_CODES))
    first = asyncio.run(strategy.run(top_n=10, params={"industry": "银行"}))
    second = asyncio.run(strategy.run(top_n=10))
    assert [item.symbol for item in first] == ["600000", "000001"]
    assert [item.symbol for item in second] == ["300750", "600000", "000001"]
    # 配置里的原始 spec 也不能被调用级参数改掉
    assert strategy.spec.filters == {
        "max_pe": 30,
        "区间涨幅": 10,
        "主力净流入": 50000000,
        "exclude_st": True,
    }
    assert "industry" not in strategy.effective_filters()


def test_concurrent_calls_on_one_instance_keep_their_own_filters():
    """API 与调度器可能同时触发同一缓存实例：两路各按自己的行业出结果。"""
    strategy = build_strategy("main_force", source=DownSource(), fallback=YieldingSpot(_spot(), BANK_CODES))

    async def both():
        return await asyncio.gather(
            strategy.run(top_n=10, params={"industry": "银行"}),
            strategy.run(top_n=10),
        )

    narrow, default = asyncio.run(both())
    assert [item.symbol for item in narrow] == ["600000", "000001"]
    assert [item.symbol for item in default] == ["300750", "600000", "000001"]


def _fallback_reason(row):
    """按兜底通道出一次结果并取命中理由：走的就是 run 里的真实路径。"""
    strategy = build_strategy("main_force", source=DownSource(), fallback=YieldingSpot(_spot()))
    return strategy.build_results([row], source_name="akshare")[0].match_reason


def test_spot_change_wording_matches_the_value_it_reads():
    """东财 / 新浪那档有「涨跌幅」：理由里的数字就是该列读数，不是别的列。"""
    text = _fallback_reason({"代码": "600000", "名称": "浦发银行", "涨跌幅": 1.23, "最新价": 10.3, "昨收": 10.2,
                             "总市值": 1.0e10, "成交额": 9.0e8})
    assert "当日涨跌幅 +1.23%" in text


def test_spot_reason_omits_change_when_the_table_has_no_such_column():
    """腾讯那档连最新价与昨收都缺时，理由里不得凭空出现涨跌幅。"""
    text = _fallback_reason({"代码": "600000", "名称": "浦发银行", "总市值": 1.0e10, "成交额": 9.0e8})
    assert "涨跌幅" not in text
    assert "市盈率 < 30" in text


def test_fallback_rows_never_claim_an_interval_change(refined):
    """现价表没有区间涨跌幅列：兜底理由只说当日涨跌幅，不说区间。"""
    reason = _run()["items"][0]["match_reason"]
    assert "区间涨跌幅" not in reason
    assert "当日涨跌幅" in reason


def test_legacy_cap_parameter_no_longer_changes_query_or_filters():
    """cap 是旧口径：新条件里没有市值，传进来也不该再改描述或兜底筛选。"""
    strategy = _strategy()
    assert strategy.build_query({"cap": "10-60亿"}) == strategy.build_query()
    assert "min_market_cap" not in strategy.effective_filters()
    assert "max_market_cap" not in strategy.effective_filters()


def test_fallback_ranking_uses_the_daily_change_it_can_read():
    rows = [
        {"代码": "600001", "名称": "甲", "最新价": 10.0, "昨收": 10.0, "总市值": 1.0e10, "成交额": 9.0e8},
        {"代码": "600002", "名称": "乙", "最新价": 11.0, "昨收": 10.0, "总市值": 1.0e10, "成交额": 9.0e8},
    ]
    strategy = build_strategy("main_force", source=DownSource(), fallback=YieldingSpot(rows))
    payload = asyncio.run(strategy.run(top_n=10))
    assert [item.symbol for item in payload] == ["600002", "600001"]


class IndustryAwareSource:
    """问财替身：只在条件串带行业段时返回一行，用来与本地兜底通道对照。"""

    name = "wencai"
    available = True

    def __init__(self, industry_marker: str) -> None:
        self.industry_marker = industry_marker

    async def fetch(self, question, limit):
        await asyncio.sleep(0)
        if self.industry_marker in question:
            return [
                {"代码": "600519", "名称": "贵州茅台", "区间主力净流入": 1.2e9, "区间涨跌幅": 5.0, "总市值": 1.5e12}
            ]
        return []


class IndustryDefectiveSpot(YieldingSpot):
    """本地兜底替身：带行业条件时取数失败，逼迫这一路改走问财。"""

    async def fetch(self, filters, limit, order_by=None):
        if filters.get("industries"):
            raise RuntimeError("本地行业映射暂时不可用")
        return await super().fetch(filters, limit, order_by)


def test_concurrent_calls_do_not_share_the_source_name(monkeypatch):
    """并发时「本次结果来自哪个通道」也必须是调用级状态，否则一路会按另一路的通道拼理由。

    带行业的一路本地取数失败 → 走问财；不带行业的一路本地成功 → 走兜底。
    """
    monkeypatch.setattr(sources, "industry_code_whitelist", lambda names: {"600519"})
    strategy = build_strategy(
        "main_force",
        source=IndustryAwareSource("行业为银行"),
        fallback=IndustryDefectiveSpot(_spot(), BANK_CODES),
    )

    async def both():
        return await asyncio.gather(
            strategy.run(top_n=10, params={"industry": "银行"}),
            strategy.run(top_n=10),
        )

    primary_side, fallback_side = asyncio.run(both())
    assert [item.symbol for item in primary_side] == ["600519"]
    assert "区间涨跌幅 +5.00%" in primary_side[0].match_reason
    assert [item.symbol for item in fallback_side] == ["300750", "600000", "000001"]
    assert "当日涨跌幅" in fallback_side[0].match_reason
    assert "区间涨跌幅" not in fallback_side[0].match_reason


def test_spot_change_ignores_dated_columns_with_the_same_prefix():
    """现价表按同名列取值：``涨跌幅[近5日]`` 是另一种口径，不能当成当日读数。"""
    text = _fallback_reason(
        {
            "代码": "600000",
            "名称": "浦发银行",
            "涨跌幅[近5日]": 12.3,
            "最新价": 10.3,
            "昨收": 10.2,
            "总市值": 1.0e10,
            "成交额": 9.0e8,
        }
    )
    assert "当日涨跌幅 +0.98%" in text
    assert "12.30" not in text


def test_non_positive_previous_close_yields_no_change_phrase():
    """昨收为 0 或负值占位时不给涨跌幅：除零、或看着合理但来源不可信的百分比都不写。"""
    for previous in (0.0, -1.0):
        text = _fallback_reason({"代码": "600000", "名称": "浦发银行", "最新价": 10.3, "昨收": previous,
                                 "总市值": 1.0e10, "成交额": 9.0e8})
        assert "涨跌幅" not in text


def test_order_by_secondary_field_is_remapped_too():
    """次级排序字段若也是问财口径的区间涨跌幅，同样换成现价表能读到的列。"""
    strategy = _strategy()
    rule = strategy.call_order_by({"field": "区间涨跌幅", "field2": "涨跌幅", "desc": True})
    assert rule == {"field": "涨跌幅", "field2": "涨跌幅", "desc": True}
    assert strategy.call_order_by(None) is None


def test_fallback_fetch_ranks_before_truncating(refined):
    """兜底通道一次取满候选再排序：不能按任意顺序截断到 limit 之后再排。"""
    rows = [
        {"代码": "600001", "名称": "甲", "最新价": 10.0, "昨收": 10.0, "市盈率-动态": 10.0,
         "总市值": 1.0e10, "成交额": 9.0e8},
        {"代码": "600003", "名称": "丙", "最新价": 10.5, "昨收": 10.0, "市盈率-动态": 11.0,
         "总市值": 1.0e10, "成交额": 9.0e8},
        {"代码": "600002", "名称": "乙", "最新价": 10.2, "昨收": 10.0, "市盈率-动态": 12.0,
         "总市值": 1.0e10, "成交额": 9.0e8},
    ]
    strategy = build_strategy("main_force", source=DownSource(), fallback=AkshareSource(loader=lambda: rows))
    payload = asyncio.run(strategy.run(top_n=1))
    assert [item.symbol for item in payload] == ["600003"]
    assert "当日涨跌幅 +5.00%" in payload[0].match_reason


def test_build_results_does_not_leave_the_channel_marker_set():
    """出完结果要把通道标记还原：直接调用 build_results 后不得残留「来自兜底通道」。"""
    strategy = build_strategy("main_force", source=DownSource(), fallback=YieldingSpot(_spot()))
    strategy.build_results([{"代码": "600000", "名称": "浦发银行", "总市值": 1.0e10}], source_name="akshare")
    assert strategy.on_fallback is False


# ---- 主力策略出口：空结果与取数失败分开，与通用策略同一口径 ----

def test_complete_data_without_matches_returns_empty_for_main_force():
    """主力策略出口：数据取到了、只是没有标的达标 → 空列表 + 空降级清单，不抛异常。"""
    strategy = build_strategy("main_force", source=DownSource(), fallback=EmptyFallback())
    rows, channel = asyncio.run(strategy.fetch_rows(10))
    assert (rows, channel) == ([], "akshare")
    assert asyncio.run(strategy.run(top_n=10)) == []


def test_fallback_failure_names_the_source_for_main_force():
    """主力策略出口：来源取数失败 → 抛取数失败异常，文案点名来源。"""
    strategy = build_strategy("main_force", source=DownSource(), fallback=FailingFallback())
    with pytest.raises(PickerUnavailable) as excinfo:
        asyncio.run(strategy.run(top_n=10))
    message = str(excinfo.value)
    assert "兜底源 akshare" in message
    assert "东财现价表 500" in message
