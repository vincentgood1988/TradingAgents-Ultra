"""D1-FIX13：融合门禁第 21 轮 4 条意见逐条定性的回归用例。

四条都判为真问题：用例在修好之前的代码上跑必须红，修好之后必须绿。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, List, Sequence


# ---------------------------------------------------------------------------
# 条目 1：没有 ``reset_round`` 的取数对象，读数同样要先归零
# ---------------------------------------------------------------------------

class _StaleSourceWithoutHook:
    """取数对象替身：读数停在上一轮，既没有 ``reset_round`` 也没有 ``readings``。"""

    def __init__(self) -> None:
        self.last_source = "tdx"
        self.last_degraded = True
        self.last_missing = ["000002"]

    def fetch(self, symbols: Sequence[str]) -> Dict[str, Any]:
        return {"600519": {"price": 1688.0, "source": "monitor_tencent"}}


def test_item_01_a_fetcher_without_the_hook_still_starts_from_zero():
    """只有 ``last_*`` 属性的注入对象：取数之前三个字段归零，读数不是上一轮留下的缺口名单。

    ``run_tick`` 的取数段就是「清读数 → 取数 → 读读数」这三步，这里按同一次序钉住
    没有钩子的那一支；「清读数必须在取数之前」由 test_d1fix5_ocr 的条目 5 钉住。
    """
    from fusion.monitor import tick

    fetcher = _StaleSourceWithoutHook()
    tick._reset_readings(fetcher)
    fetcher.fetch(["600519"])

    assert tick._round_readings(fetcher) == {
        "source_used": "",
        "degraded": False,
        "missing": [],
    }


def test_item_01_the_hook_keeps_working_when_it_is_declared():
    """口径锁：声明了 ``reset_round`` 的对象仍由它自己清，tick 不越过它改写字段。"""
    from fusion.monitor import tick

    class _HookSource:
        def __init__(self) -> None:
            self.last_missing = ["000002"]
            self.resets = 0

        def reset_round(self) -> None:
            self.resets += 1
            self.last_missing = ["from-hook"]

    fetcher = _HookSource()
    tick._reset_readings(fetcher)

    assert fetcher.resets == 1
    assert fetcher.last_missing == ["from-hook"], "钩子已经清了，兜底不许再覆盖一次"


def test_item_01_a_fetcher_without_the_reading_fields_is_only_written_where_it_has_them():
    """口径锁：读侧对缺字段是「用默认值」，写侧同样不许因为对象没这字段就崩。"""
    from fusion.monitor import tick

    class _Bare:
        def fetch(self, symbols):
            return {}

    bare = _Bare()
    tick._reset_readings(bare)

    assert not hasattr(bare, "last_missing"), "对象没有的字段不许凭空长出来"
    assert tick._round_readings(bare) == {"source_used": "", "degraded": False, "missing": []}


# ---------------------------------------------------------------------------
# 条目 2：往更早年份回退时，附件年份跟着专题页走
# ---------------------------------------------------------------------------

_PBC_INDEX_TWO_YEARS = """
<ul>
  <li><a href="/pbc/2027/index.html">2027年统计数据</a></li>
  <li><a href="/pbc/2026/index.html">2026年统计数据</a></li>
