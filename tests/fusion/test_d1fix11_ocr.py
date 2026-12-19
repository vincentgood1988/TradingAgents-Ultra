"""D1-FIX11：九条定向修复各自的钉住用例。

每条用例对应一条复验意见：退回修前实现必须变红，改好之后才绿。
相邻的正确行为各配一条口径锁，钉住修法不许顺手改掉别的分支。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence

import pytest
from macro_data import series_row


# ---------------------------------------------------------------------------
# 条目 2：状态码读不成整数只作废这一天，不许冲出整条通道
# ---------------------------------------------------------------------------

_CCTV_HTML = (
    "<ul>"
    '<li><a href="https://tv.cctv.com/2026/11/07/VIDEa.shtml" '
    'title="[视频]中央发出通知 部署代表选举工作">x</a></li>'
    "</ul>"
)


class _Response:
    """最小响应替身：状态码按用例给，正文给字节。"""

    def __init__(self, status_code: Any, body: str = "") -> None:
        self.status_code = status_code
        self.content = str(body).encode("utf-8")
        self.encoding = "utf-8"


class _NoLimiter:
    """限流替身：用例不该为令牌桶等真时钟。"""

    def acquire(self, tokens: float = 1.0) -> float:
        return 0.0


def _cctv_adapter(http: Any) -> Any:
    from fusion.config import FusionConfig
    from fusion.news import collector

    adapter = collector.CctvAdapter(
        {
            "key": "cctv",
            "name": "新闻联播",
            "channel": "http",
            "endpoint": "https://tv.cctv.com/lm/xwlb/?date={ymd}",
        },
        http=http,
        config=FusionConfig({"FUSION_ENABLE_NEWSFLOW": "true"}),
    )
    adapter.limiter = _NoLimiter()
    return adapter


def test_item_02_a_bad_status_code_only_costs_that_day():
    """状态码是字符串/替身对象时按「无状态码」处置，更早一天的页面照常取回来。"""
    pages = [_Response("not-a-number"), _Response(200, _CCTV_HTML)]
    asked: List[str] = []

    class _Http:
        def get(self, url: str, **_kwargs: Any) -> Any:
            asked.append(url)
            return pages[min(len(asked) - 1, len(pages) - 1)]

    adapter = _cctv_adapter(_Http())
    items = adapter._fetch()

    assert len(asked) == 2, "状态码读不成整数的那一天应当只作废自己"
    assert [item["title"] for item in items] == ["中央发出通知 部署代表选举工作"]


def test_item_02_all_days_unreadable_names_the_conversion_failure():
    """三天的状态码都读不成整数：回执要写明是转换失败，不是「页面解析不出条目」。"""

    class _Http:
        def get(self, url: str, **_kwargs: Any) -> Any:
            return _Response("not-a-number")

    adapter = _cctv_adapter(_Http())

    with pytest.raises(Exception) as caught:
        adapter._fetch()

    assert "不能转成整数" in str(caught.value), str(caught.value)


# ---------------------------------------------------------------------------
# 条目 3：主源失败时回执形状不变，缺口四个键不许整段消失
# ---------------------------------------------------------------------------

_GAP_KEYS = ("missing_series", "unfilled", "unfillable", "untried")


def _empty_leg(provider: str) -> Any:
    def _fetch() -> Dict[str, Any]:
        return {"source": provider, "series": [], "errors": []}

    return _fetch


def test_item_03_the_payload_defaults_keep_the_gap_fields():
    """``_payload`` 的缺省键里必须有缺口那四个，读侧才敢直接下标取值。"""
    from fusion.macro import scheduler as macro_scheduler

    payload = macro_scheduler._payload(macro_scheduler.STATUS_EMPTY)

    for key in _GAP_KEYS:
        assert payload[key] == [], key


def test_item_03_a_failed_primary_still_reports_the_gap_fields(mysql_scratch):
    """整轮取空的回执同样要带缺口键：主源失手不等于这几个键可以缺席。"""
    from fusion.macro import scheduler as macro_scheduler

    result = macro_scheduler.run_daily(
        live=True,
        ak_fetcher=_empty_leg("akshare"),
        nbs_fetcher=_empty_leg("nbs"),
        engine=mysql_scratch("item03"),
    )

    assert result["status"] == "empty"
    for key in _GAP_KEYS:
        assert result[key] == [], key


# ---------------------------------------------------------------------------
# 条目 4：只注入降级段的统计局取数函数时，主源那几条腿一条都不许出网
# ---------------------------------------------------------------------------

def test_item_04_every_official_leg_is_blocked_without_its_injection(monkeypatch):
    """主源四条腿各自的「没注入就不出网」开关都挂在同一个映射上：一条都不许漏。"""
    import requests

    from fusion.macro import official_api

    def _boom(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("没有注入取数对象的官方腿不许出网")

    monkeypatch.setattr(requests, "get", _boom)
    monkeypatch.setattr(requests.Session, "request", _boom)

    result = official_api.fetch_all(live=True, offline=True)

    assert result["series"] == []
    assert {item["source"] for item in result["errors"]} == set(official_api.LEG_INJECTION)
    assert all(item.get("offline") for item in result["errors"]), result["errors"]


def test_item_04_only_the_fallback_fetcher_injected_stays_off_the_network(
    monkeypatch, mysql_scratch
):
    """只给降级段的 ``nbs_fetcher``：主源照旧跑一级，但它这一轮的官方腿全按离线跳过。

    这条是卡面第 4 条的反证：主源真正会出网的那几条腿由 ``offline_primary`` 拦在
    「没注入就不联网」这一支上，真实端点本来就打不到；把哨兵条件补成
    ``ak_fetcher or nbs_fetcher`` 之后，主源那一级的尝试记录会整段消失。
    """
    import requests

    from fusion.macro import nbs_api, scheduler as macro_scheduler

    def _boom(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("只注入降级段取数函数的一轮不许打真实端点")

    monkeypatch.setattr(requests, "get", _boom)
    monkeypatch.setattr(requests.Session, "request", _boom)
    monkeypatch.setattr(nbs_api, "fetch_series", _boom)

    calls: List[str] = []

    def _nbs() -> Dict[str, Any]:
        calls.append("nbs")
        return {"source": "nbs", "series": [series_row("pmi")], "errors": []}

    result = macro_scheduler.run_daily(
        live=True,
        nbs_fetcher=_nbs,
        engine=mysql_scratch("item04"),
    )

    assert calls == ["nbs"], calls
    assert result["source_used"] == "nbs", result["source_used"]
    providers = [item["provider"] for item in result["attempts"]]
    assert providers[0] == "macro_official", result["attempts"]


# ---------------------------------------------------------------------------
# 条目 5：来源只写真正进返回体的那几只标的
# ---------------------------------------------------------------------------

class _GreedyFallback:
    """降级段替身：缺口那只与缺口外的标的都回，缺口外的那只不该进返回体。"""

    def fetch(self, symbols: Sequence[str]) -> Dict[str, Any]:
        return {
            "000002": {"price": 9.9, "source": "tdx"},
            "000004": {"price": 1.0, "source": "cn_akshare"},
        }


def _chained(payload: Mapping[str, Any], fallback: Any) -> Any:
    from fusion.adapters import FusionAdapter, FusionAdapterRegistry
    from fusion.adapters.chain import SourceChain
    from fusion.config import FusionConfig
    from fusion.monitor import quotes as quotes_mod
    from fusion.monitor.tick import ChainedQuoteSource

    class _Primary(FusionAdapter):
        module = "monitor"

        def __init__(self) -> None:
            super().__init__(
                FusionConfig({"FUSION_ENABLE_MONITOR": "true"}),
                max_retries=0,
                backoff_base=0.0,
            )
            self.name = quotes_mod.NAME

        def _fetch(self, symbols: Any, **_kwargs: Any) -> Dict[str, Any]:
            return dict(payload)

    registry = FusionAdapterRegistry()
    registry.register(_Primary())
    return ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary=quotes_mod.NAME, fallbacks=("tdx",)),
        registry=registry,
        fallback=fallback,
    ), quotes_mod


def test_item_05_last_source_names_only_the_quotes_that_were_written():
    """降级段回了缺口外的标的：那只没进返回体，它的源名也不许拼进来源。"""
    from fusion.monitor import quotes as quotes_mod

    source, quotes_mod = _chained(
        {
            "600519": {"price": 1688.0, "source": quotes_mod.NAME},
            quotes_mod.MISSING_KEY: ["000002"],
        },
        _GreedyFallback(),
    )

    source.fetch(["600519", "000002"])

    assert "000004" not in source.last_source.split(","), source.last_source
    assert source.last_source == f"{quotes_mod.NAME},tdx", source.last_source
    assert source.last_missing == []


def test_item_05_a_prefixed_primary_key_is_not_credited_to_the_fallback():
    """主源用带前缀的键给了这只、又把它列进缺口：它的源名不该被算成降级段供的数。"""
    from fusion.monitor import quotes as quotes_mod

    source, quotes_mod = _chained(
        {
            "sh600519": {"price": 1688.0, "source": quotes_mod.NAME},
            quotes_mod.MISSING_KEY: ["600519", "000002"],
        },
        _GreedyFallback(),
    )

    source.fetch(["600519", "000002"])

    assert source.last_source == f"{quotes_mod.NAME},tdx", source.last_source


# ---------------------------------------------------------------------------
# 条目 6：价读不出来的一笔不许被写成「成交额读不出来」
# ---------------------------------------------------------------------------

def test_item_06_a_missing_price_is_not_reported_as_a_missing_amount(caplog):
    """价非有限、额的读数好好的：日志要说清是价或额，不许只说额。"""
    from fusion.config import FusionConfig
    from fusion.monitor import quotes as quotes_mod

    body = '0=[0,"0/09:30/1e999/0.00/100/5000/B"];'

    class _Http:
        def get(self, url: str, **_kwargs: Any) -> Any:
            return _Response(200, body)

    adapter = quotes_mod.MonitorTencentAdapter(
        FusionConfig({"FUSION_ENABLE_MONITOR": "true"}),
        http=_Http(),
        max_retries=0,
        backoff_base=0.0,
    )
    adapter.limiter = _NoLimiter()

    with caplog.at_level("WARNING", logger=quotes_mod.logger.name):
        summary = adapter._tick_summary("sh600519")

    assert summary[quotes_mod.TICKS_MISSING_KEY] is True
    messages = [record.getMessage() for record in caplog.records]
    assert any("价或成交额读不出来" in item for item in messages), messages


# ---------------------------------------------------------------------------
# 条目 7：一页对一页的 +1 特判只对「请求第 0 页」成立
# ---------------------------------------------------------------------------

def test_item_07_the_one_based_echo_only_fits_page_zero():
    """请求第 2 页、回显第 3 页不是「同一页的两种写法」，必须判成对不上。"""
    from fusion.monitor import quotes as quotes_mod

    assert quotes_mod._page_echo_matches(1, 0) is True
    assert quotes_mod._page_echo_matches(3, 2) is False
    assert quotes_mod._page_echo_matches(2, 2) is True


def test_item_07_page_zero_still_accepts_both_numberings():
    """口径锁：0 起计与 1 起计在首页上仍是同一条口径。"""
    from fusion.monitor import quotes as quotes_mod

    assert quotes_mod._page_echo_matches(0, 0) is True
    assert quotes_mod._page_echo_matches("1", "0") is True
    assert quotes_mod._page_echo_matches(None, 0) is None


# ---------------------------------------------------------------------------
# 条目 8：有专题但不是最新页，不许写成「这一年没有专题」
# ---------------------------------------------------------------------------

_PBC_INDEX_TWO_YEARS = (
    '<a href="/pbc/2027/index.html">2027年统计数据</a>'
    '<a href="/pbc/2026/index.html">2026年统计数据</a>'
)


def test_item_08_the_warning_does_not_claim_the_year_page_lacks_the_topic(caplog):
    """2026 年页上有专题，只是不是最新页：文案不许说成 2027/2026 年页没有专题。"""
    from fusion.macro import official_api

    pages = {
        2027: '<a href="/pbc/2027/">信贷收支表</a>',
        2026: '<a href="/pbc/2026/topic.xls.html">社会融资规模</a>',
    }

    with caplog.at_level("WARNING", logger=official_api.logger.name):
        picked, page_year = official_api.find_social_financing_xls(
            _PBC_INDEX_TWO_YEARS, lambda href, year: pages[year]
        )

    assert picked == "/pbc/2026/topic.xls.html"
    assert page_year == 2026, "用的是哪一年那一页，年份就要跟着交出去"
    messages = [record.getMessage() for record in caplog.records]
    assert any("2026 年页有「社会融资规模」专题" in item for item in messages), messages
    assert not any("2026 年页没有" in item for item in messages), messages


# ---------------------------------------------------------------------------
# 条目 9：社融专题锚在增量那张表上，存量不许当专题
# ---------------------------------------------------------------------------

_PBC_INDEX_ONE_YEAR = '<a href="/pbc/2027/index.html">2027年统计数据</a>'


def test_item_09_the_increment_topic_wins_over_the_stock_topic():
    """同一页同时挂着两张表的入口：要取增量那张，不许按页面顺序拿到存量。"""
    from fusion.macro import official_api

    page = (
        '<a href="/pbc/2027/cunliang.xls.html">社会融资规模</a>'
        '<a href="/pbc/2027/zengliang.xls.html">社会融资规模增量</a>'
    )

    picked, page_year = official_api.find_social_financing_xls(
        _PBC_INDEX_ONE_YEAR, lambda href, year: page
    )

    assert picked == "/pbc/2027/zengliang.xls.html", picked
    assert page_year == 2027


def test_item_09_a_page_with_only_the_stock_table_is_not_a_topic():
    """口径锁：整页只有「社会融资规模存量」时，这一年按没有社融专题算。"""
    from fusion.macro import official_api

    page = '<a href="/pbc/2027/cunliang.xls.html">社会融资规模存量</a>'

    with pytest.raises(ValueError) as caught:
        official_api.find_social_financing_xls(_PBC_INDEX_ONE_YEAR, lambda href, year: page)

    assert "社会融资规模" in str(caught.value)
