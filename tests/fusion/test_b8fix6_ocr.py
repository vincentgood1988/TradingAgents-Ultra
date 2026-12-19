"""B8-FIX6：第七轮 OCR 意见的逐条回归用例。

每条用例对应一条意见，名字带条目号；真问题那条在修好之前的代码上会红。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List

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

DAY = "2025-06-10"

#: 深交所榜单：一只带明细跳转参数（``bz`` 里的 ``ZBDM``）的票。
SZSE_LIST_PAYLOAD = [
    {
        "metadata": {"tabkey": "tab1"},
        "data": [
            {
                "zqdm": "000001",
                "zqjc": "平安银行",
                "dqrq": DAY,
                "cjje": "1.5",
                "plyy": "日涨幅偏离值达7%的前5只证券",
                "bz": "ZBDM=1234",
            }
        ],
    }
]

#: 深交所逐标的明细：席位行本身正常，坏的是这一块的 ``metadata``。
SZSE_DETAIL_SEATS = [
    {"zsmc": "某证券营业部", "mmlb": "买入", "mrje": "1000", "mcje": "0"},
    {"zsmc": "另一证券营业部", "mmlb": "卖出", "mrje": "0", "mcje": "400"},
]


class _SzseDetailHttp:
    """深交所榜单给一只票，明细给一块 ``metadata`` 由用例指定的应答。"""

    def __init__(self, metadata: Any) -> None:
        self.metadata = metadata
        self.catalogs: List[str] = []

    def get(self, url, params=None, headers=None, timeout=None):
        params = params or {}
        catalog = str(params.get("CATALOGID") or "")
        self.catalogs.append(catalog)
        if "showTradePublicFile" in url:
            text = "cb(" + json.dumps({"fileContents": []}) + ")"
            return SimpleNamespace(status_code=200, text=text, content=text.encode("utf-8"))
        if catalog == "1842_detal":
            body = [{"metadata": self.metadata, "data": list(SZSE_DETAIL_SEATS)}]
        else:
            body = SZSE_LIST_PAYLOAD
        text = json.dumps(body, ensure_ascii=False)
        return SimpleNamespace(status_code=200, text=text, content=text.encode("utf-8"))


def _szse_adapter(metadata: Any):
    from fusion.longhubang.exchange import ExchangeLhbAdapter

    adapter = ExchangeLhbAdapter(
        FusionConfig({"FUSION_ENABLE_LONGHUBANG": "true"}),
        http=_SzseDetailHttp(metadata),
        interval_sec=0.0,
    )
    adapter.max_retries = 0
    return adapter


# ---------------------------------------------------------------------------
# 条目 3：``metadata`` 为 null 时不许把整份榜单打掉
# ---------------------------------------------------------------------------

def test_item_03_null_metadata_does_not_kill_the_whole_board():
    """旧实现 ``item.get("metadata", {})`` 在值为 null 时返回 None，``.get`` 直接抛 AttributeError。"""
    adapter = _szse_adapter(None)

    payload = adapter.fetch(DAY, 5, True)

    assert [item["symbol"] for item in payload["stocks"]] == ["000001"]
    assert payload["missing_markets"] == []


def test_item_03_null_metadata_keeps_the_seat_rows():
    """metadata 读不出 tab 标记时按候选块处理：席位行照收，不整块丢弃。"""
    adapter = _szse_adapter(None)

    payload = adapter.fetch(DAY, 5, True)

    assert [(row["seat"], row["buy_amt"], row["sell_amt"]) for row in payload["records"]] == [
        ("某证券营业部", 1000.0, 0.0),
        ("另一证券营业部", 0.0, 400.0),
    ]
    assert payload["seat_warnings"] == []


def test_item_03_non_mapping_metadata_is_ignored_instead_of_raising():
    """metadata 是字符串 / 数字时同样是 AttributeError 的来源。"""
    from fusion.longhubang.exchange import _szse_seats

    for metadata in ("tab2", 42, ["tab2"]):
        rows = _szse_seats(
            [{"metadata": metadata, "data": list(SZSE_DETAIL_SEATS)}],
            {"symbol": "000001", "trade_date": DAY},
        )
        assert [row["seat"] for row in rows] == ["某证券营业部", "另一证券营业部"]


def test_item_03_explicit_other_tab_is_still_skipped():
    """口径锁：读得出 tab 标记且不是 tab2 的块照旧跳过，tab1 的榜单行不许混进席位。"""
    from fusion.longhubang.exchange import _szse_seats

    payload = [
        {"metadata": {"tabkey": "tab1"}, "data": list(SZSE_DETAIL_SEATS)},
        {"metadata": {"tabkey": "tab2"}, "data": [SZSE_DETAIL_SEATS[0]]},
    ]

    rows = _szse_seats(payload, {"symbol": "000001", "trade_date": DAY})

    assert [row["seat"] for row in rows] == ["某证券营业部"]


# ---------------------------------------------------------------------------
# 条目 4：单家交易所的解析异常只算这一家失败，不许整份榜单作废
# ---------------------------------------------------------------------------

SSE_ONE_BLOCK = [
    "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
    "(1) 600569 安阳钢铁 10.18% 113800476 20849.10",
    "证券代码: 600569 证券简称: 安阳钢铁",
    "买入营业部名称",
    "(1) 某证券营业部          1234.00",
]


class _BothExchangesHttp:
    """深沪各给一份合法应答；解析层的异常由用例注入。"""

    def get(self, url, params=None, headers=None, timeout=None):
        if "showTradePublicFile" in url:
            text = "cb(" + json.dumps({"fileContents": list(SSE_ONE_BLOCK)}, ensure_ascii=False) + ")"
            return SimpleNamespace(status_code=200, text=text, content=text.encode("utf-8"))
        text = json.dumps(SZSE_LIST_PAYLOAD, ensure_ascii=False)
        return SimpleNamespace(status_code=200, text=text, content=text.encode("utf-8"))


def _both_exchanges_adapter():
    from fusion.longhubang.exchange import ExchangeLhbAdapter

    adapter = ExchangeLhbAdapter(
        FusionConfig({"FUSION_ENABLE_LONGHUBANG": "true"}),
        http=_BothExchangesHttp(),
        interval_sec=0.0,
    )
    adapter.max_retries = 0
    return adapter


def test_item_04_parse_error_in_one_market_keeps_the_other_market(monkeypatch):
    """旧实现只接 FusionError：解析层的 KeyError 直接穿出，缺半张榜的降级路径一次都走不到。"""
    from fusion.longhubang import exchange

    def _boom(_payload):
        raise KeyError("zqdm")

    monkeypatch.setattr(exchange, "_szse_rows", _boom)
    adapter = _both_exchanges_adapter()

    payload = adapter.fetch(DAY, 5, False)

    assert [item["symbol"] for item in payload["stocks"]] == ["600569"]
    assert payload["missing_markets"] == ["szse"]
    assert payload["degraded"] is True
    assert payload["warnings"][0]["market"] == "szse"
    assert payload["warnings"][0]["unexpected"] is True


def test_item_04_parse_error_is_logged_with_a_traceback(monkeypatch, caplog):
    """编程错误仍要留完整栈：降级不等于把缺陷吞掉。"""
    from fusion.longhubang import exchange

    def _boom(_payload):
        raise TypeError("'NoneType' object is not subscriptable")

    monkeypatch.setattr(exchange, "_szse_rows", _boom)
    adapter = _both_exchanges_adapter()

    with caplog.at_level("ERROR", logger="fusion.longhubang.exchange"):
        adapter.fetch(DAY, 5, False)

    errors = [record for record in caplog.records if record.levelname == "ERROR"]
    assert errors and errors[0].exc_info is not None
    assert "TypeError" in caplog.text


def test_item_04_both_markets_failing_on_parse_still_reports_both_unavailable(monkeypatch):
    """对照组：两家都在解析层炸掉时，仍是原来那句「均不可用」，不是可重试的上游错误。"""
    from fusion.longhubang import exchange

    def _boom(_payload):
        raise KeyError("zqdm")

    monkeypatch.setattr(exchange, "_szse_rows", _boom)
    monkeypatch.setattr(exchange, "parse_sse_file", lambda _lines: [{"symbol": None}])
    adapter = _both_exchanges_adapter()

    with pytest.raises(FusionError) as caught:
        adapter.fetch(DAY, 5, False)

    assert caught.value.code == FusionErrorCode.PROVIDER_UNAVAILABLE.code
    assert "均不可用" in caught.value.message


# ---------------------------------------------------------------------------
# 条目 5：解析函数只报「解析出席位与否」，要不要席位由调用方合成
# ---------------------------------------------------------------------------

SSE_NO_SEATS = [
    "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
    "(1) 600569 安阳钢铁 10.18% 113800476 20849.10",
    "证券代码: 600569 证券简称: 安阳钢铁",
]


def test_item_05_parse_sse_file_reports_parsed_seats_without_a_missing_flag():
    """旧实现无条件写 ``seats_missing``：单独调用时「没取席位」与「缺席位」读成同一件事。"""
    from fusion.longhubang.exchange import parse_sse_file

    blocks = parse_sse_file(SSE_NO_SEATS)

    assert blocks[0]["records"] == []
    assert blocks[0]["seats_parsed"] is False
    assert "seats_missing" not in blocks[0]


def test_item_05_parse_sse_file_reports_parsed_seats_when_seat_rows_exist():
    """口径锁：解析出席位时该事实为真，与调用方取不取席位无关。"""
    from fusion.longhubang.exchange import parse_sse_file

    blocks = parse_sse_file(SSE_ONE_BLOCK)

    assert blocks[0]["seats_parsed"] is True
    assert [row["seat"] for row in blocks[0]["records"]] == ["某证券营业部"]


def test_item_05_skipping_seats_on_the_adapter_path_is_not_a_missing_seat():
    """调用方不取席位时合成结果仍是不缺席位：这条老口径不许因为改语义而失效。"""
    adapter = _both_exchanges_adapter()

    payload = adapter.fetch(DAY, 5, False)

    stock = [item for item in payload["stocks"] if item["symbol"] == "600569"][0]
    assert stock["seats_missing"] is False
    assert stock["amount_missing"] is False


# ---------------------------------------------------------------------------
# 条目 1：适配器抛出的普通 ``ValueError`` 是缺陷，不许降级成一行 warning
# ---------------------------------------------------------------------------

class _RaisingAdapter(FusionAdapter):
    """可控桩：取数时抛预置异常。"""

    module = "longhubang"
    name = "broken"

    def __init__(self, name: str, exc: BaseException) -> None:
        super().__init__(FusionConfig({"FUSION_ENABLE_LONGHUBANG": "true"}))
        self.name = name
        self._exc = exc
        self.max_retries = 0

    def _fetch(self, *args: Any, **kwargs: Any) -> Any:
        raise self._exc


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


def _run_with(exc: BaseException, monkeypatch=None, caplog=None):
    broken = _RaisingAdapter("a", exc)
    working = _StubAdapter("b", {"source": "lhb_akshare"})
    chain = SourceChain(module="longhubang", primary="a", fallbacks=("b",))
    return run_chain(_ChainRegistry({"a": broken, "b": working}), chain)


def test_item_01_value_error_from_adapter_is_flagged_as_a_defect(caplog):
    """旧实现把 ``ValueError`` 归进上游类：``int("")`` 这类缺陷只留一行 warning。"""
    with caplog.at_level("ERROR", logger="fusion.adapters.chain"):
        outcome = _run_with(ValueError("invalid literal for int() with base 10: ''"))

    attempt = outcome.attempts[0]
    assert attempt["unexpected"] is True
    errors = [record for record in caplog.records if record.levelname == "ERROR"]
    assert errors and errors[0].exc_info is not None
    assert "ValueError" in caplog.text


def test_item_01_value_error_still_degrades_to_the_next_provider(caplog):
    """口径锁：标成缺陷不等于掐断链，降级顺序与读数一个都不变。"""
    with caplog.at_level("ERROR", logger="fusion.adapters.chain"):
        outcome = _run_with(ValueError("bad unpacking"))

    assert outcome.provider_used == "b"
    assert outcome.degraded is True
    assert outcome.source_used == "lhb_akshare"


class _RawFetchAdapter:
    """只提供 ``run_chain`` 契约里的 ``fetch``：不走基类，异常原样抛出。"""

    def __init__(self, name: str, exc: BaseException) -> None:
        self.name = name
        self._exc = exc

    def fetch(self, *args: Any, **kwargs: Any) -> Any:
        raise self._exc


def test_item_01_value_error_escaping_fetch_directly_is_flagged(caplog):
    """不经基类归一化的适配器：``ValueError`` 直接穿进来，同样要按缺陷留痕。"""
    broken = _RawFetchAdapter("a", ValueError("too many values to unpack (expected 2)"))
    working = _StubAdapter("b", {"source": "lhb_akshare"})

    with caplog.at_level("ERROR", logger="fusion.adapters.chain"):
        outcome = run_chain(
            _ChainRegistry({"a": broken, "b": working}),
            SourceChain(module="longhubang", primary="a", fallbacks=("b",)),
        )

    assert outcome.attempts[0]["unexpected"] is True
    assert [record for record in caplog.records if record.levelname == "ERROR"]


def test_item_01_json_decode_error_stays_a_plain_upstream_failure(caplog):
    """正文不是 JSON 是内容坏掉，不是适配器写错：仍按普通降级处理，不留栈。"""
    with caplog.at_level("WARNING", logger="fusion.adapters.chain"):
        outcome = _run_with(json.JSONDecodeError("Expecting value", "<html>", 0))

    assert "unexpected" not in outcome.attempts[0]
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


# ---------------------------------------------------------------------------
# 条目 2：统计局腿的 ``transform`` 要写实际生效的那个
# ---------------------------------------------------------------------------

class _NbsSession:
    """统计局直连的假会话：按「国家数据」新版的 ``data[]`` 结构返回一期读数。"""

    def __init__(self, value: Any) -> None:
        self.value = value
        self.calls = 0

    def post(self, url, json=None, params=None, headers=None, timeout=None):
        self.calls += 1
        payload = {
            "data": [
                {
                    "code": "202602MM",
                    "name": "2026年2月",
                    "values": [{"value": str(self.value)}],
                }
            ]
        }
        return SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: payload,
        )


def test_item_02_nbs_leg_records_the_transform_that_was_applied():
    """旧实现改写成主源规格（``none``）：值已经减过 100，标记却说没有变换。"""
    from fusion.macro import official_api

    rows = official_api.fetch_nbs(
        official_api.SERIES_MAP["cpi_yoy"], fetcher=_NbsSession(100.7)
    )

    assert rows[0]["series_code"] == "cpi_yoy"
    assert rows[0]["value"] == 0.7
    assert rows[0]["transform"] == "index_minus_100"


def test_item_02_nbs_leg_keeps_none_when_nothing_was_transformed():
    """口径锁：统计局规格本来就是 ``none`` 的序列，标记与改前一致。"""
    from fusion.macro import official_api

    spec = dict(official_api.SERIES_MAP["pmi"], nbs_key="pmi")
    rows = official_api.fetch_nbs(spec, fetcher=_NbsSession(49.5))

    assert rows[0]["value"] == 49.5
    assert rows[0]["transform"] == "none"


# ---------------------------------------------------------------------------
# 条目 6：分钟线判层按形状，不按信封字段名
# ---------------------------------------------------------------------------

MINUTE_ROWS = ["0930 10.50 100 105000", "0931 10.60 120 127200"]


def test_item_06_bare_node_carrying_code_and_msg_is_not_taken_for_an_envelope():
    """节点自己的顶层也有 ``code`` / ``msg`` 时，旧实现把它当信封剥掉一层，返回 None。"""
    from fusion.monitor.quotes import parse_minute

    node = {
        "code": "sz000001",
        "msg": "",
        "data": {"data": list(MINUTE_ROWS), "date": "20250610"},
        "qt": {"sz000001": ["1", "平安银行", "000001"]},
    }

    quote = parse_minute(node, "sz000001")

    assert quote is not None and quote["price"] == 10.6


def test_item_06_envelope_without_code_and_msg_is_still_peeled_once():
    """信封也可能不带 ``code`` / ``msg``：旧实现把整份信封当节点，标的直接进 missing。"""
    from fusion.monitor.quotes import parse_minute

    payload = {"data": {"sz000001": {"data": {"data": list(MINUTE_ROWS), "date": "20250610"}}}}

    quote = parse_minute(payload, "sz000001")

    assert quote is not None and quote["price"] == 10.6


def test_item_06_other_symbols_node_is_never_read():
    """口径锁：信封里没有本标的时仍是 None，不拿别的标的的节点顶替。"""
    from fusion.monitor.quotes import parse_minute

    payload = {"data": {"sz000002": {"data": {"data": list(MINUTE_ROWS), "date": "20250610"}}}}

    assert parse_minute(payload, "sz000001") is None


# ---------------------------------------------------------------------------
# 条目 7：「缺半个市场」只属于主源，降级源自己的缺口不许记成主源的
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


class _DegradedFallbackProvider(_FetchOnlyProvider):
    """降级源：载荷里带着自己的 ``degraded`` / ``missing_markets``。"""

    def __init__(self) -> None:
        super().__init__(
            "lhb_akshare",
            {
                "source": "lhb_akshare",
                "stocks": [{"symbol": "000001", "name": "平安银行", "trade_date": DAY}],
                "records": [],
                "degraded": True,
                "missing_markets": ["szse"],
            },
        )


def test_item_07_fallback_payload_gap_is_not_recorded_as_the_primary_gap(monkeypatch, caplog):
    """旧实现按载荷判 ``partial``：降级源自带的缺口被记成「主源只覆盖半个市场」。"""
    from fusion.adapters import reset_state, module_state
    from fusion.longhubang import fetch as lhb_fetch

    calls: List[Dict[str, Any]] = []
    # 可能被误触的只有「主源残缺」那一支：这条路是降级源供的数，两支都不该进。
    monkeypatch.setattr(lhb_fetch, "remember_partial_primary", lambda *a, **k: calls.append(k))
    reset_state()
    service = _lhb_service(
        monkeypatch,
        {
            "lhb_exchange": _FetchOnlyProvider(
                "lhb_exchange", exc=FusionError(FusionErrorCode.UPSTREAM_ERROR, "交易所接口 502")
            ),
            "lhb_akshare": _DegradedFallbackProvider(),
        },
        "lhb_exchange,lhb_akshare",
    )

    with caplog.at_level("WARNING", logger="fusion.longhubang.fetch"):
        body = service.fetch(DAY, top_n=5, include_seats=False, persist=False)

    assert calls == []
    assert "只覆盖了部分市场" not in caplog.text
    assert body["degraded"] is True
    assert body["message"].startswith("主源未取到数，已降级到 lhb_akshare")
    state = module_state("longhubang")
    assert state["last_provider"] == "lhb_akshare"
    assert state["last_role"] == "fallback"


def test_item_07_partial_primary_payload_is_still_recorded_as_a_gap(monkeypatch, caplog):
    """口径锁：主源自己只覆盖半个市场时，降级记账与日志一字不改。"""
    from fusion.adapters import module_state, reset_state

    reset_state()
    service = _lhb_service(
        monkeypatch,
        {
            "lhb_exchange": _FetchOnlyProvider(
                "lhb_exchange",
                {
                    "source": "lhb_exchange",
                    "stocks": [{"symbol": "000001", "name": "平安银行", "trade_date": DAY}],
                    "records": [],
                    "degraded": True,
                    "missing_markets": ["sse"],
                },
            )
        },
        "lhb_exchange",
    )

    with caplog.at_level("WARNING", logger="fusion.longhubang.fetch"):
        body = service.fetch(DAY, top_n=5, include_seats=False, persist=False)

    assert "只覆盖了部分市场" in caplog.text
    assert body["missing_markets"] == ["sse"]
    state = module_state("longhubang")
    assert state["primary_ok"] is False
    assert state["last_provider"] == "lhb_exchange"
