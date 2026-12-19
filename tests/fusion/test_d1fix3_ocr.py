"""D1 门禁第三轮 8 条复核意见的判别性用例：每条一个 ``test_item_NN_`` 前缀。"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from macro_data import series_row


# ---------------------------------------------------------------------------
# 条目 1：注册表取一次就抛，不许掐断整条链
# ---------------------------------------------------------------------------

class _OkAdapter:
    """降级级的替身：只要求 ``fetch`` 这一个契约。"""

    def fetch(self, *_args: Any, **_kwargs: Any) -> Dict[str, Any]:
        return {"source": "ok", "series": []}


class _RaisingRegistry:
    """名字里带 ``boom`` 的取用一律抛：模拟「有 get 但 get 会炸」的注册表。"""

    def get(self, name: str) -> Any:
        if "boom" in str(name):
            raise RuntimeError(f"注册表取 {name} 失败")
        return _OkAdapter()


def test_item_01_a_raising_registry_does_not_escape_the_chain(caplog):
    """``get(name)`` 抛异常时按本级失败继续降级：抛出去会绕过运行态记账。"""
    from fusion.adapters.chain import SourceChain, reset_state, run_chain

    reset_state()
    chain = SourceChain(module="monitor", primary="provider_boom", fallbacks=("ok",))

    with caplog.at_level("WARNING"):
        outcome = run_chain(_RaisingRegistry(), chain)

    assert outcome.provider_used == "ok"
    first = outcome.attempts[0]
    assert first["provider"] == "provider_boom"
    assert "注册表取 provider_boom 失败" in first["message"]
    # 注册表自己抛的是编程错误，不是「上游这次没取到」：必须带完整栈留痕。
    assert first["unexpected"] is True
    assert [record for record in caplog.records if record.levelname == "ERROR"]


def test_item_01_every_level_raising_is_reported_as_a_chain_failure():
    """全链都取不出来时仍是 ``FUSION_PROVIDER_UNAVAILABLE``，且运行态记成失败。"""
    from fusion.adapters.chain import SourceChain, module_state, reset_state, run_chain
    from fusion.adapters.errors import FusionError, FusionErrorCode

    reset_state()
    chain = SourceChain(module="monitor", primary="boom_a", fallbacks=("boom_b",))

    with pytest.raises(FusionError) as caught:
        run_chain(_RaisingRegistry(), chain)

    assert caught.value.code == FusionErrorCode.PROVIDER_UNAVAILABLE.code
    details = caught.value.details or {}
    assert [item["provider"] for item in details.get("attempts") or []] == ["boom_a", "boom_b"]
    state = module_state("monitor")
    assert state["primary_ok"] is False and state["last_source"] == ""


# ---------------------------------------------------------------------------
# 条目 2：注入的统计局取数函数要真的作用到主源那条腿
# ---------------------------------------------------------------------------

def _nbs_stub(calls: List[str]) -> Any:
    """统计局取数替身：被调用一次记一笔，回一行 PMI。"""

    def _fetch() -> Dict[str, Any]:
        calls.append("nbs")
        return {"series": [series_row("pmi", "pmi", 49.6)], "errors": []}

    return _fetch


def _only_pmi(monkeypatch, official_api: Any) -> None:
    """主源只留统计局那一条腿：用例只验这条腿收没收到替身。"""
    monkeypatch.setattr(official_api, "OFFICIAL_SERIES", (official_api.SERIES_MAP["pmi"],))
    monkeypatch.setattr(official_api, "live_enabled", lambda value=None: True)


def test_item_02_run_daily_sends_the_injected_fetcher_to_the_primary_leg(monkeypatch):
    """注入主源那条统计局腿的取数函数时，主源照跑且那条腿用替身：旧实现把整级主源跳过了。"""
    from fusion.macro import nbs_api, official_api
    from fusion.macro import scheduler as macro_scheduler

    calls: List[str] = []
    _only_pmi(monkeypatch, official_api)
    monkeypatch.setattr(
        nbs_api, "fetch_series", lambda *_a, **_k: pytest.fail("替身没被用上，打了真实端点")
    )

    result = macro_scheduler.run_daily(live=True, official_nbs_fetcher=_nbs_stub(calls))

    assert calls == ["nbs"], "注入的取数函数一次都没进主源那条腿"
    assert result["status"] == "success"
    # 主源那级留在 attempts 的第一条：主源被跳过时这里会是降级段第一级。
    assert result["attempts"][0]["provider"] == "macro_official", result["attempts"]
    assert result["source_used"].startswith("macro_official"), result["source_used"]


def test_item_02_legs_without_an_injected_client_do_not_leave_the_process(monkeypatch):
    """同一条路上没注入的官方腿按离线复核跳过：回执逐条点名，且不发请求。"""
    from fusion.macro import nbs_api, official_api
    from fusion.macro import scheduler as macro_scheduler

    calls: List[str] = []
    _only_pmi(monkeypatch, official_api)
    monkeypatch.setattr(
        official_api,
        "OFFICIAL_SERIES",
        (
            official_api.SERIES_MAP["pmi"],
            official_api.SERIES_MAP["social_financing"],
            official_api.SERIES_MAP["lpr_1y"],
            official_api.SERIES_MAP["bond_yield_10y"],
        ),
    )
    monkeypatch.setattr(
        nbs_api, "fetch_series", lambda *_a, **_k: pytest.fail("替身没被用上，打了真实端点")
    )

    result = macro_scheduler.collect_official(
        official_nbs_fetcher=_nbs_stub(calls), offline=True
    )

    assert result["ok"] is True
    offline = [item for item in result["errors"] if item.get("offline")]
    assert [item["series"] for item in offline] == [
        "social_financing",
        "lpr_1y",
        "bond_yield_10y",
    ]
    assert all("不发请求" in item["message"] for item in offline)
    # 缺口逐条点名：这几条本次是「没打」，不是「上游没给」。
    assert result["missing_series"] == ["social_financing", "lpr_1y", "bond_yield_10y"]


def test_item_02_run_daily_keeps_the_uninjected_legs_offline(monkeypatch):
    """任务体这一层也不许漏：没注入的三条官方腿一个请求都不发。

    与上一条的区别在这条走的是整张主源序列表：只把序列表缩到一条腿时，
    「offline 没传下去」这件事根本不会被触发。
    """
    from fusion.macro import nbs_api, official_api
    from fusion.macro import scheduler as macro_scheduler

    calls: List[str] = []
    monkeypatch.setattr(official_api, "live_enabled", lambda value=None: True)
    monkeypatch.setattr(
        nbs_api, "fetch_series", lambda *_a, **_k: pytest.fail("替身没被用上，打了真实端点")
    )
    for name in ("fetch_pbc_social_financing", "fetch_bond_yield", "fetch_lpr"):
        monkeypatch.setattr(official_api, name, lambda *_a, **_k: pytest.fail(f"{name} 出网了"))

    result = macro_scheduler.run_daily(live=True, official_nbs_fetcher=_nbs_stub(calls))

    assert result["status"] == "success"
    assert calls[0] == "nbs"
    # 主源那几条腿按「没注入」记成缺口，不是记成上游没给数。
    assert {"social_financing", "lpr_1y", "bond_yield_10y"} <= set(result["missing_series"])


# ---------------------------------------------------------------------------
# 条目 3：降级段本次没打的缺口，不许报成「降级链也没有补到」
# ---------------------------------------------------------------------------

def test_item_03_an_offline_fallback_leg_leaves_the_gap_in_its_own_bucket():
    """两级都没注入（离线复现）时，缺口是「没试过」：``unfilled`` 里不许有它们。"""
    from fusion.macro import scheduler as macro_scheduler

    filled = macro_scheduler._fill_missing_series(["pmi"], live_fallback=False)

    assert filled["unfilled"] == [], "没打过的缺口被报成了「补过没补上」"
    assert filled["untried"] == ["pmi"]
    # 级序按全局链：统计局 → akshare → a-stock-data。前两级都有 pmi 口径、这一轮都没打；
    # a-stock-data 压根没有这条口径，所以只记「没有缺口序列的口径」。
    assert [item["reason"] for item in filled["attempts"]] == [
        macro_scheduler.FALLBACK_OFFLINE_REASON,
        macro_scheduler.FALLBACK_OFFLINE_REASON,
        macro_scheduler.FALLBACK_NO_SERIES_REASON,
    ]


def test_item_03_a_tried_leg_that_returned_nothing_stays_in_unfilled():
    """口径锁：真打过却没供上，仍是 ``unfilled``——两个桶不许互相顶替。"""
    from fusion.macro import scheduler as macro_scheduler

    filled = macro_scheduler._fill_missing_series(
        ["pmi"],
        ak_fetcher=lambda: {"source": "akshare", "series": [], "errors": []},
        nbs_fetcher=lambda: {"source": "nbs", "series": [], "errors": []},
    )

    assert filled["unfilled"] == ["pmi"]
    assert filled["untried"] == []


def test_item_03_the_receipt_says_the_legs_were_not_run(monkeypatch, mysql_scratch):
    """端到端：主源残缺 + 降级段一级没打，回执不许说「降级链也没有补到」。"""
    from fusion.macro import scheduler as macro_scheduler

    def _official() -> Dict[str, Any]:
        return {
            "source": "macro_official",
            "series": [series_row("pmi", "pmi", 49.5)],
            "missing_series": ["social_financing"],
            "errors": [],
        }

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official,
        engine=mysql_scratch("item03-untried"),
    )

    assert result["untried"] == ["social_financing"]
    assert result["unfilled"] == []
    assert "降级链也没有补到" not in result["message"]
    assert "降级段本次没打 social_financing" in result["message"]


# ---------------------------------------------------------------------------
# 条目 4：金额列位的两条分支都要判得了
# ---------------------------------------------------------------------------

def test_item_04_the_amount_probe_separates_missing_word_from_a_position():
    """表头没有那个词时只能用声明列序——这个「没有」必须与「第 0 列」分得开。"""
    from fusion.macro import official_api

    assert official_api._amount_column_index(["月份"] + [""] * 4) is None
    assert official_api._amount_column_index(["", official_api.PBC_AMOUNT_HEADER]) == 1


def test_item_04_a_truncated_data_row_is_an_error_not_a_short_read():
    """列数不足的社融行整表报错：按位取值会把截断后的相邻单元格当成金额。"""
    from fusion.macro import official_api

    head = ["月份"] + [""] * (len(official_api.PBC_COLUMNS) - 1)

    with pytest.raises(ValueError) as caught:
        official_api.parse_social_financing([head, ["2026.09", 31300]])

    assert "列数不足" in str(caught.value)



# ---------------------------------------------------------------------------
# 条目 6 / 8：席位分区结束要复位，方向不许跟着跑到下一块
# ---------------------------------------------------------------------------

#: 第一只票只有买入分区；第二只票的抬头读不出证券代码（全角冒号），旧实现于是把
#: 第二只票的席位行按「买入」追加进第一块。
SSE_BUY_ONLY_THEN_UNREADABLE_HEADER = [
    "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
    "证券代码: 600569 证券简称: 安阳钢铁",
    "买入营业部名称",
    "(1) 甲营业部          1234.00",
    "证券代码：600570 证券简称：恒生电子",
    "(1) 乙营业部          5678.00",
]


def test_item_06_seat_rows_after_the_section_ends_are_not_folded_into_the_last_block():
    """分区结束后遇到认不出的抬头：这些席位行不许按上一块的方向记账。"""
    from fusion.longhubang.exchange import parse_sse_file

    blocks = parse_sse_file(SSE_BUY_ONLY_THEN_UNREADABLE_HEADER)

    assert [record["seat"] for record in blocks[0]["records"]] == ["甲营业部"]
    assert blocks[0]["buy_amt"] == 1234.0, "上一块把别只票的买入额算成了自己的"
    # 不静默：这行确实像席位行，但它没有归属，要计入未匹配。
    assert blocks[0]["seats_unmatched"] == 1


def test_item_06_a_new_block_still_takes_its_own_sections():
    """口径锁：抬头读得出时，第二只票的席位照旧归它自己，不受分区复位影响。"""
    from fusion.longhubang.exchange import parse_sse_file

    lines = list(SSE_BUY_ONLY_THEN_UNREADABLE_HEADER)
    lines[4:5] = ["证券代码: 600570 证券简称: 恒生电子", "买入营业部名称"]

    blocks = parse_sse_file(lines)

    assert [block["symbol"] for block in blocks] == ["600569", "600570"]
    assert [record["seat"] for record in blocks[1]["records"]] == ["乙营业部"]
    assert blocks[1]["buy_amt"] == 5678.0
    assert blocks[0]["seats_unmatched"] == 0



# ---------------------------------------------------------------------------
# 条目 7：限速要落在每一次请求上
# ---------------------------------------------------------------------------

#: 每条限速记录一份「取了几次令牌」的替身：不看墙钟，只数次数。
class _TokenCounter:
    def __init__(self) -> None:
        self.tokens = 0.0

    def acquire(self, tokens: float = 1.0) -> float:
        self.tokens += tokens
        return 0.0


class _MinuteOnlyHttp:
    """分钟线按代码回一份最小可解析载荷；逐笔回一条成交。"""

    def __init__(self) -> None:
        self.calls: List[str] = []

    def get(self, url: str, params: Any = None, headers: Any = None, timeout: Any = None) -> Any:
        from types import SimpleNamespace

        from fusion.monitor import quotes

        self.calls.append(url)
        if url == quotes.TICK_URL:
            body = '0=[0,"0/09:30/10.00/0.00/100/100000/B"];'
            return SimpleNamespace(status_code=200, text=body, content=body.encode("utf-8"))
        code = str((params or {}).get("code") or "sh600519")
        payload = {
            "data": {
                code: {
                    "data": {"data": ["0930 10.00 1561 226345000.00"], "date": "20261106"},
                    "qt": {code: ["1", "贵州茅台", code, "10.00", "9.90"] + [""] * 55},
                }
            }
        }
        body = json.dumps(payload, ensure_ascii=False)
        return SimpleNamespace(status_code=200, text=body, content=body.encode("utf-8"))


def test_item_07_every_request_passes_the_token_bucket():
    """一轮三只标的＝三条请求：只在入口取一次令牌，等于限速对这三条一条都没生效。"""
    from fusion.monitor.quotes import MonitorTencentAdapter

    http = _MinuteOnlyHttp()
    adapter = MonitorTencentAdapter(http=http, with_ticks=False)
    adapter.max_retries = 0
    counter = _TokenCounter()
    adapter.limiter = counter

    adapter.fetch(["600519", "000001", "300750"], top_n=3)

    assert len(http.calls) == 3
    # 三条请求各一次，加上入口那一次：比这少的读法就是「请求没被限速」。
    assert counter.tokens == 4, counter.tokens


def test_item_07_the_tick_request_is_paced_too():
    """口径锁：同一只票的逐笔是第二条请求，同样要过令牌桶。"""
    from fusion.monitor.quotes import MonitorTencentAdapter

    http = _MinuteOnlyHttp()
    adapter = MonitorTencentAdapter(http=http, with_ticks=True)
    adapter.max_retries = 0
    counter = _TokenCounter()
    adapter.limiter = counter

    quote = adapter.fetch(["600519"], top_n=1)["600519"]

    assert len(http.calls) == 2
    assert counter.tokens == 3, counter.tokens
    assert quote["ticks"]["count"] == 1
