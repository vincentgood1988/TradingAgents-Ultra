"""选股引擎验收：五套策略齐全、配置驱动、降级与错误隔离。"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from fusion.picker import llm_parse, nlp, registry, sources
from fusion.picker.base import PickerUnavailable, StrategyError, load_strategy_specs
from fusion.picker.registry import FACTORIES, canonical_id
from fusion.picker.service import StockPickerService
from fusion.picker.sources import AkshareSource, PickerDataUnavailable

PICKER_DIR = Path(__file__).resolve().parents[2] / "fusion/picker"
STRATEGY_DIR = PICKER_DIR / "strategies"


class StubSource:
    name = "wencai"
    available = True

    def __init__(self, rows, fail_on=None):
        self.rows = rows
        self.fail_on = fail_on or ""
        self.queries = []

    async def fetch(self, question, limit):
        self.queries.append(question)
        if self.fail_on and self.fail_on in question:
            raise RuntimeError("问财登录态失效")
        return list(self.rows)[:limit]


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


def _rows():
    return [
        {"股票代码": "600519.SH", "股票简称": "贵州茅台", "主力资金净流入": 2.8e8, "区间涨跌幅": 6.5, "所属行业": "白酒", "最新价": 1932.0},
        {"股票代码": "300750", "股票简称": "宁德时代", "主力资金净流入": 1.2e8, "区间涨跌幅": 3.1, "最新价": 268.4},
        {"股票代码": "600519", "股票简称": "贵州茅台", "主力资金净流入": 2.8e8, "区间涨跌幅": 6.5},
    ]


def test_five_strategy_files_exactly():
    files = sorted(item.name for item in STRATEGY_DIR.glob("*.py"))
    assert len(files) == 5
    assert files == [
        "low_price_bull.py",
        "main_force.py",
        "profit_growth.py",
        "small_cap.py",
        "value_low_pe.py",
    ]


def test_registry_covers_every_configured_strategy():
    specs = load_strategy_specs()
    assert set(specs) == set(FACTORIES) == {"main_force", "low_price_bull", "small_cap", "value_low_pe", "profit_growth"}
    assert canonical_id("value_stock") == "value_low_pe"


def test_strategy_templates_are_config_driven(tmp_path):
    raw = (PICKER_DIR / "strategies.yaml").read_text(encoding="utf-8").replace(
        "股价<10元，净利润增长率≥100%，沪深A股", "股价<8元，净利润增长率≥120%，沪深A股"
    )
    custom = tmp_path / "strategies.yaml"
    custom.write_text(raw, encoding="utf-8")
    specs = load_strategy_specs(custom)
    strategy = registry.build_strategy("low_price_bull", specs=specs)
    assert strategy.build_query() == "股价<8元，净利润增长率≥120%，沪深A股"


BOSS_CONDITIONS = (
    "近5日涨幅小于10%",
    "资金净流入大于5000万",
    "市盈率低于30",
    "非ST",
)


def test_main_force_query_carries_boss_conditions_and_optional_industry():
    strategy = registry.build_strategy("main_force", specs=load_strategy_specs())
    base = strategy.build_query()
    for token in BOSS_CONDITIONS:
        assert token in base
    assert "行业为" not in base and "***" not in base
    custom = strategy.build_query({"industry": "半导体"})
    assert custom.endswith("，行业为半导体")
    assert "***" not in custom


def test_fallback_query_chain_keeps_three_candidates():
    strategy = registry.build_strategy("main_force", specs=load_strategy_specs())
    queries = strategy.candidate_queries()
    assert len(queries) == 3
    assert queries[1].startswith("5日涨幅小于10%")
    for question in queries:
        assert "资金净流入" in question and "市盈率" in question and "st" in question.lower()


def test_missing_template_parameter_is_reported():
    strategy = registry.build_strategy("main_force", specs=load_strategy_specs())
    strategy.resolve_params = lambda params: {}
    with pytest.raises(StrategyError):
        strategy.build_query()


def test_run_dedupes_and_orders_by_configured_field():
    service = StockPickerService(source=StubSource(_rows()), fallback=None, engine=None)
    payload = asyncio.run(service.run(strategy_id="main_force", top_n=5, persist=False))
    symbols = [item["symbol"] for item in payload["items"]]
    assert symbols == ["600519", "300750"]
    assert payload["items"][0]["score"] >= payload["items"][1]["score"]
    assert payload["items"][0]["trade_win_rate"] is None


def test_top_n_truncates_result():
    service = StockPickerService(source=StubSource(_rows()), fallback=None)
    payload = asyncio.run(service.run(strategy_id="main_force", top_n=1, persist=False))
    assert payload["count"] == 1


def test_primary_channel_failure_uses_fallback_with_real_growth_values(monkeypatch):
    spot = [
        {"代码": "600519", "名称": "贵州茅台", "最新价": 8.5, "市盈率-动态": 12.0, "市净率": 1.1, "总市值": 4.0e9, "成交额": 1.2e8},
        {"代码": "600000", "名称": "ST测试", "最新价": 8.0, "市盈率-动态": 9.0, "市净率": 0.9, "总市值": 3.0e9, "成交额": 1.5e8},
    ]
    monkeypatch.setattr(
        sources,
        "fetch_performance_snapshot",
        lambda: {"600519": {"revenue_yoy": 5.0, "profit_yoy": 120.0}},
    )
    service = StockPickerService(
        source=DownSource(),
        fallback=AkshareSource(loader=lambda: spot),
    )
    payload = asyncio.run(service.run(strategy_id="low_price_bull", persist=False))
    assert payload["source"] == "akshare"
    assert [item["symbol"] for item in payload["items"]] == ["600519"]
    # 净利润增速已真正执行：返回体不再有降级清单字段，结果行带着真实读数。
    assert "degraded_filters" not in payload
    assert payload["items"][0]["净利润同比增长"] == 120.0


def test_all_channels_down_raises_picker_unavailable():
    service = StockPickerService(source=DownSource(), fallback=FailingFallback())
    with pytest.raises(PickerUnavailable):
        asyncio.run(service.run(strategy_id="small_cap", persist=False))


def test_run_all_isolates_single_strategy_failure():
    source = StubSource(_rows(), fail_on="净利润增长率≥10%")
    service = StockPickerService(source=source, fallback=FailingFallback())
    output, failures = asyncio.run(service.run_all(top_n=2, persist=False))
    assert set(failures) == {"profit_growth"}
    assert output["main_force"]["count"] > 0
    assert output["profit_growth"]["status"] == "failed"


def test_natural_language_run_returns_parsed_facets(monkeypatch):
    # 自然语言入口已改为模型解析；本用例只验证返回体的 facets 结构，模型调用用规则解析替代。
    monkeypatch.setattr(llm_parse, "parse", nlp.parse)
    service = StockPickerService(source=StubSource(_rows()), fallback=None)
    payload = asyncio.run(service.run(text="主力资金净流入大于 5000 万，市盈率低于 30", persist=False))
    assert payload["strategy_id"] == "nlp"
    assert payload["parsed"]["badges"][0] == "资金面：主力净流入 > 5000 万"
    assert "市盈率" in payload["query"]


def test_picker_sources_have_no_streamlit_dependency():
    for path in PICKER_DIR.rglob("*"):
        if path.suffix not in (".py", ".yaml"):
            continue
        text = path.read_text(encoding="utf-8")
        assert "import streamlit" not in text, path
        assert not re.search(r"st\.", text), path


def test_unknown_strategy_is_rejected():
    service = StockPickerService(source=StubSource(_rows()), fallback=None)
    with pytest.raises(StrategyError):
        asyncio.run(service.run(strategy_id="no_such_strategy", persist=False))


# ---- 数据取不到必须报错，数据取到但没有标的符合条件仍返回空集 ----

def _availability_spot():
    """现价表样例：两行都能过粗筛，精算条件由各用例自己决定通不通过。"""
    return [
        {"代码": "600001", "名称": "甲", "最新价": 8.0, "昨收": 7.9, "市盈率-动态": 10.0,
         "市净率": 1.0, "总市值": 3.0e9, "成交额": 1.0e8},
        {"代码": "600002", "名称": "乙", "最新价": 9.0, "昨收": 8.9, "市盈率-动态": 12.0,
         "市净率": 1.1, "总市值": 4.0e9, "成交额": 1.1e8},
    ]


def _source():
    return AkshareSource(loader=_availability_spot)


def _not_loaded(name):
    def loader():
        raise AssertionError(f"{name} 不在本次条件里，不应被加载")

    return loader


SMALL_CAP_FILTERS = {
    "max_market_cap": 5_000_000_000,
    "营收同比增长": 10,
    "净利润同比增长": 100,
    "exclude_st": True,
}


def test_performance_snapshot_outage_names_the_source(monkeypatch):
    """业绩快照返回空表：报错点名业绩快照，没被用到的资金流与比率来源不加载。"""
    monkeypatch.setattr(sources, "fetch_performance_snapshot", lambda: {})
    # 快照空时东财适配器会向数据中心兜底；这里同样给空表，验证仍按取数失败报错。
    monkeypatch.setattr(
        "fusion.adapters.eastmoney.fetch_financial_metrics", lambda *args, **kwargs: {}
    )
    monkeypatch.setattr(sources, "fetch_fund_flow_snapshot", _not_loaded("资金流快照"))
    monkeypatch.setattr(sources, "fetch_ratio_snapshot", _not_loaded("比率快照"))
    with pytest.raises(PickerDataUnavailable) as excinfo:
        asyncio.run(_source().fetch(SMALL_CAP_FILTERS, 10))
    message = str(excinfo.value)
    assert "业绩快照" in message
    assert "返回空表" in message


def test_performance_snapshot_exception_names_the_source(monkeypatch):
    """取数函数自己抛错：同样收敛成点名来源的取数失败异常，不按空表继续。"""
    def boom():
        raise RuntimeError("报告期接口 500")

    monkeypatch.setattr(sources, "fetch_performance_snapshot", boom)
    # 快照抛错时东财适配器还会再问一次数据中心；这里同样给空表，错误文案保留快照原文。
    monkeypatch.setattr(
        "fusion.adapters.eastmoney.fetch_financial_metrics", lambda *args, **kwargs: {}
    )
    with pytest.raises(PickerDataUnavailable) as excinfo:
        asyncio.run(_source().fetch(SMALL_CAP_FILTERS, 10))
    message = str(excinfo.value)
    assert "业绩快照" in message
    assert "RuntimeError" in message
    assert "报告期接口 500" in message


def test_fund_flow_snapshot_outage_names_the_source(monkeypatch):
    monkeypatch.setattr(sources, "fetch_fund_flow_snapshot", lambda: {})
    with pytest.raises(PickerDataUnavailable) as excinfo:
        asyncio.run(
            _source().fetch({"max_pe": 30, "主力净流入": 50_000_000, "exclude_st": True}, 10)
        )
    assert "资金流快照" in str(excinfo.value)


def test_ratio_snapshot_outage_names_the_missing_field(monkeypatch):
    """比率快照只取到资产负债率、股息率整表为空：点名比率快照与缺的那一项。"""
    monkeypatch.setattr(
        sources,
        "fetch_ratio_snapshot",
        lambda: {"600001": {"debt_ratio": 20.0}},
    )
    with pytest.raises(PickerDataUnavailable) as excinfo:
        asyncio.run(
            _source().fetch(
                {"max_pe": 20, "股息率": 1, "资产负债率": 30, "exclude_st": True}, 10
            )
        )
    message = str(excinfo.value)
    assert "比率快照" in message
    assert "股息率" in message


def test_complete_data_without_matches_returns_empty_without_error(monkeypatch):
    """数据完整取到、只是没有标的达标：正常空结果，不抛异常。"""
    calls = []

    def performance():
        calls.append(1)
        return {"600001": {"revenue_yoy": 50.0, "profit_yoy": 5.0},
                "600002": {"revenue_yoy": 50.0, "profit_yoy": 6.0}}

    monkeypatch.setattr(sources, "fetch_performance_snapshot", performance)
    rows = asyncio.run(_source().fetch(SMALL_CAP_FILTERS, 10))
    assert rows == []
    assert calls == [1]


# ---- 策略出口：空结果与取数失败分开，两边口径一致 ----

def test_complete_data_without_matches_returns_empty_for_generic_strategy():
    """通用策略出口：数据取到了、只是没有标的达标 → 空列表 + 空降级清单，不抛异常。"""
    strategy = registry.build_strategy("small_cap", source=DownSource(), fallback=EmptyFallback())
    rows, channel = asyncio.run(strategy.fetch_rows(5))
    assert (rows, channel) == ([], "akshare")
    assert asyncio.run(strategy.run(top_n=5)) == []


def test_fallback_failure_names_the_source_for_generic_strategy():
    """通用策略出口：来源取数失败 → 抛取数失败异常，文案点名来源。"""
    strategy = registry.build_strategy("small_cap", source=DownSource(), fallback=FailingFallback())
    with pytest.raises(PickerUnavailable) as excinfo:
        asyncio.run(strategy.run(top_n=5))
    message = str(excinfo.value)
    assert "兜底源 akshare" in message
    assert "东财现价表 500" in message


class DataUnavailableSource:
    """数据源层：明确报出是哪一项数据取不到。"""

    name = "wencai"
    available = True

    async def fetch(self, question, limit):
        raise PickerDataUnavailable(
            "业绩快照取数失败：返回空表，无法区分「没有符合条件的标的」与「数据管道中断」"
        )


def test_data_unavailable_is_a_picker_unavailable_and_ledger_records_the_source():
    """数据不可用按选股不可用处理：失败运行留痕，上抛文案带来源名，不是通用内部错误。"""
    assert issubclass(PickerDataUnavailable, PickerUnavailable)
    # 本地兜底先失败，才轮到主通道；主通道也报数据不可用 → 整单失败并留痕。
    service = StockPickerService(source=DataUnavailableSource(), fallback=FailingFallback())
    with pytest.raises(PickerUnavailable) as excinfo:
        asyncio.run(service.run(strategy_id="small_cap", top_n=5))
    # 行为变化（卡R5）：取数不可用现在带 empty_reason，类型固定为 PickerDataUnavailable
    # （PickerUnavailable 的子类），不再是裸 PickerUnavailable；仍不是通用内部错误。
    assert type(excinfo.value) is PickerDataUnavailable
    assert excinfo.value.empty_reason == "sources_failed"
    assert "业绩快照" in str(excinfo.value)
    assert "兜底源 akshare" in str(excinfo.value)
    run = service.latest_run("small_cap")
    assert run["status"] == "failed"
    assert run["result_count"] == 0
    assert "业绩快照" in run["error_msg"]
