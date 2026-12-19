"""B8-FIX3：第三轮 OCR 12 条意见的逐条回归用例。

每条用例对应一条意见，名字带条目号，断言钉在缺陷本身上：缺陷还在时它们会红。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping

import pytest

from fusion.adapters import (
    FusionAdapter,
    FusionAdapterRegistry,
    FusionError,
    FusionErrorCode,
    SourceChain,
    module_state,
    reset_state,
    run_chain,
)
from fusion.config import FusionConfig


@pytest.fixture(autouse=True)
def _clean_chain_state():
    reset_state()
    yield
    reset_state()


@pytest.fixture
def monitor_on(isolated_news_engine):
    """打开盯盘模块开关：非凭据键只认数据库覆盖层，故写进本用例的临时库。"""
    from fusion.config import registry, reload_config

    registry.save_overrides({"FUSION_ENABLE_MONITOR": "true"})
    reload_config()
    yield
    registry.clear_overrides()
    reload_config()


# ---------------------------------------------------------------------------
# 条目 6：主源快照必须带判定要读的涨跌幅 / 换手率 / 量比
# ---------------------------------------------------------------------------

#: ``sh600519`` 分钟线响应里 ``qt`` 报价数组的真实内容（88 段，2026-11-06 实测抓取，
#: 与同一时刻 ``qt.gtimg.cn`` 报价串逐段一致）：``[4]`` 昨收 1452.00、``[32]`` 涨跌幅 0.07、
#: ``[38]`` 换手率 0.34、``[49]`` 量比 0.65。
REAL_QT_ROW: List[str] = [
    "1", "贵州茅台", "600519", "1453.00", "1452.00", "1450.00", "42848", "23139", "19709",
    "1452.00", "2", "1451.60", "1", "1451.33", "1", "1451.01", "1", "1451.00", "5", "1453.00",
    "2", "1453.01", "2", "1453.06", "1", "1453.07", "8", "1453.19", "1", "", "20261106161458",
    "1.00", "0.07", "1457.72", "1436.00", "1453.00/42848/6199528289", "42848", "619953", "0.34",
    "22.11", "", "1457.72", "1436.00", "1.50", "18163.69", "18163.69", "6.70", "1597.20",
    "1306.80", "0.65", "-4", "1446.87", "21.13", "22.06", "", "", "-0.02", "619952.8289",
    "232.4800", "16", "   A", "GP-A", "7.70", "4.38", "3.58", "30.29", "26.74", "1539.98",
    "1151.01", "8.84", "15.04", "11.04", "1250081601", "1250081601", "-16.67", "-2.94",
    "1250081601", "", "", "5.05", "0.21", "", "CNY", "0", "___D__F__N", "1450.04", "3", "",
]


def _real_minute_payload(last_row: str = "1500 1453.00 42848 6199528289") -> Dict[str, Any]:
    return {
        "code": 0,
        "msg": "",
        "data": {
            "sh600519": {
                "data": {"data": ["0930 1450.00 1561 226345000.00", last_row], "date": "20261106"},
                "qt": {"v_ff_sh600519": [], "sh600519": list(REAL_QT_ROW)},
            }
        },
    }


def test_item_06_snapshot_carries_the_three_fields_condition_reads():
    """旧实现只给 price / volume / amount：涨跌幅与量比条件在主源成功时永远 skipped。"""
    from fusion.monitor import quotes

    quote = quotes.parse_minute(_real_minute_payload(), "sh600519")

    assert quote["prev_close"] == 1452.0
    # 自己按 最新价 / 昨收 - 1 算，结果与对端给的 [32] = 0.07 一致
    assert quote["change_pct"] == 0.07
    assert quote["turnover_rate"] == 0.34
    assert quote["volume_ratio"] == 0.65


def test_item_06_fields_drive_the_condition_layer_instead_of_skipping():
    """主源快照进了判定层要真能判：涨幅 3% 的默认阈值够得着，量比也参与判定。"""
    from fusion.monitor import condition, quotes

    quote = quotes.parse_minute(_real_minute_payload("1500 1510.00 42848 6199528289"), "sh600519")
    settings = {
        "change_up": 3.0,
        "change_down": -2.0,
        "volume_ratio": 0.6,
        "switches": {"change_pct": True, "volume_ratio": True},
    }

    evaluation = condition.evaluate({"symbol": "600519"}, quote, conditions=settings)

    assert "change_pct" not in evaluation.skipped
    assert "volume_ratio" not in evaluation.skipped
    assert {hit.code for hit in evaluation.hits} >= {"change_pct", "volume_ratio"}


def test_item_06_missing_qt_row_keeps_the_keys_absent():
    """没有报价数组时不补 0：缺值继续由判定层判 skipped，不伪造「涨跌幅 0%」。"""
    from fusion.monitor import quotes

    payload = {
        "code": 0,
        "msg": "",
        "data": {"sh600519": {"data": {"data": ["0930 1450.00 1561 226345000.00"]}}},
    }

    quote = quotes.parse_minute(payload, "sh600519")

    assert "change_pct" not in quote and "volume_ratio" not in quote
    assert "turnover_rate" not in quote


# ---------------------------------------------------------------------------
# 条目 7：标的归一不许「搜数字再截前六位」，那是另一只票
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw", ["600519.5", "600519,000001", "sh6005195", "600519000001"])
def test_item_07_code_with_extra_digits_is_rejected_not_truncated(raw):
    """旧实现把整串数字拼起来取前六位：``600519.5`` 会变成贵州茅台，``600519,000001`` 也一样。"""
    from fusion.monitor.quotes import tencent_code

    assert tencent_code(raw) == ""


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("600519", "sh600519"),
        ("sh600519", "sh600519"),
        ("600519.SH", "sh600519"),
        ("SH.600519", "sh600519"),
        ("920000", "bj920000"),
    ],
)
def test_item_07_documented_forms_still_resolve(raw, expected):
    """收窄归一只收窄「猜」：四种合法写法与段位表兜底照旧成立。"""
    from fusion.monitor.quotes import tencent_code

    assert tencent_code(raw) == expected


def test_item_07_failed_code_is_dropped_from_the_request_instead_of_misattributed():
    """认不出就不取数：坏写法不许变成「另一只票的成功响应」写进快照。"""
    from fusion.monitor import quotes

    class _Http:
        def __init__(self) -> None:
            self.calls: List[str] = []

        def get(self, url, params=None, **_kwargs):
            self.calls.append(str((params or {}).get("code")))
            raise FusionError(FusionErrorCode.UPSTREAM_ERROR, "不该发请求", provider=quotes.NAME)

    http = _Http()
    adapter = quotes.MonitorTencentAdapter(http=http, with_ticks=False)
    adapter.max_retries = 0

    with pytest.raises(FusionError) as caught:
        adapter.fetch(["600519.5"])

    assert http.calls == []
    assert caught.value.code == FusionErrorCode.INVALID_PARAM.code


# ---------------------------------------------------------------------------
# 条目 5：部分标的失败要落到返回体里，不许静默消失
# ---------------------------------------------------------------------------

def _minute_payload(code: str, price: str = "1500 10.60 120 127200") -> Dict[str, Any]:
    return {"code": 0, "msg": "", "data": {code: {"data": {"data": [price], "date": "20261106"}}}}


def test_item_05_partial_failure_is_written_into_the_adapter_payload():
    """一只成功一只失败：失败的标的不许从载荷里消失（旧实现只留成功的那只）。"""
    from fusion.monitor import quotes

    class _Http:
        def get(self, url, params=None, **_kwargs):
            code = str((params or {}).get("code"))
            if code == "sz000002":
                return SimpleNamespace(status_code=500, content=b"", text="")
            return SimpleNamespace(
                status_code=200,
                content=json.dumps(_minute_payload(code)).encode("utf-8"),
                text=json.dumps(_minute_payload(code)),
            )

    adapter = quotes.MonitorTencentAdapter(http=_Http(), with_ticks=False)
    adapter.max_retries = 0

    payload = adapter.fetch(["600519", "000002"])

    assert set(payload) == {"600519", quotes.MISSING_KEY}
    assert payload[quotes.MISSING_KEY] == ["000002"]
    assert payload["600519"]["price"] == 10.6


def test_item_05_chain_strips_the_reserved_key_and_keeps_the_unfilled_gap():
    """链上消费方只拿标的字典，缺值单独落在 ``last_missing``，不混进标的键。

    主源缺的那几只现在会再问降级段一次；这里的降级段桩一只都不给，缺口因此照旧留着。
    """
    from fusion.monitor import quotes
    from fusion.monitor.tick import ChainedQuoteSource

    class _Stub(FusionAdapter):
        def __init__(self) -> None:
            super().__init__(FusionConfig({"FUSION_ENABLE_MONITOR": "true"}), max_retries=0, backoff_base=0.0)
            self.name = quotes.NAME
            self.module = "monitor"

        def _fetch(self, symbols, **_kwargs):
            return {
                "600519": {"price": 1688.0, "source": quotes.NAME},
                quotes.MISSING_KEY: ["000002"],
            }

    class _Fallback:
        calls = 0

        def fetch(self, symbols):
            _Fallback.calls += 1
            return {}

    registry = FusionAdapterRegistry()
    registry.register(_Stub())
    source = ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary=quotes.NAME, fallbacks=("tdx",)),
        registry=registry,
        fallback=_Fallback(),
    )

    payload = source.fetch(["600519", "000002"])

    assert set(payload) == {"600519"}
    assert source.last_missing == ["000002"]
    assert source.last_degraded is False
    # 缺口那一只问过一次降级段；降级段没供数，所以既没补上、也没记成降级在跑。
    assert _Fallback.calls == 1


def test_item_05_run_tick_reports_missing_symbols_next_to_skipped(monitor_on, monitor_engine):
    """返回体里点得出是哪只没取到：``missing`` 与 ``skipped`` 不再只能靠猜。"""
    from fusion.monitor import tick, watch

    watch.save_watch("u1", {"symbol": "000002"}, engine=monitor_engine)

    class _Source:
        last_source = "monitor_tencent"
        last_degraded = False

        def fetch(self, symbols):
            # 读数按轮刷新：tick 在取数之前把三个字段归零，缺口由取数这一侧重新写出来。
            self.last_missing = ["000002"]
            return {}

    result = tick.run_tick(
        user_id="u1",
        quotes={},
        engine=monitor_engine,
        live=True,
        source=_Source(),
        now=datetime(2026, 10, 22, 2, tzinfo=timezone.utc),
    )

    assert result["missing"] == ["000002"]
    assert result["skipped"] == 1


# ---------------------------------------------------------------------------
# 条目 2：央视回退循环要把「200 但正文没条目」也当成没发布，继续往前退
# ---------------------------------------------------------------------------

CCTV_GOOD_PAGE = (
    "<html><body><ul>"
    '<li><a href="https://tv.cctv.com/2026/11/06/VIDEa.shtml" title="[视频]中央发出通知 部署代表选举工作">x</a></li>'
    '<li><a href="https://tv.cctv.com/2026/11/06/VIDEb.shtml" title="世界媒体峰会在北京举办">x</a></li>'
    "</ul></body></html>"
)

CCTV_EMPTY_PAGE = "<html><body><div class='empty'>页面正在生成</div></body></html>"


class _ByDayHttp:
    """按日期页返回预置正文：字典里缺的那天按 HTTP 404 处理。"""

    def __init__(self, pages: Mapping[str, Any]) -> None:
        self.pages = dict(pages)
        self.calls: List[str] = []

    def get(self, url, **_kwargs):
        self.calls.append(url)
        page = self.pages.get(url)
        if page is None:
            return SimpleNamespace(status_code=404, content=b"", text="")
        if isinstance(page, int):
            return SimpleNamespace(status_code=page, content=b"", text="")
        return SimpleNamespace(status_code=200, content=page.encode("utf-8"), text=page)


def test_item_02_200_but_empty_body_falls_back_to_an_earlier_day():
    """首日 200 空壳页：旧实现从解析里抛 UPSTREAM_ERROR 直接跳出循环，整条通道失败。"""
    from fusion.news import collector

    days = collector.cctv_candidates()
    http = _ByDayHttp(
        {
            f"https://tv.cctv.com/{days[0]}.shtml": CCTV_EMPTY_PAGE,
            f"https://tv.cctv.com/{days[1]}.shtml": CCTV_GOOD_PAGE,
        }
    )
    adapter = collector.CctvAdapter(
        {
            "key": "cctv",
            "name": "新闻联播",
            "channel": "http",
            "endpoint": "https://tv.cctv.com/{ymd}.shtml",
        },
        http=http,
    )
    adapter.max_retries = 0

    items = adapter.fetch(10)

    assert [item["title"] for item in items] == [
        "中央发出通知 部署代表选举工作",
        "世界媒体峰会在北京举办",
    ]
    assert http.calls == [
        f"https://tv.cctv.com/{days[0]}.shtml",
        f"https://tv.cctv.com/{days[1]}.shtml",
    ]


def test_item_02_all_three_days_empty_still_reports_one_upstream_failure():
    """三天都取不到才失败，且错误里说得清最后一次是「解析不出条目」还是状态码。"""
    from fusion.news import collector

    days = collector.cctv_candidates()
    http = _ByDayHttp({f"https://tv.cctv.com/{day}.shtml": CCTV_EMPTY_PAGE for day in days})
    adapter = collector.CctvAdapter(
        {
            "key": "cctv",
            "name": "新闻联播",
            "channel": "http",
            "endpoint": "https://tv.cctv.com/{ymd}.shtml",
        },
        http=http,
    )
    adapter.max_retries = 0

    with pytest.raises(FusionError) as caught:
        adapter.fetch(10)

    assert caught.value.code == FusionErrorCode.UPSTREAM_ERROR.code
    assert "没有解析出条目" in caught.value.message
    assert len(http.calls) == len(days)


# ---------------------------------------------------------------------------
# 条目 3：整期节目要整条判，别把标题里带这六个字的真新闻一起扔掉
# ---------------------------------------------------------------------------

def test_item_03_news_item_whose_title_contains_the_phrase_is_kept():
    """``新闻联播完整版`` 只是标题的一部分时不是整期节目：旧写法 search 到就丢。"""
    from fusion.news import collector

    html = (
        "<html><body><ul>"
        '<li><a href="https://tv.cctv.com/2026/11/06/VIDEa.shtml" title="评论：新闻联播完整版上线十周年">x</a></li>'
        '<li><a href="https://tv.cctv.com/2026/11/06/VIDEb.shtml" title="世界媒体峰会在北京举办">x</a></li>'
        "</ul></body></html>"
    )

    items = collector.parse_cctv_list(html, 10)

    assert [item["title"] for item in items] == [
        "评论：新闻联播完整版上线十周年",
        "世界媒体峰会在北京举办",
    ]


@pytest.mark.parametrize(
    "whole_show",
    [
        "《新闻联播》 20261106 19:00",
        "《新闻联播》20261106",
        "新闻联播完整版",
        "新闻联播完整版 20261106",
    ],
)
def test_item_03_whole_show_titles_are_still_filtered(whole_show):
    """收窄判据不许放过整期节目本身：四种真实写法都要继续被跳过。"""
    from fusion.news import collector

    html = (
        "<html><body><ul>"
        f'<li><a href="https://tv.cctv.com/2026/11/06/VIDEwhole.shtml" title="{whole_show}">x</a></li>'
        '<li><a href="https://tv.cctv.com/2026/11/06/VIDEb.shtml" title="世界媒体峰会在北京举办">x</a></li>'
        "</ul></body></html>"
    )

    items = collector.parse_cctv_list(html, 10)

    assert [item["title"] for item in items] == ["世界媒体峰会在北京举办"]


def test_item_03_whole_show_with_video_prefix_is_still_filtered():
    """整期那条常写成 ``[视频]《新闻联播》 …``：剥前缀再判，别为了收窄判据把它漏过去。"""
    from fusion.news import collector

    html = (
        "<html><body><ul>"
        '<li><a href="https://tv.cctv.com/2026/11/06/VIDEwhole.shtml" title="[视频]《新闻联播》 20261106 19:00">x</a></li>'
        '<li><a href="https://tv.cctv.com/2026/11/06/VIDEb.shtml" title="世界媒体峰会在北京举办">x</a></li>'
        "</ul></body></html>"
    )

    items = collector.parse_cctv_list(html, 10)

    assert [item["title"] for item in items] == ["世界媒体峰会在北京举办"]


# ---------------------------------------------------------------------------
# 条目 4：单轮上限要跟着启用家数走，不能只跟定义表
# ---------------------------------------------------------------------------

def test_item_04_round_cap_never_exceeds_the_enabled_platforms(monkeypatch):
    """定义表 24 条、启用 5 条：上限仍是 5（旧实现只读定义表常量 23，与启用家数无关）。"""
    from fusion.news import collector, platforms

    grown = list(platforms.PLATFORMS) + [
        dict(platforms.PLATFORMS[0], key="extra_offline", name="离线占位", enabled=False)
    ]
    monkeypatch.setattr(platforms, "PLATFORMS", grown)
    monkeypatch.setattr(collector, "MAX_PLATFORMS_PER_RUN", len(grown))

    enabled = platforms.enabled_keys()

    assert collector.platform_cap() == len(enabled)
    assert collector.platform_cap() < len(grown)
    assert collector.NewsCollector(FusionConfig({}))._targets(None) == enabled


def test_item_04_explicit_keys_are_still_capped_by_the_same_limit(monkeypatch):
    """点名跑哪几家也走同一个上限：上限变化不许只作用在「不点名」那条路上。"""
    from fusion.news import collector, platforms

    enabled = platforms.enabled_keys()
    collector_obj = collector.NewsCollector(FusionConfig({}))
    monkeypatch.setattr(collector, "MAX_PLATFORMS_PER_RUN", 2)

    assert collector.platform_cap() == 2
    assert collector_obj._targets(None) == enabled[:2]
    assert collector_obj._targets(enabled) == enabled[:2]


# ---------------------------------------------------------------------------
# 条目 8：摘要抬头的平台家数按这批行算，不按启用中的平台定义算
# ---------------------------------------------------------------------------

def _news_rows(platforms: List[str]) -> List[Dict[str, Any]]:
    return [
        {
            "platform": key,
            "title": f"{key} 的政策与资金面更新",
            "hot_value": 100.0 + index,
        }
        for index, key in enumerate(platforms)
    ]


def test_item_08_header_counts_the_sample_platforms_not_the_enabled_ones():
    """只给一家平台的行：抬头必须写 1，而不是启用家数（旧实现写 5）。"""
    from fusion.news import platforms, sentiment

    text = sentiment.as_analyst_input(_news_rows(["cls"]))

    assert text.startswith("## 1 平台新闻舆情摘要")
    assert len(platforms.enabled_keys()) > 1


def test_item_08_header_counts_platforms_that_are_not_enabled_today():
    """22 家的历史行：抬头按 22 写，与今天启用了几家无关。"""
    from fusion.news import sentiment

    names = [f"source_{index:02d}" for index in range(22)]

    text = sentiment.as_analyst_input(_news_rows(names))

    assert text.startswith("## 22 平台新闻舆情摘要")


def test_item_08_empty_sample_does_not_claim_zero_platforms():
    """零样本时不虚报平台家数：不写任何家数，改为点明「平台未标注」。"""
    from fusion.news import sentiment

    text = sentiment.as_analyst_input([])
    assert text.startswith("## 新闻舆情摘要（样本 0 条，平台未标注）")
    assert "平台 " not in text.splitlines()[0]


# ---------------------------------------------------------------------------
# 条目 9：沪市行要显式带缺值标记，缺成交额时排序不许整组塌成 0
# ---------------------------------------------------------------------------

#: 榜单行在后、逐标的块在前的沪市文本：块先被扫到，榜单行的成交额只能靠事后补。
SSE_TEXT_SUMMARY_AFTER_BLOCK = [
    "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
    "证券代码: 600569 证券简称: 安阳钢铁",
    "买入营业部名称",
    "(1) 某证券营业部          1234.00",
    "卖出营业部名称",
    "(1) 另一证券营业部          567.00",
    "(1) 600569 安阳钢铁 10.18% 113800476 20849.10",
]


def test_item_09_summary_line_after_the_block_still_fills_turnover_amount():
    """榜单行在块后面：旧实现冻结时取不到，成交额一路是 None（= 排序里的 0）。"""
    from fusion.longhubang import exchange

    blocks = exchange.parse_sse_file(SSE_TEXT_SUMMARY_AFTER_BLOCK)

    assert blocks[0]["turnover_amount"] == 20849.10 * 1e4
    assert blocks[0]["deviation_pct"] == 10.18


def test_item_09_sse_rows_carry_the_missing_flag_explicitly():
    """沪市行也要写 ``amount_missing``：不写就被当成「金额已知」，缺金额的行混进净额 0 的那堆。"""
    from fusion.longhubang import exchange

    class _Http:
        def get(self, url, params=None, headers=None, timeout=None):
            body = {"fileContents": list(SSE_TEXT_SUMMARY_AFTER_BLOCK)}
            return SimpleNamespace(status_code=200, text=f"cb({json.dumps(body, ensure_ascii=False)})")

        def get_json(self, *args, **kwargs):  # pragma: no cover - 沪市走原始文本
            raise AssertionError("沪市不走 JSON 入口")

    adapter = exchange.ExchangeLhbAdapter(http=_Http(), interval_sec=0.0)
    adapter.max_retries = 0

    # 不取席位明细时没有「席位合计回填」那条路，缺值标记只能由本行自己的金额推出来。
    stocks, records = adapter._fetch_sse("2025-06-10", 5, include_seats=False)

    assert records == []
    assert stocks[0]["amount_missing"] is False
    assert stocks[0]["net_amt"] == 1234.0 - 567.0
    assert stocks[0]["buy_amt"] == 1234.0


def test_item_09_sort_key_does_not_collapse_when_turnover_amount_is_missing():
    """成交额缺（None）但席位金额已知：按这行自己的买卖合计排，不塌成同一个 0。"""
    from fusion.longhubang.exchange import lhb_sort_key

    heavy = {"amount_missing": True, "net_amt": 0.0, "turnover_amount": None,
             "buy_amt": 9.0e8, "sell_amt": 1.0e8}
    light = {"amount_missing": True, "net_amt": 0.0, "turnover_amount": None,
             "buy_amt": 1.0e7, "sell_amt": 0.0}

    assert lhb_sort_key(heavy) != lhb_sort_key(light)
    assert sorted([light, heavy], key=lhb_sort_key) == [heavy, light]


# ---------------------------------------------------------------------------
# 条目 10：没有席位记录但有交易所给的行内金额，缺值标记必须清掉
# ---------------------------------------------------------------------------

def test_item_10_renumber_clears_the_flag_for_rows_carrying_their_own_amounts():
    """行里已有买卖金额、只是没有席位记录可回填：旧实现把 amount_missing 留成 True。"""
    from fusion.longhubang.exchange import _renumber

    stock = {
        "symbol": "600569",
        "buy_amt": 1234.0,
        "sell_amt": 567.0,
        "net_amt": 667.0,
        "amount_missing": True,
    }

    picked, rows = _renumber([stock], [], "2025-06-10")

    assert picked[0]["amount_missing"] is False
    assert picked[0]["net_amt"] == 667.0
    assert picked[0]["buy_amt"] == 1234.0
    assert rows == []


def test_item_10_renumber_keeps_the_flag_when_no_amount_exists_anywhere():
    """对照组：真的一点金额都没有（深市明细失败的行），标记必须留着，净额不许当真实的 0。"""
    from fusion.longhubang.exchange import _renumber

    stock = {"symbol": "300750", "buy_amt": 0.0, "sell_amt": 0.0, "net_amt": 0.0,
             "amount_missing": True}

    picked, _rows = _renumber([stock], [], "2025-06-10")

    assert picked[0]["amount_missing"] is True
    assert picked[0]["net_amt"] == 0.0


def test_item_10_seat_totals_still_win_over_the_rows_own_amounts():
    """有席位记录时仍按席位合计定稿：这条老口径不许因为新增的兜底分支而失效。"""
    from fusion.longhubang.exchange import _renumber

    stock = {"symbol": "000001", "buy_amt": 1.0, "sell_amt": 1.0, "net_amt": 0.0,
             "amount_missing": True}
    records = [
        {"symbol": "000001", "seat": "某营业部", "buy_amt": 500.0, "sell_amt": 0.0},
        {"symbol": "000001", "seat": "另一营业部", "buy_amt": 0.0, "sell_amt": 125.0},
    ]

    picked, _rows = _renumber([stock], records, "2025-06-10")

    assert picked[0]["buy_amt"] == 500.0
    assert picked[0]["sell_amt"] == 125.0
    assert picked[0]["net_amt"] == 375.0
    assert picked[0]["amount_missing"] is False


# ---------------------------------------------------------------------------
# 条目 11：一家交易所失败时，链路与健康检查要知道这半张榜缺了
# ---------------------------------------------------------------------------

#: 深交所榜单：一只票上榜、不带明细跳转参数（本用例只验「半张榜」的口径）。
SZSE_ONLY = [
    {
        "data": [
            {
                "zqdm": "000001",
                "zqjc": "平安银行",
                "dqrq": "2025-06-10",
                "cjje": "1.5",
                "plyy": "日涨幅偏离值达7%的前5只证券",
            }
        ]
    }
]


class _HalfBrokenExchangeHttp:
    """深交所给数、沪市给一段不是 JSONP 的正文：主源只覆盖半个市场。"""

    def __init__(self) -> None:
        self.urls: List[str] = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.urls.append(url)
        if "showTradePublicFile" in url:
            return SimpleNamespace(status_code=200, text="系统繁忙，请稍后再试", content=b"")
        return SimpleNamespace(
            status_code=200,
            text=json.dumps(SZSE_ONLY, ensure_ascii=False),
            content=json.dumps(SZSE_ONLY, ensure_ascii=False).encode("utf-8"),
        )


def _half_broken_service(monkeypatch):
    from fusion.longhubang import fetch as lhb_fetch

    monkeypatch.setattr(lhb_fetch, "is_trade_day", lambda day: True)
    registry = lhb_fetch.build_registry(loader=None, exchange_http=_HalfBrokenExchangeHttp())
    registry.get("lhb_exchange").max_retries = 0
    return lhb_fetch.LonghubangService(registry=registry, chain="lhb_exchange")


def test_item_11_partial_market_failure_marks_the_batch_degraded(monkeypatch):
    """旧实现只有「两家都失败」才算失败：缺了沪市仍然报 degraded=False。"""
    service = _half_broken_service(monkeypatch)

    body = service.fetch("2025-06-10", top_n=5, include_seats=False, persist=False)

    assert body["status"] == "success"
    assert body["degraded"] is True
    assert body["missing_markets"] == ["sse"]
    assert "上交所" in body["message"]
    assert body["count"] == 1


def test_item_11_partial_market_failure_is_visible_in_chain_health(monkeypatch):
    """健康检查不许还报主源全绿：缺半个市场记「主源残缺」，不记「降级在跑」。"""
    service = _half_broken_service(monkeypatch)

    service.fetch("2025-06-10", top_n=5, include_seats=False, persist=False)

    state = module_state("longhubang")
    assert state["primary_ok"] is False
    # 这一档里主源自己供上了数据、降级段一条都没跑：没有任何降级源在供数，
    # ``fallback_in_use`` 只能为假，来源照实写主源。
    assert state["fallback_in_use"] is False
    assert state["last_provider"] == "lhb_exchange"
    assert state["last_role"] == "primary"


def test_item_11_full_board_stays_success_without_missing_markets(monkeypatch):
    """对照组：两家都给数时不带 missing_markets、也不算降级。"""
    from fusion.longhubang import fetch as lhb_fetch

    class _BothGood:
        def get(self, url, params=None, headers=None, timeout=None):
            if "showTradePublicFile" in url:
                body = {"fileContents": []}
                return SimpleNamespace(
                    status_code=200,
                    text=f"cb({json.dumps(body)})",
                    content=f"cb({json.dumps(body)})".encode("utf-8"),
                )
            return SimpleNamespace(
                status_code=200,
                text=json.dumps(SZSE_ONLY, ensure_ascii=False),
                content=json.dumps(SZSE_ONLY, ensure_ascii=False).encode("utf-8"),
            )

    monkeypatch.setattr(lhb_fetch, "is_trade_day", lambda day: True)
    registry = lhb_fetch.build_registry(loader=None, exchange_http=_BothGood())
    registry.get("lhb_exchange").max_retries = 0
    service = lhb_fetch.LonghubangService(registry=registry, chain="lhb_exchange")

    body = service.fetch("2025-06-10", top_n=5, include_seats=False, persist=False)

    assert body["degraded"] is False
    assert body["missing_markets"] == []
    assert body["message"] == "抓取完成"


# ---------------------------------------------------------------------------
# 条目 1：LPR 也要按数值挑当月最后一天，别拿字符串比日期
# ---------------------------------------------------------------------------

def test_item_01_lpr_picks_the_late_day_when_dates_are_not_zero_padded():
    """``"2026-9-9" > "2026-9-10"`` 字面为真：旧实现让 9 号的读数盖掉 10 号的。"""
    from fusion.macro.official_api import parse_lpr

    payload = {
        "result": {
            "data": [
                {"TRADE_DATE": "2026-09-10", "LPR1Y": 3.10},
                {"TRADE_DATE": "2026-9-9", "LPR1Y": 3.45},
            ]
        }
    }

    rows = parse_lpr(payload)

    assert rows == [{"period_code": "202609", "value": 3.1}]


def test_item_01_lpr_compares_like_the_bond_yield_path():
    """中债那条路已经按 ``_day_key`` 比：两条路径对同一种写法必须给出同一个「当月最后一天」。"""
    from fusion.macro.official_api import _day_key, parse_lpr

    payload = {
        "result": {
            "data": [
                {"TRADE_DATE": "2026-9-9", "LPR1Y": 3.45},
                {"TRADE_DATE": "2026-9-10", "LPR1Y": 3.10},
            ]
        }
    }

    assert _day_key("2026-9-10") > _day_key("2026-9-9")
    assert parse_lpr(payload) == [{"period_code": "202609", "value": 3.1}]


def test_item_01_lpr_keeps_one_point_per_month():
    """跨月的两组读数各留一条，且都是各月最后一天。"""
    from fusion.macro.official_api import parse_lpr

    payload = {
        "result": {
            "data": [
                {"TRADE_DATE": "2026-8-20", "LPR1Y": 3.55},
                {"TRADE_DATE": "2026-8-9", "LPR1Y": 3.65},
                {"TRADE_DATE": "2026-9-9", "LPR1Y": 3.45},
            ]
        }
    }

    assert parse_lpr(payload) == [
        {"period_code": "202608", "value": 3.55},
        {"period_code": "202609", "value": 3.45},
    ]


# ---------------------------------------------------------------------------
# 条目 12：attempts 只有一种形状，下游按一种字段名读得到
# ---------------------------------------------------------------------------

_MACRO_ROW = {
    "series_code": "pmi",
    "nbs_code": "",
    "name": "制造业 PMI",
    "dataset": "pmi",
    "indicator": "pmi",
    "period_code": "202609",
    "period": "2026年9月",
    "value": 50.1,
    "unit": "",
    "transform": "none",
}


def test_item_12_normalized_chain_attempt_keeps_the_reason_readable():
    """归一之后失败原因进 ``reason``：口径文案里点得出是哪一级、因为什么失败。"""
    from fusion.macro import scheduler as macro_scheduler

    chain_attempt = {
        "provider": "macro_official",
        "role": "primary",
        "code": "FUSION_UPSTREAM_ERROR",
        "message": "官方口径 502",
    }

    normalized = macro_scheduler._normalize_attempt(chain_attempt)
    text = macro_scheduler._count_message([normalized])

    assert set(macro_scheduler.ATTEMPT_KEYS) <= set(normalized)
    assert "macro_official" in text and "官方口径 502" in text


def test_item_12_run_daily_attempts_share_one_shape_after_primary_failure(mysql_scratch):
    """主源失败再降级成功：合并后的 attempts 不许一边有 reason、一边只有 message。"""
    from fusion.macro import scheduler as macro_scheduler

    engine = mysql_scratch("b8fix3-macro")

    def _boom():
        raise RuntimeError("官方口径 502")

    def _ak():
        return {"source": "akshare", "series": [dict(_MACRO_ROW)], "errors": [], "missing": []}

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_boom,
        ak_fetcher=_ak,
        # 一级（统计局）这一轮取空：链按数据集往下走，akshare 在三级兜住数据。
        nbs_fetcher=lambda: {"source": "nbs", "series": [], "errors": []},
        engine=engine,
    )

    assert result["status"] == "success"
    for item in result["attempts"]:
        assert {"provider", "series", "errors", "reason"} <= set(item)
    # 拼 message 这条路必须走得通（旧实现在这里 KeyError）
    assert "macro_official" in macro_scheduler._count_message(result["attempts"])


def test_item_12_primary_success_attempts_also_carry_the_same_keys(mysql_scratch):
    """主源成功时本级摘要与链上记录同形状：运营端按同一组字段名读，不按「哪种记录」分支。"""
    from fusion.macro import scheduler as macro_scheduler

    engine = mysql_scratch("b8fix3-macro-hit")

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=lambda: {"source": "macro_official", "series": [dict(_MACRO_ROW)], "errors": []},
        ak_fetcher=lambda: pytest.fail("主源成功就不该打 akshare"),
        nbs_fetcher=lambda: pytest.fail("主源成功就不该打统计局"),
        engine=engine,
    )

    assert result["status"] == "success"
    assert result["attempts"]
    for item in result["attempts"]:
        assert set(macro_scheduler.ATTEMPT_KEYS) <= set(item)
        assert isinstance(item["series"], int) and isinstance(item["errors"], int)
