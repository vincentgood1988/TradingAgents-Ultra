"""D1-FIX5：8 条 OCR 意见逐条定性的回归用例。

每条用例钉住一条意见：判为真问题的那些，用例在修好之前的代码上跑必须红；
判为口径锁的那些，用例钉住「改完这一支之后另一支不许跟着变」的契约。
"""

from __future__ import annotations

import importlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Sequence

import pytest

from fusion.adapters import chain as chain_mod
from fusion.adapters import http as fusion_http
from fusion.adapters.errors import FusionError, FusionErrorCode
from fusion.adapters import FusionAdapter, FusionAdapterRegistry
from fusion.config import FusionConfig
from fusion.monitor import quotes as quotes_mod


# ---------------------------------------------------------------------------
# 条目 1：``get_json`` 只捕 JSON 解析那一步的 ValueError
# ---------------------------------------------------------------------------

class _TextBoomResponse:
    """响应对象本身不满足契约：正文属性一读就抛 TypeError，也没有 content 兜底。"""

    status_code = 200
    content = None
    encoding = "utf-8"

    @property
    def text(self) -> str:
        raise TypeError("正文属性不是字符串")


def test_item_01_a_malformed_response_object_is_not_reported_as_bad_json():
    """``TypeError`` 从解码里漏出来是适配器侧的契约缺陷，不许归成「上游不是 JSON」。"""
    http = SimpleNamespace(get=lambda *a, **k: _TextBoomResponse())

    with pytest.raises(TypeError):
        fusion_http.get_json(http, "https://example.invalid/quote", provider="probe")


def test_item_01_a_body_that_is_not_json_is_still_an_upstream_error():
    """口径锁：正文真不是 JSON 时错误码与措辞不变。"""
    http = SimpleNamespace(get=lambda *a, **k: SimpleNamespace(status_code=200, content=b"<html>"))

    with pytest.raises(FusionError) as excinfo:
        fusion_http.get_json(http, "https://example.invalid/quote", provider="probe")

    assert excinfo.value.code == FusionErrorCode.UPSTREAM_ERROR.code
    assert excinfo.value.message == "响应不是 JSON"


def test_item_01_a_bytes_body_still_decodes_without_a_type_error():
    """口径锁：``response_text`` 吞掉的 ``TypeError`` 不再从这里第二次抛出去。"""
    http = SimpleNamespace(
        get=lambda *a, **k: SimpleNamespace(status_code=200, content=b'{"ok": true}')
    )

    assert fusion_http.get_json(http, "https://example.invalid/quote") == {"ok": True}


# ---------------------------------------------------------------------------
# 条目 2：缺口回填的键要与行情键同口径，补到的数据才落进正确的槽位
# ---------------------------------------------------------------------------

class _FallbackSource:
    """降级段替身：按预置字典回行情，并记下被问过哪些标的。"""

    def __init__(self, payload: Mapping[str, Any]) -> None:
        self.payload = dict(payload)
        self.asked: List[List[str]] = []

    def fetch(self, symbols: Sequence[str]) -> Dict[str, Any]:
        self.asked.append([str(item) for item in symbols])
        wanted = {quotes_mod.tencent_code(str(item)) for item in symbols}
        return {
            key: dict(value)
            for key, value in self.payload.items()
            if not wanted or quotes_mod.tencent_code(key) in wanted
        }


class _PrimaryAdapter(FusionAdapter):
    """主源替身：固定吐一份载荷，``MISSING_KEY`` 就是它明说取不到的标的。"""

    module = "monitor"

    def __init__(self, payload: Mapping[str, Any]) -> None:
        super().__init__(
            FusionConfig({"FUSION_ENABLE_MONITOR": "true"}), max_retries=0, backoff_base=0.0
        )
        self.payload = dict(payload)
        self.name = quotes_mod.NAME

    def _fetch(self, symbols, **_kwargs):
        return dict(self.payload)


def _chained_quotes(payload: Mapping[str, Any], fallback: Any) -> Any:
    from fusion.adapters import FusionAdapterRegistry
    from fusion.adapters.chain import SourceChain
    from fusion.monitor.tick import ChainedQuoteSource

    registry = FusionAdapterRegistry()
    registry.register(_PrimaryAdapter(payload))
    return ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary=quotes_mod.NAME, fallbacks=("tdx",)),
        registry=registry,
        fallback=fallback,
    )


