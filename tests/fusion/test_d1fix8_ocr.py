"""D1 门禁第十八轮 6 条复核意见的判别性用例：每条一个 ``test_item_NN_`` 前缀。

每条用例钉住一处「读不出来」与「读数真的是 0 / 真的是缺」的分界：修好之前的代码上
这些用例是红的，读到的正是把解析失败混成真实读数的那种结果。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence

import pytest

from fusion.adapters import FusionError, FusionErrorCode

#: 沪深两家共用的交易日：解析层用例直接调函数，日期只参与回填。
DAY = "2025-06-10"


# ---------------------------------------------------------------------------
# 条目 1：沪市席位行的金额位读不出时，不许落成一条金额 0 的席位记录
# ---------------------------------------------------------------------------

#: 沪市每日交易信息片段：第一条席位行的金额位只有一个 ``,``（一个数字都没有），
#: 第二条是正常金额。区块的买入合计只该由第二条构成。
SSE_SEAT_BAD_AMOUNT = [
    "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
    "(1) 600569 安阳钢铁 10.18% 113800476 20849.10",
    "证券代码: 600569 证券简称: 安阳钢铁",
    "买入营业部名称",
    "(1) 某证券营业部          ,",
    "(2) 另一证券营业部          1234.00",
]


def test_item_01_unreadable_seat_amount_is_not_recorded_as_a_real_zero():
    """旧实现的记录里有一条 ``buy_amt == 0.0`` 的席位：读不出被写成了「金额真是 0」。"""
    from fusion.longhubang.exchange import parse_sse_file

    blocks = parse_sse_file(SSE_SEAT_BAD_AMOUNT)

    seats = blocks[0]["records"]
    assert [row["seat"] for row in seats] == ["另一证券营业部"]
    assert [row["buy_amt"] for row in seats] == [1234.0]
    assert seats[0]["net_amt"] == 1234.0
    # 坏金额那一行不进买卖合计：合计是交易所给的实数，不是「0 也算一笔」。
    assert blocks[0]["buy_amt"] == 1234.0
    assert blocks[0]["sell_amt"] == 0.0


def test_item_01_the_bad_amount_row_is_counted_so_it_does_not_vanish(caplog):
    """不落记录不等于静默丢掉：坏金额的行数记在块上，并留一行 warning。"""
    from fusion.longhubang.exchange import parse_sse_file

    with caplog.at_level("WARNING"):
        blocks = parse_sse_file(SSE_SEAT_BAD_AMOUNT)

    assert blocks[0]["seats_bad_amount"] == 1
    assert blocks[0]["seats_unmatched"] == 0, "这不是「缺买卖分区标题」，两种留痕要分开"
    assert any("金额读不出" in record.getMessage() for record in caplog.records)


def test_item_01_a_real_zero_seat_amount_is_still_a_record():
    """口径锁：金额位写着 ``0`` 是交易所给的实数，照旧落一条金额 0 的记录。"""
    from fusion.longhubang.exchange import parse_sse_file

    blocks = parse_sse_file(
        [line.replace("          ,", "          0") for line in SSE_SEAT_BAD_AMOUNT]
    )

    assert [row["buy_amt"] for row in blocks[0]["records"]] == [0.0, 1234.0]
    assert blocks[0]["seats_bad_amount"] == 0


def test_item_01_the_seat_section_keeps_mapping_after_a_bad_amount_row():
    """口径锁：坏金额那一行不许复位 ``side``，同区后面的席位行照旧归到买入侧。"""
    from fusion.longhubang.exchange import parse_sse_file

    text = [
        "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
        "(1) 600569 安阳钢铁 10.18% 113800476 20849.10",
        "证券代码: 600569 证券简称: 安阳钢铁",
        "买入营业部名称",
        "(1) 某证券营业部          ..",
        "(2) 另一证券营业部          1234.00",
        "(3) 第三证券营业部          567.00",
    ]

    block = parse_sse_file(text)[0]

    assert [row["seat"] for row in block["records"]] == ["另一证券营业部", "第三证券营业部"]
    assert block["buy_amt"] == 1801.0
    assert block["seats_unmatched"] == 0


# ---------------------------------------------------------------------------
# 条目 2：同一榜单行的偏离度与成交额必须同一把尺（金额非法时同为缺值）
# ---------------------------------------------------------------------------

#: 沪市榜单行：偏离度写成 ``..``、成交额位只有一个 ``,``，两个字段都读不出。
SSE_SUMMARY_BAD_AMOUNT = [
    "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
    "(1) 600569 安阳钢铁 ..% 113800476 ,",
    "证券代码: 600569 证券简称: 安阳钢铁",
]


def test_item_02_deviation_and_turnover_are_both_missing_when_the_amount_is_junk():
    """旧实现读出「偏离度 None + 成交额 0.0」：同一行两个字段各用一把尺，组合自相矛盾。"""
    from fusion.longhubang.exchange import parse_sse_file

    block = parse_sse_file(SSE_SUMMARY_BAD_AMOUNT)[0]

    assert block["deviation_pct"] is None
    assert block["turnover_amount"] is None


def test_item_02_a_real_zero_turnover_is_still_a_reading():
    """口径锁：成交额位写着 ``0`` 是交易所给的实数，不许按缺值处理。"""
    from fusion.longhubang.exchange import parse_sse_file

    block = parse_sse_file(
        [line.replace("113800476 ,", "113800476 0") for line in SSE_SUMMARY_BAD_AMOUNT]
    )[0]

    assert block["turnover_amount"] == 0.0
    assert block["deviation_pct"] is None


def test_item_02_readable_amounts_are_unchanged():
    """口径锁：金额可读时两个字段与改前逐字一致（含万元换算与两位小数）。"""
    from fusion.longhubang.exchange import parse_sse_file

    block = parse_sse_file(
        [
            "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
            "(1) 600569 安阳钢铁 10.18% 113800476 20849.10",
            "证券代码: 600569 证券简称: 安阳钢铁",
        ]
    )[0]

    assert block["deviation_pct"] == 10.18
    assert block["turnover_amount"] == 20849.10 * 1e4


def test_item_02_a_row_with_missing_turnover_still_sorts_by_its_own_amounts():
    """同一条读数的下游后果：成交额缺值的行仍退到这行自己的买卖合计，不塌成 0。"""
    from fusion.longhubang.exchange import lhb_sort_key

    heavy = {"amount_missing": True, "turnover_amount": None, "buy_amt": 9.9e8, "sell_amt": 0.0}
    tiny = {"amount_missing": True, "turnover_amount": None, "buy_amt": 1.0, "sell_amt": 0.0}

    assert lhb_sort_key(heavy) < lhb_sort_key(tiny)


# ---------------------------------------------------------------------------
# 条目 3：链事实只认模块顶部那一份导入，函数体内不再重复导入
# ---------------------------------------------------------------------------

def test_item_03_chain_facts_reads_the_module_level_import(monkeypatch):
    """旧实现在函数体里又导了一次：替身换了顶部的名字，函数照样用自己那份。"""
    import importlib

    router_mod = importlib.import_module("api.fusion.router")
    seen: Dict[str, Any] = {}

    def _fake_state(module: str) -> Dict[str, Any]:
        seen["module"] = module
        return {
            "primary_ok": True,
            "fallback_in_use": False,
            "last_source": "lhb_exchange",
            "fetched_primary": "lhb_exchange",
        }

    monkeypatch.setattr(router_mod, "module_state", _fake_state)
    chain = SimpleNamespace(module="longhubang", primary="lhb_exchange")

    facts = router_mod.chain_facts(chain)

    assert seen["module"] == "longhubang"
    assert facts == {"primary_ok": True, "fallback_in_use": False, "last_source": "lhb_exchange"}


def test_item_03_a_foreign_primary_still_reports_unknown():
    """口径锁：主源对不上时照旧报未知，改导入不改变这一条。"""
    import importlib

    from fusion.adapters import reset_state

    router_mod = importlib.import_module("api.fusion.router")
    reset_state()
    chain = SimpleNamespace(module="longhubang", primary="lhb_exchange")

    facts = router_mod.chain_facts(chain)

    assert facts == router_mod.UNKNOWN_CHAIN_FACTS


# ---------------------------------------------------------------------------
# 条目 4：没有主源的链「全链失败」不许记成「主源失败」
# ---------------------------------------------------------------------------

def test_item_04_a_primaryless_chain_failure_is_not_a_primary_failure():
    """旧实现无条件记 ``primary_ok=False``：``primary=""`` 的链一次失败就挂上假故障。"""
    from fusion.adapters import chain as chain_mod

    chain = chain_mod.SourceChain(module="probe4", primary="", fallbacks=("tdx",))
    chain_mod.reset_state()

    chain_mod.remember_failure(chain)

    state = chain_mod.module_state("probe4")
    assert state["primary_ok"] is None, "压根没有主源可失败，这一项不适用"
    assert state["fallback_in_use"] is False
    assert state["last_source"] == ""


def test_item_04_the_health_snapshot_does_not_report_a_primary_failure():
    """健康检查读同一份链事实：只跑降级链且全挂的一轮不许被判成「主源失手」。"""
    import importlib

    from fusion.adapters import chain as chain_mod

    chain = chain_mod.SourceChain(module="probe5", primary="", fallbacks=("tdx",))
    chain_mod.reset_state()
    chain_mod.remember_failure(chain)

    health_router = importlib.import_module("api.fusion.router")
    facts = health_router.chain_facts(chain)

    assert facts["primary_ok"] is None
    assert facts["fallback_in_use"] is False
    assert any(item.get("primary_ok") is False for item in (facts,)) is False


def test_item_04_a_real_primary_failure_is_still_recorded():
    """口径锁：配了主源、全链失败时照旧记「主源没取到数」，降级标记仍为假。"""
    from fusion.adapters import chain as chain_mod

    chain = chain_mod.SourceChain(module="probe6", primary="primary_x", fallbacks=("tdx",))
    chain_mod.reset_state()

    chain_mod.remember_failure(chain)

    state = chain_mod.module_state("probe6")
    assert state["primary_ok"] is False
    assert state["fallback_in_use"] is False
    assert state["last_source"] == ""


def test_item_04_the_monitor_gap_fill_path_records_the_same_thing():
    """同一把尺落在盯盘那一支：``primary=""`` 且降级段一只都没给时不许报主源失败。"""
    from fusion.adapters import chain as chain_mod
    from fusion.monitor.tick import ChainedQuoteSource

    class _EmptyFallback:
        def fetch(self, symbols: Sequence[str]) -> Dict[str, Any]:
            return {}

    chain_mod.reset_state()
    source = ChainedQuoteSource(
        chain=chain_mod.SourceChain(module="probe7", primary="", fallbacks=("tdx",)),
        fallback=_EmptyFallback(),
    )

    assert source.fetch(["600519"]) == {}

    state = chain_mod.module_state("probe7")
    assert state["primary_ok"] is None
    assert state["fallback_in_use"] is False


# ---------------------------------------------------------------------------
# 条目 5：降级段补缺口时，「回数据」不等于「补进了返回体」
# ---------------------------------------------------------------------------

class _PayloadPrimary:
    """主源替身：给出预置载荷（含缺值位）。"""

    name = "monitor_tencent"

    def __init__(self, payload: Dict[str, Any]) -> None:
        self._payload = dict(payload)
        self.calls = 0

    def fetch(self, symbols: Sequence[str]) -> Dict[str, Any]:
        self.calls += 1
        return dict(self._payload)


class _RecordedFallback:
    """降级段替身：返回预置行情，并记下这一轮被问到哪几只。"""

    def __init__(self, quotes: Dict[str, Any]) -> None:
        self.quotes = dict(quotes)
        self.asked: List[List[str]] = []

    def fetch(self, symbols: Sequence[str]) -> Dict[str, Any]:
        self.asked.append([str(item) for item in symbols])
        return dict(self.quotes)


def _chained_monitor(primary: Any, fallback: Any):
    from fusion.adapters import SourceChain
    from fusion.monitor import quotes as quotes_mod
    from fusion.monitor.tick import ChainedQuoteSource

    class _Registry:
        def get(self, name: str) -> Any:
            return primary if name == quotes_mod.NAME else None

    return ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary=quotes_mod.NAME, fallbacks=("tdx",)),
        registry=_Registry(),
        fallback=fallback,
    )


def test_item_05_a_fallback_that_fills_nothing_is_not_recorded_as_degraded():
    """旧实现只判「降级段回没回数据」：回的都不是缺口标的，这一轮仍记成已降级。"""
    from fusion.adapters import module_state
    from fusion.monitor import quotes as quotes_mod

    primary = _PayloadPrimary(
        {"600519": {"price": 1688.0, "source": quotes_mod.NAME},
         quotes_mod.MISSING_KEY: ["000002", "000003"]}
    )
    fallback = _RecordedFallback({"000009": {"price": 7.7, "source": "tdx"}})
    source = _chained_monitor(primary, fallback)

    payload = source.fetch(["600519", "000002", "000003"])

    assert set(payload) == {"600519"}, "缺口外的标的不许写进返回体"
    assert fallback.asked == [["000002", "000003"]]
    assert source.last_degraded is False
    assert source.last_source == quotes_mod.NAME, "没有任何降级源供数，来源不许拼进它的名字"
    assert source.last_missing == ["000002", "000003"]
    state = module_state("monitor")
    assert state["fallback_in_use"] is False
    assert state["last_source"] == quotes_mod.NAME


def test_item_05_a_fallback_that_really_fills_the_gap_is_still_recorded():
    """口径锁：降级段真的补上缺口时照旧记降级，来源仍把两段名字拼起来。"""
    from fusion.adapters import module_state
    from fusion.monitor import quotes as quotes_mod

    primary = _PayloadPrimary(
        {"600519": {"price": 1688.0, "source": quotes_mod.NAME},
         quotes_mod.MISSING_KEY: ["000002", "000003"]}
    )
    fallback = _RecordedFallback({"000002": {"price": 9.9, "source": "tdx"}})
    source = _chained_monitor(primary, fallback)

    payload = source.fetch(["600519", "000002", "000003"])

    assert sorted(payload) == ["000002", "600519"]
    assert source.last_degraded is True
    assert source.last_source == f"{quotes_mod.NAME},tdx"
    assert source.last_missing == ["000003"]
    assert module_state("monitor")["fallback_in_use"] is True


# ---------------------------------------------------------------------------
# 条目 6：一只都没取到是确定结果，不许按整批重试把同一轮再跑几遍
# ---------------------------------------------------------------------------

#: 一份可解析的腾讯分钟线正文：用于「一只坏一只好」那一支。
_OK_MINUTE_BODY = {
    "code": 0,
    "msg": "",
    "data": {
        "sz000001": {
            "data": {"data": ["0930 10.50 100 105000", "0931 10.60 120 127200"], "date": "20250610"},
        }
    },
}


class _AlwaysBrokenHttp:
    """每一只都 HTTP 503：逐只失败、整批零结果。"""

    def __init__(self) -> None:
        self.calls: List[str] = []

    def get(self, url: str, params: Any = None, **_kwargs: Any) -> Any:
        self.calls.append(str((params or {}).get("code") or ""))
        return SimpleNamespace(status_code=503, text="blocked", content=b"blocked")


class _OneBrokenHttp:
    """只有 ``sh600519`` 失败，另一只给一份正常分钟线正文。"""

    def __init__(self, ok_body: Dict[str, Any]) -> None:
        self.calls: List[str] = []
        self._ok_body = ok_body

    def get(self, url: str, params: Any = None, **_kwargs: Any) -> Any:
        code = str((params or {}).get("code") or "")
        self.calls.append(code)
        if code == "sh600519":
            return SimpleNamespace(status_code=503, text="blocked", content=b"blocked")
        text = json.dumps(self._ok_body, ensure_ascii=False)
        return SimpleNamespace(status_code=200, text=text, content=text.encode("utf-8"))


def _counting_rounds(adapter: Any, monkeypatch: Any) -> List[int]:
    """把 ``_fetch`` 包一层：记下这一批被跑了几轮。"""
    rounds: List[int] = []
    real = adapter._fetch

    def _counting(*args: Any, **kwargs: Any) -> Any:
        rounds.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(adapter, "_fetch", _counting)
    return rounds


def test_item_06_zero_results_runs_a_single_round(monkeypatch):
    """旧实现抛可重试的上游错误：基类把整批 N 只标的连同 8 秒超时再跑 max_retries 遍。"""
    from fusion.monitor import quotes

    http = _AlwaysBrokenHttp()
    adapter = quotes.MonitorTencentAdapter(http=http, with_ticks=False)
    adapter.max_retries = 2
    rounds = _counting_rounds(adapter, monkeypatch)

    with pytest.raises(FusionError) as caught:
        adapter.fetch(["600519", "000001"])

    assert len(rounds) == 1, "零结果是确定结果，整批重试只是把同一份结果再跑几遍"
    assert len(http.calls) == 2, "每只标的只发一次请求"
    assert caught.value.code == FusionErrorCode.UPSTREAM_ERROR.code
    assert caught.value.retryable is False
    assert caught.value.details["missing"] == ["sh600519", "sz000001"]


def test_item_06_partial_failure_still_returns_the_good_symbol(monkeypatch):
    """口径锁：一只失败一只成功时照旧交出取到的那只，且一轮跑完不重试。"""
    from fusion.monitor import quotes

    http = _OneBrokenHttp(_OK_MINUTE_BODY)
    adapter = quotes.MonitorTencentAdapter(http=http, with_ticks=False)
    adapter.max_retries = 2
    rounds = _counting_rounds(adapter, monkeypatch)

    payload = adapter.fetch(["600519", "000001"])

    assert len(rounds) == 1
    assert [key for key in payload if key != quotes.MISSING_KEY] == ["000001"]
    assert payload[quotes.MISSING_KEY] == ["600519"]


def test_item_06_other_error_codes_keep_their_retry_caliber():
    """口径锁：这一条只改「零结果」，其它可重试错误码的语义一个字不动。"""
    assert FusionErrorCode.UPSTREAM_ERROR.retryable is True
    assert FusionErrorCode.TIMEOUT.retryable is True
    assert FusionError(FusionErrorCode.UPSTREAM_ERROR, "别的上游错误").retryable is True
