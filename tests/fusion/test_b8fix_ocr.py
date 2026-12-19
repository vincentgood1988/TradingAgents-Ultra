"""B8-FIX：OCR 意见逐条定性的回归用例。

每条用例对应一条 OCR 意见，命名带条目号；用例都钉在缺陷本身上：
缺陷存在时它们会红（断言的是修复后的行为，不是实现细节）。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import importlib

health_router = importlib.import_module("api.fusion.router")
from fusion.adapters import (
    FusionAdapter,
    FusionAdapterRegistry,
    FusionError,
    FusionErrorCode,
    SourceChain,
    build_chain,
    module_state,
    reset_state,
    run_chain,
)
from fusion.config import FusionConfig, get_config


@pytest.fixture(autouse=True)
def _clean_state():
    reset_state()
    yield
    reset_state()


def _config(module: str = "longhubang") -> FusionConfig:
    return FusionConfig({f"FUSION_ENABLE_{module.upper()}": "true"})


class _Stub(FusionAdapter):
    """可控桩：返回预置载荷或抛预置异常。"""

    def __init__(self, name: str, payload: Any = None, *, module: str = "longhubang", error=None) -> None:
        super().__init__(_config(module), backoff_base=0.0, max_retries=0)
        self.name = name
        self.module = module
        self.payload = payload
        self.error = error
        self.calls = 0

    def _fetch(self, *args, **kwargs):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.payload


class _Raising:
    """fetch 直接抛非 FusionError 的 provider（模拟 requests / json 的库异常）。"""

    def __init__(self, name: str, error: BaseException) -> None:
        self.name = name
        self.error = error
        self.calls = 0

    def fetch(self, *args, **kwargs):
        self.calls += 1
        raise self.error


class _Mapping:
    """最小注册表：只按名字查表，别的接口不提供。"""

    def __init__(self, mapping: Dict[str, Any]) -> None:
        self._mapping = mapping

    def get(self, name: str):
        return self._mapping.get(name)


# ---------------------------------------------------------------------------
# 条目 1：全链失败（primary_ok=False 且 fallback_in_use=False）也必须报降级
# ---------------------------------------------------------------------------

class _Healthy(FusionAdapter):
    def __init__(self, name: str, module: str) -> None:
        super().__init__(_config(module))
        self.name = name
        self.module = module

    def _fetch(self, *args, **kwargs):  # pragma: no cover - 健康检查不取数
        raise AssertionError("健康检查不允许取数")

    def health(self):
        payload = super().health()
        payload["enabled"] = True
        return payload


class _StubRegistry:
    def __init__(self, mapping) -> None:
        self._mapping = mapping

    def list_for_module(self, module):
        return list(self._mapping.get(module, []))

    def list_names(self):
        return sorted(name for adapters in self._mapping.values() for item in adapters for name in (item.name,))


def _health_body(monkeypatch):
    mapping = {
        module: [_Healthy(f"{module}_probe", module)] for module in get_config().module_states()
    }
    monkeypatch.setattr(health_router, "get_default_registry", lambda: _StubRegistry(mapping))
    app = FastAPI()
    app.include_router(health_router.router)
    return TestClient(app).get("/v1/fusion/health").json()


def test_item_01_full_chain_failure_is_reported_degraded(monkeypatch):
    """主源与降级源全失败时，运行态是 primary_ok=False / fallback_in_use=False。"""
    registry = FusionAdapterRegistry()
    registry.register(_Stub("lhb_exchange", error=FusionError(FusionErrorCode.TIMEOUT, "超时")))
    registry.register(_Stub("lhb_akshare", error=FusionError(FusionErrorCode.TIMEOUT, "超时")))
    with pytest.raises(FusionError):
        run_chain(
            registry,
            SourceChain(module="longhubang", primary="lhb_exchange", fallbacks=("lhb_akshare",)),
        )
    state = module_state("longhubang")
    assert state["primary_ok"] is False
    assert state["fallback_in_use"] is False

    body = _health_body(monkeypatch)
    assert body["modules"]["longhubang"]["primary_ok"] is False
    assert body["status"] == "degraded"


# ---------------------------------------------------------------------------
# 条目 0：两个 provider 的 HTTP GET + JSON 解析收成一处的公共实现
# ---------------------------------------------------------------------------

class _Response:
    def __init__(self, text: str = "{}", status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code


class _Http:
    """记录请求参数的假 HTTP 客户端。"""

    def __init__(self, response: _Response) -> None:
        self.response = response
        self.requests: List[Dict[str, Any]] = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.requests.append(
            {"url": url, "params": dict(params or {}), "headers": dict(headers or {}), "timeout": timeout}
        )
        return self.response


def test_item_00_both_providers_go_through_the_shared_http_client(monkeypatch):
    """两个 provider 的 GET 都走 ``fusion.adapters.http``：换掉底层就不该再有第二份实现。"""
    from fusion.adapters import http as fusion_http
    from fusion.longhubang import exchange
    from fusion.monitor import quotes

    seen: List[str] = []
    real_request = fusion_http.request

    def _spy(*args, **kwargs):
        seen.append(str(kwargs.get("provider") or ""))
        return real_request(*args, **kwargs)

    monkeypatch.setattr(fusion_http, "request", _spy)

    lhb_http = _Http(_Response('{"data": []}'))
    adapter = exchange.ExchangeLhbAdapter(http=lhb_http)
    adapter.max_retries = 0
    adapter._get_json(exchange.SZSE_LIST_URL, {"TABKEY": "tab1"}, exchange.SZSE_REFERER)

    quote_http = _Http(_Response("{}"))
    monitor = quotes.MonitorTencentAdapter(http=quote_http)
    monitor._get(quotes.MINUTE_URL, {"code": "sh600519"})

    assert seen == [exchange.NAME, quotes.NAME]
    assert lhb_http.requests[0]["headers"]["Referer"] == exchange.SZSE_REFERER
    assert quote_http.requests[0]["headers"]["Referer"] == quotes.QUOTE_REFERER


def test_item_00_shared_client_keeps_error_semantics(monkeypatch):
    """公共实现保持原语义：状态码 >= 400 与「非 JSON」都归一成上游错误。"""
    from fusion.adapters import http as fusion_http

    with pytest.raises(FusionError) as caught:
        fusion_http.get_json(_Http(_Response("busy", 503)), "https://x/y", provider="p")
    assert caught.value.code == "FUSION_UPSTREAM_ERROR"
    assert caught.value.message == "HTTP 503"

    with pytest.raises(FusionError) as caught:
        fusion_http.get_json(_Http(_Response("<html>")), "https://x/y", provider="p")
    assert caught.value.code == "FUSION_UPSTREAM_ERROR"
    assert caught.value.message == "响应不是 JSON"


# ---------------------------------------------------------------------------
# 条目 2：同一 provider 同时被配成主源与降级源时，描述里不许自相矛盾
# ---------------------------------------------------------------------------

def test_item_02_primary_is_not_listed_again_as_fallback():
    chain = SourceChain(
        module="longhubang",
        primary="lhb_exchange",
        fallbacks=("lhb_exchange", "lhb_akshare"),
    )
    described = chain.describe()
    assert described["fallbacks"] == ["lhb_akshare"]
    assert described["chain"] == ["lhb_exchange", "lhb_akshare"]
    assert described["roles"] == {"lhb_exchange": "primary", "lhb_akshare": "fallback"}


# ---------------------------------------------------------------------------
# 条目 3：显式留空的主源表示只跑降级链，不能被 get_str 的缺省值吞掉
# ---------------------------------------------------------------------------

def test_item_03_blank_primary_means_no_primary_source(monkeypatch):
    config = get_config()
    # B8-FIX2 条目 11：链读的是「显式覆盖值」（空串也是值），打桩点随之从 get 移到 override。
    monkeypatch.setattr(
        config,
        "override",
        lambda key: {
            "FUSION_MONITOR_PRIMARY": "",
            "FUSION_MONITOR_FALLBACKS": "tdx,cn_akshare",
        }.get(key),
    )
    chain = build_chain("monitor")
    assert chain.primary == ""
    assert chain.names() == ("tdx", "cn_akshare")
    assert chain.role_of("tdx") == "fallback"


def test_item_03_unset_primary_falls_back_to_factory_chain(monkeypatch):
    config = get_config()
    monkeypatch.setattr(config, "override", lambda key: {"FUSION_MONITOR_FALLBACKS": "tdx"}.get(key))
    assert build_chain("monitor").primary == "monitor_tencent"


# ---------------------------------------------------------------------------
# 条目 8：适配器抛非 FusionError 异常时，链要继续降级而不是当场掐断
# ---------------------------------------------------------------------------

def test_item_08_non_fusion_error_does_not_abort_the_chain():
    primary = _Raising("lhb_exchange", RuntimeError("connection reset by peer"))
    outcome = run_chain(
        _Mapping({"lhb_exchange": primary, "lhb_akshare": _Stub("lhb_akshare", {"source": "lhb_akshare"})}),
        SourceChain(module="longhubang", primary="lhb_exchange", fallbacks=("lhb_akshare",)),
    )
    assert outcome.provider_used == "lhb_akshare"
    assert outcome.degraded is True
    assert primary.calls == 1
    assert outcome.attempts[0]["code"] == "FUSION_UPSTREAM_ERROR"
    assert outcome.attempts[0]["message"] == "connection reset by peer"


def test_item_08_all_providers_raising_library_errors_records_failure():
    outcome_registry = _Mapping(
        {
            "lhb_exchange": _Raising("lhb_exchange", KeyError("data")),
            "lhb_akshare": _Raising("lhb_akshare", ValueError("bad json")),
        }
    )
    with pytest.raises(FusionError) as caught:
        run_chain(
            outcome_registry,
            SourceChain(module="longhubang", primary="lhb_exchange", fallbacks=("lhb_akshare",)),
        )
    assert caught.value.code == "FUSION_PROVIDER_UNAVAILABLE"
    assert [item["provider"] for item in caught.value.details["attempts"]] == [
        "lhb_exchange",
        "lhb_akshare",
    ]
    state = module_state("longhubang")
    assert state["primary_ok"] is False
    assert state["last_source"] == ""


# ---------------------------------------------------------------------------
# 条目 4：东财通道 stats() 与在途请求并发时不许踩到被裁剪的日志
# ---------------------------------------------------------------------------

def test_item_04_stats_survives_concurrent_trim_of_starts():
    from fusion.adapters.eastmoney import EastmoneyChannel

    class _TrimmedLog(list):
        """模拟在途请求把日志裁短：任何按下标取值都出界。"""

        def __getitem__(self, index):
            raise IndexError("list index out of range")

    ticks = iter([0.0, 1.0, 2.0, 3.0])
    channel = EastmoneyChannel(
        http=_Http(_Response("{}")),
        interval=0.0,
        jitter=0.0,
        sleep=lambda seconds: None,
        clock=lambda: next(ticks, 9.0),
    )
    for _ in range(3):
        channel.get("https://push2.eastmoney.com/api/qt/stock/get")

    channel.starts = _TrimmedLog([0.0, 1.0, 2.0])  # 真实并发下的裁剪结果
    stats = channel.stats()
    assert stats["samples"] == 2
    assert stats["calls"] == 3


def test_item_04_stats_does_not_block_on_in_flight_request():
    """读数不碰串行锁：在途请求把串行锁占着时，``stats()`` 照旧立即返回。"""
    import threading
    import time as _time

    from fusion.adapters.eastmoney import EastmoneyChannel

    channel = EastmoneyChannel(http=_Http(_Response("{}")), interval=0.0, jitter=0.0)
    holding = threading.Event()
    release = threading.Event()

    def _hold_lock():
        with channel._pace_lock:
            holding.set()
            release.wait(2.0)

    worker = threading.Thread(target=_hold_lock, daemon=True)
    worker.start()
    assert holding.wait(2.0)

    started = _time.monotonic()
    channel.stats()
    elapsed = _time.monotonic() - started
    release.set()
    worker.join(2.0)

    assert elapsed < 0.3


# ---------------------------------------------------------------------------
# 条目 5：逐笔结构不符（parse_ticks 返回 None）不许与「没有逐笔」混成一个 0
# ---------------------------------------------------------------------------

def _quote_http(minute_text: str, tick_text: str = "") -> _Http:
    class _Router:
        def __init__(self) -> None:
            self.calls: List[str] = []

        def get(self, url, params=None, headers=None, timeout=None):
            self.calls.append(url)
            if "data/index.php" in url:
                return _Response(tick_text)
            return _Response(minute_text)

    class _Client:
        def __init__(self) -> None:
            self.routes = _Router()

        def get(self, url, params=None, headers=None, timeout=None):
            return self.routes.get(url, params, headers, timeout)

    return _Client()


MINUTE_PAYLOAD = (
    '{"data":{"sh600519":{"data":{"data":["0930 1688.00 100 16880000","0931 1689.50 300 50685000"]}}}}'
)


def test_item_05_tick_shape_mismatch_is_logged_not_silently_zeroed(caplog):
    from fusion.monitor import quotes

    client = _quote_http(MINUTE_PAYLOAD, tick_text='detail=[0, "0/09:30/1688.00/1.0/300/506400"]')
    adapter = quotes.MonitorTencentAdapter(http=client)
    adapter.max_retries = 0

    with caplog.at_level("WARNING", logger=quotes.logger.name):
        summary = adapter._tick_summary("sh600519")

    # 结构不符按缺值处置：数值是 0，但带上缺值标记，与「今日零笔」分开。
    assert summary == {"count": 0, "buy_amount": 0.0, "sell_amount": 0.0, "missing": True}
    assert any("结构与预期不符" in record.getMessage() for record in caplog.records)


def test_item_05_empty_tick_page_is_not_a_structure_error(caplog):
    from fusion.monitor import quotes

    client = _quote_http(MINUTE_PAYLOAD, tick_text='detail=[0, ""]')
    adapter = quotes.MonitorTencentAdapter(http=client)
    adapter.max_retries = 0

    with caplog.at_level("WARNING", logger=quotes.logger.name):
        summary = adapter._tick_summary("sh600519")

    # 空页是「今天真的一笔都没有」，不是缺值：标记必须是 False。
    assert summary == {"count": 0, "buy_amount": 0.0, "sell_amount": 0.0, "missing": False}
    assert not [r for r in caplog.records if "结构与预期不符" in r.getMessage()]


# ---------------------------------------------------------------------------
# 条目 10：腾讯代码的交易所前缀按整段判，不按首位一刀切
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "symbol,expected",
    [
        ("920000", "bj920000"),
        ("900901", "sh900901"),
        ("510300", "sh510300"),
        ("600519", "sh600519"),
        ("000001", "sz000001"),
        ("300750", "sz300750"),
        ("200011", "sz200011"),
        ("159915", "sz159915"),
        ("430047", "bj430047"),
        ("830799", "bj830799"),
        ("600519.SH", "sh600519"),
        ("sh600519", "sh600519"),
        ("700001", ""),
        ("", ""),
    ],
)
def test_item_10_tencent_code_uses_the_segment_table(symbol, expected):
    from fusion.monitor.quotes import tencent_code

    assert tencent_code(symbol) == expected


# ---------------------------------------------------------------------------
# 条目 6 / 9：整轮取不到行情时清空上一轮的来源，并把失败事实写进运行态
# ---------------------------------------------------------------------------

class _EmptyFallback:
    def __init__(self) -> None:
        self.calls = 0

    def fetch(self, symbols):
        self.calls += 1
        return {}


class _HitFallback:
    def __init__(self, source: str = "tdx") -> None:
        self.source = source
        self.calls = 0

    def fetch(self, symbols):
        self.calls += 1
        return {"600519": {"price": 1688.0, "source": self.source}}


def _chained(primary_ok: bool = False) -> Any:
    from fusion.monitor.tick import ChainedQuoteSource

    registry = FusionAdapterRegistry()
    if primary_ok:
        registry.register(_Stub("monitor_tencent", {"600519": {"price": 1688.0, "source": "monitor_tencent"}}, module="monitor"))
    else:
        registry.register(
            _Stub("monitor_tencent", error=FusionError(FusionErrorCode.TIMEOUT, "超时"), module="monitor")
        )
    adapter = registry.get("monitor_tencent")
    adapter.max_retries = 0
    return ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="monitor_tencent", fallbacks=("tdx",)),
        registry=registry,
        fallback=_EmptyFallback(),
    )


def test_item_06_failed_tick_does_not_carry_the_previous_source():
    source = _chained()
    source._fallback = _HitFallback("tdx")
    assert source.fetch(["600519"]) == {"600519": {"price": 1688.0, "source": "tdx"}}
    assert source.last_source == "tdx"
    assert source.last_degraded is True

    source._fallback = _EmptyFallback()
    assert source.fetch(["600519"]) == {}
    assert source.last_source == ""
    assert source.last_degraded is False


def test_item_09_failed_tick_records_the_failure_in_runtime_state():
    """主源为空、只跑降级段时，整轮失败没有任何地方写运行态（run_chain 根本没被调用）。

    成功那一档不记降级：链上没有主源就是配置里的唯一来源，没有任何东西在兜底。
    """
    from fusion.monitor.tick import ChainedQuoteSource

    source = ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="", fallbacks=("tdx",)),
        registry=FusionAdapterRegistry(),
        fallback=_HitFallback("tdx"),
    )
    source.fetch(["600519"])
    state = module_state("monitor")
    assert state["fallback_in_use"] is False and state["last_source"] == "tdx"

    source._fallback = _EmptyFallback()
    assert source.fetch(["600519"]) == {}
    state = module_state("monitor")
    # 同上：没有主源的链全轮失败记「不适用」，不记「主源失手」。
    assert state["primary_ok"] is None
    assert state["fallback_in_use"] is False
    assert state["last_source"] == ""


# ---------------------------------------------------------------------------
# 条目 11：降级段按链上的降级顺序取，配置改了就该真生效
# ---------------------------------------------------------------------------

def test_item_11_fallback_uses_configured_chain_order(monkeypatch):
    from fusion.monitor import tick

    class _Providers:
        def __init__(self, available) -> None:
            self.available = available
            self.asked: List[str] = []

        def get(self, name):
            self.asked.append(name)
            return self.available.get(name)

    class _Provider:
        def __init__(self, source: str) -> None:
            self.source = source

        def get_realtime_quotes(self, codes):
            return json.dumps({code: {"price": 1.0, "source": self.source} for code in codes})

    providers = _Providers({"cn_akshare": _Provider("cn_akshare"), "tdx": _Provider("tdx")})
    monkeypatch.setattr(
        "tradingagents.dataflows.providers.build_default_registry", lambda: providers
    )

    source = tick.ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="monitor_tencent", fallbacks=("cn_akshare",)),
        registry=FusionAdapterRegistry(),
    )
    merged = source.fetch(["600519"])

    assert providers.asked == ["cn_akshare"]
    assert merged["600519"]["source"] == "cn_akshare"
    assert source.last_source == "cn_akshare"


# ---------------------------------------------------------------------------
# 条目 13：中债收益率按月取最后交易日时，日期按数值比而不是字符串比
# ---------------------------------------------------------------------------

def _chinabond_html(records) -> str:
    from fusion.macro.official_api import CHINABOND_HEADER

    head = "".join(f"<th>{cell}</th>" for cell in CHINABOND_HEADER)
    body = []
    for date, value in records:
        cells = ["中债国债收益率曲线", date, "1.1", "1.2", "1.3", "1.4", "1.5", "1.6", value, "2.0"]
        body.append("<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>")
    return "<table><tr><th>other</th></tr></table><table><tr><td>x</td></tr></table><table><tr>" + head + "</tr>" + "".join(body) + "</table>"


def test_item_13_last_trading_day_of_month_is_compared_as_date():
    from fusion.macro.official_api import parse_yield_table

    html = _chinabond_html([("2026-9-9", "1.70"), ("2026-9-10", "1.75")])
    rows = parse_yield_table(html)

    assert rows == [{"period_code": "202609", "value": 1.75}]


# ---------------------------------------------------------------------------
# 条目 14：单月数字的口径按来源分流（数值单元格是尾零丢失，文本是字面月份）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw,expected",
    [
        (2026.1, "202610"),
        (2026.01, "202601"),
        ("2026.1", "202601"),
        ("2026.10", "202610"),
        ("2026-9-9", "202609"),
        ("2026-09-20", "202609"),
        ("202609", "202609"),
        ("2026.5", "202605"),
        (2026.5, ""),
        ("", ""),
        (None, ""),
    ],
)
def test_item_14_period_code_reads_single_digit_month_by_source(raw, expected):
    from fusion.macro.official_api import period_code_of

    assert period_code_of(raw) == expected


# ---------------------------------------------------------------------------
# 条目 15：正文解码不静默丢字节，也不把 bytes 的 repr 当正文
# ---------------------------------------------------------------------------

class _TextResponse:
    def __init__(self, content=None, *, text: str = "", encoding=None, apparent=None) -> None:
        if content is not None:
            self.content = content
        self.text = text
        self.encoding = encoding
        self.apparent_encoding = apparent


def test_item_15_unknown_encoding_falls_back_to_real_text_not_bytes_repr():
    from fusion.macro.official_api import _text

    body = "社会融资规模".encode("utf-8")
    assert _text(_TextResponse(body, encoding="x-not-a-codec")) == "社会融资规模"


def test_item_15_str_content_is_used_as_is():
    from fusion.macro.official_api import _text

    assert _text(_TextResponse("<html>社会融资规模</html>")) == "<html>社会融资规模</html>"


def test_item_15_undecodable_bytes_are_not_silently_dropped():
    from fusion.macro.official_api import _text

    body = b"\xff\xfeabc"
    decoded = _text(_TextResponse(body))
    assert "abc" in decoded
    assert "\ufffd" in decoded  # 替换字符：告诉调用方这里有解不出来的字节


# ---------------------------------------------------------------------------
# 条目 16：href 拼接按 URL 规则，协议相对地址与绝对地址都不能拼歪
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "href,expected",
    [
        ("//www.pbc.gov.cn/attachment/x.xls", "https://www.pbc.gov.cn/attachment/x.xls"),
        ("/diaochatongjisi/116219/x.html", "https://www.pbc.gov.cn/diaochatongjisi/116219/x.html"),
        ("116219/x.html", "https://www.pbc.gov.cn/116219/x.html"),
        ("https://www.pbc.gov.cn/a.xls", "https://www.pbc.gov.cn/a.xls"),
    ],
)
def test_item_16_href_is_joined_by_url_rules(href, expected):
    from fusion.macro.official_api import _absolute

    assert _absolute("https://www.pbc.gov.cn", href) == expected


# ---------------------------------------------------------------------------
# 条目 17：社融表数据行的列数也要像中债那样校验，短行不许当数据吞下
# ---------------------------------------------------------------------------

def _pbc_frame():
    from fusion.macro.official_api import PBC_COLUMNS

    head = ["月份"] + [""] * (len(PBC_COLUMNS) - 1)
    full = ["2026.09", 31300] + [0] * (len(PBC_COLUMNS) - 2)
    short = ["2026.10", 15000]
    return [head, full, short]


def test_item_17_short_data_row_is_a_structural_error_not_data():
    from fusion.macro.official_api import parse_social_financing

    with pytest.raises(ValueError) as caught:
        parse_social_financing(_pbc_frame())
    assert "列数不足" in str(caught.value)


def test_item_17_wide_rows_still_parse():
    from fusion.macro.official_api import PBC_COLUMNS, parse_social_financing

    head = ["月份"] + [""] * (len(PBC_COLUMNS) - 1)
    wide = ["2026.09", 31300] + [0] * (len(PBC_COLUMNS) - 1)  # 尾部多一列空值
    assert parse_social_financing([head, wide]) == [{"period_code": "202609", "value": 31300.0}]


# ---------------------------------------------------------------------------
# 条目 21：中债 10Y 的无参取数窗口要覆盖整条月度序列
# ---------------------------------------------------------------------------

def test_item_21_bond_yield_default_window_covers_monthly_history():
    from datetime import date

    from fusion.macro.official_api import BOND_YIELD_HISTORY_DAYS, fetch_bond_yield

    class _Client:
        def __init__(self) -> None:
            self.params = None

        def get(self, url, params=None, timeout=None):
            self.params = dict(params or {})
            return _TextResponse("<html></html>", text="<html></html>")

    client = _Client()
    with pytest.raises(ValueError):
        fetch_bond_yield(http=client)  # 空页面解析失败无所谓，这里只看请求区间

    start = date.fromisoformat(client.params["startDate"])
    end = date.fromisoformat(client.params["endDate"])
    assert (end - start).days == BOND_YIELD_HISTORY_DAYS
    assert (end - start).days >= 365 * 2


# ---------------------------------------------------------------------------
# 条目 12：主源适配器要能收下注入的串行限流通道，并把它交给 LPR 那条腿
# ---------------------------------------------------------------------------

def test_item_12_official_adapter_forwards_injected_channel(monkeypatch):
    from fusion.macro import official_api

    seen: Dict[str, Any] = {}
    row = {"series_code": "lpr_1y", "value": 3.0}

    def _fake_fetch_all(*args, **kwargs):
        seen.update(kwargs)
        return {"source": "macro_official", "series": [row], "errors": [], "missing": []}

    monkeypatch.setattr(official_api, "fetch_all", _fake_fetch_all)
    channel = object()
    adapter = official_api.MacroOfficialAdapter(channel=channel)
    adapter.max_retries = 0

    assert adapter._fetch()["series"] == [row]
    assert seen["channel"] is channel


def test_item_12_lpr_leg_uses_the_injected_channel(monkeypatch):
    from fusion.macro import official_api

    calls: List[Any] = []

    def _fake_fetch_lpr(*, channel=None):
        calls.append(channel)
        return [{"series_code": "lpr_1y", "value": 3.0}]

    monkeypatch.setattr(official_api, "fetch_lpr", _fake_fetch_lpr)
    channel = object()
    result = official_api.fetch_all(
        series_list=[official_api.SERIES_MAP["lpr_1y"]], live=True, channel=channel
    )

    assert calls == [channel]
    assert result["series"][0]["series_code"] == "lpr_1y"


# ---------------------------------------------------------------------------
# 条目 20：顶层 errors 与成功路径同口径（序列级条数），逐 provider 的条数留在 attempts
# ---------------------------------------------------------------------------

CPI_ROW = {
    "series_code": "cpi_yoy",
    "nbs_code": "cpi_yoy",
    "name": "CPI 当月同比",
    "dataset": "cpi_ppi",
    "indicator": "cpi",
    "period_code": "202609",
    "period": "2026年9月",
    "value": 0.4,
    "unit": "%",
    "transform": "none",
}


def _run_official(mysql_scratch, payload):
    """主源成功路径的跑法：只喂一段注入的取数结果，不碰真实接口。"""
    from fusion.macro import scheduler as macro_scheduler

    engine = mysql_scratch("b8fix-official")
    return macro_scheduler.run_daily(
        live=True, official_fetcher=lambda: payload, engine=engine
    )


def test_item_20_empty_branch_counts_series_errors_not_provider_totals(mysql_scratch):

    from fusion.macro import scheduler as macro_scheduler

    engine = mysql_scratch("b8fix-errors")
    result = macro_scheduler.run_daily(
        live=True,
        ak_fetcher=lambda: {
            "series": [],
            "errors": [{"series": "a"}, {"series": "b"}],
            "missing": [],
            "source": "akshare",
        },
        nbs_fetcher=lambda: {
            "series": [],
            "errors": [{"series": "c"}],
            "missing": [],
            "source": "nbs",
        },
        engine=engine,
    )

    assert result["status"] == "empty"
    # 与成功路径同口径：数的是「序列级失败条数」，不是「挂了几条腿」；跨腿累加 = 2 + 1。
    assert result["errors"] == 3
    # 逐 provider 的条数仍在：按数据集记之后同一级有多条，取该级第一条。
    by_provider: Dict[str, int] = {}
    for item in result["attempts"]:
        by_provider.setdefault(item["provider"], item["errors"])
    assert by_provider["nbs"] == 1 and by_provider["akshare"] == 2


def test_item_20_success_branch_keeps_series_error_count(mysql_scratch):
    result = _run_official(
        mysql_scratch,
        {"source": "macro_official", "series": [CPI_ROW], "errors": [{"series": "ppi_yoy"}]},
    )
    assert result["status"] == "success"
    assert result["errors"] == 1


# ---------------------------------------------------------------------------
# 条目 18：深交所拿不到席位明细的标的要标缺值，且不许因此被挤出榜单
# ---------------------------------------------------------------------------

SZSE_LIST_PAYLOAD = [
    {
        "metadata": {"tabkey": "tab1"},
        "data": [
            {
                "zqdm": "000001",
                "zqjc": "平安银行",
                "dqrq": "2025-06-10",
                "plyy": "日换手率达到37.30%",
                "cjje": "1.23",
                "bz": "ZBDM=0101",
            },
            {
                "zqdm": "300750",
                "zqjc": "宁德时代",
                "dqrq": "2025-06-10",
                "plyy": "日涨幅偏离值达7%",
                "cjje": "9.87",
                "bz": "ZBDM=0102",
            },
        ],
    }
]

SZSE_DETAIL_OK = [
    {
        "metadata": {"tabkey": "tab2"},
        "data": [
            {"zsmc": "机构专用", "mmlb": "买", "mrje": "38,846,886", "mcje": "0"},
            {"zsmc": "某游资", "mmlb": "卖", "mrje": "0", "mcje": "1,000,000"},
        ],
    }
]


class _SzseClient:
    """深交所假客户端：榜单一次成功，明细按 ZQDM 决定成功或失败。"""

    def __init__(self, fail_symbol: str = "300750") -> None:
        self.fail_symbol = fail_symbol
        self.calls: List[Dict[str, Any]] = []

    def get(self, url, params=None, headers=None, timeout=None):
        params = dict(params or {})
        self.calls.append(params)
        if params.get("CATALOGID") == "1842_detal":
            if params.get("ZQDM") == self.fail_symbol:
                return _Response("busy", 503)
            return _Response(json.dumps(SZSE_DETAIL_OK))
        return _Response(json.dumps(SZSE_LIST_PAYLOAD))


def _szse_adapter(client) -> Any:
    from fusion.longhubang.exchange import ExchangeLhbAdapter

    adapter = ExchangeLhbAdapter(http=client, interval_sec=0.0)
    adapter.max_retries = 0
    return adapter


def test_item_18_rows_without_seats_are_marked_missing_not_zero():
    from fusion.longhubang.exchange import _szse_rows

    rows = _szse_rows(SZSE_LIST_PAYLOAD)
    assert [row["amount_missing"] for row in rows] == [True, True]
    assert [row["net_amt"] for row in rows] == [0.0, 0.0]


def test_item_18_seat_backfill_clears_the_missing_flag():
    adapter = _szse_adapter(_SzseClient(fail_symbol="none"))
    payload = adapter.fetch("2025-06-10", top_n=2, include_seats=True)
    by_symbol = {row["symbol"]: row for row in payload["stocks"]}
    assert by_symbol["000001"]["amount_missing"] is False
    assert by_symbol["000001"]["net_amt"] == 38846886.0 - 1000000.0


def test_item_18_board_keeps_rows_whose_detail_failed():
    adapter = _szse_adapter(_SzseClient(fail_symbol="300750"))
    payload = adapter.fetch("2025-06-10", top_n=2, include_seats=True)

    symbols = [row["symbol"] for row in payload["stocks"]]
    assert symbols == ["000001", "300750"]  # 缺明细的标的仍在榜单里
    missing = [row for row in payload["stocks"] if row["symbol"] == "300750"][0]
    assert missing["amount_missing"] is True


def test_item_18_sort_key_orders_by_turnover_within_the_missing_group():
    from fusion.longhubang.exchange import lhb_sort_key

    known = {"net_amt": 1.0}
    missing_small = {"amount_missing": True, "net_amt": 0.0, "turnover_amount": 1.0}
    missing_big = {"amount_missing": True, "net_amt": 0.0, "turnover_amount": 9.9e8}

    ordered = sorted([missing_small, missing_big, known], key=lhb_sort_key)
    assert ordered == [known, missing_big, missing_small]


# ---------------------------------------------------------------------------
# 条目 19：沪市榜单行的偏离度做容错转换，非法浮点串不许整份文本解析失败
# ---------------------------------------------------------------------------

SSE_TEXT = [
    "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
    "(1) 600569 安阳钢铁 ..% 113800476 20849.10",
    "证券代码: 600569 证券简称: 安阳钢铁",
    "买入营业部名称",
    "(1) 某证券营业部          1234.00",
    "卖出营业部名称",
    "(1) 另一证券营业部          567.00",
]


def test_item_19_invalid_deviation_text_does_not_fail_the_whole_market():
    from fusion.longhubang.exchange import parse_sse_file

    blocks = parse_sse_file(SSE_TEXT)

    assert len(blocks) == 1
    assert blocks[0]["symbol"] == "600569"
    assert blocks[0]["deviation_pct"] is None  # 读不出就是缺值，不拿 0 顶替
    assert blocks[0]["turnover_amount"] == 208491000.0


# ---------------------------------------------------------------------------
# 条目 22：显式配置的 FUSION_LONGHUBANG_CHAIN 是整条链，第一条即主源
# ---------------------------------------------------------------------------

def test_item_22_explicit_legacy_chain_defines_the_whole_chain(monkeypatch):
    from fusion.config import get_config
    from fusion.longhubang.fetch import load_source_chain

    config = get_config()
    real = config.get_str
    monkeypatch.setattr(
        config,
        "get_str",
        lambda key, default="": "lhb_akshare,lhb_tushare"
        if key == "FUSION_LONGHUBANG_CHAIN"
        else real(key, default),
    )
    chain = load_source_chain()

    assert chain.primary == "lhb_akshare"
    assert chain.fallbacks == ("lhb_tushare",)
    assert "lhb_exchange" not in chain.names()


def test_item_22_default_chain_keeps_the_exchange_primary(monkeypatch):
    from fusion.config import get_config
    from fusion.longhubang.fetch import load_source_chain

    config = get_config()
    real = config.get_str
    monkeypatch.setattr(
        config,
        "get_str",
        lambda key, default="": "" if key == "FUSION_LONGHUBANG_CHAIN" else real(key, default),
    )
    chain = load_source_chain()

    assert chain.primary == "lhb_exchange"
    assert chain.names()[0] == "lhb_exchange"


# ---------------------------------------------------------------------------
# 条目 23：央视网标题只解一次实体，双重转义的标题不许被当成非法标题丢掉
# ---------------------------------------------------------------------------

def test_item_23_doubly_escaped_title_survives_single_unescape():
    from fusion.news.collector import parse_cctv_list

    html_text = (
        '<ul><li><a href="//tv.cctv.com/VIDE2026a.shtml" '
        'title="新闻联播：经济数据 &amp;lt; 预期 &amp;amp; 政策加码">x</a></li></ul>'
    )
    items = parse_cctv_list(html_text, limit=5)

    assert len(items) == 1
    assert items[0]["title"] == "新闻联播：经济数据 &lt; 预期 &amp; 政策加码"
    assert items[0]["url"] == "https://tv.cctv.com/VIDE2026a.shtml"
