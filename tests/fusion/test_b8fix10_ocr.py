"""OCR 复验意见的逐条钉住用例：每条以意见里的稳定事实为准，退回修前代码必须红。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from fusion.adapters import FusionAdapter, FusionAdapterRegistry, FusionError, FusionErrorCode, SourceChain


def _minute_payload(code: str, price: str = "1500 10.60 120 127200") -> Dict[str, Any]:
    return {"code": 0, "msg": "", "data": {code: {"data": {"data": [price], "date": "20261106"}}}}


class _MinuteHttp:
    """腾讯分钟线替身：按 ``code`` 参数回一份最小响应，记下每一次请求的代码。"""

    def __init__(self, fail: Any = ()) -> None:
        self.calls: List[str] = []
        self._fail = set(fail)

    def get(self, url: str, params=None, **_kwargs):
        code = str((params or {}).get("code"))
        self.calls.append(code)
        if code in self._fail:
            return SimpleNamespace(status_code=500, content=b"", text="")
        body = json.dumps(_minute_payload(code))
        return SimpleNamespace(status_code=200, content=body.encode("utf-8"), text=body)


# ---------------------------------------------------------------------------
# 条目 4：段外代码不许被拼成一个像合法代码的字符串，也不许静默消失
# ---------------------------------------------------------------------------

OUT_OF_SEGMENT = ["700001", "140001", "170001", "190001", "201001", "210001"]


def test_item_04_out_of_segment_code_never_becomes_a_literal_none_code():
    """段位表判不出来的六位代码回空串：拼成 ``"None700001"`` 就等于造一只不存在的标的。"""
    from fusion.monitor.quotes import tencent_code

    built = {body: tencent_code(body) for body in OUT_OF_SEGMENT}

    assert set(built.values()) == {""}, built
    assert not [code for code in built.values() if "none" in code.lower()]


def test_item_04_whole_batch_failure_keeps_the_unreadable_symbols():
    """读得出的那些全失败时，段外代码也不许从 ``details.missing`` 里消失。"""
    from fusion.monitor import quotes

    adapter = quotes.MonitorTencentAdapter(http=_MinuteHttp(fail=["sh600519"]), with_ticks=False)
    adapter.max_retries = 0

    with pytest.raises(FusionError) as caught:
        adapter.fetch(["600519", "700001"])

    assert caught.value.code == FusionErrorCode.UPSTREAM_ERROR.code
    # 「一只都没取到」那条异常里 ``missing`` 一直是带交易所前缀的请求代码（既有断言钉住），
    # 段外代码另用 ``unreadable`` 交出去：两个形状不混在一张清单里。
    assert caught.value.details.get("missing") == ["sh600519"]
    assert caught.value.details.get("unreadable") == ["700001"]
    assert caught.value.details.get("not_a_code") == []


def test_item_04_out_of_segment_code_is_not_sent_to_tencent():
    from fusion.monitor import quotes

    http = _MinuteHttp()
    adapter = quotes.MonitorTencentAdapter(http=http, with_ticks=False)
    adapter.max_retries = 0

    adapter.fetch(["600519", "700001"])

    assert http.calls == ["sh600519"]


def test_item_04_unreadable_symbol_is_reported_in_the_missing_list():
    """没进请求的标的必须出现在缺值清单里：否则「少了一只」与「没点名」长得一样。"""
    from fusion.monitor import quotes

    adapter = quotes.MonitorTencentAdapter(http=_MinuteHttp(), with_ticks=False)
    adapter.max_retries = 0

    payload = adapter.fetch(["600519", "700001"])

    assert payload[quotes.MISSING_KEY] == ["700001"]
    assert set(payload) == {"600519", quotes.MISSING_KEY}


def test_item_04_missing_list_keeps_one_shape_only():
    """缺值清单与行情键同口径：元素一律是六位代码文本，不混入原始入参。"""
    from fusion.monitor import quotes

    adapter = quotes.MonitorTencentAdapter(http=_MinuteHttp(), with_ticks=False)
    adapter.max_retries = 0

    payload = adapter.fetch(["600519", "700001", "73800001", "ABC"])

    assert payload[quotes.MISSING_KEY] == ["700001"]
    assert all(item.isdigit() and len(item) == 6 for item in payload[quotes.MISSING_KEY])


def test_item_04_symbol_without_a_six_digit_body_is_logged(caplog):
    """连六位本体都没有的入参不是「这一只没读数」，但也不许无声跳过。"""
    from fusion.monitor import quotes

    adapter = quotes.MonitorTencentAdapter(http=_MinuteHttp(), with_ticks=False)
    adapter.max_retries = 0

    with caplog.at_level("WARNING", logger="fusion.monitor.quotes"):
        adapter.fetch(["600519", "ABC"])

    assert "不是六位代码" in caplog.text
    assert "ABC" in caplog.text


def test_item_04_all_unreadable_symbols_fail_with_the_list_in_details():
    """全部判不出来时仍按入参错误报出，缺的标的一条不落地写进 ``details``。"""
    from fusion.monitor import quotes

    http = _MinuteHttp()
    adapter = quotes.MonitorTencentAdapter(http=http, with_ticks=False)
    adapter.max_retries = 0

    with pytest.raises(FusionError) as caught:
        adapter.fetch(["700001", "210001"])

    assert http.calls == []
    assert caught.value.code == FusionErrorCode.INVALID_PARAM.code
    assert caught.value.details.get("missing") == []
    assert caught.value.details.get("unreadable") == ["700001", "210001"]
    assert caught.value.details.get("not_a_code") == []


# ---------------------------------------------------------------------------
# 条目 1：先于买卖分区标题出现的席位行不许静默丢弃
# ---------------------------------------------------------------------------

SSE_SEATS_WITHOUT_HEADERS = [
    "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
    "(1) 600569 安阳钢铁 10.18% 113800476 20849.10",
    "证券代码: 600569 证券简称: 安阳钢铁",
    "(1) 某证券营业部          1234.00",
    "(2) 另一家证券营业部       5678.00",
]

SSE_NORMAL_LAYOUT = [
    *SSE_SEATS_WITHOUT_HEADERS[:3],
    "买入营业部名称",
    "(1) 某证券营业部          1234.00",
]


def test_item_01_seat_rows_before_any_section_header_are_counted():
    """没有分区标题时这些行不归位，但条数必须记下来：否则整块与「没有席位」同形。"""
    from fusion.longhubang.exchange import parse_sse_file

    blocks = parse_sse_file(SSE_SEATS_WITHOUT_HEADERS)

    assert blocks[0]["records"] == []
    assert blocks[0]["seats_unmatched"] == 2


def test_item_01_structural_change_is_logged_where_it_used_to_be_silent(caplog):
    from fusion.longhubang.exchange import parse_sse_file

    with caplog.at_level("WARNING", logger="fusion.longhubang.exchange"):
        parse_sse_file(SSE_SEATS_WITHOUT_HEADERS)

    assert "没有买卖分区标题" in caplog.text
    assert "600569" in caplog.text


def test_item_01_normal_layout_reports_zero_unmatched():
    """口径锁：版式正常时这个计数为 0，席位照常归位。"""
    from fusion.longhubang.exchange import parse_sse_file

    blocks = parse_sse_file(SSE_NORMAL_LAYOUT)

    assert blocks[0]["seats_unmatched"] == 0
    assert blocks[0]["seats_parsed"] is True


class _SseFileHttp:
    """上交所每日交易信息替身：只回这一份文件，别家交易所不参与。"""

    def __init__(self, lines: List[str]) -> None:
        self._lines = lines

    def get(self, url: str, params=None, headers=None, timeout=None):
        text = "cb(" + json.dumps({"fileContents": list(self._lines)}, ensure_ascii=False) + ")"
        return SimpleNamespace(status_code=200, text=text, content=text.encode("utf-8"))


def test_item_01_adapter_row_carries_the_unmatched_count():
    """端到端：版式变了的那只票在榜单行上留下条数，与「这次没取席位」分得开。"""
    from fusion.config import FusionConfig
    from fusion.longhubang.exchange import ExchangeLhbAdapter

    adapter = ExchangeLhbAdapter(
        FusionConfig({"FUSION_ENABLE_LONGHUBANG": "true"}),
        http=_SseFileHttp(SSE_SEATS_WITHOUT_HEADERS),
        interval_sec=0.0,
    )
    adapter.max_retries = 0

    rows, _records = adapter._fetch_sse("2026-11-06", 5, True)

    assert rows[0]["seats_unmatched"] == 2
    assert rows[0]["seats_missing"] is True


# ---------------------------------------------------------------------------
# 条目 2：主源只取到一部分时，早退路径也要更新运行态
# ---------------------------------------------------------------------------

class _PrimaryStub(FusionAdapter):
    """盯盘主源替身：返回预置载荷，名字与模块按链路约定写死。"""

    module = "monitor"

    def __init__(self, name: str, payload: Dict[str, Any]) -> None:
        super().__init__(_config(), max_retries=0, backoff_base=0.0)
        self.name = name
        self.payload = payload
        self.calls = 0

    def _fetch(self, symbols, **_kwargs):
        self.calls += 1
        return dict(self.payload)


def _config(**values: str):
    from fusion.config import FusionConfig

    base = {"FUSION_ENABLE_MONITOR": "true"}
    base.update(values)
    return FusionConfig(base)


def _registry(*adapters: FusionAdapter) -> FusionAdapterRegistry:
    registry = FusionAdapterRegistry()
    for adapter in adapters:
        registry.register(adapter)
    return registry


def _chained(primary_payload: Dict[str, Any], fallback: Any = None):
    from fusion.monitor import quotes
    from fusion.monitor.tick import ChainedQuoteSource

    primary = _PrimaryStub(quotes.NAME, primary_payload)
    source = ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary=quotes.NAME, fallbacks=("tdx",)),
        registry=_registry(primary),
        fallback=fallback,
    )
    return source, primary


def test_item_02_partial_primary_marks_the_runtime_as_not_healthy():
    """主源给了一只、缺了另一只：运行态不许还是全绿（``run_chain`` 那一步只看有返回）。"""
    from fusion.adapters import module_state
    from fusion.monitor import quotes

    source, _primary = _chained(
        {"600519": {"price": 1688.0, "source": quotes.NAME}, quotes.MISSING_KEY: ["000002"]}
    )

    quotes_payload = source.fetch(["600519", "000002"])

    state = module_state("monitor")
    assert quotes_payload["600519"]["price"] == 1688.0
    assert state["primary_ok"] is False
    # 没有任何降级源供数：这一条不许记成「降级在跑」。
    assert state["fallback_in_use"] is False
    assert source.last_degraded is False
    assert source.last_missing == ["000002"]


def test_item_02_full_primary_coverage_stays_healthy():
    """口径锁：一只不缺的那一轮仍是全绿，不许因为改这一支就一律记残缺。"""
    from fusion.adapters import module_state
    from fusion.monitor import quotes

    source, _primary = _chained({"600519": {"price": 1688.0, "source": quotes.NAME}})

    source.fetch(["600519"])

    state = module_state("monitor")
    assert state["primary_ok"] is True
    assert state["fallback_in_use"] is False


# ---------------------------------------------------------------------------
# 条目 5：降级行情一条 ``source`` 标签都没有时，来源不许留空
# ---------------------------------------------------------------------------

class _BareFallback:
    """降级段桩：行情能取到，但节点上一个 ``source`` 标签都没有。"""

    def __init__(self, quotes: Dict[str, Any]) -> None:
        self.quotes = quotes
        self.calls = 0

    def fetch(self, symbols):
        self.calls += 1
        return dict(self.quotes)


def _primary_that_fails():
    """主源这一轮没给行情：走降级段，且缺值标签是空的。"""
    from fusion.monitor import quotes

    return {quotes.MISSING_KEY: []}


def _bare_degraded_source():
    fallback = _BareFallback({"600519": {"price": 1688.0}, "000002": {"price": 9.9}})
    source, _primary = _chained(_primary_that_fails(), fallback)
    return source, fallback


def test_item_05_degraded_round_without_source_tags_reports_the_declared_sources():
    """``source_used`` 与 ``degraded`` 不许一个空一个有值：空的那个上屏只能写占位词。"""
    from fusion.adapters import module_state

    source, fallback = _bare_degraded_source()

    source.fetch(["600519", "000002"])

    assert fallback.calls == 1
    assert source.last_degraded is True
    assert source.last_source == "tdx"
    assert module_state("monitor")["last_source"] == "tdx"


def test_item_05_named_sources_still_win_over_the_declared_list():
    """口径锁：节点带着真来源时仍报真来源，不被声明表顶替。"""
    fallback = _BareFallback({"600519": {"price": 1688.0, "source": "cn_akshare"}})
    source, _primary = _chained(_primary_that_fails(), fallback)

    source.fetch(["600519"])

    assert source.last_source == "cn_akshare"


def test_item_05_tick_message_names_the_source_instead_of_a_placeholder(monkeypatch, monitor_engine):
    """上屏那一句点名真实来源：来源为空时旧写法只能写「备用源」这个占位词。"""
    from fusion.monitor import tick, watch

    monkeypatch.setattr(tick, "get_config", lambda *args, **kwargs: _config(FUSION_MONITOR_LIVE="true"))
    watch.save_watch("u1", {"symbol": "600519"}, engine=monitor_engine)
    source, _fallback = _bare_degraded_source()

    result = tick.run_tick(
        user_id="u1",
        engine=monitor_engine,
        live=True,
        source=source,
        now=datetime(2026, 10, 22, 2, 0, tzinfo=timezone.utc),
    )

    assert result["scanned"] == 1
    assert result["degraded"] is True
    assert result["source_used"] == "tdx"
    assert "备用源" not in result["message"]
    assert "tdx" in result["message"]


# ---------------------------------------------------------------------------
# 条目 3：LPR 这条序列要翻页，不许只留第一页的两年
# ---------------------------------------------------------------------------

def _lpr_rows(months: int, start_year: int = 2026) -> List[Dict[str, Any]]:
    """按交易日倒序生成 ``months`` 个月的 LPR 行：每月 20 日一条。"""
    rows: List[Dict[str, Any]] = []
    year, month = start_year, 12
    for _ in range(months):
        rows.append({"TRADE_DATE": f"{year}-{month:02d}-20", "LPR1Y": 3.0, "LPR5Y": 3.6})
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return rows


class _LprChannel:
    """东财数据中心替身：按 ``pageNumber`` / ``pageSize`` 切片返回，并记下每一次请求。"""

    def __init__(self, rows: List[Dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: List[Dict[str, Any]] = []

    def get(self, url: str, params=None, **_kwargs):
        params = dict(params or {})
        self.calls.append(params)
        page = int(params.get("pageNumber") or 1)
        size = int(params.get("pageSize") or 24)
        chunk = self.rows[(page - 1) * size : page * size]
        body = json.dumps({"success": True, "result": {"data": chunk} if chunk else None})
        return SimpleNamespace(status_code=200, text=body, content=body.encode("utf-8"))


def test_item_03_lpr_history_is_read_across_pages():
    """一页 24 条只够两年：要覆盖十年月度读数就得翻页，榜首那一页不是整条序列。"""
    from fusion.macro import official_api

    channel = _LprChannel(_lpr_rows(130))

    rows = official_api.fetch_lpr(channel=channel)

    assert len(rows) == official_api.EASTMONEY_LPR_HISTORY_MONTHS
    assert [int(call["pageNumber"]) for call in channel.calls] == [1, 2, 3, 4, 5]
    assert len({row["period_code"] for row in rows}) == len(rows)


def test_item_03_lpr_stops_at_the_short_last_page():
    """最后一页不满就不再往后翻：多打一次请求等于白吃一次限流令牌。"""
    from fusion.macro import official_api

    channel = _LprChannel(_lpr_rows(27))

    rows = official_api.fetch_lpr(channel=channel)

    assert len(rows) == 27
    assert len(channel.calls) == 2


def test_item_03_a_null_result_page_ends_paging_instead_of_failing():
    """第二页给 ``result: null`` 是「没有下一页」：按末页收尾，不许把整条序列判失败。"""
    from fusion.macro import official_api

    class _NullAfterFirst:
        def __init__(self) -> None:
            self.calls: List[str] = []
            self.rows = _lpr_rows(24)

        def get(self, url, params=None, **_kwargs):
            params = dict(params or {})
            self.calls.append(params["pageNumber"])
            chunk = self.rows if params["pageNumber"] == "1" else None
            body = json.dumps({"success": True, "result": {"data": chunk} if chunk else None})
            return SimpleNamespace(status_code=200, text=body, content=body.encode("utf-8"))

    channel = _NullAfterFirst()

    rows = official_api.fetch_lpr(channel=channel)

    assert len(rows) == 24
    assert channel.calls == ["1", "2"]


def test_item_03_single_short_page_costs_one_request():
    """口径锁：只有一页读数时仍然只打一次请求，取值口径不变。"""
    from fusion.macro import official_api

    channel = _LprChannel(_lpr_rows(3))

    rows = official_api.fetch_lpr(channel=channel)

    assert len(rows) == 3
    assert len(channel.calls) == 1


def test_item_03_first_page_without_a_data_list_still_fails_loud():
    """口径锁：第一页就没有 data 列表是结构错误，不许折成「这条序列这次没取到」。"""

    class _Broken:
        def get(self, url, params=None, **_kwargs):
            body = json.dumps({"success": True, "result": None})
            return SimpleNamespace(status_code=200, text=body, content=body.encode("utf-8"))

    from fusion.macro import official_api

    with pytest.raises(ValueError) as caught:
        official_api.fetch_lpr(channel=_Broken())

    assert "没有 data 列表" in str(caught.value)


def test_item_03_parse_lpr_reports_a_null_result_as_a_structure_error():
    """口径锁：``result`` 为 null 时报结构错误（ValueError），不许抛 AttributeError。"""
    from fusion.macro.official_api import parse_lpr

    with pytest.raises(ValueError) as caught:
        parse_lpr({"success": True, "result": None})

    assert "没有 data 列表" in str(caught.value)
