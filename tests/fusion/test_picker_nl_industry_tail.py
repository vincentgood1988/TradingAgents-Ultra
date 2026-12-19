"""「X行业」词尾写法与解析失败的接口语义验收。

行业映射表、现价表、资金流与五日涨幅全部注入，不触网；映射表按真实三分支语义
（缺板块 → StrategyError / 空表 → PickerDataUnavailable）验证，不改取数层。
"""

from __future__ import annotations

import asyncio

import pytest

from fusion.picker import llm_parse, nlp, sources
from fusion.picker.base import StrategyError
from fusion.picker.service import StockPickerService
from fusion.picker.sources import AkshareSource, PickerDataUnavailable


@pytest.fixture(autouse=True)
def regex_parse_as_model(monkeypatch):
    """本文件验证行业词尾解析与接口语义；模型调用本身在 ``test_picker_llm_parse.py``。"""
    def regex_as_model(text):
        try:
            return nlp.parse(text)
        except ValueError as exc:
            raise llm_parse.LLMParseError(str(exc)) from exc

    monkeypatch.setattr(llm_parse, "parse", regex_as_model)


SEMICONDUCTOR = {"600001", "600002", "600003", "600004", "600005"}
NONFERROUS = {"000601"}

INDUSTRY_MAP = {"半导体": set(SEMICONDUCTOR), "有色金属": set(NONFERROUS)}

SPOT = [
    {"代码": "600001", "名称": "半导体甲", "最新价": 10.0, "市盈率-动态": 20.0, "总市值": 3e9},
    {"代码": "600002", "名称": "半导体乙", "最新价": 11.0, "市盈率-动态": 30.0, "总市值": 4e9},
    {"代码": "600003", "名称": "半导体丙", "最新价": 12.0, "市盈率-动态": 40.0, "总市值": 5e9},
    {"代码": "600004", "名称": "半导体丁", "最新价": 13.0, "市盈率-动态": 60.0, "总市值": 6e9},
    {"代码": "600005", "名称": "半导体戊", "最新价": 14.0, "市盈率-动态": 10.0, "总市值": 7e9},
    {"代码": "000601", "名称": "有色甲", "最新价": 9.0, "市盈率-动态": 10.0, "总市值": 2e9},
]

INFLOWS = {
    "600001": 8e7,
    "600002": 6e7,
    "600003": 7e7,
    "600004": 9e7,
    "600005": 4e7,
    "000601": 9e7,
}

FIVE_DAY = {row["代码"]: 1.0 for row in SPOT}


class DownSource:
    """主通道不可用：强制走兜底筛法，且不向网络发请求。"""

    name = "wencai"
    available = False

    async def fetch(self, question, limit):
        raise AssertionError("不可用的通道不应被调用")


@pytest.fixture
def stubbed_sources(monkeypatch):
    monkeypatch.setattr(sources, "load_industry_map", lambda: dict(INDUSTRY_MAP))
    monkeypatch.setattr(sources, "fetch_fund_flow_snapshot", lambda: dict(INFLOWS))
    monkeypatch.setattr(sources, "fetch_five_day_return", lambda code: FIVE_DAY.get(code))


def _service(rows=None):
    return StockPickerService(
        source=DownSource(),
        fallback=AkshareSource(loader=lambda: list(rows or SPOT)),
    )


def _run(text, rows=None):
    return asyncio.run(_service(rows).run(text=text, top_n=10, persist=False))


def _client(service):
    from conftest import authed_fusion_client
    from api.fusion import stock_picker as picker_module

    return authed_fusion_client(overrides={picker_module.get_picker_service: lambda: service})


def test_industry_tail_alone_is_recognised_and_returns_200(stubbed_sources):
    """①「半导体行业」：industries 是半导体，不再抛 ValueError，接口 200。"""
    assert nlp.parse("半导体行业").industries == ["半导体"]
    assert nlp.parse("半导体行业和有色金属行业").industries == ["半导体", "有色金属"]
    assert nlp.parse("半导体行业，主力净流入大于5000万").industries == ["半导体"]
    # 原「行业为/是/：」写法继续生效，词尾分支不回退它。
    assert nlp.parse("行业为半导体").industries == ["半导体"]

    response = _client(_service()).post("/v1/fusion/picker/run", json={"text": "半导体行业"})
    assert response.status_code == 200
    assert response.json()["parsed"]["industries"] == ["半导体"]


def test_industry_tail_with_conditions_filters_out_non_members(stubbed_sources):
    """② 带「的股票」与其它条件的整句：行业片段不进 unmatched，结果只剩成员股。"""
    text = "半导体行业的股票，主力净流入大于5000万，市盈率低于50"
    parsed = nlp.parse(text)
    assert parsed.industries == ["半导体"]
    assert parsed.unmatched == []

    response = _client(_service()).post("/v1/fusion/picker/run", json={"text": text})
    assert response.status_code == 200
    payload = response.json()
    assert payload["parsed"]["industries"] == ["半导体"]
    assert payload["parsed"]["unmatched"] == []
    assert "degraded_filters" not in payload
    assert payload["count"] == 3
    assert [(item["symbol"], item["name"]) for item in payload["items"]] == [
        ("600001", "半导体甲"),
        ("600002", "半导体乙"),
        ("600003", "半导体丙"),
    ]


def test_unparsable_text_and_unknown_industry_are_400_not_500(stubbed_sources):
    """③ 未知行业「金融行业」与完全解析不出的句子都必须是用户侧 400，不许冒成 500。"""
    with pytest.raises(ValueError):
        nlp.parse("今天天气不错")
    with pytest.raises(StrategyError) as excinfo:
        _run("今天天气不错")
    message = str(excinfo.value)
    assert "无法从条件串解析出可用条件" in message
    assert "今天天气不错" in message

    response = _client(_service()).post("/v1/fusion/picker/run", json={"text": "今天天气不错"})
    assert response.status_code == 400

    # 有可解析的条件、同时混进一条认不出的：整单 400 并点名该条，不返回部分条件的结果。
    response = _client(_service()).post(
        "/v1/fusion/picker/run", json={"text": "市盈率低于50，董事长姓张"}
    )
    assert response.status_code == 400
    assert "董事长姓张" in response.json()["detail"]

    # 映射表里没有「金融」板块：词尾写法必须报错点名，不允许静默落到 unmatched。
    with pytest.raises(StrategyError) as excinfo:
        _run("金融行业")
    industry_message = str(excinfo.value)
    assert "金融行业" in industry_message
    assert "不在" in industry_message

    response = _client(_service()).post("/v1/fusion/picker/run", json={"text": "金融行业"})
    assert response.status_code == 400
    assert "金融行业" in response.json()["detail"]


def test_empty_industry_map_is_503_and_still_says_uninitialised(monkeypatch):
    """④ 映射表整体为空是取数不可用（503），不是「没有这个行业」（400）。"""
    monkeypatch.setattr(sources, "load_industry_map", lambda: {})

    # 映射表校验层本身按 PickerDataUnavailable 报错（服务层会把兜底通道的这类异常
    # 归并成 PickerUnavailable，接口层同属 503 分支）。
    with pytest.raises(PickerDataUnavailable) as excinfo:
        asyncio.run(
            AkshareSource(loader=lambda: list(SPOT)).fetch(
                {"max_pe": 50, "industries": ["半导体"]}, 10
            )
        )
    assert "尚未初始化" in str(excinfo.value)

    response = _client(_service()).post("/v1/fusion/picker/run", json={"text": "半导体行业"})
    assert response.status_code == 503
    assert "尚未初始化" in response.json()["detail"]
