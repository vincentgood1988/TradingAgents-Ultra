"""D1 门禁 16 条复核意见的判别性用例：每条一个 ``test_item_NN_`` 前缀。"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List

import pytest

from macro_data import series_row


# ---------------------------------------------------------------------------
# 条目 1：宏观主源适配器把注入的统计局取数函数送到统计局那条腿
# ---------------------------------------------------------------------------

def test_item_01_adapter_hands_the_injected_fetcher_to_the_statistics_leg(monkeypatch):
    """构造参数里的 ``nbs_fetcher`` 要一路走到统计局那条腿，不许死在适配器里。"""
    from fusion.macro import official_api

    seen: Dict[str, Any] = {}

    def _fake_fetch_nbs(spec: Any, *, periods: Any = None, fetcher: Any = None) -> List[Dict[str, Any]]:
        seen["fetcher"] = fetcher
        return [series_row("pmi", "pmi", 49.6)]

    def _stub() -> Dict[str, Any]:
        return {"series": [series_row("pmi", "pmi", 49.6)], "errors": []}

    monkeypatch.setattr(official_api, "live_enabled", lambda value=None: True)
    monkeypatch.setattr(official_api, "OFFICIAL_SERIES", (official_api.SERIES_MAP["pmi"],))
    monkeypatch.setattr(official_api, "fetch_nbs", _fake_fetch_nbs)

    adapter = official_api.MacroOfficialAdapter(nbs_fetcher=_stub)
    adapter.max_retries = 0
    rows = adapter.fetch()["series"]

    assert seen["fetcher"] is _stub
    assert [row["series_code"] for row in rows] == ["pmi"]

def test_item_02_collect_official_reports_the_skip_sentinel_as_skipped():
    """哨兵表示「这一轮不跑主源」：回执要写跳过，不许变成一次上游失败。"""
    from fusion.macro import scheduler as macro_scheduler

    result = macro_scheduler.collect_official(macro_scheduler._SKIP_OFFICIAL)

    assert result["skipped"] is True
    assert result["reason"] == macro_scheduler.SKIP_OFFICIAL_REASON
    assert result["attempts"] == []


def test_item_02_build_registry_does_not_turn_the_sentinel_into_a_provider():
    from fusion.macro import scheduler as macro_scheduler

    assert macro_scheduler.build_registry(macro_scheduler._SKIP_OFFICIAL).list_names() == []


# ---------------------------------------------------------------------------
# 条目 7：主源适配器要收下注入的统计局取数函数
# ---------------------------------------------------------------------------

def test_item_07_collect_official_forwards_the_injected_nbs_fetcher(monkeypatch):
    """只注入统计局取数函数时，主源那条腿必须用它，不许去打真实端点。"""
    from fusion.macro import nbs_api, official_api, scheduler as macro_scheduler

    calls: List[int] = []

    def _stub() -> Dict[str, Any]:
        calls.append(1)
        return {"series": [series_row("pmi", "pmi", 49.6)], "errors": []}

    def _real_endpoint(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("注入的取数函数没被传下去，统计局这条腿打了真实端点")

    monkeypatch.setattr(official_api, "live_enabled", lambda value=None: True)
    monkeypatch.setattr(official_api, "OFFICIAL_SERIES", (official_api.SERIES_MAP["pmi"],))
    monkeypatch.setattr(nbs_api, "fetch_series", _real_endpoint)

    result = macro_scheduler.collect_official(official_nbs_fetcher=_stub)

    assert calls, "注入的取数函数一次都没被调用"
    assert result["ok"] is True, result
    assert [row["series_code"] for row in result["series"]] == ["pmi"]


# ---------------------------------------------------------------------------
# 条目 8：注入的取数函数点名某条序列失败，是上游错误而不是适配器缺陷
# ---------------------------------------------------------------------------

def test_item_08_a_series_failure_from_a_window_blind_fetcher_is_not_retried():
    """注入对象报「这条序列取不到」时按上游错误抛；它收不到窗口，所以不按窗口重试。"""
    from fusion.adapters.chain import defect_cause
    from fusion.adapters.errors import FusionError, FusionErrorCode
    from fusion.macro import official_api

    calls: List[int] = []

    def _stub() -> Dict[str, Any]:
        calls.append(1)
        return {"series": [], "errors": [{"series": "pmi", "error": "Timeout"}]}

    with pytest.raises(FusionError) as caught:
        official_api.fetch_nbs(official_api.SERIES_MAP["pmi"], fetcher=_stub)

    assert caught.value.code == FusionErrorCode.UPSTREAM_ERROR.code
    assert defect_cause(caught.value) is None
    assert "Timeout" in caught.value.message
    # 零参取数函数看不到窗口：再调一次拿回的是同一份失败，那是假重试，所以只调一次。
    # 收得下 periods 的注入对象仍按真窗口重试，见 test_d1fix6_ocr 的条目 1。
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# 条目 3：东财 LPR 的翻页收尾——只有真的翻到上限还没凑够才留警告
# ---------------------------------------------------------------------------

def _lpr_pages(months: List[List[str]]) -> Any:
    """按页给 LPR 报表载荷：每页若干条按月倒序的报价。"""
    payloads = {
        index: {
            "success": True,
            "result": {
                "data": [{"TRADE_DATE": f"{month}-15", "LPR1Y": 3.0} for month in row_months]
            },
        }
        for index, row_months in enumerate(months, start=1)
    }

    def _page(_client: Any, page: int) -> Any:
        return payloads.get(page) or {"success": True, "result": {"data": []}}

    return _page


def test_item_03_hitting_the_history_target_stops_without_a_truncation_warning(monkeypatch, caplog):
    """凑够目标月数就停：这是正常收尾，不该留「序列可能被截断」。"""
    from fusion.macro import official_api

    monkeypatch.setattr(official_api, "EASTMONEY_LPR_PAGE_SIZE", 2)
    monkeypatch.setattr(official_api, "EASTMONEY_LPR_MAX_PAGES", 4)
    monkeypatch.setattr(official_api, "EASTMONEY_LPR_HISTORY_MONTHS", 3)
    monkeypatch.setattr(
        official_api,
        "_lpr_page",
        _lpr_pages([["2026-10", "2026-09"], ["2026-08", "2026-07"]]),
    )
    caplog.set_level("WARNING", logger=official_api.logger.name)

    rows = official_api.fetch_lpr()

    assert [row["period_code"] for row in rows] == ["202607", "202608", "202609", "202610"]
    assert "截断" not in caplog.text


def test_item_03_exhausting_the_page_cap_still_reports_the_truncation(monkeypatch, caplog):
    """翻到上限还没凑够月数：这一条警告必须出来，并说清翻了几页、拿到几个月。"""
    from fusion.macro import official_api

    monkeypatch.setattr(official_api, "EASTMONEY_LPR_PAGE_SIZE", 2)
    monkeypatch.setattr(official_api, "EASTMONEY_LPR_MAX_PAGES", 2)
    monkeypatch.setattr(official_api, "EASTMONEY_LPR_HISTORY_MONTHS", 10)
    monkeypatch.setattr(
        official_api,
        "_lpr_page",
        _lpr_pages([["2026-10", "2026-09"], ["2026-08", "2026-07"]]),
    )
    caplog.set_level("WARNING", logger=official_api.logger.name)

    rows = official_api.fetch_lpr()

    assert len(rows) == 4
    assert "翻到 2 页只取到 4 个月" in caplog.text


# ---------------------------------------------------------------------------
# 条目 4：单笔成交额读不出来时，逐笔摘要不许当成「完整读数」
# ---------------------------------------------------------------------------

def _summary_of(tick_text: str) -> Dict[str, Any]:
    """把预置的逐笔正文直接喂进摘要：只替换发请求这一步。"""
    from types import SimpleNamespace

    from fusion.monitor import quotes

    adapter = quotes.MonitorTencentAdapter(http=object())
    adapter.max_retries = 0
    adapter._get = lambda *_args, **_kwargs: SimpleNamespace(
        status_code=200, text=tick_text, content=tick_text.encode("utf-8")
    )
    return adapter._tick_summary("sh600519")


def test_item_04_unreadable_amount_marks_the_summary_as_missing(caplog):
    """一笔成交额是空的：聚合值少一笔，摘要必须报缺失，不许看上去完整。"""
    from fusion.monitor import quotes

    body = 'detail=[0, "0/09:30/1688.00/0.00/100//B|1/09:31/1689.50/0.01/200/202.00/S"]'
    with caplog.at_level("WARNING", logger=quotes.logger.name):
        summary = _summary_of(body)

    assert summary["count"] == 2
    assert summary["buy_amount"] == 0.0
    assert summary["sell_amount"] == 202.0
    assert summary["missing"] is True
    assert any("成交额读不出来" in record.getMessage() for record in caplog.records)


def test_item_04_all_amounts_readable_keeps_the_summary_complete(caplog):
    """口径锁：三笔都读得出成交额时，摘要照旧完整且不多出警告。"""
    from fusion.monitor import quotes

    body = 'detail=[0, "0/09:30/1688.00/0.00/100/100.00/B|1/09:31/1689.50/0.01/200/202.00/S"]'
    with caplog.at_level("WARNING", logger=quotes.logger.name):
        summary = _summary_of(body)

    assert summary == {"count": 2, "buy_amount": 100.0, "sell_amount": 202.0, "missing": False}
    assert not [record for record in caplog.records if "成交额读不出来" in record.getMessage()]


# ---------------------------------------------------------------------------
# 条目 5：主源只缺几只时，缺口要交给降级段补
# ---------------------------------------------------------------------------

def _chained_source(primary: Dict[str, Any], filled: Dict[str, Any]) -> Any:
    """主源回预置载荷、降级段回预置缺口：记录降级段被问了哪些标的。"""
    from types import SimpleNamespace

    from fusion.adapters import SourceChain
    from fusion.monitor import quotes
    from fusion.monitor.tick import ChainedQuoteSource

    asked: List[List[str]] = []

    def _fallback_fetch(symbols: Any) -> Dict[str, Any]:
        asked.append([str(item) for item in symbols])
        return dict(filled)

    source = ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary=quotes.NAME, fallbacks=("tdx",)),
        registry={quotes.NAME: SimpleNamespace(fetch=lambda _codes: dict(primary))},
        fallback=SimpleNamespace(fetch=_fallback_fetch),
    )
    return source, asked


def test_item_05_partial_primary_gap_is_filled_by_the_fallback():
    """主源给了一只、缺了另一只：缺的那只要去问降级段，不许直接进入「未发布」状态。"""
    from fusion.adapters import module_state
    from fusion.monitor import quotes

    source, asked = _chained_source(
        {"600519": {"price": 1688.0, "source": quotes.NAME}, quotes.MISSING_KEY: ["000002"]},
        {"000002": {"price": 9.9, "source": "tdx"}},
    )

    payload = source.fetch(["600519", "000002"])

    assert set(payload) == {"600519", "000002"}
    assert payload["600519"]["price"] == 1688.0
    assert asked == [["000002"]], "降级段只该被问缺口那几只，不许整轮重取"
    assert source.last_missing == []
    assert source.last_degraded is True
    state = module_state("monitor")
    assert state["primary_ok"] is False
    assert state["fallback_in_use"] is True


def test_item_05_gap_left_open_when_the_fallback_supplies_nothing():
    """口径锁：降级段一只都没补到时，缺口照旧点名，也不记成「降级在跑」。"""
    from fusion.monitor import quotes

    source, asked = _chained_source(
        {"600519": {"price": 1688.0, "source": quotes.NAME}, quotes.MISSING_KEY: ["000002"]},
        {},
    )

    payload = source.fetch(["600519", "000002"])

    assert set(payload) == {"600519"}
    assert asked == [["000002"]]
    assert source.last_missing == ["000002"]
    assert source.last_degraded is False


# ---------------------------------------------------------------------------
# 条目 10：链上没有主源时，跑降级链不是「降级」
# ---------------------------------------------------------------------------

def test_item_10_chain_without_a_primary_records_no_primary_fact_and_no_degrade():
    """主源留空 = 只跑降级链：没有东西坏掉，运行态也不许记成「主源失手」或「降级在跑」。

    口径与 ``fusion/adapters/chain.py`` 的 ``remember`` / ``remember_degraded`` 对齐：
    没有主源可成时 ``primary_ok`` 为 ``None``（不适用），``fallback_in_use`` 为假。
    """
    from types import SimpleNamespace

    from fusion.adapters import SourceChain, module_state
    from fusion.monitor.tick import ChainedQuoteSource

    source = ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="", fallbacks=("tdx",)),
        registry={},
        fallback=SimpleNamespace(fetch=lambda _symbols: {"600519": {"price": 1688.0, "source": "tdx"}}),
    )

    payload = source.fetch(["600519"])

    assert set(payload) == {"600519"}
    assert source.last_degraded is False
    assert source.last_source == "tdx"
    state = module_state("monitor")
    assert state["primary_ok"] is None
    assert state["fallback_in_use"] is False


# ---------------------------------------------------------------------------
# 条目 6：点名单与「这一轮跑不到」的名单必须出自同一份判定
# ---------------------------------------------------------------------------

def _enabled_table(extra: int) -> List[Dict[str, Any]]:
    from fusion.news import platforms

    grown = [dict(item, enabled=True) for item in platforms.PLATFORMS]
    grown.extend(dict(grown[0], key=f"extra_{index}", name=f"附加{index}") for index in range(extra))
    return grown


def test_item_06_reversed_keys_leave_exactly_the_platforms_that_did_not_run(monkeypatch):
    """倒序点名单时，跑不到的那份名单与实跑名单必须互补，不能各自算一遍。"""
    from fusion.news import collector, platforms

    monkeypatch.setattr(platforms, "PLATFORMS", _enabled_table(2))
    monkeypatch.setattr(collector, "MAX_PLATFORMS_PER_RUN", 3)

    enabled = platforms.enabled_keys()
    reversed_keys = list(reversed(enabled))
    targets = collector.NewsCollector()._targets(reversed_keys)
    unrun = collector.platform_unrun(reversed_keys)

    assert targets == reversed_keys[:3]
    assert set(targets) & set(unrun) == set()
    assert set(targets) | set(unrun) == set(enabled)


def test_item_06_named_subset_still_names_the_enabled_platforms_left_out(monkeypatch, caplog):
    """只点名一部分时，没被点到的启用平台也要点名，否则与「没启用」同形。"""
    from fusion.news import collector, platforms

    monkeypatch.setattr(platforms, "PLATFORMS", _enabled_table(2))
    monkeypatch.setattr(collector, "MAX_PLATFORMS_PER_RUN", 3)

    enabled = platforms.enabled_keys()
    named = enabled[2:]
    unrun = collector.platform_unrun(named)
    caplog.set_level("WARNING", logger=collector.logger.name)

    targets = collector.NewsCollector()._targets(named)

    assert targets == named[:3]
    assert set(enabled[:2]) <= set(unrun)
    assert set(targets) & set(unrun) == set()
    for key in enabled[:2]:
        assert key in caplog.text


# ---------------------------------------------------------------------------
# 条目 9：东财通道的实测读数取自同一份快照
# ---------------------------------------------------------------------------

def test_item_09_stats_reads_one_snapshot_instead_of_the_live_counter():
    """计数与时刻表必须同批读到：在途请求只加一还没发布快照时，读数不许半更新。"""
    from fusion.adapters.eastmoney import EastmoneyChannel

    from types import SimpleNamespace

    clock = {"now": 100.0}
    channel = EastmoneyChannel(
        http=SimpleNamespace(get=lambda *_a, **_k: SimpleNamespace(status_code=200)),
        interval=0.0,
        jitter=0.0,
        clock=lambda: clock["now"],
        sleep=lambda _seconds: None,
    )
    channel.get("https://data.eastmoney.com/a")
    first = channel.stats()
    assert first["calls"] == 1
    assert first["samples"] == 0

    # 在途请求已经加一、快照还没发布的那一刻：读数仍然是上一份完整快照。
    channel.calls = 2
    assert channel.stats()["calls"] == 1
    channel.calls = 1

    clock["now"] = 101.0
    channel.get("https://data.eastmoney.com/b")
    second = channel.stats()
    assert second["calls"] == 2
    assert second["samples"] == 1


# ---------------------------------------------------------------------------
# 条目 14：适配层的公共出口覆盖各子模块的公开面
# ---------------------------------------------------------------------------

def test_item_14_adapters_package_exports_the_submodule_public_surface():
    """子模块声明为公开的名字，包级出口要一样能取到：消费方按两个入口读同一份事实。"""
    import fusion.adapters as adapters
    from fusion.adapters import chain, notify_router

    missing = [name for name in (*chain.__all__, *notify_router.__all__) if name not in adapters.__all__]
    assert missing == []
    for name in ("NAMED_GAP_KEYS", "UPSTREAM_EXCEPTIONS", "defect_cause", "named_gap", "remember"):
        assert hasattr(adapters, name), name
    for name in ("primary_key", "fallbacks_key", "CHANNELS_SWITCH_KEY"):
        assert hasattr(adapters, name), name


# ---------------------------------------------------------------------------
# 条目 15：正文解码先试 utf-8，猜出来的单字节编码不许抢在前面
# ---------------------------------------------------------------------------

class _Body:
    """只带正文三件套的响应替身。"""

    def __init__(self, content: bytes, *, encoding: Any = None, apparent: Any = None) -> None:
        self.content = content
        self.encoding = encoding
        self.apparent_encoding = apparent
        self.text = ""


def test_item_15_utf8_body_is_not_decoded_with_a_single_byte_guess():
    """猜成 ISO-8859-1 时也要解出原来的中文：单字节编码对任意字节都能「成功」。"""
    from fusion.adapters.http import response_text

    body = "沪市龙虎榜".encode("utf-8")
    text = response_text(_Body(body, apparent="ISO-8859-1"))

    assert text == "沪市龙虎榜"


def test_item_15_declared_single_byte_encoding_still_works_when_utf8_fails():
    """口径锁：正文真不是 UTF-8 时，声明的编码照旧生效。"""
    from fusion.adapters.http import response_text

    body = "沪市龙虎榜".encode("gb18030")

    assert response_text(_Body(body, encoding="gb18030")) == "沪市龙虎榜"


def test_item_15_real_charset_beats_a_wrong_detection():
    """声明过具体编码时以声明为准：探测结果猜成单字节编码也拦不住它。"""
    from fusion.adapters.http import response_text

    body = "沪市龙虎榜".encode("gb18030")

    assert response_text(_Body(body, encoding="gb18030", apparent="Windows-1252")) == "沪市龙虎榜"


# ---------------------------------------------------------------------------
# 条目 11：显式旧链只认显式配置，出厂值不算
# ---------------------------------------------------------------------------

def _lhb_chain(monkeypatch, **values: str) -> List[str]:
    from fusion.config import FusionConfig
    from fusion import config as config_module
    from fusion.longhubang import fetch as lhb_fetch

    monkeypatch.setattr(config_module, "get_config", lambda *a, **k: FusionConfig(values))
    return list(lhb_fetch.load_source_chain().describe()["chain"])


def test_item_11_empty_fallbacks_really_runs_no_fallback(monkeypatch):
    """降级段留空 = 不跑降级链：底座 data_vendors 的出厂值不许把它补回来。"""
    assert _lhb_chain(monkeypatch, FUSION_LONGHUBANG_FALLBACKS="") == ["lhb_exchange"]


def test_item_11_vendor_factory_value_is_not_an_explicit_chain(monkeypatch):
    """底座那一条与出厂值相同就算没配：默认部署仍按出厂的「主源 + 两条降级」。"""
    from fusion.longhubang import fetch as lhb_fetch

    assert _lhb_chain(monkeypatch) == ["lhb_exchange", "lhb_akshare", "lhb_tushare"]
    assert lhb_fetch.explicit_legacy_chain() == ()


def test_item_11_vendor_chain_set_by_hand_is_still_honoured(monkeypatch):
    """口径锁：真的改过底座 dragon_tiger 时，那条链照旧补进降级段。"""
    import fusion.config as fusion_config
    from fusion.config import FusionConfig
    from fusion.longhubang import fetch as lhb_fetch

    monkeypatch.setattr(fusion_config, "get_config", lambda *a, **k: FusionConfig({}))
    monkeypatch.setattr(
        "tradingagents.dataflows.config.get_config",
        lambda: {"data_vendors": {"dragon_tiger": "lhb_tushare"}},
    )

    assert lhb_fetch.explicit_legacy_chain() == ("lhb_tushare",)


# ---------------------------------------------------------------------------
# 条目 13：沪深两家的失败阈值按市场表推导
# ---------------------------------------------------------------------------

def test_item_13_market_table_of_one_still_fails_closed(monkeypatch):
    """市场表只剩一家时，这一家失败就是整级失败：阈值不许写死成 2。"""
    from fusion.adapters.errors import FusionError, FusionErrorCode
    from fusion.longhubang import exchange

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise FusionError(FusionErrorCode.UPSTREAM_ERROR, "深交所不可用")

    monkeypatch.setattr(exchange, "MARKETS", (("szse", "_fetch_szse"),))
    adapter = exchange.ExchangeLhbAdapter(http=object())
    adapter.max_retries = 0
    monkeypatch.setattr(adapter, "_fetch_szse", _boom)

    with pytest.raises(FusionError) as caught:
        adapter._fetch("2026-11-06", 5, False)

    assert caught.value.code == FusionErrorCode.PROVIDER_UNAVAILABLE.code


def test_item_13_single_market_success_is_not_a_failure(monkeypatch):
    """口径锁：市场表只剩一家且取到数时，照旧返回正常载荷。"""
    from fusion.longhubang import exchange

    monkeypatch.setattr(exchange, "MARKETS", (("szse", "_fetch_szse"),))
    adapter = exchange.ExchangeLhbAdapter(http=object())
    adapter.max_retries = 0
    monkeypatch.setattr(adapter, "_fetch_szse", lambda *_args: ([], []))

    payload = adapter._fetch("2026-11-06", 5, False)

    assert payload["degraded"] is False
    assert payload["missing_markets"] == []


# ---------------------------------------------------------------------------
# 条目 12：整链失败与「当日没有榜」的措辞不许混成一句
# ---------------------------------------------------------------------------

def _lhb_service(monkeypatch: Any, workers: Dict[str, Any], chain: str) -> Any:
    from types import SimpleNamespace

    from fusion.longhubang import fetch as lhb_fetch

    monkeypatch.setattr(lhb_fetch, "is_trade_day", lambda _day: True)
    registry = {name: SimpleNamespace(fetch=worker) for name, worker in workers.items()}
    return lhb_fetch.LonghubangService(registry=registry, chain=chain)


def test_item_12_all_chain_failure_keeps_the_failure_message(monkeypatch):
    """全链失败的回执要写失败本身，不许换成「非异动日属正常」。"""
    from fusion.adapters.errors import FusionError, FusionErrorCode

    def _fail(*_args: Any, **_kwargs: Any) -> Any:
        raise FusionError(FusionErrorCode.PROVIDER_UNAVAILABLE, "交易所与降级源均不可用")

    service = _lhb_service(
        monkeypatch, {"lhb_exchange": _fail, "lhb_akshare": _fail}, "lhb_exchange,lhb_akshare"
    )

    result = service.fetch("2026-11-06", top_n=5, include_seats=False, persist=False)

    assert result["status"] == "degraded"
    assert "全部失败" in result["message"]
    assert "非异动日" not in result["message"]


def test_item_12_empty_chain_run_keeps_the_non_event_wording(monkeypatch):
    """口径锁：链跑成功但当日无榜，才是「非异动日属正常」。"""
    empty = {
        "records": [],
        "stocks": [],
        "missing_markets": [],
        "warnings": [],
        "seat_warnings": [],
    }
    service = _lhb_service(monkeypatch, {"lhb_exchange": lambda *_a: dict(empty)}, "lhb_exchange")

    result = service.fetch("2026-11-06", top_n=5, include_seats=False, persist=False)

    assert result["status"] == "empty"
    assert result["message"] == "当日无龙虎榜数据（非异动日属正常）"


# ---------------------------------------------------------------------------
# 条目 16：上榜窗口的子查询是可移植的形态
# ---------------------------------------------------------------------------

def _anonymous_derived_tables(statement: str) -> List[str]:
    """``FROM ( ... )`` 后面没跟别名的派生表：MySQL 对这种形态直接报错。"""
    anonymous: List[str] = []
    for match in re.finditer(r"FROM\s*\(", statement):
        depth = 0
        for index in range(match.end() - 1, len(statement)):
            if statement[index] == "(":
                depth += 1
            elif statement[index] == ")":
                depth -= 1
                if depth == 0:
                    tail = statement[index + 1 :].lstrip()
                    if not re.match(r"(AS\s+)?[A-Za-z_]\w*", tail):
                        anonymous.append(statement[match.start() : index + 1])
                    break
    return anonymous


def test_item_16_window_subquery_has_no_anonymous_derived_table(monkeypatch):
    """窗口子查询要带别名：MySQL 对无名派生表直接报 1248，宽松的库却跑得通。"""
    from fusion.longhubang import score as lhb_score

    seen: Dict[str, str] = {}

    class _Cursor:
        def fetchall(self) -> List[Any]:
            return []

    class _Conn:
        def execute(self, statement: Any, params: Any = None) -> _Cursor:
            seen["sql"] = str(statement)
            return _Cursor()

        def __enter__(self) -> "_Conn":
            return self

        def __exit__(self, *_exc: Any) -> bool:
            return False

    class _Engine:
        def connect(self) -> _Conn:
            return _Conn()

    monkeypatch.setattr(lhb_score, "ensure_schema", lambda engine=None: _Engine())

    lhb_score.history_counts("2026-11-05", days=20)

    assert _anonymous_derived_tables(seen["sql"]) == []


def test_item_16_window_counts_only_the_last_trading_days():
    """口径锁：窗口仍是「此前最近的若干交易日」，宽松库上读数不变。"""
    from fusion.longhubang import score as lhb_score

    for day in ("2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05"):
        seats = [{"symbol": "600519", "seat": "机构专用", "buy_amt": 3.0e8, "sell_amt": 2.0e7}]
        lhb_score.replace_scores(day, lhb_score.score_day(day, seats))

    assert lhb_score.history_counts("2026-11-05", days=2) == {"600519": 2}
    assert lhb_score.history_counts("2026-11-05", days=10) == {"600519": 3}


@pytest.mark.skipif(
    not os.environ.get("MYSQL_TEST_URL"),
    reason="没有 MYSQL_TEST_URL：跳过真 MySQL 的窗口子查询用例，不假装通过",
)
def test_item_16_window_query_runs_on_mysql(mysql_engine):
    """真 MySQL 8 上跑同一条语句：无名派生表在这一步会直接报错。"""
    from fusion.longhubang import score as lhb_score

    for day in ("2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05"):
        seats = [{"symbol": "600519", "seat": "机构专用", "buy_amt": 3.0e8, "sell_amt": 2.0e7}]
        results = lhb_score.score_day(day, seats)
        lhb_score.replace_scores(day, results, engine=mysql_engine)

    assert lhb_score.history_counts("2026-11-05", days=2, engine=mysql_engine) == {"600519": 2}