def test_item_02_the_filled_quote_lands_in_the_slot_the_gap_named():
    """降级段用带前缀的键回数据时，补到的那只必须落在缺口点名的六位槽位上。"""
    fallback = _FallbackSource({"sz000002": {"price": 9.9, "source": "tdx"}})
    source = _chained_quotes(
        {
            "600519": {"price": 1688.0, "source": quotes_mod.NAME},
            quotes_mod.MISSING_KEY: ["000002"],
        },
        fallback,
    )

    payload = source.fetch(["600519", "000002"])

    assert fallback.asked == [["000002"]]
    assert set(payload) == {"600519", "000002"}, "补到的数据落在没人读的键上，等于补了个空"
    assert payload["000002"]["price"] == 9.9
    assert source.last_missing == []


def test_item_03_the_merged_quote_keeps_one_slot_per_symbol():
    """同一只票不许因为键的写法不同而各占一格，主源已给的读数也不许被回填顶掉。"""
    fallback = _FallbackSource(
        {
            "sh600519": {"price": 1.0, "source": "tdx"},
            "000002.SZ": {"price": 9.9, "source": "tdx"},
        }
    )
    source = _chained_quotes(
        {
            "600519": {"price": 1688.0, "source": quotes_mod.NAME},
            quotes_mod.MISSING_KEY: ["000002"],
        },
        fallback,
    )

    payload = source.fetch(["600519", "000002"])

    assert set(payload) == {"600519", "000002"}
    assert payload["600519"]["price"] == 1688.0, "主源给出的读数一条都不许动"
    assert payload["000002"]["price"] == 9.9


# ---------------------------------------------------------------------------
# 条目 4：缺口覆盖按实际返回的行情算，不按回填的那一份算
# ---------------------------------------------------------------------------

def test_item_04_coverage_is_judged_against_the_quotes_that_are_returned():
    """返回体里已经有这只的读数，就不许再把它报成缺口。"""
    fallback = _FallbackSource({"000002": {"price": 9.9, "source": "tdx"}})
    source = _chained_quotes(
        {
            # 上游一边把 600519 列进缺口、一边又给了它一份读数（缓存行 / 上一级合并来的行）。
            "600519": {"price": 1688.0, "source": quotes_mod.NAME},
            quotes_mod.MISSING_KEY: ["600519", "000003"],
        },
        fallback,
    )

    payload = source.fetch(["600519", "000002", "000003"])

    assert payload["600519"]["price"] == 1688.0
    assert source.last_missing == ["000003"], "交出去的行情里有这只，缺值清单里就不该有它"


# ---------------------------------------------------------------------------
# 条目 5：一轮的取数读数只有一个写入点，读数不许从上一轮带过来
# ---------------------------------------------------------------------------

class _StaleSource:
    """取数对象替身：读数停在上一轮，声明了清空钩子，取数时自己不刷新读数。"""

    def __init__(self) -> None:
        self.last_source = "tdx"
        self.last_degraded = True
        self.last_missing = ["000002"]
        self.resets = 0

    def reset_round(self) -> None:
        self.resets += 1
        self.last_source = ""
        self.last_degraded = False
        self.last_missing = []

    def fetch(self, symbols: Sequence[str]) -> Dict[str, Any]:
        return {"600519": {"price": 1688.0, "source": "monitor_tencent"}}


def test_item_05_round_readings_are_cleared_before_the_fetch(monkeypatch, monitor_engine):
    """读数写在对象上：取数之前先清，上一轮的缺口名单不许出现在这一轮的上屏字典里。"""
    from fusion.monitor import tick, watch

    monkeypatch.setattr(
        tick, "get_config", lambda *args, **kwargs: FusionConfig({"FUSION_ENABLE_MONITOR": "true"})
    )
    watch.save_watch("u1", {"symbol": "600519"}, engine=monitor_engine)
    fetcher = _StaleSource()

    result = tick.run_tick(
        user_id="u1",
        engine=monitor_engine,
        live=True,
        source=fetcher,
        now=datetime(2026, 10, 22, 2, tzinfo=timezone.utc),
    )

    assert fetcher.resets >= 1, "取数对象声明了清空钩子，取数之前必须先清"
    assert result["missing"] == []
    assert result["degraded"] is False
    assert result["source_used"] == ""


def test_item_05_a_round_without_fetch_publishes_empty_readings(monkeypatch, monitor_engine):
    """口径锁：注入行情的那一轮同样有点名的读数（空来源、未降级、无缺口），只是取值为空。"""
    from fusion.monitor import tick, watch

    monkeypatch.setattr(
        tick, "get_config", lambda *args, **kwargs: FusionConfig({"FUSION_ENABLE_MONITOR": "true"})
    )
    watch.save_watch("u1", {"symbol": "600519"}, engine=monitor_engine)

    result = tick.run_tick(
        user_id="u1",
        quotes={"600519": {"price": 1900.0}},
        engine=monitor_engine,
        live=False,
        now=datetime(2026, 10, 22, 2, tzinfo=timezone.utc),
    )

    assert result["scanned"] == 1
    assert result["missing"] == []
    assert result["degraded"] is False
    assert result["source_used"] == ""


