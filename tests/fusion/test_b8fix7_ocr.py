"""B8-FIX7：OCR 意见的逐条回归用例。

每条用例对应一条意见，名字带条目号；真问题的那条在修好之前的代码上会红。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Sequence

import pytest

from fusion.adapters import (
    FusionAdapter,
    FusionAdapterRegistry,
    FusionError,
    FusionErrorCode,
    SourceChain,
    run_chain,
)
from fusion.config import FusionConfig


class _StubAdapter(FusionAdapter):
    """可控桩：返回预置载荷。"""

    module = "longhubang"

    def __init__(self, name: str, payload: Any) -> None:
        super().__init__(FusionConfig({"FUSION_ENABLE_LONGHUBANG": "true"}))
        self.name = name
        self._payload = payload

    def _fetch(self, *args: Any, **kwargs: Any) -> Any:
        return self._payload


class _ChainRegistry(FusionAdapterRegistry):
    """按名字查桩的注册表。"""

    def __init__(self, adapters: Dict[str, Any]) -> None:
        super().__init__()
        self._adapters = adapters

    def get(self, name: str) -> Any:
        return self._adapters.get(name)


# ---------------------------------------------------------------------------
# 条目 1：缺陷类型不许只认 ``cause`` 一条路
# ---------------------------------------------------------------------------

class _ChainedAdapter(FusionAdapter):
    """``_fetch`` 抛的 ``FusionError`` 不写 ``cause=``：类型只剩在链式属性上。"""

    module = "longhubang"

    def __init__(self, name: str, *, mode: str, wrapped: BaseException) -> None:
        super().__init__(FusionConfig({"FUSION_ENABLE_LONGHUBANG": "true"}))
        self.name = name
        self._mode = mode
        self._wrapped = wrapped
        self.max_retries = 0

    def _fetch(self, *args: Any, **kwargs: Any) -> Any:
        if self._mode == "explicit":
            raise FusionError(FusionErrorCode.INTERNAL, "适配器解析失败") from self._wrapped
        try:
            raise self._wrapped
        except BaseException:
            raise FusionError(FusionErrorCode.INTERNAL, "适配器解析失败")


def _run_chained(name_exc: BaseException, mode: str):
    broken = _ChainedAdapter("a", mode=mode, wrapped=name_exc)
    working = _StubAdapter("b", {"source": "lhb_akshare"})
    chain = SourceChain(module="longhubang", primary="a", fallbacks=("b",))
    return run_chain(_ChainRegistry({"a": broken, "b": working}), chain)


def test_item_01_defect_survives_an_explicit_from_clause(caplog):
    """``raise FusionError(...) from exc`` 不写 ``cause=``：旧实现读不到类型，缺陷当普通降级。"""
    with caplog.at_level("ERROR", logger="fusion.adapters.chain"):
        outcome = _run_chained(AttributeError("no attribute 'data'"), "explicit")

    assert outcome.attempts[0]["unexpected"] is True
    errors = [record for record in caplog.records if record.levelname == "ERROR"]
    assert errors and errors[0].exc_info is not None


def test_item_01_defect_survives_an_implicit_context(caplog):
    """``except`` 里直接 ``raise FusionError(...)``：类型只剩在 ``__context__`` 上。"""
    with caplog.at_level("ERROR", logger="fusion.adapters.chain"):
        outcome = _run_chained(KeyError("payload"), "implicit")

    assert outcome.attempts[0]["unexpected"] is True
    errors = [record for record in caplog.records if record.levelname == "ERROR"]
    assert errors and errors[0].exc_info is not None


def test_item_01_upstream_exception_stays_a_plain_degrade():
    """口径锁：链上包的是正文坏掉这类上游异常时，仍按普通降级记账。"""
    outcome = _run_chained(
        json.JSONDecodeError("Expecting value", "{}", 0), "explicit"
    )

    assert "unexpected" not in outcome.attempts[0]
    assert outcome.provider_used == "b"


# ---------------------------------------------------------------------------
# 条目 2：主源「一只都没取到、只点名缺哪几只」时，那份点名清单不许丢
# ---------------------------------------------------------------------------

class _PayloadAdapter(FusionAdapter):
    """按预置载荷返回的行情源桩。"""

    module = "monitor"

    def __init__(self, name: str, payload: Mapping[str, Any]) -> None:
        super().__init__(FusionConfig({"FUSION_ENABLE_MONITOR": "true"}))
        self.name = name
        self._payload = dict(payload)
        self.max_retries = 0

    def _fetch(self, *args: Any, **kwargs: Any) -> Any:
        return dict(self._payload)


class _FallbackSource:
    """降级段桩：返回预置行情，并记下被调用过。"""

    def __init__(self, quotes: Mapping[str, Any]) -> None:
        self.quotes = dict(quotes)
        self.calls = 0
        self.asked: List[List[str]] = []

    def fetch(self, symbols: Sequence[str]) -> Dict[str, Any]:
        self.calls += 1
        self.asked.append([str(item) for item in symbols])
        return dict(self.quotes)


def _chained(payload: Mapping[str, Any], fallback: _FallbackSource):
    from fusion.monitor import quotes as quotes_mod
    from fusion.monitor.tick import ChainedQuoteSource

    registry = FusionAdapterRegistry()
    registry.register(_PayloadAdapter(quotes_mod.NAME, payload))
    return ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary=quotes_mod.NAME, fallbacks=("tdx",)),
        registry=registry,
        fallback=fallback,
    )


def test_item_02_primary_named_missing_survives_the_fallback():
    """主源一只行情都没给、只点名 ``000001`` / ``000002``：降级段只补到一只，另一只不许消失。"""
    from fusion.monitor import quotes as quotes_mod

    fallback = _FallbackSource({"000002": {"price": 9.9, "source": "tdx"}})
    source = _chained({quotes_mod.MISSING_KEY: ["000001", "000002"]}, fallback)

    payload = source.fetch(["000001", "000002"])

    assert set(payload) == {"000002"}
    assert source.last_degraded is True
    assert source.last_missing == ["000001"]


def test_item_02_primary_named_missing_survives_an_empty_fallback():
    """降级段也一只都没补到：主源点名的两只都得留在缺值清单里。"""
    from fusion.monitor import quotes as quotes_mod

    source = _chained({quotes_mod.MISSING_KEY: ["000001", "000002"]}, _FallbackSource({}))

    assert source.fetch(["000001", "000002"]) == {}
    assert source.last_missing == ["000001", "000002"]


def test_item_02_partial_primary_gap_is_filled_from_the_fallback():
    """主源给出了行情、只缺一只：缺口那一只交给降级段补，主源已给的读数不动。"""
    from fusion.monitor import quotes as quotes_mod

    fallback = _FallbackSource({"000002": {"price": 9.9, "source": "tdx"}})
    source = _chained(
        {"600519": {"price": 1688.0, "source": quotes_mod.NAME}, quotes_mod.MISSING_KEY: ["000002"]},
        fallback,
    )

    payload = source.fetch(["600519", "000002"])

    assert set(payload) == {"600519", "000002"}
    assert payload["600519"]["price"] == 1688.0
    assert payload["000002"]["price"] == 9.9
    assert fallback.asked == [["000002"]]
    assert source.last_missing == []
    assert source.last_degraded is True


# ---------------------------------------------------------------------------
# 条目 3：``missing`` 的元素形状跨来源必须一致
# ---------------------------------------------------------------------------

def _official_fetch_one(spec: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """官方主源的点名取数桩：每条序列给一行，值不参与判定。"""
    return [
        {
            "series": str(spec.get("key") or ""),
            "name": str(spec.get("name") or ""),
            "period": "2026-09",
            "value": 1.0,
            "unit": str(spec.get("unit") or ""),
            "transform": "none",
        }
    ]


def test_item_03_missing_carries_series_gap_records_not_specs():
    """``missing`` 的元素与 akshare 那条腿同形：``series`` / ``name`` / ``reason``。"""
    from fusion.macro import official_api

    result = official_api.fetch_all(live=True, fetch_one=_official_fetch_one)

    assert [sorted(item) for item in result["missing"]] == [
        ["name", "reason", "series"] for _ in result["missing"]
    ]
    assert [item["series"] for item in result["missing"]] == ["sw_industry"]


def test_item_03_missing_and_missing_series_are_two_different_fields():
    """``missing_series`` 是序列键字符串，``missing`` 是逐序列缺口记录：同源同形，不混。"""
    from fusion.macro import akshare_api, official_api

    official = official_api.fetch_all(live=True, fetch_one=_official_fetch_one)
    degraded = akshare_api.fetch_all(live=True, fetch_one=lambda spec: [])

    assert set(official["missing"][0]) == set(degraded["missing"][0])
    assert all(isinstance(item, str) for item in official["missing_series"])
    assert official["missing_series"] == []


# ---------------------------------------------------------------------------
# 条目 4：裸节点里的行列表按行字符串读，不再往下剥一层
# ---------------------------------------------------------------------------

MINUTE_ROWS = ["0930 10.50 100 105000", "0931 10.60 120 127200"]


def test_item_04_bare_node_whose_data_is_the_row_list_is_parsed():
    """裸节点的 ``data`` 直接是行列表：``rows[-1]`` 就是末行，价格 / 量 / 额读得出来。"""
    from fusion.monitor.quotes import parse_minute

    node = {"data": list(MINUTE_ROWS), "qt": {"sz000001": ["1", "平安银行", "000001"]}}

    quote = parse_minute(node, "sz000001")

    assert quote["price"] == 10.6
    assert quote["time"] == "0931"
    assert quote["volume"] == 120.0
    assert quote["minute_rows"] == 2


def test_item_04_bare_node_whose_data_is_the_wrapper_is_parsed():
    """裸节点的 ``data`` 是 ``{"data": 行列表}`` 这层包装：只在这个位置剥一次。"""
    from fusion.monitor.quotes import parse_minute

    node = {"data": {"data": list(MINUTE_ROWS), "date": "20250610"}, "qt": {}}

    assert parse_minute(node, "sz000001")["price"] == 10.6


def test_item_04_row_list_of_nodes_is_not_read_as_a_row():
    """口径锁：``data`` 里放的是节点（不是行字符串）时读不出价格，返回 ``None``。"""
    from fusion.monitor.quotes import parse_minute

    payload = {"data": {"data": [{"code": "sz000001", "data": list(MINUTE_ROWS)}], "date": "20250610"}}

    assert parse_minute(payload, "sz000001") is None


# ---------------------------------------------------------------------------
# 条目 5：北交所不取逐笔，判据要看六位本体，不只看拼出来的前缀
# ---------------------------------------------------------------------------

class _TickRecordingHttp:
    """分钟线一律给行情，逐笔按调用记录：用来判「这一只有没有去要逐笔」。"""

    def __init__(self) -> None:
        self.tick_codes: List[str] = []

    def get(self, url, params=None, headers=None, timeout=None):
        params = params or {}
        if "appn" in params:
            self.tick_codes.append(str(params.get("c") or ""))
            text = "var data=[[],'']"
        else:
            code = str(params.get("code") or "")
            body = {"code": 0, "msg": "", "data": {code: {"data": {"data": list(MINUTE_ROWS)}}}}
            text = json.dumps(body)
        return SimpleNamespace(status_code=200, text=text, content=text.encode("utf-8"))


def _minute_adapter(http: Any) -> Any:
    from fusion.monitor import quotes as quotes_mod

    adapter = quotes_mod.MonitorTencentAdapter(http=http, with_ticks=True)
    adapter.max_retries = 0
    return adapter


@pytest.mark.parametrize("symbol", ["430047", "830799", "870199", "920000"])
def test_item_05_beijing_codes_never_ask_for_ticks(symbol):
    """北交所三套段位（4 / 8 / 92）都不取逐笔：腾讯那边返回空，读数是「0 笔」。"""
    http = _TickRecordingHttp()

    _minute_adapter(http).fetch([symbol])

    assert http.tick_codes == []


@pytest.mark.parametrize("symbol", ["SZ430047", "sh430047", "bj.430047"])
def test_item_05_marker_on_the_request_does_not_send_a_beijing_code_to_ticks(symbol):
    """入参自带交易所标记时前缀按入参走：判「要不要逐笔」仍按六位本体。"""
    http = _TickRecordingHttp()

    _minute_adapter(http).fetch([symbol])

    assert http.tick_codes == []


def test_item_05_shanghai_and_shenzhen_codes_still_ask_for_ticks():
    """口径锁：沪深个股照旧取逐笔，判据收紧不许把正常标的的逐笔一起掐掉。

    逐标的取数走线程池之后，两只标的谁先发出去由调度决定，收单顺序不稳定
    （实测六次里两次是 ``['sz000001', 'sh600519']``）：这里要钉的是「这两只都发了」，
    按集合比，不按到达顺序比。
    """
    http = _TickRecordingHttp()

    _minute_adapter(http).fetch(["600519", "000001"])

    assert sorted(http.tick_codes) == ["sh600519", "sz000001"]


# ---------------------------------------------------------------------------
# 条目 6：单轮上限的硬顶跟着定义表走，不在 import 期定死
# ---------------------------------------------------------------------------

def _all_enabled_platforms(extra: int) -> List[Dict[str, Any]]:
    """整张定义表的副本，全部置为启用，并在尾部补 ``extra`` 条同样启用的平台。"""
    from fusion.news import platforms

    grown = [dict(item, enabled=True) for item in platforms.PLATFORMS]
    for index in range(extra):
        grown.append(
            dict(
                platforms.PLATFORMS[0],
                key=f"grown_{index}",
                name=f"新增平台{index}",
                enabled=True,
            )
        )
    return grown


def test_item_06_ceiling_follows_a_longer_platform_table(monkeypatch):
    """整表全开且长到 26 条：上限要跟到 26，旧实现停在 import 期定死的 23。"""
    from fusion.news import collector, platforms

    grown = _all_enabled_platforms(3)
    monkeypatch.setattr(platforms, "PLATFORMS", grown)

    assert collector.platform_cap() == len(grown)
    assert len(collector.NewsCollector(FusionConfig({}))._targets(None)) == len(grown)


def test_item_06_ceiling_never_exceeds_the_table(monkeypatch):
    """整表缩到 3 条：上限跟着缩到 3，不留一个比定义表还大的硬顶。"""
    from fusion.news import collector, platforms

    monkeypatch.setattr(platforms, "PLATFORMS", _all_enabled_platforms(0)[:3])

    assert collector.platform_cap() == 3


def test_item_06_explicit_ceiling_still_caps_the_round(monkeypatch):
    """口径锁：显式压上限时按显式值走，点名与不点名两条路同一个上限。"""
    from fusion.news import collector, platforms

    enabled = platforms.enabled_keys()
    monkeypatch.setattr(collector, "MAX_PLATFORMS_PER_RUN", 2)
    collector_obj = collector.NewsCollector(FusionConfig({}))

    assert collector.platform_cap() == 2
    assert collector_obj._targets(None) == enabled[:2]
    assert collector_obj._targets(enabled) == enabled[:2]


# ---------------------------------------------------------------------------
# 条目 7：深市明细「解析不出」与「真没席位」要分得开
# ---------------------------------------------------------------------------

SZSE_DAY = "2025-06-10"

SZSE_TWO_STOCKS = [
    {
        "metadata": {"tabkey": "tab1"},
        "data": [
            {
                "zqdm": "000001",
                "zqjc": "平安银行",
                "dqrq": SZSE_DAY,
                "cjje": "1.5",
                "plyy": "日涨幅偏离值达7%的前5只证券",
                "bz": "ZBDM=1234",
            },
            {
                "zqdm": "000002",
                "zqjc": "万科A",
                "dqrq": SZSE_DAY,
                "cjje": "2.5",
                "plyy": "日涨幅偏离值达7%的前5只证券",
                "bz": "ZBDM=5678",
            },
        ],
    }
]

SZSE_SEAT_ROWS = [
    {"zsmc": "某证券营业部", "mmlb": "买入", "mrje": "1000", "mcje": "0"},
    {"zsmc": "另一证券营业部", "mmlb": "卖出", "mrje": "0", "mcje": "400"},
]


class _SzseDetailHttp:
    """深交所榜单固定两只票，逐只明细由用例指定。"""

    def __init__(self, details: Mapping[str, Any]) -> None:
        self.details = dict(details)
        self.detail_requests: List[str] = []

    def get(self, url, params=None, headers=None, timeout=None):
        params = params or {}
        if "showTradePublicFile" in url:
            text = "cb(" + json.dumps({"fileContents": []}) + ")"
            return SimpleNamespace(status_code=200, text=text, content=text.encode("utf-8"))
        if str(params.get("CATALOGID") or "") == "1842_detal":
            symbol = str(params.get("ZQDM") or "")
            self.detail_requests.append(symbol)
            body = self.details.get(symbol)
            if isinstance(body, int):
                return SimpleNamespace(status_code=body, text="", content=b"")
            text = json.dumps(body, ensure_ascii=False)
            return SimpleNamespace(status_code=200, text=text, content=text.encode("utf-8"))
        text = json.dumps(SZSE_TWO_STOCKS, ensure_ascii=False)
        return SimpleNamespace(status_code=200, text=text, content=text.encode("utf-8"))


def _lhb_adapter(http: Any) -> Any:
    from fusion.longhubang.exchange import ExchangeLhbAdapter

    adapter = ExchangeLhbAdapter(
        FusionConfig({"FUSION_ENABLE_LONGHUBANG": "true"}),
        http=http,
        interval_sec=0.0,
    )
    adapter.max_retries = 0
    return adapter


def _stock_by_symbol(payload: Mapping[str, Any]) -> Dict[str, Any]:
    return {row["symbol"]: row for row in payload["stocks"]}


def test_item_07_unreadable_detail_marks_the_row_as_seats_missing():
    """一只明细解析不出、一只正常：解析不出的那只必须带缺值标记并进席位告警。"""
    http = _SzseDetailHttp(
        {
            "000001": [{"metadata": {"tabkey": "tab2"}, "data": "结构变了"}],
            "000002": [{"metadata": {"tabkey": "tab2"}, "data": list(SZSE_SEAT_ROWS)}],
        }
    )

    payload = _lhb_adapter(http).fetch(SZSE_DAY, 5, True)
    stocks = _stock_by_symbol(payload)

    assert stocks["000001"]["seats_missing"] is True
    assert stocks["000001"]["amount_missing"] is True
    assert stocks["000002"]["seats_missing"] is False
    assert stocks["000002"]["amount_missing"] is False
    assert [item["symbol"] for item in payload["seat_warnings"]] == ["000001"]


def test_item_07_detail_request_failure_also_marks_seats_missing():
    """明细请求本身就失败（HTTP 500）时同样是「没取到席位」，不许当成「没有席位」。"""
    http = _SzseDetailHttp({"000001": 500, "000002": [{"metadata": {"tabkey": "tab2"}, "data": list(SZSE_SEAT_ROWS)}]})

    payload = _lhb_adapter(http).fetch(SZSE_DAY, 5, True)
    stocks = _stock_by_symbol(payload)

    assert stocks["000001"]["seats_missing"] is True
    assert [item["symbol"] for item in payload["seat_warnings"]] == ["000001"]


def test_item_07_empty_seat_block_is_parsed_not_missing():
    """口径锁：明细结构认得、只是这一块没有席位行时，不算「解析不出」。"""
    http = _SzseDetailHttp(
        {
            "000001": [{"metadata": {"tabkey": "tab2"}, "data": []}],
            "000002": [{"metadata": {"tabkey": "tab2"}, "data": list(SZSE_SEAT_ROWS)}],
        }
    )

    payload = _lhb_adapter(http).fetch(SZSE_DAY, 5, True)
    stocks = _stock_by_symbol(payload)

    assert stocks["000001"]["seats_missing"] is False
    assert payload["seat_warnings"] == []


def test_item_07_seats_not_requested_carry_no_missing_flag():
    """口径锁：不取席位的那一轮，行上没有席位记录属于预期，不是缺值。"""
    http = _SzseDetailHttp({})

    payload = _lhb_adapter(http).fetch(SZSE_DAY, 5, False)

    assert http.detail_requests == []
    assert all(row["seats_missing"] is False for row in payload["stocks"])
    assert payload["seat_warnings"] == []
