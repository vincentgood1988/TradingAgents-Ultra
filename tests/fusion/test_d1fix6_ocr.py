"""D1-FIX6：11 条 OCR 意见逐条定性的回归用例。

每条用例钉住一条意见：判为真问题的那些，用例在修好之前的代码上跑必须红；
判为误报或口径锁的那些，用例钉住「为什么不是问题」这一事实，防止下一次再被改回去。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence

import pytest

from conftest import temporary_mysql_database
from fusion.adapters import FusionAdapter
from fusion.adapters.errors import FusionError
from fusion.config import FusionConfig
from fusion.monitor import quotes as quotes_mod
from macro_data import series_row


@pytest.fixture
def macro_db():
    """每条用例一个空的真 MySQL 库：宏观快照自己建表，用完删库。"""
    with temporary_mysql_database("macro-d1fix6", install_schema=False) as engine:
        yield engine


# ---------------------------------------------------------------------------
# 条目 4：打分表的写入列清单存裸列名，反引号只在拼语句那一层加

def test_item_04_the_score_insert_quotes_the_reserved_rank_column():
    """``rank`` 是保留字：写进 MySQL 的 INSERT 必须带反引号，否则 1064。"""
    from fusion import db
    from fusion.longhubang import score

    statement = db.upsert_sql(score.SCORE_TABLE, score.SCORE_COLUMNS)

    assert "`rank`" in statement, statement
    assert "``rank``" not in statement, "列名被加了两次引号，同样是 1064"


def test_item_04_the_column_constant_keeps_bare_names():
    """常量表存裸列名：占位符（``:rank``）与取值字典的键都靠它，写成 ``RANK`` 会两处都断。"""
    from fusion import db
    from fusion.longhubang import score

    assert "rank" in score.SCORE_COLUMNS
    assert score.RANK == db.quote_ident("rank")
    statement = db.upsert_sql(score.SCORE_TABLE, score.SCORE_COLUMNS)
    assert ":rank" in statement, "占位符跟着列名走，裸名字才对得上"


# ---------------------------------------------------------------------------
# 条目 1：统计局这条腿的取数注入——看得见窗口才谈得上换窗口

def _nbs_error(series: str = "pmi") -> Dict[str, Any]:
    return {"series": [], "errors": [{"series": series, "error": "Timeout"}]}


def test_item_01_a_window_blind_fetcher_is_not_asked_twice_for_the_same_window(caplog):
    """零参取数函数看不到窗口：再调一次拿到的是同一份失败，那是假重试。"""
    from fusion.macro import official_api

    calls: List[int] = []

    def _fetch() -> Dict[str, Any]:
        calls.append(1)
        return _nbs_error()

    with caplog.at_level("WARNING", logger=official_api.logger.name):
        with pytest.raises(FusionError) as caught:
            official_api.fetch_nbs(official_api.SERIES_MAP["pmi"], fetcher=_fetch)

    assert caught.value.code and len(calls) == 1, "同一个窗口不许调两次"
    assert any("不接受窗口参数" in record.getMessage() for record in caplog.records), caplog.text


def test_item_01_a_window_aware_fetcher_is_retried_with_the_fallback_window():
    """能收窗口参数的取数函数按真窗口重试：这一次才可能换出另一份载荷。"""
    from fusion.macro import official_api

    calls: List[str] = []

    def _fetch(*, periods: str = official_api.NBS_HISTORY_PERIODS) -> Dict[str, Any]:
        calls.append(periods)
        if periods != official_api.NBS_FALLBACK_PERIODS:
            raise TimeoutError("上游不认这个窗口")
        return {"series": [series_row("pmi", "pmi", 49.6)], "errors": []}

    rows = official_api.fetch_nbs(official_api.SERIES_MAP["pmi"], fetcher=_fetch)

    assert calls == [official_api.NBS_HISTORY_PERIODS, official_api.NBS_FALLBACK_PERIODS]
    assert [row["series_code"] for row in rows] == ["pmi"]


def test_item_01_an_empty_payload_from_a_window_blind_fetcher_is_not_asked_twice(caplog):
    """回空表时同理：同一个零参取数函数不会再被问一次「短窗口」。"""
    from fusion.macro import official_api

    calls: List[int] = []

    def _fetch() -> Dict[str, Any]:
        calls.append(1)
        return {"series": [], "errors": []}

    with caplog.at_level("WARNING", logger=official_api.logger.name):
        rows = official_api.fetch_nbs(official_api.SERIES_MAP["pmi"], fetcher=_fetch)

    assert rows == []
    assert len(calls) == 1


def test_item_01_a_window_aware_fetcher_retries_an_empty_table_too():
    """口径锁：看得见窗口的注入对象仍按「空表 = 宽窗口不成立」退回短窗口。"""
    from fusion.macro import official_api

    calls: List[str] = []

    def _fetch(*, periods: str = official_api.NBS_HISTORY_PERIODS) -> Dict[str, Any]:
        calls.append(periods)
        if periods == official_api.NBS_FALLBACK_PERIODS:
            return {"series": [series_row("pmi", "pmi", 49.6)], "errors": []}
        return {"series": [], "errors": []}

    rows = official_api.fetch_nbs(official_api.SERIES_MAP["pmi"], fetcher=_fetch)

    assert calls == [official_api.NBS_HISTORY_PERIODS, official_api.NBS_FALLBACK_PERIODS]
    assert [row["series_code"] for row in rows] == ["pmi"]


# ---------------------------------------------------------------------------
# 条目 2：LPR 翻页收尾——只要没凑够目标月数留警告，三种收尾一视同仁

def _lpr_report(monkeypatch, caplog, months: Sequence[Sequence[str]], *,
                page_size: int, max_pages: int, history_months: int) -> List[Dict[str, Any]]:
    """按页装一份东财 LPR 报表并跑一次取数：常量与页序都由调用方给定。"""
    from fusion.macro import official_api

    payloads = {
        index: {
            "success": True,
            "result": {
                "data": [{"TRADE_DATE": f"{month}-15", "LPR1Y": 3.0} for month in row_months]
            },
        }
        for index, row_months in enumerate(months, start=1)
    }
    monkeypatch.setattr(official_api, "EASTMONEY_LPR_PAGE_SIZE", page_size)
    monkeypatch.setattr(official_api, "EASTMONEY_LPR_MAX_PAGES", max_pages)
    monkeypatch.setattr(official_api, "EASTMONEY_LPR_HISTORY_MONTHS", history_months)
    monkeypatch.setattr(
        official_api,
        "_lpr_page",
        lambda _client, page: payloads.get(page) or {"success": True, "result": {"data": []}},
    )
    caplog.set_level("WARNING", logger=official_api.logger.name)
    return official_api.fetch_lpr()


def test_item_02_a_short_last_page_still_reports_the_truncation(monkeypatch, caplog):
    """最后一页不满就停，但没凑够目标月数：这条同样是被截断，不许静默下发。"""
    rows = _lpr_report(
        monkeypatch, caplog, [["2026-10", "2026-09", "2026-08"], ["2026-07", "2026-06"]],
        page_size=3, max_pages=6, history_months=10,
    )

    assert len(rows) == 5
    assert "翻到 2 页只取到 5 个月" in caplog.text


def test_item_02_a_report_that_ends_on_an_empty_page_is_still_reported(monkeypatch, caplog):
    """翻到最后一页拿的是空 result（没有下一页）：这条收尾也要过一遍截断判定。"""
    rows = _lpr_report(
        monkeypatch, caplog, [["2026-10", "2026-09"], ["2026-08", "2026-07"]],
        page_size=2, max_pages=6, history_months=10,
    )

    assert len(rows) == 4
    assert "翻到 3 页只取到 4 个月" in caplog.text


def test_item_02_reaching_the_target_month_count_keeps_quiet(monkeypatch, caplog):
    """口径锁：凑够目标月数时不留警告，翻页也停在那里。"""
    rows = _lpr_report(
        monkeypatch, caplog, [["2026-10", "2026-09"], ["2026-08", "2026-07"]],
        page_size=2, max_pages=6, history_months=3,
    )

    assert [row["period_code"] for row in rows] == ["202607", "202608", "202609", "202610"]
    assert "截断" not in caplog.text


# ---------------------------------------------------------------------------
# 条目 3：统计局这一级有两个用途，两个入口各有一个参数

def _only_pmi(monkeypatch, official_api: Any) -> None:
    monkeypatch.setattr(official_api, "OFFICIAL_SERIES", (official_api.SERIES_MAP["pmi"],))
    monkeypatch.setattr(official_api, "live_enabled", lambda value=None: True)


def test_item_03_the_fallback_nbs_fetcher_does_not_drive_the_official_leg(monkeypatch, macro_db):
    """只注入降级段那一级的取数函数时，主源那条统计局腿不许拿它冒充自己的取数口子。"""
    from fusion.macro import official_api, scheduler as macro_scheduler

    calls: List[str] = []
    _only_pmi(monkeypatch, official_api)

    def _nbs() -> Dict[str, Any]:
        calls.append("nbs")
        return {"source": "nbs", "series": [series_row("pmi", "pmi", 49.6)], "errors": []}

    result = macro_scheduler.run_daily(
        live=True, nbs_fetcher=_nbs, engine=macro_db
    )

    assert calls == ["nbs"], "注入的取数函数应当在降级段那一级被调用一次"
    assert result["source_used"] == "nbs", result["source_used"]
    assert [item["provider"] for item in result["attempts"]][0] == "macro_official", result["attempts"]


def test_item_03_the_official_leg_has_its_own_injection_point(monkeypatch, macro_db):
    """主源那条统计局腿有自己的参数：注入它时主源照跑，且用的是它，不是降级段那一份。"""
    from fusion.macro import nbs_api, official_api, scheduler as macro_scheduler

    calls: List[str] = []
    _only_pmi(monkeypatch, official_api)
    monkeypatch.setattr(
        nbs_api, "fetch_series", lambda *_a, **_k: pytest.fail("主源那条腿打了真实端点")
    )

    def _official_nbs() -> Dict[str, Any]:
        calls.append("official")
        return {"series": [series_row("pmi", "pmi", 49.6)], "errors": []}

    result = macro_scheduler.run_daily(
        live=True,
        official_nbs_fetcher=_official_nbs,
        engine=macro_db,
    )

    assert calls == ["official"]
    assert result["status"] == "success", result
    assert result["source_used"].startswith("macro_official"), result["source_used"]


# ---------------------------------------------------------------------------
# 条目 7：补缺行按 (序列, 所属期) 合并，同一条序列按时间序交出去

def _pmi_row(period: str, value: float) -> Dict[str, Any]:
    row = series_row("pmi", "pmi", value)
    row["indicator"] = "pmi"
    row["period_code"] = period
    row["period"] = f"{period[:4]}-{period[4:]}"
    return row


def _official_with_gap(missing: Sequence[str], rows: Sequence[Mapping[str, Any]]) -> Any:
    def _fetch() -> Dict[str, Any]:
        return {
            "source": "macro_official",
            "series": [dict(row) for row in rows],
            "errors": [{"series": key} for key in missing],
            "missing_series": list(missing),
            "degraded": True,
        }

    return _fetch


def test_item_07_a_fill_row_does_not_override_the_primary_reading_of_the_same_month(macro_db):
    """降级源交回的是整段序列：主源已经写过的那个月，读数不许被它顶掉。"""
    from fusion.macro import nbs_api, scheduler as macro_scheduler, snapshot as macro_snapshot

    engine = macro_db
    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official_with_gap(["pmi"], [_pmi_row("202609", 49.6)]),
        ak_fetcher=lambda: {
            "source": "akshare",
            "series": [_pmi_row("202607", 49.0), _pmi_row("202608", 49.2), _pmi_row("202609", 51.0)],
            "errors": [],
            "missing": [],
        },
        engine=engine,
    )

    assert result["status"] == "success", result
    stored = macro_snapshot.load_latest(engine=engine)
    pairs = [
        (row["period_code"], row["value"])
        for row in stored["series"]
        if str(row.get("series_code") or "") == "pmi"
    ]
    assert pairs == [("202607", 49.0), ("202608", 49.2), ("202609", 49.6)], pairs
    assert nbs_api.indicator_overrides(stored["series"])["pmi"] == 49.6


def test_item_07_the_merged_series_is_in_period_order(macro_db):
    """两段拼起来之后按所属期升序：读侧取最后一条当最新的前提就是这个顺序。"""
    from fusion.macro import scheduler as macro_scheduler, snapshot as macro_snapshot

    engine = macro_db
    macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official_with_gap(
            ["pmi", "social_financing"], [_pmi_row("202609", 49.6)]
        ),
        ak_fetcher=lambda: {
            "source": "akshare",
            "series": [
                series_row("social_financing", "social_financing_m2", 3.1),
                _pmi_row("202606", 48.8),
            ],
            "errors": [],
            "missing": [],
        },
        engine=engine,
    )

    stored = macro_snapshot.load_latest(engine=engine)
    pairs = [(row["series_code"], row["period_code"]) for row in stored["series"]]
    assert pairs == [
        ("pmi", "202606"),
        ("pmi", "202609"),
        ("social_financing", "202609"),
    ], pairs


def test_item_07_rows_that_only_repeat_the_primary_periods_are_not_a_degrade(macro_db):
    """补回来的行全是主源已有的期：这一轮没有任何降级源供数，运行态不许记成「降级在跑」。"""
    from fusion.adapters import module_state
    from fusion.macro import scheduler as macro_scheduler

    engine = macro_db
    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official_with_gap(["pmi"], [_pmi_row("202609", 49.6)]),
        ak_fetcher=lambda: {
            "source": "akshare",
            "series": [_pmi_row("202609", 51.0)],
            "errors": [],
            "missing": [],
        },
        engine=engine,
    )

    assert result["status"] == "success", result
    assert "已用降级源补" not in result["message"]
    assert "主源已有的期" in result["message"]
    state = module_state("macro")
    assert state["fallback_in_use"] is False
    assert state["primary_ok"] is False


# ---------------------------------------------------------------------------
# 条目 5：宏观降级段的执行顺序由任务卡钉死（原口径「按配置走」已废止）

@pytest.fixture
def macro_chain_config(monkeypatch):
    """把宏观链的两项配置按需装进进程级配置快照（与运营端保存后 reload 同一条路）。"""
    def _apply(**values: str) -> None:
        config = FusionConfig({key: value for key, value in values.items()})
        monkeypatch.setattr("fusion.config.get_config", lambda reload=False: config)

    return _apply


def test_item_05_the_fallback_order_is_fixed_by_the_task_card(macro_chain_config):
    """宏观的级序由任务卡钉死（统计局 → a-stock-data → akshare），运营端的整轮链配置改不动。

    改前这条口径读 ``FUSION_MACRO_FALLBACKS``（整轮一条链）；现在按数据集逐条判缺口，
    顺序直接决定「一级有数时二级还打不打」，不能随整轮链配置漂移到「akshare 先跑」。
    """
    from fusion.macro import scheduler as macro_scheduler

    calls: List[str] = []

    def _ak() -> Dict[str, Any]:
        calls.append("akshare")
        return {"source": "akshare", "series": [], "errors": []}

    def _nbs() -> Dict[str, Any]:
        calls.append("nbs")
        return {"source": "nbs", "series": [], "errors": []}

    macro_chain_config(FUSION_MACRO_FALLBACKS="akshare,nbs")
    macro_scheduler.collect_chain(ak_fetcher=_ak, nbs_fetcher=_nbs, live_fallback=False)

    assert calls == ["nbs", "akshare"], calls
    assert macro_scheduler.DATASET_CHAIN == ("nbs", "astock", "akshare")


def test_item_05_a_leg_that_is_not_wired_is_reported_by_name(monkeypatch):
    """某一级没接入：按名字报出来，不许拿别的源顶替，也不许静默跳过。"""
    from fusion.macro import scheduler as macro_scheduler

    # 只留两级：a-stock-data 这一级「登记了没接入」。
    modules = dict(macro_scheduler._fallback_modules())
    modules.pop("astock")
    monkeypatch.setattr(macro_scheduler, "_fallback_modules", lambda: modules)

    result = macro_scheduler.collect_chain(
        ak_fetcher=lambda: {"source": "akshare", "series": [], "errors": []},
        nbs_fetcher=lambda: {"source": "nbs", "series": [], "errors": []},
        live_fallback=False,
    )

    reasons = [
        item for item in result["attempts"] if item["provider"] == "astock"
    ]
    assert reasons and all("未接入" in item["reason"] for item in reasons), result["attempts"]


def test_item_05_the_three_legs_run_in_the_chain_order():
    """口径锁：没注入时按全局链解析出的三级依次问，缺口补满就停。"""
    from fusion.macro import scheduler as macro_scheduler

    calls: List[str] = []

    def _ak() -> Dict[str, Any]:
        calls.append("akshare")
        return {"source": "akshare", "series": [], "errors": []}

    macro_scheduler.collect_chain(ak_fetcher=_ak, nbs_fetcher=None, live_fallback=False)

    assert calls == ["akshare"]
    filled = macro_scheduler._fill_missing_series(["pmi"], live_fallback=False)
    assert [item["provider"] for item in filled["attempts"]] == ["nbs", "akshare", "astock"]


# ---------------------------------------------------------------------------
# 条目 8：显式留空的降级链不许被旧链补回来

def _vendor_chain(monkeypatch, chain: str) -> None:
    """只把底座 ``data_vendors["dragon_tiger"]`` 按需换掉：运营改的正是这一条。"""
    import tradingagents.dataflows.config as ta_config

    monkeypatch.setattr(ta_config, "get_config", lambda *a, **k: {"data_vendors": {"dragon_tiger": chain}})


def test_item_08_an_explicitly_empty_fallback_chain_stays_empty(monkeypatch):
    """``FUSION_LONGHUBANG_FALLBACKS=""`` 的含义是「不跑降级链」，运行期必须照这个走。"""
    from fusion.longhubang import fetch as lhb_fetch

    monkeypatch.setattr(
        "fusion.config.get_config", lambda reload=False: FusionConfig({"FUSION_LONGHUBANG_FALLBACKS": ""})
    )
    _vendor_chain(monkeypatch, "lhb_akshare")

    chain = lhb_fetch.load_source_chain()

    assert chain.fallbacks == (), chain


def test_item_08_an_empty_chain_key_falls_back_to_the_vendor_chain(monkeypatch):
    """口径锁：``FUSION_LONGHUBANG_CHAIN`` 留空表示沿用底座那条链，不表示「一级都不跑」。"""
    from fusion.longhubang import fetch as lhb_fetch

    monkeypatch.setattr("fusion.config.get_config", lambda reload=False: FusionConfig({}))
    _vendor_chain(monkeypatch, "lhb_akshare")

    chain = lhb_fetch.load_source_chain()

    assert chain.primary == "lhb_exchange"
    assert "lhb_akshare" in chain.fallbacks


def test_item_08_an_unset_fallback_key_keeps_the_factory_chain(monkeypatch):
    """口径锁：没配过这一项时按出厂两级跑，旧链只补进降级段。"""
    from fusion.longhubang import fetch as lhb_fetch

    monkeypatch.setattr("fusion.config.get_config", lambda reload=False: FusionConfig({}))
    _vendor_chain(monkeypatch, "lhb_akshare,lhb_tushare")

    chain = lhb_fetch.load_source_chain()

    assert chain.fallbacks == ("lhb_akshare", "lhb_tushare"), chain


# ---------------------------------------------------------------------------
# 条目 6 / 9：市场情绪块只算一次，注入的取数函数直接进这一次计算

class _BarLoader:
    def __init__(self) -> None:
        self.calls: List[Sequence[Any]] = []

    def __call__(self, symbol: str, period: int) -> List[Dict[str, Any]]:
        self.calls.append((symbol, period))
        return [{"date": f"2026-09-{index:02d}", "open": 1.0, "high": 2.0, "low": 0.5,
                 "close": 1.5, "volume": 100} for index in range(1, 27)]


class _IndexLoader:
    def __init__(self) -> None:
        self.calls: List[str] = []

    def __call__(self, symbol: str) -> Dict[str, Any]:
        self.calls.append(symbol)
        return {"index_code": symbol, "index_name": "上证指数", "index_value": 3200.0,
                "index_pct": 0.5, "up_count": 3000, "down_count": 2000, "flat_count": 100}


@pytest.fixture
def market_live_on():
    from fusion.config import registry, reload_config

    reload_config()
    try:
        registry.save_overrides({"FUSION_MARKET_LIVE": "true", "FUSION_ENABLE_NEWSFLOW": "true"})
        reload_config()
        yield
    finally:
        registry.clear_overrides()
        reload_config()


def test_item_06_the_live_body_is_not_computed_twice_when_loaders_are_injected(
    monkeypatch, market_live_on
):
    """注入了取数函数时，市场情绪块只由注入的那一份算一次，不再先按默认口径算一遍。"""
    from api.fusion import news_flow
    from fusion.news import sentiment as news_sentiment

    monkeypatch.setattr(
        news_sentiment,
        "market_sentiment",
        lambda *args, **kwargs: pytest.fail("注入了取数函数，不许再按默认口径算一遍"),
    )
    bars = _BarLoader()
    index = _IndexLoader()
    service = news_flow.NewsFlowService(index_loader=index, bar_loader=bars)

    market = service.market_sentiment(demo=False)

    body = news_flow.news_scheduler.sentiment_body(
        [], as_of=None, demo=False, market=market
    )

    assert body["market_sentiment"] == market, "注入的那一份原样进响应体，不按默认口径再算一遍"
    assert body["market_sentiment"]["status"] != "unavailable"
    assert bars.calls and index.calls


def test_item_06_the_injected_loaders_reach_the_body_computation(monkeypatch, market_live_on):
    """现场计算这一条路上，市场情绪块由注入的取数函数算出来，不走默认行情源。"""
    from api.fusion import news_flow
    from fusion.news import sentiment as news_sentiment

    monkeypatch.setattr(
        news_sentiment,
        "load_bars",
        lambda *_args, **_kwargs: pytest.fail("注入了日线取数函数，不许打默认行情源"),
    )
    monkeypatch.setattr(
        news_sentiment,
        "load_index_snapshot",
        lambda *_args, **_kwargs: pytest.fail("注入了指数取数函数，不许打默认行情源"),
    )
    bars = _BarLoader()
    index = _IndexLoader()
    service = news_flow.NewsFlowService(index_loader=index, bar_loader=bars)

    body = service._live_sentiment(demo=False, stream_limit=5)

    assert body["market_sentiment"]["status"] == "ok", body["market_sentiment"]
    assert bars.calls == [("510300", 26)]
    assert index.calls == ["000001"]


def test_item_09_the_market_service_is_built_one_way(market_live_on):
    """服务构造只有一个分支：注入什么就带什么，都不注入就是默认口径。"""
    from api.fusion import news_flow

    bars = _BarLoader()
    index = _IndexLoader()

    injected = news_flow.NewsFlowService(index_loader=index, bar_loader=bars)._market_service()
    assert injected._bar_loader is bars and injected._index_loader is index

    plain = news_flow.NewsFlowService()._market_service()
    assert plain._bar_loader is None and plain._index_loader is None


# ---------------------------------------------------------------------------
# 条目 10：补缺口这一步也要分开「上游失败」与「适配器缺陷」

class _RaisingFallback:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc
        self.asked: List[List[str]] = []

    def fetch(self, symbols: Sequence[str]) -> Dict[str, Any]:
        self.asked.append([str(item) for item in symbols])
        raise self._exc


class _EmptyFallback:
    def fetch(self, symbols: Sequence[str]) -> Dict[str, Any]:
        return {}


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
        fallback=fallback if fallback is not None else _EmptyFallback(),
    )


def test_item_10_an_adapter_defect_in_the_gap_fill_is_logged_with_its_traceback(caplog):
    """补缺口时抛 ``TypeError`` 是适配器写错了，不是上游失败：要留完整栈。"""
    fallback = _RaisingFallback(TypeError("列表当字典用"))
    source = _chained_quotes(
        {"600519": {"price": 1688.0, "source": quotes_mod.NAME}, quotes_mod.MISSING_KEY: ["000002"]},
        fallback,
    )

    with caplog.at_level("WARNING", logger="fusion.monitor.tick"):
        source.fetch(["600519", "000002"])

    assert any(record.exc_info for record in caplog.records), "适配器缺陷必须留栈，不能只有一行警告"
    assert any("适配器缺陷" in record.getMessage() for record in caplog.records), caplog.text
    assert source.last_missing == ["000002"]


def test_item_10_an_upstream_failure_in_the_gap_fill_stays_a_one_line_warning(caplog):
    """口径锁：上游超时只留一行警告，不按缺陷记。"""
    fallback = _RaisingFallback(TimeoutError("行情接口超时"))
    source = _chained_quotes(
        {"600519": {"price": 1688.0, "source": quotes_mod.NAME}, quotes_mod.MISSING_KEY: ["000002"]},
        fallback,
    )

    with caplog.at_level("WARNING", logger="fusion.monitor.tick"):
        source.fetch(["600519", "000002"])

    assert not any(record.exc_info for record in caplog.records), caplog.text
    assert any("补缺口失败" in record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# 条目 11：缺口没补齐时，这一轮的说明里必须写出这件事

def test_item_11_the_round_message_names_the_gap_that_stayed_open(monkeypatch, monitor_engine):
    """缺口没补上时：``degraded`` 仍是「降级源在供数」，但说明里必须点出还缺几只。"""
    from datetime import datetime, timezone

    from fusion.monitor import tick, watch

    monkeypatch.setattr(
        tick, "get_config", lambda *args, **kwargs: FusionConfig({"FUSION_ENABLE_MONITOR": "true"})
    )
    watch.save_watch("u1", {"symbol": "600519"}, engine=monitor_engine)
    watch.save_watch("u1", {"symbol": "000002"}, engine=monitor_engine)
    source = _chained_quotes(
        {"600519": {"price": 1688.0, "source": quotes_mod.NAME}, quotes_mod.MISSING_KEY: ["000002"]},
        _RaisingFallback(TimeoutError("行情接口超时")),
    )

    result = tick.run_tick(
        user_id="u1",
        engine=monitor_engine,
        live=True,
        source=source,
        now=datetime(2026, 10, 22, 2, tzinfo=timezone.utc),
    )

    assert result["missing"] == ["000002"]
    assert result["degraded"] is False
    assert "1 只" in result["message"], result["message"]


def test_item_11_a_round_without_gaps_keeps_the_plain_message(monkeypatch, monitor_engine):
    """口径锁：一只不缺的一轮说明不变。"""
    from datetime import datetime, timezone

    from fusion.monitor import tick, watch

    monkeypatch.setattr(
        tick, "get_config", lambda *args, **kwargs: FusionConfig({"FUSION_ENABLE_MONITOR": "true"})
    )
    watch.save_watch("u1", {"symbol": "600519"}, engine=monitor_engine)
    source = _chained_quotes({"600519": {"price": 1688.0, "source": quotes_mod.NAME}}, None)

    result = tick.run_tick(
        user_id="u1",
        engine=monitor_engine,
        live=True,
        source=source,
        now=datetime(2026, 10, 22, 2, tzinfo=timezone.utc),
    )

    assert result["missing"] == []
    assert "没取到" not in result["message"], result["message"]


# ---------------------------------------------------------------------------
# 条目 10 的同类入口：宏观降级段的两处 catch 也分开上游失败与适配器缺陷
# ---------------------------------------------------------------------------

def test_item_10_the_macro_fallback_leg_keeps_the_traceback_of_a_defect(caplog):
    """降级段两级里任一层的 TypeError 都是适配器缺陷，同样要留完整栈。"""
    from fusion.macro import scheduler as macro_scheduler

    def _boom() -> Dict[str, Any]:
        raise TypeError("返回载荷不是字典")

    with caplog.at_level("WARNING", logger=macro_scheduler.logger.name):
        macro_scheduler.collect_chain(ak_fetcher=_boom, nbs_fetcher=None, live_fallback=False)

    assert any(record.exc_info for record in caplog.records), caplog.text
    assert any("适配器缺陷" in record.getMessage() for record in caplog.records), caplog.text


def test_item_10_the_macro_gap_fill_keeps_the_traceback_of_a_defect(caplog):
    """补缺口那一处的 catch 同理：缺陷留栈，缺口照旧留在 unfilled 里。"""
    from fusion.macro import scheduler as macro_scheduler

    def _boom() -> Dict[str, Any]:
        raise AttributeError("载荷没有 series")

    with caplog.at_level("WARNING", logger=macro_scheduler.logger.name):
        filled = macro_scheduler._fill_missing_series(
            ["pmi"], ak_fetcher=_boom, nbs_fetcher=None, live_fallback=False
        )

    assert any(record.exc_info for record in caplog.records), caplog.text
    assert filled["rows"] == []


def test_item_10_an_upstream_failure_in_the_macro_fallback_stays_a_warning(caplog):
    """口径锁：上游超时只留一行 warning，不按缺陷记。"""
    from fusion.macro import scheduler as macro_scheduler

    def _timeout() -> Dict[str, Any]:
        raise TimeoutError("上游超时")

    with caplog.at_level("WARNING", logger=macro_scheduler.logger.name):
        macro_scheduler.collect_chain(ak_fetcher=_timeout, nbs_fetcher=None, live_fallback=False)

    assert not any(record.exc_info for record in caplog.records), caplog.text