# ---------------------------------------------------------------------------
# 条目 6：字段数够但价不是数的逐笔行不算读数
# ---------------------------------------------------------------------------

#: 一页三条：价那一格全是文字（整页垃圾页），字段数都是 7。
TICK_ALL_GARBAGE = 'detail=[0, "0/09:30/一/garbage/100/100.00/B|1/09:31/二/garbage/100/100.00/S"]'

#: 一条真读数 + 一条价不是数的行。
TICK_WITH_ONE_GARBAGE = 'detail=[0, "0/09:30/1688.00/0.00/100/100.00/B|1/09:31/错/0.00/100/100.00/S"]'


class _TickHttp:
    """逐笔接口替身：不论问哪只都回同一页正文。"""

    def __init__(self, body: str) -> None:
        self.body = body

    def get(self, url: str, params: Any = None, headers: Any = None, timeout: Any = None):
        return SimpleNamespace(status_code=200, text=self.body, content=self.body.encode("utf-8"))


def test_item_06_a_page_of_unreadable_prices_is_a_structure_mismatch():
    """整页七个字段都在、价都不是数：这是结构破损，不是「今日有 2 笔成交」。"""
    assert quotes_mod.parse_ticks(TICK_ALL_GARBAGE) is None


def test_item_06_the_garbage_row_is_skipped_next_to_the_readable_ones(caplog):
    """混着一页时只丢那一行，真读数照旧留着，并留一条警告。"""
    with caplog.at_level("WARNING", logger=quotes_mod.logger.name):
        records = quotes_mod.parse_ticks(TICK_WITH_ONE_GARBAGE)

    assert records is not None
    assert [row["time"] for row in records] == ["09:30"]
    assert any("价不是数" in record.getMessage() for record in caplog.records), (
        [record.getMessage() for record in caplog.records]
    )


def test_item_06_a_non_finite_price_still_leaves_a_record():
    """口径锁：价是数但非有限（``1e999``）仍是读数，只是值按缺值处理，不许一起当垃圾丢掉。"""
    records = quotes_mod.parse_ticks('detail=[0, "0/09:30/1e999/0.00/1/100.00/B"]')

    assert records is not None and len(records) == 1
    assert records[0]["price"] is None


def test_item_06_a_readable_turnover_with_an_unreadable_price_is_marked_missing():
    """摘要按缺失标记：价读不出来的一笔不许带着一份「完整读数」交出去。"""
    adapter = quotes_mod.MonitorTencentAdapter(http=_TickHttp('detail=[0, "0/09:30/1e999/0.00/1/100.00/B"]'))
    adapter.max_retries = 0

    summary = adapter._tick_summary("sh600519")

    assert summary["count"] == 1
    assert summary["buy_amount"] == 100.0
    assert summary["missing"] is True


# ---------------------------------------------------------------------------
# 条目 7：链上没有主源时，取数成功不记「在走降级」
# ---------------------------------------------------------------------------

class _HitAdapter(FusionAdapter):
    """降级段适配器替身：固定回一份行情。"""

    module = "monitor"

    def __init__(self, name: str = "tdx") -> None:
        super().__init__(
            FusionConfig({"FUSION_ENABLE_MONITOR": "true"}), max_retries=0, backoff_base=0.0
        )
        self.name = name

    def _fetch(self, symbols, **_kwargs):
        return {"600519": {"price": 1688.0, "source": self.name}}


def test_item_07_a_chain_without_a_primary_is_not_recorded_as_degraded():
    """``primary=""`` 的链上取数成功，运行态既不是「主源失手」也不是「降级在跑」。"""
    chain = chain_mod.SourceChain(module="probe", primary="", fallbacks=("fallback_a",))
    registry = FusionAdapterRegistry()
    registry.register(_HitAdapter("fallback_a"))
    chain_mod.reset_state()

    outcome = chain_mod.run_chain(registry, chain, ["600519"])

    assert outcome.source_used == "fallback_a", "来源照实写这一级自己报的名字"
    assert outcome.degraded is False
    state = chain_mod.module_state("probe")
    assert state["primary_ok"] is None, "没有主源可成，这一项不适用"
    assert state["fallback_in_use"] is False
    assert state["last_source"] == "fallback_a"
    assert state["last_role"] == chain_mod.ROLE_FALLBACK