</ul>
"""

_PBC_YEAR_2027_WITHOUT_TOPIC = '<ul><li><a href="/pbc/2027/loans.html">信贷收支表</a></li></ul>'
_PBC_YEAR_2026_WITH_TOPIC = '<ul><li><a href="/pbc/2026/topic.html">社会融资规模</a></li></ul>'
_PBC_TOPIC_2026 = (
    '<ul><li><a href="/pbc/2026/P020260101.xls">2026年社会融资规模增量统计表</a></li></ul>'
)
_PBC_TOPIC_2027_WITHOUT_CURRENT_YEAR = (
    '<ul><li><a href="/pbc/2025/P020250101.xls">2025年社会融资规模增量统计表</a></li></ul>'
)

_PBC_FRAME = [
    ["月份", "afre_total", "rmb_loans", "fx_loans", "entrusted_loans", "trust_loans",
     "undiscounted_acceptance", "corporate_bonds", "government_bonds", "equity_financing",
     "abs_by_depository", "loans_written_off"],
    ["2026年9月", 31300, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
]


class _PbcHttp:
    """人民银行三次跳转的替身：按地址片段取页面，附件一律回空内容。"""

    def __init__(self, pages: Dict[str, str]) -> None:
        self.pages = dict(pages)

    def get(self, url: str, **kwargs: Any) -> SimpleNamespace:
        if url.endswith(".xls") or url.endswith(".xlsx"):
            return SimpleNamespace(status_code=200, content=b"", text="")
        for fragment, html in self.pages.items():
            if fragment in url:
                return SimpleNamespace(status_code=200, content=html.encode("utf-8"), text=html)
        return SimpleNamespace(
            status_code=200, content=_PBC_INDEX_TWO_YEARS.encode("utf-8"), text=_PBC_INDEX_TWO_YEARS
        )


def _read_pbc_frame(content: Any) -> Any:
    return _PBC_FRAME


def test_item_02_a_successful_fallback_does_not_raise_a_false_alarm(caplog):
    """社融专题来自更早年份：一次成功取数不许配一条「没有本年报表」的假红告警。"""
    from fusion.macro import official_api

    http = _PbcHttp(
        {
            "2027/index.html": _PBC_YEAR_2027_WITHOUT_TOPIC,
            "2026/index.html": _PBC_YEAR_2026_WITH_TOPIC,
            "2026/topic": _PBC_TOPIC_2026,
        }
    )

    with caplog.at_level("WARNING", logger=official_api.logger.name):
        rows = official_api.fetch_pbc_social_financing(http=http, reader=_read_pbc_frame)

    messages = [record.getMessage() for record in caplog.records]
    assert rows[0]["period_code"] == "202609"
    assert not any("没有 2027 年的报表" in item for item in messages), messages


def test_item_02_a_topic_page_without_the_current_year_still_warns(caplog):
    """口径锁：专题页本身就取不到当年报表时必须照旧告警——这条告警不许被一起删掉。"""
    from fusion.macro import official_api

    http = _PbcHttp(
        {
            "2027/index.html": '<ul><li><a href="/pbc/2027/topic.html">社会融资规模</a></li></ul>',
            "2027/topic": _PBC_TOPIC_2027_WITHOUT_CURRENT_YEAR,
        }
    )

    with caplog.at_level("WARNING", logger=official_api.logger.name):
        official_api.fetch_pbc_social_financing(http=http, reader=_read_pbc_frame)

    messages = [record.getMessage() for record in caplog.records]
    assert any("没有 2027 年的报表" in item for item in messages), messages


def test_item_02_the_searched_year_travels_with_the_topic_page():
    """回退到哪一年，就报哪一年：这个年份必须与专题页地址一起交出来。"""
    from fusion.macro import official_api

    pages = {
        2027: _PBC_YEAR_2027_WITHOUT_TOPIC,
        2026: _PBC_YEAR_2026_WITH_TOPIC,
    }

    topic_href, year = official_api.find_social_financing_xls(
        _PBC_INDEX_TWO_YEARS, lambda href, page_year: pages[page_year]
    )

    assert topic_href == "/pbc/2026/topic.html"
    assert year == 2026


# ---------------------------------------------------------------------------
# 条目 3：``untried`` 只报「既没试过、也还缺着」的键
# ---------------------------------------------------------------------------

def test_item_03_a_gap_filled_by_a_later_leg_leaves_untried():
    """一级没打、下一级把缺口补上了：回执不许同时说「补上了」与「没试过」。"""
    from fusion.macro import scheduler as macro_scheduler

    def _nbs() -> Dict[str, Any]:
        return {
            "source": "nbs",
            "series": [{"series_code": "pmi", "period_code": "202609", "value": 49.5}],
            "errors": [],
        }

    filled = macro_scheduler._fill_missing_series(
        ["pmi", "social_financing"],
        ak_fetcher=None,
        nbs_fetcher=_nbs,
        live_fallback=False,
    )

    assert filled["unfilled"] == []
    assert filled["untried"] == ["social_financing"], filled["untried"]
    assert "pmi" not in filled["untried"], "补上的缺口被报成了「没试过」"


def test_item_03_a_leg_left_unrun_still_reports_its_gap():
    """口径锁：一级都没打过时，缺口仍在 ``untried`` 里，不许为了对齐把这一桶清空。"""
    from fusion.macro import scheduler as macro_scheduler

    filled = macro_scheduler._fill_missing_series(["pmi"], live_fallback=False)

    assert filled["untried"] == ["pmi"]
    assert filled["unfilled"] == []


# ---------------------------------------------------------------------------
# 条目 4：``demo`` 为真时忽略注入的市场块
# ---------------------------------------------------------------------------

def test_item_04_demo_ignores_the_injected_market_block(monkeypatch):
    """demo 是「演示数据」：调用方同时传 demo 与实时市场块时，实时读数一个字都不能进。"""
    from fusion.news import scheduler as news_scheduler
    from fusion.news import sentiment as sentiment_mod

    live_block = {
        "status": "ok",
        "reason": "",
        "ar": 180.0,
        "br": 420.0,
        "fear_greed": 88,
    }
    calls: List[Any] = []
    real = sentiment_mod.market_sentiment

    def _record(enabled: Any = None) -> Dict[str, Any]:
        calls.append(enabled)
        return real(enabled=enabled)

    monkeypatch.setattr(sentiment_mod, "market_sentiment", _record)

    body = news_scheduler.sentiment_body([], demo=True, market=live_block)

    assert calls == [False], "demo 为真时必须走占位那一支，不许把注入的市场块原样发出"
    assert body["demo"] is True
    assert body["market_sentiment"]["status"] == "unavailable"
    assert body["market_sentiment"]["reason"] == "market_live_disabled"
    assert all(body["market_sentiment"][key] is None for key in sentiment_mod.MARKET_KEYS)


def test_item_04_the_injected_block_still_wins_when_demo_is_off():
    """口径锁：非 demo 的实时路径照旧用注入的那一份，不再按默认口径算第二遍。"""
    from fusion.news import scheduler as news_scheduler

    live_block = {"status": "ok", "reason": "", "ar": 180.0, "br": 420.0}

    body = news_scheduler.sentiment_body([], demo=False, market=live_block)

    assert body["market_sentiment"] == live_block
    assert body["demo"] is False
