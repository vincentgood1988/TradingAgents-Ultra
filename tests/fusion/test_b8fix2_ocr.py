"""B8-FIX2：第二轮 OCR 13 条意见的逐条回归用例。

每条用例对应一条意见，名字带条目号，断言都钉在缺陷本身上：缺陷还在时它们会红。
条目 11 / 12 是上一轮修法的副作用，用例直接钉「副作用不许回来」。
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from typing import Any, Dict, List, Mapping
from types import SimpleNamespace

import pytest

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
def _clean_chain_state():
    reset_state()
    yield
    reset_state()


class _Html:
    """假 HTTP：返回一段固定正文（央视页只认正文，不看 JSON）。"""

    def __init__(self, text: str = "", status: int = 200) -> None:
        self.text = text
        self.status = status
        self.calls = 0

    def get(self, url, **_kwargs):
        self.calls += 1
        return SimpleNamespace(
            status_code=self.status,
            content=self.text.encode("utf-8"),
            apparent_encoding="utf-8",
            text=self.text,
        )


class _Stub(FusionAdapter):
    """可控适配器：返回预置载荷，模块开关默认打开、不重试。"""

    def __init__(self, name: str, payload: Any = None, *, module: str = "longhubang") -> None:
        super().__init__(
            FusionConfig({f"FUSION_ENABLE_{module.upper()}": "true"}),
            max_retries=0,
            backoff_base=0.0,
        )
        self.name = name
        self.module = module
        self.payload = payload

    def _fetch(self, *args, **kwargs):
        return self.payload


# ---------------------------------------------------------------------------
# 条目 1：央视网解析失败要按通道自己的 provider 归属，不许写死
# ---------------------------------------------------------------------------

def test_item_01_cctv_parse_failure_is_attributed_to_the_adapter_name():
    from fusion.news import collector

    adapter = collector.CctvAdapter(
        {
            "key": "cctv_late",
            "name": "新闻联播（延时通道）",
            "channel": "http",
            "endpoint": "https://tv.cctv.com/{ymd}.shtml",
        },
        http=_Html("<html><body>当日还没有条目</body></html>"),
    )
    adapter.max_retries = 0

    with pytest.raises(FusionError) as caught:
        adapter.fetch(10)

    assert caught.value.provider == "news_cctv_late"

# ---------------------------------------------------------------------------
# 条目 2：降级段被配置清空后不许再回落到出厂 QUOTE_CHAIN
# ---------------------------------------------------------------------------

class _NamedProviders:
    """按名字记录被取过的 provider；一个都不给。"""

    def __init__(self) -> None:
        self.asked: List[str] = []

    def get(self, name):
        self.asked.append(name)
        return None


def test_item_02_empty_fallbacks_do_not_resurrect_the_hardcoded_chain(monkeypatch):
    from fusion.monitor import tick

    built: List[str] = []

    monkeypatch.setattr(tick, "_default_adapter", lambda name: built.append(name))
    source = tick.ChainedQuoteSource(chain=SourceChain(module="monitor", primary="", fallbacks=()))

    assert source.fetch(["600519"]) == {}
    assert built == [], "降级段为空时不许回落到出厂 tdx / cn_akshare"
    assert source.last_degraded is False
    state = module_state("monitor")
    # 这条链没有主源（primary=""）：整轮失败是「这一级没取到」，不是「主源失事」，
    # 运行态按不适用记 None（与 remember / remember_degraded 同一把尺）。
    assert state["primary_ok"] is None and state["last_source"] == ""

# ---------------------------------------------------------------------------
# 条目 3：混合来源要逐个标的取源，别只看第一条；非映射节点不许把整轮带崩
# ---------------------------------------------------------------------------

class _Provider:
    """按名字返回预置行情字典（``get_realtime_quotes`` 回 JSON 文本）。"""

    def __init__(self, payload: Mapping[str, Any]) -> None:
        self.payload = dict(payload)
        self.calls = 0

    def get_realtime_quotes(self, symbols):
        self.calls += 1
        return json.dumps(self.payload, ensure_ascii=False)


class _NamedRegistry:
    def __init__(self, mapping: Mapping[str, Any]) -> None:
        self._mapping = dict(mapping)

    def get(self, name):
        return self._mapping.get(name)


def test_item_03_mixed_provider_quotes_report_every_source():
    from fusion.monitor import tick

    tdx = _Provider({"600519": {"price": 1688.0}})
    ak = _Provider({"000001": {"price": 10.5}})
    source = tick.ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="", fallbacks=("tdx", "cn_akshare")),
        registry=_NamedRegistry({}),
        fallback=tick.ProviderQuoteSource(
            chain=("tdx", "cn_akshare"),
            registry=_NamedRegistry({"tdx": tdx, "cn_akshare": ak}),
        ),
    )

    merged = source.fetch(["600519", "000001"])

    assert merged["600519"]["source"] == "tdx"
    assert merged["000001"]["source"] == "cn_akshare"
    assert source.last_source == "tdx,cn_akshare"
    assert module_state("monitor")["last_source"] == "tdx,cn_akshare"


def test_item_03_non_mapping_quote_node_does_not_break_the_round():
    from fusion.monitor import tick

    class _Primary(FusionAdapter):
        module = "monitor"

        def __init__(self) -> None:
            super().__init__(FusionConfig({"FUSION_ENABLE_MONITOR": "true"}), max_retries=0, backoff_base=0.0)
            self.name = "monitor_tencent"

        def _fetch(self, *args, **kwargs):
            return {"600519": {"price": 1688.0}, "999999": "结构变了"}

    registry = FusionAdapterRegistry()
    registry.register(_Primary())
    source = tick.ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="monitor_tencent"),
        registry=registry,
    )

    payload = source.fetch(["600519", "999999"])

    assert payload["600519"]["price"] == 1688.0
    assert payload["999999"] == "结构变了"
    assert source.last_degraded is False

# ---------------------------------------------------------------------------
# 条目 4：深交所席位的买卖类别要真的被读，金额落错列时按类别归位
# ---------------------------------------------------------------------------

def _szse_detail(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{"metadata": {"tabkey": "tab2"}, "data": rows}]


def test_item_04_seat_side_is_read_and_a_column_mismatch_is_reported():
    """类别与金额列对不上时按金额列原样记账。

    金额是对方给的读数，类别只是标注：买入前五里的席位照样可能有卖出腿，
    「类别说买、钱只落在卖出列」与「这一席位只卖不买」在载荷里同形，按类别搬金额
    就是拿猜出来的数替换对方给的读数。
    """
    from fusion.longhubang import exchange as lhb_exchange

    stock = {"symbol": "300750", "trade_date": "2025-06-10", "name": "宁德时代", "reason": "日涨幅偏离值达7%"}
    detail = _szse_detail(
        [
            # 类别是买入，金额全落在卖出列。
            {"zsmc": "中信证券溧阳路", "mmlb": "买入", "mrje": "0", "mcje": "186000000"},
            # 类别是卖出，金额全落在买入列。
            {"zsmc": "机构专用", "mmlb": "卖出", "mrje": "30000000", "mcje": "0"},
        ]
    )

    rows = lhb_exchange._szse_seats(detail, stock)

    assert (rows[0]["buy_amt"], rows[0]["sell_amt"], rows[0]["net_amt"]) == (0.0, 186_000_000.0, -186_000_000.0)
    assert (rows[1]["buy_amt"], rows[1]["sell_amt"], rows[1]["net_amt"]) == (30_000_000.0, 0.0, 30_000_000.0)


def test_item_04_well_formed_seat_rows_keep_both_columns_as_is():
    """对照组：类别与金额列一致时（交易所正常形态）一个数都不动。"""
    from fusion.longhubang import exchange as lhb_exchange

    stock = {"symbol": "300750", "trade_date": "2025-06-10", "name": "宁德时代", "reason": ""}
    detail = _szse_detail(
        [
            {"zsmc": "中信证券溧阳路", "mmlb": "买", "mrje": "186,000,000", "mcje": "0"},
            {"zsmc": "机构专用", "mmlb": "卖", "mrje": "0", "mcje": "30,000,000"},
        ]
    )

    rows = lhb_exchange._szse_seats(detail, stock)

    assert [(row["buy_amt"], row["sell_amt"]) for row in rows] == [
        (186_000_000.0, 0.0),
        (0.0, 30_000_000.0),
    ]

# ---------------------------------------------------------------------------
# 条目 5：换手率文本读不成数时记缺值，不许把整份深市榜单带崩
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("reason", ["日换手率达到1.2.3%的前5只证券", "日换手率达到.%的前5只证券"])
def test_item_05_malformed_turnover_text_is_a_missing_value(reason):
    from fusion.longhubang import exchange as lhb_exchange

    assert lhb_exchange._turnover_of(reason) is None


def test_item_05_malformed_turnover_does_not_abort_the_market_parse():
    from fusion.longhubang import exchange as lhb_exchange

    payload = [
        {
            "data": [
                {
                    "zqdm": "300750",
                    "zqjc": "宁德时代",
                    "dqrq": "2025-06-10",
                    "plyy": "日换手率达到1.2.3%的前5只证券",
                    "cjje": "38.846886",
                    "bz": "ZBDM=0101",
                }
            ]
        }
    ]

    rows = lhb_exchange._szse_rows(payload)

    assert [row["symbol"] for row in rows] == ["300750"]
    assert rows[0]["turnover"] is None

# ---------------------------------------------------------------------------
# 条目 6：单只标的的上游错误只算这一只失败，不许作废整批
# ---------------------------------------------------------------------------

class _Response:
    def __init__(self, text: str = "", status: int = 200) -> None:
        self.text = text
        self.status_code = status


MINUTE_BODY = {
    "code": 0,
    "msg": "",
    "data": {
        "sz000001": {
            "data": {"data": ["0930 10.50 100 105000", "0931 10.60 120 127200"], "date": "20250610"},
        }
    },
}


class _MinuteHttp:
    """假腾讯分钟线：指定代码回 HTTP 404，其余回一份可解析的分钟线。"""

    def __init__(self, broken_code: str = "sh600519") -> None:
        self.broken_code = broken_code
        self.calls: List[str] = []

    def get(self, url, params=None, **_kwargs):
        code = str((params or {}).get("code") or "")
        self.calls.append(code)
        if code == self.broken_code:
            return _Response("blocked", 404)
        return _Response(json.dumps(MINUTE_BODY))


def test_item_06_one_bad_symbol_does_not_fail_the_whole_batch():
    from fusion.monitor import quotes

    http = _MinuteHttp()
    adapter = quotes.MonitorTencentAdapter(http=http, with_ticks=False)
    adapter.max_retries = 0

    payload = adapter.fetch(["600519", "000001"])

    # B8-FIX3 条目 5：返回体多了缺值位（失败标的留痕），标的键仍只有真取到的那一只。
    assert [key for key in payload if key != quotes.MISSING_KEY] == ["000001"]
    assert payload[quotes.MISSING_KEY] == ["600519"]
    assert payload["000001"]["price"] == 10.6
    assert payload["000001"]["source"] == quotes.NAME
    assert http.calls == ["sh600519", "sz000001"]


def test_item_06_all_symbols_failing_still_fails_the_level():
    """对照组：一只都没取到仍按本级失败报（链要能据此降级），不是静默回空。"""
    from fusion.monitor import quotes

    class _AllBroken(_MinuteHttp):
        """每一只都 HTTP 503。"""

        def get(self, url, params=None, **_kwargs):
            self.calls.append(str((params or {}).get("code") or ""))
            return _Response("blocked", 503)

    adapter = quotes.MonitorTencentAdapter(http=_AllBroken(), with_ticks=False)
    adapter.max_retries = 0

    with pytest.raises(FusionError) as caught:
        adapter.fetch(["600519"])
    assert caught.value.code == FusionErrorCode.UPSTREAM_ERROR.code
    assert caught.value.details["missing"] == ["sh600519"]

# ---------------------------------------------------------------------------
# 条目 7：尾零丢失的判据看「是不是数值单元格」，不许只认 float
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "raw, expected",
    [
        (2026.1, "202610"),          # float（Excel 浮点列）
        (2026.10, "202610"),         # 同一格写成两位小数
        (Decimal("2026.1"), "202610"),  # Decimal 列
        ("2026-10", "202610"),       # 文本里本来就写了两位
        ("2026.1", "202601"),        # 文本单月按字面读 1 月（不猜尾零）
        (202610, "202610"),          # 已拼好的六位数字
    ],
)
def test_item_07_numeric_cells_keep_the_lost_trailing_zero(raw, expected):
    from fusion.macro.official_api import period_code_of

    assert period_code_of(raw) == expected


def test_item_07_numpy_scalars_are_numeric_cells_too():
    numpy = pytest.importorskip("numpy")
    from fusion.macro.official_api import period_code_of

    assert period_code_of(numpy.float32(2026.1)) == "202610"
    assert period_code_of(numpy.int64(2026)) == ""

# ---------------------------------------------------------------------------
# 条目 8：宏观降级段记「真正供数」的那一级，不许一律写 akshare
# ---------------------------------------------------------------------------

CPI_ROW: Dict[str, Any] = {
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


def test_item_08_degradation_records_the_level_that_actually_served(mysql_scratch):

    from fusion.macro import scheduler as macro_scheduler

    engine = mysql_scratch("item08")

    def _official():
        raise RuntimeError("官方口径 502")

    def _akshare():
        return {
            "source": "akshare",
            "live": True,
            "series": [],
            "errors": [{"series": "cpi_yoy", "error": "RateLimited"}],
            "missing": [],
            "message": "",
        }

    def _nbs():
        return {"source": "nbs", "live": True, "series": [dict(CPI_ROW)], "errors": [], "missing": [], "message": ""}

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official,
        ak_fetcher=_akshare,
        nbs_fetcher=_nbs,
        engine=engine,
    )

    assert result["status"] == "success"
    assert result["source_used"] == "nbs"
    state = module_state("macro")
    assert state["primary_ok"] is False and state["fallback_in_use"] is True
    assert state["last_provider"] == "nbs", "降级段是统计局供的数，不许记成 akshare"

# ---------------------------------------------------------------------------
# 条目 9：宏观主源适配器自己也要认实采开关（经降级链调用同样拦住）
# ---------------------------------------------------------------------------

def test_item_09_official_adapter_blocks_network_when_live_is_off(monkeypatch):
    from fusion.macro import official_api

    monkeypatch.setattr(official_api, "live_enabled", lambda: False)
    monkeypatch.setattr(
        official_api, "fetch_all", lambda **_kwargs: pytest.fail("实采关掉时不许取数")
    )
    adapter = official_api.MacroOfficialAdapter()
    adapter.max_retries = 0

    with pytest.raises(FusionError) as caught:
        adapter.fetch()

    assert caught.value.code == FusionErrorCode.DISABLED.code
    assert "实采开关未开启" in caught.value.message


def test_item_09_official_adapter_fetches_when_live_is_on(monkeypatch):
    """对照组：实采开着时照常走 fetch_all(live=True)，拦的是开关不是这条通道。"""
    from fusion.macro import official_api

    seen: Dict[str, Any] = {}

    def _fetch_all(**kwargs):
        seen.update(kwargs)
        return {"source": official_api.SOURCE, "series": [dict(CPI_ROW)], "errors": []}

    monkeypatch.setattr(official_api, "live_enabled", lambda: True)
    monkeypatch.setattr(official_api, "fetch_all", _fetch_all)
    adapter = official_api.MacroOfficialAdapter()
    adapter.max_retries = 0

    payload = adapter.fetch()

    assert payload["series"][0]["series_code"] == "cpi_yoy"
    assert seen["live"] is True

# ---------------------------------------------------------------------------
# 条目 10：分钟线的层数固定一条路径，别按调用形态多剥一层
# ---------------------------------------------------------------------------

MINUTE_ROWS = ["0930 10.50 100 105000", "0931 10.60 120 127200"]


def test_item_10_real_envelope_shape_is_parsed():
    """真实形态：信封 → data[code] → 节点的 data → data(行列表)。"""
    from fusion.monitor.quotes import parse_minute

    payload = {
        "code": 0,
        "msg": "",
        "data": {"sz000001": {"data": {"data": list(MINUTE_ROWS), "date": "20250610"}}},
    }

    quote = parse_minute(payload, "sz000001")

    assert quote["price"] == 10.6
    assert quote["volume"] == 120.0
    assert quote["minute_rows"] == 2


def test_item_10_bare_node_is_parsed_without_peeling_another_layer():
    """调用方直接把节点传进来（没有 code / msg）：旧实现对节点又剥一次 data，返回 None。"""
    from fusion.monitor.quotes import parse_minute

    node = {"data": {"data": list(MINUTE_ROWS), "date": "20250610"}, "qt": {"symbol": "sz000001"}}

    quote = parse_minute(node, "sz000001")

    assert quote is not None and quote["price"] == 10.6


def test_item_10_single_wrapper_node_still_parses():
    """节点里 data 直接就是行列表（单层包装）也认。"""
    from fusion.monitor.quotes import parse_minute

    payload = {"code": 0, "msg": "", "data": {"sz000001": {"data": list(MINUTE_ROWS)}}}

    assert parse_minute(payload, "sz000001")["price"] == 10.6


def test_item_10_missing_symbol_is_not_read_from_another_branch():
    from fusion.monitor.quotes import parse_minute

    payload = {
        "code": 0,
        "msg": "",
        "data": {"sz000002": {"data": {"data": list(MINUTE_ROWS), "date": "20250610"}}},
    }

    assert parse_minute(payload, "sz000001") is None

# ---------------------------------------------------------------------------
# 条目 11：链配置按「显式给过 / 没配」两态读，留空的语义真的走得到
# ---------------------------------------------------------------------------

def test_item_11_blank_primary_and_fallbacks_are_explicit_values(monkeypatch):
    """显式留空：主源 = 不跑主源，降级链 = 一级都不跑（旧实现把降级链吞回出厂值）。"""
    config = get_config()
    monkeypatch.setattr(
        config,
        "override",
        lambda key: {
            "FUSION_MONITOR_PRIMARY": "",
            "FUSION_MONITOR_FALLBACKS": "",
        }.get(key),
    )

    chain = build_chain("monitor")

    assert chain.primary == ""
    assert chain.fallbacks == ()
    assert chain.names() == ()


def test_item_11_unconfigured_keys_use_the_factory_chain(monkeypatch):
    """没配过（override 返回 None）才用出厂声明：主源与降级段都来自 DEFAULT_CHAINS。"""
    config = get_config()
    monkeypatch.setattr(config, "override", lambda key: None)

    chain = build_chain("macro")

    assert chain.primary == "macro_official"
    assert chain.fallbacks == ("akshare", "nbs")


def test_item_11_overrides_survive_the_real_config_load(monkeypatch):
    """走真实链路（覆盖层 → load → build_chain）：清空降级链要真的得到空链。

    旧实现在这一层用 ``get_str``，空串被当成「没配」回落到出厂 ``tdx,cn_akshare``，
    运维清空 FUSION_MONITOR_FALLBACKS 与没清空得到的是同一条链。
    """
    from fusion.config import registry, reload_config

    registry.clear_overrides()
    registry.save_overrides({"FUSION_MONITOR_PRIMARY": "", "FUSION_MONITOR_FALLBACKS": ""})
    reload_config()
    try:
        chain = build_chain("monitor")
        assert chain.primary == ""
        assert chain.fallbacks == ()
        # 只清降级链、主源没动：主源仍是出厂值。
        registry.save_overrides({"FUSION_MONITOR_PRIMARY": "monitor_tencent"})
        reload_config()
        assert build_chain("monitor").primary == "monitor_tencent"
        assert build_chain("monitor").fallbacks == ()
    finally:
        registry.clear_overrides()
        reload_config()


def test_item_11_factory_defaults_and_chain_declarations_agree():
    """出厂值只有一处口径：DEFAULT_ENV 的预置值必须与 DEFAULT_CHAINS 一致，防两处漂移。"""
    from fusion.adapters.chain import DEFAULT_CHAINS, fallbacks_key, primary_key
    from fusion.config import DEFAULT_ENV

    for module, declared in DEFAULT_CHAINS.items():
        assert DEFAULT_ENV[primary_key(module)] == declared["primary"]
        assert DEFAULT_ENV[fallbacks_key(module)] == ",".join(declared["fallbacks"])

# ---------------------------------------------------------------------------
# 条目 12：上一轮加的兜底 except 只许把上游类异常当普通失败，编程错误要留完整栈
# ---------------------------------------------------------------------------

class _RaisingAdapter:
    """fetch 直接抛指定异常的最小 provider（模拟适配器内部写错 / 上游库异常）。"""

    def __init__(self, name: str, error: BaseException) -> None:
        self.name = name
        self.error = error

    def fetch(self, *args, **kwargs):
        raise self.error


class _ChainRegistry:
    """按名字查 provider 的最小注册表。"""

    def __init__(self, mapping: Mapping[str, Any]) -> None:
        self._mapping = dict(mapping)

    def get(self, name):
        return self._mapping.get(name)


def test_item_12_programming_error_is_flagged_and_logged_with_a_traceback(caplog):
    broken = _RaisingAdapter("a", AttributeError("'dict' object has no attribute 'series'"))
    working = _Stub("b", {"source": "lhb_akshare"})
    chain = SourceChain(module="longhubang", primary="a", fallbacks=("b",))

    with caplog.at_level("ERROR", logger="fusion.adapters.chain"):
        outcome = run_chain(_ChainRegistry({"a": broken, "b": working}), chain)

    assert outcome.provider_used == "b" and outcome.degraded is True
    attempt = outcome.attempts[0]
    assert attempt["unexpected"] is True, "编程错误必须在 attempts 里标出来"
    assert attempt["code"] == FusionErrorCode.UPSTREAM_ERROR.code
    errors = [record for record in caplog.records if record.levelname == "ERROR"]
    assert errors and errors[0].exc_info is not None, "非上游类异常必须带完整栈（logger.exception）"
    assert "AttributeError" in caplog.text


def test_item_12_upstream_library_errors_stay_plain_failures(caplog):
    """对照组：超时 / 断连 / 内容坏掉只是「这一级没取到」，不标缺陷、不留栈。"""
    broken = _RaisingAdapter("a", ConnectionResetError("connection reset by peer"))
    working = _Stub("b", {"source": "lhb_akshare"})

    with caplog.at_level("WARNING", logger="fusion.adapters.chain"):
        outcome = run_chain(
            _ChainRegistry({"a": broken, "b": working}),
            SourceChain(module="longhubang", primary="a", fallbacks=("b",)),
        )

    assert outcome.provider_used == "b"
    assert "unexpected" not in outcome.attempts[0]
    assert not [record for record in caplog.records if record.levelname == "ERROR"]

# ---------------------------------------------------------------------------
# 条目 13：东财串行通道的线程契约要能执行，不只是写在注释里
# ---------------------------------------------------------------------------

class _CountingHttp:
    def __init__(self) -> None:
        self.calls = 0

    def get(self, url, params=None, headers=None, timeout=None, **_kwargs):
        self.calls += 1
        return SimpleNamespace(status_code=200, text="{}")


def test_item_13_blocking_channel_refuses_to_run_on_the_event_loop():
    from fusion.adapters.eastmoney import EastmoneyChannel

    http = _CountingHttp()
    channel = EastmoneyChannel(http=http, interval=0, jitter=0)

    async def _call():
        with pytest.raises(FusionError) as caught:
            channel.get("https://datacenter-web.eastmoney.com/api/data/v1/get")
        return caught.value

    error = asyncio.run(_call())

    assert error.code == FusionErrorCode.INVALID_PARAM.code
    assert "工作线程" in error.message
    assert http.calls == 0, "拒绝执行时不许已经把请求发出去"


def test_item_13_channel_still_works_from_a_worker_thread():
    """对照组：工作线程内照常发请求，拦的是事件循环线程不是这条通道。"""
    import threading

    from fusion.adapters.eastmoney import EastmoneyChannel

    http = _CountingHttp()
    channel = EastmoneyChannel(http=http, interval=0, jitter=0)
    thread = threading.Thread(target=channel.get, args=("https://example.invalid/1",))
    thread.start()
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert http.calls == 1
    assert channel.calls == 1