def test_item_07_the_health_facts_of_such_a_chain_are_not_a_degrade_signal():
    """健康检查读同一份链事实：只跑降级链且取数成功的一轮不许被算成降级。"""
    chain = chain_mod.SourceChain(module="monitor", primary="", fallbacks=("tdx",))
    registry = FusionAdapterRegistry()
    registry.register(_HitAdapter("tdx"))
    chain_mod.reset_state()

    chain_mod.run_chain(registry, chain, ["600519"])

    health_router = importlib.import_module("api.fusion.router")
    facts = health_router.chain_facts(chain)

    assert facts["primary_ok"] is None
    assert facts["fallback_in_use"] is False
    assert facts["last_source"] == "tdx"
    # 判降级的两个条件都在这份链事实上判一次，与端点里的写法同一口径。
    assert any(bool(item.get("fallback_in_use")) for item in (facts,)) is False
    assert any(item.get("primary_ok") is False for item in (facts,)) is False


def test_item_07_a_degraded_leg_under_a_real_primary_is_still_recorded():
    """口径锁：配了主源、主源失手、降级段供数时，运行态照旧记「降级在跑」。"""
    chain = chain_mod.SourceChain(module="probe2", primary="primary_x", fallbacks=("fallback_b",))
    registry = FusionAdapterRegistry()
    registry.register(_HitAdapter("fallback_b"))
    chain_mod.reset_state()

    chain_mod.run_chain(registry, chain, ["600519"])

    state = chain_mod.module_state("probe2")
    assert state["primary_ok"] is False
    assert state["fallback_in_use"] is True


def test_item_07_remember_degraded_keeps_the_same_caliber():
    """同一把尺子：``remember_degraded`` 在无主源的链上也不写「降级在跑」。"""
    chain = chain_mod.SourceChain(module="probe3", primary="", fallbacks=("tdx",))
    chain_mod.reset_state()

    chain_mod.remember_degraded(chain, source_used="tdx")

    state = chain_mod.module_state("probe3")
    assert state["primary_ok"] is None
    assert state["fallback_in_use"] is False
    assert state["last_source"] == "tdx"


# ---------------------------------------------------------------------------
# 条目 8：状态码缺失不是 200
# ---------------------------------------------------------------------------

class _StatuslessHttp:
    """央视页替身：正文是空的壳页，状态码由用例给（可以缺、也可以是 0）。"""

    def __init__(self, status: Optional[int]) -> None:
        self.status = status
        self.calls = 0

    def get(self, url: str, **kwargs: Any):
        self.calls += 1
        body = "<html><body><div>页面正在生成</div></body></html>"
        if self.status is None:
            return SimpleNamespace(text=body, content=body.encode("utf-8"))
        return SimpleNamespace(status_code=self.status, text=body, content=body.encode("utf-8"))


def _cctv_adapter(http: Any) -> Any:
    from fusion.news import collector, platforms

    adapter = collector.CctvAdapter(
        platforms.platform("cctv"),
        http=http,
        interval_sec=0.001,
        config=FusionConfig({"FUSION_ENABLE_NEWS": "true"}),
    )
    adapter.max_retries = 0
    return adapter


@pytest.mark.parametrize("status", [None, 0])
def test_item_08_a_missing_status_code_is_not_treated_as_a_successful_page(status, caplog):
    """状态码缺失（None / 0）不是 200：不许落进「页面解析不出条目」那一支。"""
    from fusion.news import collector

    adapter = _cctv_adapter(_StatuslessHttp(status))

    with caplog.at_level("WARNING", logger=collector.logger.name):
        with pytest.raises(FusionError) as excinfo:
            adapter.fetch(5)

    assert excinfo.value.code == FusionErrorCode.UPSTREAM_ERROR.code
    assert "无状态码" in excinfo.value.message
    messages = [record.getMessage() for record in caplog.records]
    assert any("没有可用状态码" in message for message in messages), messages
    assert not any("解析不出条目" in message for message in messages), messages


def test_item_08_a_missing_status_code_still_falls_back_to_the_earlier_day():
    """口径锁：缺状态码那一天只作废那一天，更早一天的页面照常取（回退次数不变）。"""
    from fusion.news import collector

    good = (
        "<html><body><ul>"
        '<li><a href="https://tv.cctv.com/2026/11/06/VIDEa.shtml" '
        'title="[视频]中央发出通知 部署代表选举工作">x</a></li>'
        "</ul></body></html>"
    )

    class _FirstDayBroken:
        def __init__(self) -> None:
            self.calls = 0

        def get(self, url: str, **kwargs: Any):
            self.calls += 1
            if self.calls == 1:
                return SimpleNamespace(text="", content=b"")
            return SimpleNamespace(status_code=200, text=good, content=good.encode("utf-8"))

    http = _FirstDayBroken()
    adapter = _cctv_adapter(http)

    items = adapter.fetch(5)

    assert http.calls == 2
    assert items and "中央发出通知" in items[0]["title"]
