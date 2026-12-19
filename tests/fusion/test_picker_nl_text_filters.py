"""选股条件串接线验收：解析结果落成 filters，与内置策略共用同一条兜底筛法。

全部用例注入数据，不触网：现价表、行业成分股映射表、资金流快照、五日涨幅都换成桩。
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from fusion.picker import llm_parse, nlp, sources
from fusion.picker.base import PickerUnavailable, StrategyError
from fusion.picker.service import StockPickerService, nl_filters
from fusion.picker.sources import AkshareSource, PickerDataUnavailable


@pytest.fixture(autouse=True)
def regex_parse_as_model(monkeypatch):
    """这些用例验证的是「解析结果如何落成过滤器」，不是模型调用本身。

    自然语言入口已改为模型解析；这里把模型解析替换成规则解析，保持原有用例
    对过滤器行为的判别力。模型路径的验收在 ``test_picker_llm_parse.py``。
    """

    def regex_as_model(text):
        try:
            return nlp.parse(text)
        except ValueError as exc:
            raise llm_parse.LLMParseError(str(exc)) from exc

    monkeypatch.setattr(llm_parse, "parse", regex_as_model)


DOC_TEXT = "近5日涨幅小于10%，资金净流入大于5000万，市盈率低于30，非ST，行业为半导体"

SEMICONDUCTOR = {"600001", "600002", "600003", "600004", "600005", "600006", "600007"}
BANK = {"000001"}

INDUSTRY_MAP = {"半导体": set(SEMICONDUCTOR), "银行": set(BANK)}

SPOT = [
    {"代码": "600001", "名称": "半导体甲", "最新价": 10.0, "市盈率-动态": 10.0, "总市值": 3e9},
    {"代码": "600002", "名称": "半导体乙", "最新价": 20.0, "市盈率-动态": 25.0, "总市值": 4e9},
    {"代码": "600003", "名称": "*ST半导体", "最新价": 5.0, "市盈率-动态": 10.0, "总市值": 1e9},
    {"代码": "600004", "名称": "半导体高估", "最新价": 30.0, "市盈率-动态": 35.0, "总市值": 6e9},
    {"代码": "600005", "名称": "半导体流出", "最新价": 9.0, "市盈率-动态": 12.0, "总市值": 2e9},
    {"代码": "600006", "名称": "半导体透支", "最新价": 15.0, "市盈率-动态": 18.0, "总市值": 5e9},
    {"代码": "600007", "名称": "半导体亏损", "最新价": 7.0, "市盈率-动态": -5.0, "总市值": 1e9},
    {"代码": "000001", "名称": "平安银行", "最新价": 11.0, "市盈率-动态": 5.46, "总市值": 2e11},
]

INFLOWS = {
    "600001": 8e7,
    "600002": 6e7,
    "600003": 8e7,
    "600004": 9e7,
    "600005": 4e7,
    "600006": 7e7,
    "600007": 9e7,
    "000001": 9e7,
}

FIVE_DAY = {
    "600001": 5.0,
    "600002": 9.0,
    "600003": 5.0,
    "600004": 5.0,
    "600005": 3.0,
    "600006": 12.0,
    "600007": 4.0,
    "000001": 1.0,
}


class DownSource:
    """主通道不可用：强制走兜底筛法，且不向网络发请求。"""

    name = "wencai"
    available = False

    async def fetch(self, question, limit):
        raise AssertionError("不可用的通道不应被调用")


@pytest.fixture
def semiconductor_sources(monkeypatch):
    """行业映射表、资金流与五日涨幅全部换成桩。"""
    monkeypatch.setattr(sources, "load_industry_map", lambda: dict(INDUSTRY_MAP))
    monkeypatch.setattr(sources, "fetch_fund_flow_snapshot", lambda: dict(INFLOWS))
    monkeypatch.setattr(sources, "fetch_five_day_return", lambda code: FIVE_DAY.get(code))


def _run(text: str, rows=None):
    service = StockPickerService(
        source=DownSource(),
        fallback=AkshareSource(loader=lambda: list(rows or SPOT)),
    )
    return asyncio.run(service.run(text=text, top_n=10, persist=False))


def test_doc_conditions_are_all_executed_by_the_fallback_filters(semiconductor_sources):
    payload = _run(DOC_TEXT)
    items = payload["items"]

    summary = "；".join(
        f"{item['name']}({item['symbol']}) PE={item['市盈率-动态']} "
        f"区间涨幅={item['区间涨幅']} 主力净流入={item['主力净流入']}"
        for item in items
    )
    assert [item["symbol"] for item in items] == ["600001", "600002"], summary
    assert "degraded_filters" not in payload
    assert payload["parsed"]["industries"] == ["半导体"]
    for item in items:
        assert item["symbol"] in SEMICONDUCTOR
        assert "ST" not in item["name"].upper()
        assert 0 < item["市盈率-动态"] < 30
        assert item["区间涨幅"] < 10
        assert item["主力净流入"] > 5e7


def test_non_five_day_change_is_rejected_instead_of_being_run_as_five_day():
    with pytest.raises(StrategyError) as excinfo:
        _run("近10日涨幅小于10%")
    message = str(excinfo.value)
    assert "仅支持 5 日" in message
    assert "10 日" in message


def test_unknown_industry_is_named_in_the_error(monkeypatch):
    """行业名匹配不到是用户侧参数错：必须原样抛 StrategyError，不许包成取数失败。"""
    monkeypatch.setattr(sources, "load_industry_map", lambda: dict(INDUSTRY_MAP))
    with pytest.raises(StrategyError) as excinfo:
        _run("市盈率低于30，行业为不存在的行业")
    assert type(excinfo.value) is StrategyError
    assert not isinstance(excinfo.value, PickerUnavailable)
    assert "不存在的行业" in str(excinfo.value)


class _NetworkDownFallback:
    """兜底通道网络类失败：仍应归为取数不可用。"""

    name = "akshare"

    async def fetch(self, filters, limit, order_by=None):
        raise ConnectionError("连接被重置")


def test_fallback_network_error_is_still_picker_unavailable():
    """对照组：兜底源抛的普通异常继续包成 PickerUnavailable，不被 StrategyError 分支吞掉。"""
    service = StockPickerService(source=DownSource(), fallback=_NetworkDownFallback())
    with pytest.raises(PickerUnavailable) as excinfo:
        asyncio.run(service.run(text="市盈率低于30", top_n=10, persist=False))
    assert not isinstance(excinfo.value, StrategyError)
    assert "取数失败" in str(excinfo.value)


def test_debt_ratio_condition_is_executed_by_the_filters(monkeypatch):
    monkeypatch.setattr(
        sources,
        "fetch_ratio_snapshot",
        lambda: {"600001": {"debt_ratio": 90.0}, "600002": {"debt_ratio": 20.0}},
    )
    rows = [
        {"代码": "600001", "名称": "甲", "最新价": 10.0, "市盈率-动态": 10.0, "资产负债率": 90.0},
        {"代码": "600002", "名称": "乙", "最新价": 11.0, "市盈率-动态": 20.0, "资产负债率": 20.0},
    ]
    payload = _run("市盈率低于30，资产负债率低于50%", rows=rows)

    # 资产负债率已有对应过滤键：90% 的那只必须被真正筛掉，而不是留在结果里冒充通过。
    assert [item["symbol"] for item in payload["items"]] == ["600002"]
    assert "degraded_filters" not in payload


def test_unmapped_field_is_rejected_with_the_supported_list():
    """映射不到过滤器键的条件必须整单报错，并点名该条与当前支持的字段。"""
    parsed = nlp.ParsedQuery(raw="董事长姓张")
    parsed.conditions.append(
        nlp.Condition(facet="fund", field="chairman", op="eq", value=0.0, unit="", raw="董事长姓张")
    )
    with pytest.raises(StrategyError) as excinfo:
        nl_filters(parsed)
    message = str(excinfo.value)
    assert "董事长姓张" in message
    assert "当前支持的字段" in message


def test_unknown_clause_in_a_service_run_is_rejected_not_partially_run():
    """解析器认不出的整条同样整单报错，不返回「其它条件生效」的结果。"""
    with pytest.raises(StrategyError) as excinfo:
        _run("市盈率低于30，最近有券商调研")
    assert "最近有券商调研" in str(excinfo.value)


def test_empty_result_has_no_degraded_payload_field():
    rows = [{"代码": "600001", "名称": "高估", "最新价": 10.0, "市盈率-动态": 80.0}]
    payload = _run("市盈率低于30", rows=rows)

    assert payload["count"] == 0
    assert payload["items"] == []
    assert "degraded_filters" not in payload


def test_low_price_sentence_maps_every_condition_into_filters():
    filters = nl_filters(nlp.parse("股价<10元，净利润增长率≥100%，沪深A股"))
    assert filters == {"max_price": pytest.approx(10.0), "净利润同比增长": pytest.approx(100.0)}


def test_small_cap_sentence_maps_every_condition_into_filters():
    filters = nl_filters(nlp.parse("总市值≤50亿，营收增长≥10%，净利增长≥100%"))
    assert filters == {
        "max_market_cap": pytest.approx(5e9),
        "营收同比增长": pytest.approx(10.0),
        "净利润同比增长": pytest.approx(100.0),
    }


def test_industry_alias_and_full_name_return_the_same_rows(monkeypatch):
    """「行业为医药」归一到「医药生物」后，返回条数与全名写法完全一致。"""
    monkeypatch.setattr(
        sources, "load_industry_map", lambda: {"医药生物": {"600001", "600002"}}
    )
    rows = [
        {"代码": "600001", "名称": "医药甲", "最新价": 10.0, "市盈率-动态": 10.0},
        {"代码": "600002", "名称": "医药乙", "最新价": 11.0, "市盈率-动态": 20.0},
        {"代码": "000001", "名称": "银行丙", "最新价": 12.0, "市盈率-动态": 10.0},
    ]

    alias = _run("市盈率低于30，行业为医药", rows=rows)
    full = _run("市盈率低于30，行业为医药生物", rows=rows)

    assert [item["symbol"] for item in alias["items"]] == ["600001", "600002"]
    assert alias["count"] == full["count"] == 2


def test_industry_board_outage_is_reported_not_treated_as_no_condition(monkeypatch):
    def boom():
        raise RuntimeError("东财板块接口 500")

    monkeypatch.setattr(sources, "load_industry_map", boom)
    with pytest.raises(PickerDataUnavailable) as excinfo:
        asyncio.run(
            AkshareSource(loader=lambda: list(SPOT)).fetch(
                {"max_pe": 30, "industries": ["半导体"]}, 10
            )
        )
    message = str(excinfo.value)
    assert "东财行业板块" in message
    assert "东财板块接口 500" in message


def test_industry_resolution_runs_off_the_event_loop(monkeypatch):
    """行业映射表是同步读库：必须放进线程，不能堵住整个事件循环。"""
    seen = {}

    def mapping():
        seen["fetch_thread"] = threading.get_ident()
        return {"半导体": set(SEMICONDUCTOR)}

    monkeypatch.setattr(sources, "load_industry_map", mapping)

    async def main():
        seen["loop_thread"] = threading.get_ident()
        return await AkshareSource(loader=lambda: list(SPOT)).fetch(
            {"max_pe": 30, "industries": ["半导体"]}, 10
        )

    asyncio.run(main())
    assert seen["fetch_thread"] != seen["loop_thread"]


def test_empty_industry_map_is_data_failure(monkeypatch):
    """表整体为空是「映射表未初始化」，不是「没有这个行业」：必须按取数不可用报错。"""
    monkeypatch.setattr(sources, "load_industry_map", lambda: {})
    with pytest.raises(PickerDataUnavailable) as excinfo:
        asyncio.run(
            AkshareSource(loader=lambda: list(SPOT)).fetch(
                {"max_pe": 30, "industries": ["半导体"]}, 10
            )
        )
    message = str(excinfo.value)
    assert "映射表为空" in message
    assert "sync_industry_map" in message
