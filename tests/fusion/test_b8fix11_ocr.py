"""OCR 复验意见的逐条钉住用例：每条以意见里的稳定事实为准，退回修前代码必须红。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from fusion.adapters import FusionError, FusionErrorCode

# ---------------------------------------------------------------------------
# 条目 2：``get_json`` 的解码口径必须与 ``response_text`` 同一份
# ---------------------------------------------------------------------------

class _GbkResponse:
    """没有 charset 的 GBK 响应：``text`` 是 ``requests`` 猜成 ISO-8859-1 之后的乱码。"""

    status_code = 200

    def __init__(self, body: bytes, encoding: str = "ISO-8859-1") -> None:
        self.content = body
        self.encoding = encoding
        #: ``requests`` 对无 charset 的正文会给一个探测结果，``response_text`` 优先读它。
        self.apparent_encoding = "GB18030"
        self.text = body.decode(encoding)

    @property
    def charset(self) -> str:
        return self.encoding


class _OneResponseHttp:
    def __init__(self, response: Any) -> None:
        self.response = response

    def get(self, url, params=None, headers=None, timeout=None, **_kwargs):
        return self.response


def test_item_02_get_json_does_not_return_mojibake_values():
    """中文 JSON 走 ``response.text`` 会解成乱码：解析成功、读数全错，比报错更难发现。"""
    from fusion.adapters import http as fusion_http

    payload = {"data": {"name": "沪深交易所龙虎榜", "count": 2}}
    response = _GbkResponse(json.dumps(payload, ensure_ascii=False).encode("gb18030"))
    http = _OneResponseHttp(response)

    assert json.loads(fusion_http.text_of(response)) != payload
    assert fusion_http.get_json(http, "https://data.eastmoney.com/x") == payload


def test_item_02_get_json_does_not_turn_a_valid_body_into_an_upstream_error():
    """GBK 尾字节撞上 0x5C 时乱码里会多一个反斜杠，正文本是合法 JSON 却报「响应不是 JSON」。"""
    from fusion.adapters import http as fusion_http

    body = json.dumps({"seat": "乗"}, ensure_ascii=False).encode("gb18030")
    assert b"\\" in body, "构造前提：这个字在 GBK 里的尾字节就是反斜杠"
    response = _GbkResponse(body)
    http = _OneResponseHttp(response)

    with pytest.raises(ValueError):
        json.loads(fusion_http.text_of(response))

    assert fusion_http.get_json(http, "https://data.eastmoney.com/x") == {"seat": "乗"}


# ---------------------------------------------------------------------------
# 条目 5：注入了取数函数，市场情绪这条链一次都不许再问真实行情源
# ---------------------------------------------------------------------------

BARS = [
    {"date": "2026-09-01", "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0},
    {"date": "2026-09-02", "open": 10.0, "high": 12.0, "low": 9.0, "close": 11.0},
    {"date": "2026-09-03", "open": 11.0, "high": 13.0, "low": 10.0, "close": 12.0},
]

INDEX_SNAPSHOT = {
    "index_code": "000001",
    "index_name": "上证指数",
    "index_value": 3200.5,
    "index_pct": 0.88,
    "up_count": 3000,
    "down_count": 2000,
    "flat_count": 100,
    "total_count": 5100,
    "distribution": {"up_gt_5": 120, "up_2_to_5": 300, "flat": 100, "down_2_to_5": 200, "down_gt_5": 80},
}


class _BarLoader:
    """日线替身：记下被问到的标的与周期，回固定三根日线。"""

    def __init__(self) -> None:
        self.calls: List[Any] = []

    def __call__(self, symbol, period):
        self.calls.append((symbol, period))
        return [dict(row) for row in BARS]


class _IndexLoader:
    """指数快照替身：记下被问到的标的，回固定快照。"""

    def __init__(self) -> None:
        self.calls: List[Any] = []

    def __call__(self, symbol):
        self.calls.append(symbol)
        return dict(INDEX_SNAPSHOT)


@pytest.fixture
def market_live_on():
    """市场情绪实采两个开关都打开：不开时 ``snapshot()`` 只回占位，验不到实采那一段。"""
    from fusion.config import registry, reload_config

    reload_config()
    try:
        registry.save_overrides({"FUSION_MARKET_LIVE": "true", "FUSION_ENABLE_NEWSFLOW": "true"})
        reload_config()
        yield
    finally:
        registry.clear_overrides()
        reload_config()


def _refuse_real_quote_source(monkeypatch):
    """真实取数函数一律改成「被调用即报错」：这条链上出网一次就红。"""
    from fusion.news import sentiment as news_sentiment

    def _no_live_bars(symbol, period):
        raise AssertionError(f"注入替身之后仍去问了真实日线源：{symbol}")

    def _no_live_index(symbol):
        raise AssertionError(f"注入替身之后仍去问了真实指数源：{symbol}")

    monkeypatch.setattr(news_sentiment, "load_bars", _no_live_bars)
    monkeypatch.setattr(news_sentiment, "load_index_snapshot", _no_live_index)


def test_item_05_injected_bar_loader_covers_the_arbr_half_of_the_snapshot(monkeypatch, market_live_on):
    """只透传 ``index_loader`` 时 ``snapshot()`` 的 ARBR 段仍走真实 ``load_bars``。"""
    from api.fusion import news_flow

    _refuse_real_quote_source(monkeypatch)
    bars = _BarLoader()
    index = _IndexLoader()

    payload = news_flow.NewsFlowService(index_loader=index, bar_loader=bars).market_sentiment(demo=False)

    assert bars.calls == [("510300", 26)], "注入的日线替身没被用上"
    assert index.calls == ["000001"]
    assert payload["status"] == "ok"
    assert payload["arbr"]["status"] == "ok", payload["arbr"]
    assert payload["ar"] is not None and payload["br"] is not None


def test_item_05_partially_injected_loaders_are_both_forwarded(monkeypatch, market_live_on):
    """两个取数函数各自独立生效：只注入其中一个，另一个仍回落到默认口径。"""
    from api.fusion import news_flow
    from fusion.news import sentiment as news_sentiment

    asked: List[str] = []

    def _real_bars(symbol, period):
        asked.append("bars")
        return [dict(row) for row in BARS]

    monkeypatch.setattr(news_sentiment, "load_bars", _real_bars)
    index = _IndexLoader()

    payload = news_flow.NewsFlowService(index_loader=index).market_sentiment(demo=False)

    assert asked == ["bars"], "没注入日线时不传就是默认口径，这里不许被替换"
    assert index.calls == ["000001"]
    assert payload["arbr"]["status"] == "ok"


# ---------------------------------------------------------------------------
# 条目 6：主源只覆盖半个市场时，运行态记「主源残缺」而不是「降级在跑」
# ---------------------------------------------------------------------------

class _FetchOnlyProvider:
    """只实现链契约里的 ``fetch``：返回载荷或抛预置异常。"""

    def __init__(self, name: str, payload: Any = None, exc: Any = None) -> None:
        self.name = name
        self.payload = payload
        self.exc = exc

    def fetch(self, *args: Any, **kwargs: Any) -> Any:
        if self.exc is not None:
            raise self.exc
        return self.payload


class _DictRegistry:
    def __init__(self, providers: Dict[str, Any]) -> None:
        self._providers = providers

    def get(self, name: str) -> Any:
        return self._providers.get(name)


def _lhb_service(monkeypatch, providers: Dict[str, Any], chain: str):
    from fusion.longhubang import fetch as lhb_fetch

    monkeypatch.setattr(lhb_fetch, "is_trade_day", lambda day: True)
    return lhb_fetch.LonghubangService(registry=_DictRegistry(providers), chain=chain)


def _half_board_payload() -> Dict[str, Any]:
    return {
        "source": "lhb_exchange",
        "stocks": [{"symbol": "000001", "name": "平安银行", "trade_date": "2025-06-10"}],
        "records": [],
        "degraded": True,
        "missing_markets": ["sse"],
    }


def test_item_06_partial_market_primary_is_not_recorded_as_a_running_fallback(monkeypatch):
    """主源供上了数据、降级段一条都没跑：运行态不许写成「降级在跑」。"""
    from fusion.adapters import module_state

    service = _lhb_service(
        monkeypatch, {"lhb_exchange": _FetchOnlyProvider("lhb_exchange", _half_board_payload())}, "lhb_exchange"
    )

    body = service.fetch("2025-06-10", top_n=5, include_seats=False, persist=False)

    assert body["degraded"] is True and body["missing_markets"] == ["sse"]
    state = module_state("longhubang")
    assert state["primary_ok"] is False
    assert state["fallback_in_use"] is False, "没有任何降级源在供数"
    assert state["last_provider"] == "lhb_exchange"
    assert state["last_role"] == "primary"


def test_item_06_real_fallback_keeping_the_board_is_still_recorded_as_a_running_fallback(monkeypatch):
    """口径锁：主源失败、降级源真的供了数时，``fallback_in_use`` 仍为真。"""
    from fusion.adapters import module_state

    service = _lhb_service(
        monkeypatch,
        {
            "lhb_exchange": _FetchOnlyProvider(
                "lhb_exchange", exc=FusionError(FusionErrorCode.UPSTREAM_ERROR, "交易所接口 502")
            ),
            "lhb_akshare": _FetchOnlyProvider(
                "lhb_akshare",
                {"source": "lhb_akshare", "stocks": [{"symbol": "000001", "name": "平安银行"}], "records": []},
            ),
        },
        "lhb_exchange,lhb_akshare",
    )

    body = service.fetch("2025-06-10", top_n=5, include_seats=False, persist=False)

    assert body["source_used"] == "lhb_akshare"
    state = module_state("longhubang")
    assert state["primary_ok"] is False and state["fallback_in_use"] is True
    assert state["last_provider"] == "lhb_akshare"


# ---------------------------------------------------------------------------
# 条目 4：主源整轮取空时，异常明细里点名的缺口要一路带到缺值清单
# ---------------------------------------------------------------------------

class _RaisingProvider:
    """主源替身：整轮取空，缺口照 ``quotes.py`` 的形状写在异常的 ``details`` 里。"""

    def __init__(self, details: Dict[str, Any]) -> None:
        self.details = details
        self.calls = 0

    def fetch(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        raise FusionError(
            FusionErrorCode.UPSTREAM_ERROR,
            f"腾讯分钟线一只都没取到（{len(self.details.get('missing') or [])} 只失败）",
            provider="monitor_tencent",
            details=self.details,
        )


class _PartialFallbackSource:
    """降级段替身：只补到一只，其余照旧缺着。"""

    def __init__(self, quotes: Dict[str, Any]) -> None:
        self._quotes = quotes
        self.calls = 0

    def fetch(self, symbols):
        self.calls += 1
        return dict(self._quotes)


def _chained_source(primary: Any, fallback: Any):
    from fusion.adapters import SourceChain
    from fusion.monitor.tick import ChainedQuoteSource

    return ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="monitor_tencent", fallbacks=("tdx",)),
        registry=_DictRegistry({"monitor_tencent": primary}),
        fallback=fallback,
    )


def test_item_04_symbols_named_by_a_failed_primary_survive_the_fallback(monkeypatch):
    """主源点名缺 3 只、降级段只补到 1 只：剩下 2 只不能因为走了降级段就消失。"""
    primary = _RaisingProvider(
        {"missing": ["sh600519", "sz000001"], "unreadable": ["700001"], "not_a_code": []}
    )
    fallback = _PartialFallbackSource({"600519": {"price": 1688.0, "source": "tdx"}})
    source = _chained_source(primary, fallback)

    quotes = source.fetch(["600519", "000001", "700001"])

    assert quotes == {"600519": {"price": 1688.0, "source": "tdx"}}
    assert source.last_degraded is True
    # 缺口键与成功路径同一套口径（六位代码），不是主源那份带前缀的请求代码。
    assert source.last_missing == ["000001", "700001"], "主源点名缺的标的被降级段的结果顶掉了"


def test_item_04_fallback_that_covers_every_named_symbol_leaves_no_missing(monkeypatch):
    """口径锁：降级段把点名的都补上了，缺值清单就空着，不拿「曾经缺过」当成还在缺。"""
    primary = _RaisingProvider({"missing": ["sh600519"], "unreadable": []})
    fallback = _PartialFallbackSource({"600519": {"price": 1688.0, "source": "tdx"}})
    source = _chained_source(primary, fallback)

    assert source.fetch(["600519"]) == {"600519": {"price": 1688.0, "source": "tdx"}}
    assert source.last_missing == []


# ---------------------------------------------------------------------------
# 条目 7：金额读成 NaN / ±inf 不是读数，不许流进净额、合计与排序键
# ---------------------------------------------------------------------------

def test_item_07_non_finite_amounts_are_not_read_as_numbers():
    """``float("nan")`` / ``float("inf")`` 也「能读成数」，读成数就当成了真相。"""
    import math

    from fusion.longhubang import exchange as lhb_exchange

    for text in ("nan", "NaN", "inf", "-inf", "Infinity", "1e999"):
        assert lhb_exchange._amount(text) == 0.0, text
        assert lhb_exchange._known_amount(text) is None, text
        assert lhb_exchange._number(text) is None, text

    assert math.isfinite(lhb_exchange._amount("38,846,886"))
    assert lhb_exchange._amount("38,846,886") == 38846886.0


def test_item_07_non_finite_seat_amounts_do_not_poison_the_stock_total():
    """席位合计与净额都要是有限数：NaN 进得去，排序与落库就都读同一个坏值。"""
    import math

    from fusion.longhubang import exchange as lhb_exchange

    records = [
        {"symbol": "600569", "seat": "甲营业部", "buy_amt": float("nan"), "sell_amt": float("inf")},
        {"symbol": "600569", "seat": "乙营业部", "buy_amt": "1,000", "sell_amt": "400"},
    ]
    stocks = [{"symbol": "600569", "name": "安阳钢铁", "amount_missing": True}]

    picked, rows = lhb_exchange._renumber(stocks, records, "2025-06-10")

    entry = picked[0]
    assert entry["buy_amt"] == 1000.0 and entry["sell_amt"] == 400.0
    assert entry["net_amt"] == 600.0
    assert entry["amount_missing"] is False
    assert all(math.isfinite(rows[index]["buy_amt"]) for index in range(len(rows)))
    assert math.isfinite(lhb_exchange.lhb_sort_key(entry)[1])


def test_item_07_a_row_with_only_non_finite_amounts_stays_a_missing_value():
    """口径锁：整行只有一个坏值时不把金额当成已知，按缺值排出榜单。"""
    from fusion.longhubang import exchange as lhb_exchange

    stocks = [{"symbol": "600569", "name": "安阳钢铁", "buy_amt": "nan", "sell_amt": "nan", "amount_missing": True}]

    picked, _rows = lhb_exchange._renumber(stocks, [], "2025-06-10")

    assert picked[0]["amount_missing"] is True
    assert picked[0]["net_amt"] == 0.0


# ---------------------------------------------------------------------------
# 条目 8：响应形状与预期不符要单独留痕，不许折进「这只没数据」
# ---------------------------------------------------------------------------

MINUTE_OK_BODY = '{"data":{"sh600519":{"data":{"data":["0930 1688.00 100 16880000"]}}}}'


class _RawHttp:
    """按代码回一份固定正文：换掉正文就能造出任意形状的响应。"""

    def __init__(self, bodies: Dict[str, str]) -> None:
        self._bodies = bodies
        self.calls: List[str] = []

    def get(self, url, params=None, headers=None, timeout=None):
        code = str((params or {}).get("code") or "")
        self.calls.append(code)
        body = self._bodies.get(code, self._bodies.get("*", ""))
        return SimpleNamespace(status_code=200, text=body, content=body.encode("utf-8"))


def test_item_08_a_short_last_row_is_reported_as_a_shape_change(caplog):
    """末行字段数不够时返回 ``None``：不给原因的话，上游改版会被读成一堆停牌。"""
    from fusion.monitor import quotes

    http = _RawHttp({"sh600519": MINUTE_OK_BODY, "sh600000": '{"data":{"sh600000":{"data":{"data":["0930 9.80"]}}}}'})
    adapter = quotes.MonitorTencentAdapter(http=http, with_ticks=False)
    adapter.max_retries = 0

    with caplog.at_level("WARNING", logger=quotes.logger.name):
        payload = adapter._fetch(["sh600519", "sh600000"])

    assert "600519" in payload
    assert payload[quotes.MISSING_KEY] == ["600000"]
    assert "结构与预期不符" in caplog.text
    assert "sh600000" in caplog.text


def test_item_08_row_container_that_is_no_longer_a_list_is_reported(caplog):
    """行容器不再是列表：同样是形状问题，不是「这只今天没有分钟线」。"""
    from fusion.monitor import quotes

    http = _RawHttp({"sh600000": '{"data":{"sh600000":{"data":{"data":"0930 9.80 100 980"}}}}'})
    adapter = quotes.MonitorTencentAdapter(http=http, with_ticks=False)
    adapter.max_retries = 0

    with caplog.at_level("WARNING", logger=quotes.logger.name):
        with pytest.raises(FusionError):
            adapter._fetch(["sh600000"])

    assert "结构与预期不符" in caplog.text


def test_item_08_an_absent_symbol_is_not_reported_as_a_shape_change(caplog):
    """口径锁：对方没给这只的数据（节点缺失 / 空行列表）不算结构问题，不留那条警告。"""
    from fusion.monitor import quotes

    http = _RawHttp(
        {
            "sh600519": MINUTE_OK_BODY,
            "sh600000": '{"data":{"sh600000":{"data":{"data":[]}}}}',
            "sh600001": '{"data":{}}',
        }
    )
    adapter = quotes.MonitorTencentAdapter(http=http, with_ticks=False)
    adapter.max_retries = 0

    with caplog.at_level("WARNING", logger=quotes.logger.name):
        payload = adapter._fetch(["sh600519", "sh600000", "sh600001"])

    assert sorted(payload[quotes.MISSING_KEY]) == ["600000", "600001"]
    assert "结构与预期不符" not in caplog.text


def test_item_08_parse_minute_detail_names_the_reason_for_every_branch():
    """四种形状问题各有各的原因值，直接调解析函数也读得到。"""
    from fusion.monitor import quotes

    good = json.loads(MINUTE_OK_BODY)

    assert quotes.parse_minute_detail(good, "sh600519")[1] == ""
    assert quotes.parse_minute_detail("not-a-mapping", "sh600519")[1] == quotes.NOT_A_MAPPING
    assert quotes.parse_minute_detail({"data": {}}, "sh600519")[1] == quotes.NO_NODE
    assert quotes.parse_minute_detail({"data": {"sh600519": {"data": {"data": "x"}}}}, "sh600519")[1] == quotes.ROWS_NOT_A_LIST
    assert quotes.parse_minute_detail({"data": {"sh600519": {"data": {"data": []}}}}, "sh600519")[1] == quotes.EMPTY_ROWS
    assert quotes.parse_minute_detail({"data": {"sh600519": {"data": ["0930 9.8"]}}}, "sh600519")[1] == quotes.SHORT_ROW
    assert quotes.parse_minute_detail({"data": {"sh600519": {"data": ["0930 abc 100 1000"]}}}, "sh600519")[1] == quotes.BAD_PRICE


# ---------------------------------------------------------------------------
# 条目 9：出网拦截器的家族判据要按目标自己的地址家族，不写死 AF_INET
# ---------------------------------------------------------------------------

def test_item_09_named_host_resolving_to_ipv6_loopback_is_not_blocked(monkeypatch, blocked_network_calls):
    """名字解析到 ``::1`` 也是回环：写死 ``AF_INET`` 时按名字判不过，会被误拦。"""
    import socket

    from conftest import NetworkBlockedError

    real_getaddrinfo = socket.getaddrinfo

    def _fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "ip6-only-host":
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)

    with pytest.raises(OSError) as caught:
        socket.create_connection(("ip6-only-host", 9), timeout=0.5)

    assert not isinstance(caught.value, NetworkBlockedError), "回环目标被当成外网拦下了"
    assert blocked_network_calls == []


def test_item_09_named_host_resolving_to_ipv6_outside_is_blocked(monkeypatch):
    """解析到外网 IPv6 的名字照样拦下：IPv6 那条路不是漏网口子。"""
    import socket

    from conftest import NetworkBlockedError

    def _fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", port, 0, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)

    with pytest.raises(NetworkBlockedError) as caught:
        socket.create_connection(("only-v6-outside", 443), timeout=1)
    assert "create_connection" in str(caught.value)


def test_item_09_one_external_candidate_is_enough_to_block(monkeypatch):
    """名字同时解析到回环与外部时按拦处理：多地址不能只挑好判的那一条。"""
    import socket

    from conftest import NetworkBlockedError

    def _fake_getaddrinfo(host, port, *args, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", port, 0, 0)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)

    with pytest.raises(NetworkBlockedError):
        socket.create_connection(("mixed-host", 443), timeout=1)


def test_item_09_ipv6_literal_targets_are_classified_by_their_own_family():
    """家族取自目标本身：``::1`` 是 AF_INET6、``127.0.0.1`` 是 AF_INET。"""
    import socket

    from conftest import _connection_targets, _is_local

    v6 = _connection_targets(("::1", 8080))
    v4 = _connection_targets(("127.0.0.1", 3307))

    assert v6 == ((socket.AF_INET6, ("::1", 8080)),)
    assert v4 == ((socket.AF_INET, ("127.0.0.1", 3307)),)
    assert all(_is_local(family, address) for family, address in v6 + v4)


def test_item_09_ipv6_loopback_is_not_blocked(blocked_network_calls):
    """``::1`` 上没监听也只会是连接被拒，绝不会是「测试禁真实出网」。"""
    import socket

    from conftest import NetworkBlockedError

    with pytest.raises(OSError) as caught:
        socket.create_connection(("::1", 9), timeout=0.5)

    assert not isinstance(caught.value, NetworkBlockedError)
    assert blocked_network_calls == []


def test_item_09_ipv6_external_literal_is_blocked():
    """回滚判据：外网 IPv6 字面量在 connect 之前就被拦下，一个字节都不发。"""
    import socket

    from conftest import NetworkBlockedError

    with pytest.raises(NetworkBlockedError):
        socket.create_connection(("2001:db8::1", 443), timeout=1)


# ---------------------------------------------------------------------------
# 条目 1 / 3：东财通道的 UA / Referer 经共享 request 之后仍在（意见不成立的口径锁）
# ---------------------------------------------------------------------------

TENCENT_LIKE_URL = "https://push2.eastmoney.com/api/qt/stock/get"


class _RecorderHttp:
    """底层 HTTP 替身：只记下这次调用真正带出去的头与参数。"""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def get(self, url, params=None, headers=None, timeout=None, **_kwargs):
        self.calls.append(
            {"url": url, "headers": dict(headers or {}), "params": dict(params or {}), "timeout": timeout}
        )
        body = '{"ok": 1}'
        return SimpleNamespace(status_code=200, text=body, content=body.encode("utf-8"))


def _eastmoney_channel(recorder: _RecorderHttp):
    from fusion.adapters.eastmoney import EastmoneyChannel

    return EastmoneyChannel(http=recorder, interval=0.0, jitter=0.0, sleep=lambda seconds: None)


def test_item_01_per_call_headers_are_merged_over_the_channel_defaults():
    """共享 ``get_json`` 走东财通道时，默认头与调用方给的头同时在最外层请求上。"""
    from fusion.adapters import eastmoney, http as fusion_http

    recorder = _RecorderHttp()
    channel = _eastmoney_channel(recorder)

    assert fusion_http.get_json(channel, TENCENT_LIKE_URL, {"secid": "1.600519"}, headers={"X-Trace": "t1"}) == {"ok": 1}

    sent = recorder.calls[-1]
    assert sent["headers"]["User-Agent"] == eastmoney.USER_AGENT
    assert sent["headers"]["Referer"] == "https://data.eastmoney.com/"
    assert sent["headers"]["X-Trace"] == "t1"
    assert sent["params"] == {"secid": "1.600519"}


def test_item_03_shared_request_without_headers_keeps_the_channel_defaults():
    """空头字段不会把默认头抹掉：合并发生在通道里，共享 request 只负责原样转交。"""
    from fusion.adapters import eastmoney, http as fusion_http

    recorder = _RecorderHttp()
    channel = _eastmoney_channel(recorder)

    fusion_http.request(channel, TENCENT_LIKE_URL)

    sent = recorder.calls[-1]
    assert sent["headers"] == {
        "User-Agent": eastmoney.USER_AGENT,
        "Referer": "https://data.eastmoney.com/",
    }
    assert sent["timeout"] == fusion_http.DEFAULT_TIMEOUT_SEC


def test_item_03_the_channel_itself_is_where_headers_are_merged():
    """口径锁：默认头的合并点只有 ``EastmoneyChannel.get`` 一处，单发也带得出去。"""
    from fusion.adapters import eastmoney

    recorder = _RecorderHttp()
    channel = _eastmoney_channel(recorder)

    channel.get(TENCENT_LIKE_URL, headers={"X-Trace": "t2"}, timeout=5)

    sent = recorder.calls[-1]
    assert sent["headers"]["User-Agent"] == eastmoney.USER_AGENT
    assert sent["headers"]["Referer"] == "https://data.eastmoney.com/"
    assert sent["headers"]["X-Trace"] == "t2"
    assert sent["timeout"] == 5


def test_item_06_the_partial_market_reading_still_shows_up_as_degraded_in_health(monkeypatch):
    """口径锁：运行态换成「主源残缺」之后，健康检查仍判降级，不许悄悄变成全绿。"""
    import importlib

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from fusion.adapters import FusionAdapter
    from fusion.config import FusionConfig, get_config

    health_router = importlib.import_module("api.fusion.router")

    class _HealthOnly(FusionAdapter):
        def __init__(self, name: str, module: str) -> None:
            super().__init__(FusionConfig({f"FUSION_ENABLE_{module.upper()}": "true"}))
            self.name = name
            self.module = module

        def _fetch(self, *args, **kwargs):  # pragma: no cover - 健康检查不取数
            raise AssertionError("健康检查不允许取数")

    class _StubRegistry:
        def __init__(self, mapping: Dict[str, Any]) -> None:
            self._mapping = mapping

        def list_for_module(self, module):
            return list(self._mapping.get(module, []))

        def list_names(self):
            return []

    service = _lhb_service(
        monkeypatch, {"lhb_exchange": _FetchOnlyProvider("lhb_exchange", _half_board_payload())}, "lhb_exchange"
    )
    service.fetch("2025-06-10", top_n=5, include_seats=False, persist=False)

    mapping = {module: [_HealthOnly(f"{module}_probe", module)] for module in get_config().module_states()}
    monkeypatch.setattr(health_router, "get_default_registry", lambda: _StubRegistry(mapping))
    app = FastAPI()
    app.include_router(health_router.router)

    body = TestClient(app).get("/v1/fusion/health").json()

    entry = body["modules"]["longhubang"]
    assert entry["primary_ok"] is False
    assert entry["fallback_in_use"] is False
    assert entry["last_source"] == "lhb_exchange", "主源残缺要说出供数的是主源"
    assert body["status"] == "degraded", "缺半个市场必须仍然判降级"


class _StubNewsReader:
    """新闻原文读端替身：行与落库时间都给固定值，不读库也不发请求。"""

    def load_rows(self, limit, engine=None):
        return [{"platform": "cls", "title": "主力净流入，板块上涨", "hot_value": 900, "fetched_at": "2026-11-07T09:00:00"}]

    def latest_fetched_at(self, engine=None):
        return "2026-11-07T09:00:00"

    def stats(self):
        return {"platforms": [{"key": "cls", "count": 1}]}


def test_item_05_the_sentiment_route_makes_no_request_with_both_loaders_injected(
    monkeypatch, market_live_on, isolated_news_engine, blocked_network_calls
):
    """端点级口径：两个取数函数都注入时，/news/sentiment 这条链一个外部请求都不发。"""
    from api.fusion import news_flow
    from conftest import authed_fusion_client

    _refuse_real_quote_source(monkeypatch)
    bars = _BarLoader()
    index = _IndexLoader()
    service = news_flow.NewsFlowService(
        reader=_StubNewsReader(), index_loader=index, bar_loader=bars
    )
    client = authed_fusion_client(
        {news_flow.get_news_service: lambda: service}
    )

    response = client.get("/v1/fusion/news/sentiment")

    assert response.status_code == 200
    body = response.json()
    assert body["computed_live"] is True
    assert body["market_sentiment"]["arbr"]["status"] == "ok", body["market_sentiment"]["arbr"]
    assert bars.calls == [("510300", 26)] and index.calls == ["000001"]
    assert blocked_network_calls == [], "这条链不该发任何外部请求"
