"""B8-FIX13：第十四轮复盘意见的回归用例。

每条用例对应一条意见：退回修前实现必须变红，修好之后才绿。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence

import pytest

from fusion.config import FusionConfig

DAY = "2026-11-06"

#: 沪市片段：一段正常的榜单行 + 一个带席位的证券代码块。
SSE_ONE_BLOCK: List[str] = [
    "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
    "(1) 600569 安阳钢铁 10.18% 113800476 20849.10",
    "证券代码: 600569 证券简称: 安阳钢铁",
    "买入营业部名称",
    "(1) 某证券营业部          1234.00",
]


class _GuessedEncodingResponse:
    """无 charset 的响应：``content`` 是 UTF-8 字节，``text`` 是猜成 ISO-8859-1 的那一份。

    ``requests`` 对没有 charset 的正文按猜出来的编码解（没有探测结果时就是 ISO-8859-1）：
    这时 ``response.text`` 已经是乱码，中文锚点一条也匹配不上。
    """

    def __init__(self, body: str) -> None:
        self.content = body.encode("utf-8")
        self.apparent_encoding = "utf-8"
        self.encoding = "ISO-8859-1"
        self.status_code = 200

    @property
    def text(self) -> str:
        return self.content.decode("iso-8859-1")


class _SseMojibakeHttp:
    """深交所给空榜单、沪市给一份「无 charset」的 JSONP 正文。"""

    def __init__(self, lines: Sequence[str]) -> None:
        self.lines = list(lines)
        self.responses: List[Any] = []

    def get(self, url, params=None, headers=None, timeout=None):
        if "showTradePublicFile" in url:
            body = "cb(" + json.dumps({"fileContents": self.lines}, ensure_ascii=False) + ")"
            response = _GuessedEncodingResponse(body)
            self.responses.append(response)
            return response
        payload = json.dumps([{"metadata": {"tabkey": "tab1"}, "data": []}])
        return _GuessedEncodingResponse(payload)


def _exchange_payload(http: Any, *, include_seats: bool = True) -> Dict[str, Any]:
    from fusion.longhubang.exchange import ExchangeLhbAdapter

    adapter = ExchangeLhbAdapter(
        FusionConfig({"FUSION_ENABLE_LONGHUBANG": "true"}),
        http=http,
        interval_sec=0.0,
    )
    adapter.max_retries = 0
    return adapter.fetch(DAY, 5, include_seats)


# ---------------------------------------------------------------------------
# 条目 1：沪市正文按猜出来的编码解，中文锚点失配后整份榜单静默变空
# ---------------------------------------------------------------------------

def test_item_01_sse_body_is_decoded_by_the_measured_encoding_not_the_guess():
    """响应没带 charset 时正文仍要解对：``response.text`` 那一份是乱码，锚点匹配不上。"""
    from fusion.adapters import http as fusion_http

    body = "cb(" + json.dumps({"fileContents": SSE_ONE_BLOCK}, ensure_ascii=False) + ")"
    response = _GuessedEncodingResponse(body)

    assert "证券代码" not in fusion_http.text_of(response)
    assert "证券代码" in fusion_http.response_text(response)


def test_item_01_sse_blocks_survive_a_response_without_charset():
    """旧实现走 ``response.text``：中文锚点全失配，沪市返回空表且不留痕。"""
    http = _SseMojibakeHttp(SSE_ONE_BLOCK)

    payload = _exchange_payload(http)

    assert [item["symbol"] for item in payload["stocks"]] == ["600569"]
    assert payload["stocks"][0]["seats_missing"] is False
    assert [row["seat"] for row in payload["records"]] == ["某证券营业部"]
    # 空白榜不是「今天就这些票」：这一份必须能被读成「取到了」，而不是静默的空表。
    assert payload["missing_markets"] == []


# ---------------------------------------------------------------------------
# 条目 2 / 3：异常路径点名的缺口必须是六位代码，且两种写法归到同一个键
# ---------------------------------------------------------------------------

class _RaisingPrimary:
    """主源整轮取空：按 ``quotes.py`` 的形状把缺口写进异常明细。"""

    name = "monitor_tencent"

    def __init__(self, details: Dict[str, Any]) -> None:
        self.details = details

    def fetch(self, symbols):
        from fusion.adapters import FusionError, FusionErrorCode

        raise FusionError(
            FusionErrorCode.UPSTREAM_ERROR,
            "腾讯分钟线一只都没取到",
            provider=self.name,
            details=self.details,
        )


class _FallbackSource:
    """降级段替身：给多少算多少。"""

    def __init__(self, quotes: Optional[Dict[str, Any]] = None) -> None:
        self._quotes = dict(quotes or {})

    def fetch(self, symbols):
        return dict(self._quotes)


def _chained(primary: Any, fallback: Any):
    from fusion.adapters import SourceChain
    from fusion.monitor.tick import ChainedQuoteSource

    class _Registry:
        def get(self, name):
            return primary if name == "monitor_tencent" else None

    return ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="monitor_tencent", fallbacks=("tdx",)),
        registry=_Registry(),
        fallback=fallback,
    )


def test_item_02_named_gap_uses_the_same_six_digit_keys_as_the_success_path():
    """异常路径的缺口带着 ``sh`` / ``sz`` 前缀，与成功路径（``MISSING_KEY``）不是同一套键。"""
    primary = _RaisingPrimary(
        {"missing": ["sh600519", "sz000001"], "unreadable": [], "not_a_code": []}
    )
    source = _chained(primary, _FallbackSource())

    assert source.fetch(["600519", "000001"]) == {}
    assert source.last_missing == ["600519", "000001"]


def test_item_03_two_spellings_of_the_same_gap_collapse_into_one_key():
    """``missing`` 里的 ``sz000001`` 与 ``unreadable`` 里的 ``000001`` 是同一只票。"""
    from fusion.monitor.tick import _named_missing
    from fusion.adapters import FusionError, FusionErrorCode

    exc = FusionError(
        FusionErrorCode.UPSTREAM_ERROR,
        "腾讯分钟线一只都没取到",
        details={
            "missing": ["sz000001"],
            "unreadable": ["000001", "700001"],
            "not_a_code": ["not-a-code"],
            "attempts": [{"gap": ["sz000001", "000001", "700001", "not-a-code"]}],
        },
    )

    assert _named_missing(exc) == ["000001", "700001"]


# ---------------------------------------------------------------------------
# 条目 4：逐笔摘要取不到时的 0 必须与「今日真的零笔」分得开
# ---------------------------------------------------------------------------

#: 逐笔首页正文：一条主动买单、一条主动卖单。
TICK_BODY = '0=[0,"0/09:30/10.00/0.00/100/100000/B|1/09:31/10.10/0.10/200/202000/S"];'

#: 逐笔首页正文：今天一笔都没有。
TICK_EMPTY_BODY = '0=[0,""];'


def _minute_body(code: str) -> Dict[str, Any]:
    """一只标的的分钟线响应（形状与 ``parse_minute_detail`` 的判层一致）。"""
    return {
        "code": 0,
        "msg": "",
        "data": {
            code: {
                "data": {
                    "data": ["0930 1450.00 1561 226345000.00", "1500 1453.00 42848 6199528289"],
                    "date": "20261106",
                },
                "qt": {code: ["1", "贵州茅台", code, "1453.00", "1452.00"] + [""] * 55},
            }
        },
    }


class _TickHttp:
    """分钟线正常；逐笔按用例给的形态回（``None`` = 该请求直接失败）。"""

    def __init__(self, tick_body: Optional[str]) -> None:
        self.tick_body = tick_body
        self.calls: List[str] = []

    def get(self, url, params=None, headers=None, timeout=None):
        from fusion.monitor import quotes

        self.calls.append(url)
        if url == quotes.TICK_URL:
            if self.tick_body is None:
                return SimpleNamespace(status_code=502, text="bad gateway", content=b"bad gateway")
            body = self.tick_body
            return SimpleNamespace(status_code=200, text=body, content=body.encode("utf-8"))
        code = str((params or {}).get("code") or "sh600519")
        body = json.dumps(_minute_body(code), ensure_ascii=False)
        return SimpleNamespace(status_code=200, text=body, content=body.encode("utf-8"))


def _monitor_quote(tick_body: Optional[str]) -> Dict[str, Any]:
    from fusion.monitor.quotes import MonitorTencentAdapter

    adapter = MonitorTencentAdapter(http=_TickHttp(tick_body), with_ticks=True)
    adapter.max_retries = 0
    return adapter.fetch(["600519"], top_n=1)["600519"]


def test_item_04_failed_tick_fetch_is_marked_missing_not_thirty_zero():
    """逐笔请求失败：三个数值仍是 0，但必须带上缺值标记。"""
    quote = _monitor_quote(None)

    assert quote["price"] == 1453.0
    assert quote["ticks"] == {"count": 0, "buy_amount": 0.0, "sell_amount": 0.0, "missing": True}


def test_item_04_quiet_session_is_not_marked_missing():
    """口径锁：真的零笔成交不算缺值，标记是 False——两者在快照里必须读得出来。"""
    quote = _monitor_quote(TICK_EMPTY_BODY)

    assert quote["ticks"] == {"count": 0, "buy_amount": 0.0, "sell_amount": 0.0, "missing": False}


def test_item_04_parsed_ticks_are_not_marked_missing():
    """口径锁：取到并解析出两笔时，笔数与主动买卖额照旧，标记为 False。"""
    quote = _monitor_quote(TICK_BODY)

    assert quote["ticks"] == {
        "count": 2,
        "buy_amount": 100000.0,
        "sell_amount": 202000.0,
        "missing": False,
    }


# ---------------------------------------------------------------------------
# 条目 5：逐标的请求串行排队，一轮耗时按标的数线性叠加
# ---------------------------------------------------------------------------

class _ConcurrencyProbeHttp:
    """分钟线正常回；每次请求都在锁内记一份「同时在飞的请求数」。

    探针的持有时长必须长过相邻两个请求之间的令牌间隔（限速 2/s → 0.5 秒），否则前一个
    请求在下一个拿到令牌之前就已经跑完，同时在飞数永远是 1，这条用例量的就不是并发，
    而是「单个请求比令牌间隔快」。实测：持有 0.05 / 0.3 秒时 peak=1，0.6 秒时 peak=2。
    """

    def __init__(self, hold_sec: float = 0.6) -> None:
        import threading

        self.hold_sec = hold_sec
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.codes: List[str] = []

    def get(self, url, params=None, headers=None, timeout=None):
        import time as _time

        code = str((params or {}).get("code") or "sh600519")
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.codes.append(code)
        try:
            _time.sleep(self.hold_sec)
            body = json.dumps(_minute_body(code), ensure_ascii=False)
            return SimpleNamespace(status_code=200, text=body, content=body.encode("utf-8"))
        finally:
            with self.lock:
                self.active -= 1


def test_item_05_per_symbol_requests_overlap_instead_of_queuing_up():
    """多只标的应当同时在飞：串行实现里同时在飞的请求数永远是 1。"""
    from fusion.monitor.quotes import MonitorTencentAdapter

    http = _ConcurrencyProbeHttp()
    adapter = MonitorTencentAdapter(http=http, with_ticks=False)
    codes = ["600519", "000001", "300750", "601318", "002594"]

    quotes = adapter.fetch(codes, top_n=len(codes))

    assert sorted(quotes) == sorted(codes)
    assert http.peak >= 2, f"同时在飞的请求数只有 {http.peak} 个，一轮仍是串行排队"


def test_item_05_results_stay_aligned_with_the_input_order():
    """口径锁：并发不换顺序——返回值与失败清单仍按入参顺序对齐。"""
    from fusion.monitor.quotes import MonitorTencentAdapter

    http = _ConcurrencyProbeHttp(hold_sec=0.01)
    adapter = MonitorTencentAdapter(http=http, with_ticks=False)

    quotes = adapter.fetch(["600519", "000001", "300750"], top_n=3)

    assert list(quotes) == ["600519", "000001", "300750"]


# ---------------------------------------------------------------------------
# 条目 6：单轮上限挡住启用平台这件事，不许静默
# ---------------------------------------------------------------------------

def _grown_platforms(extra: int) -> List[Dict[str, Any]]:
    from fusion.news import platforms

    grown = list(platforms.PLATFORMS)
    for index in range(extra):
        grown.append(
            dict(platforms.PLATFORMS[0], key=f"grown_{index}", name=f"新增平台{index}", enabled=True)
        )
    return grown


def test_item_06_platforms_blocked_by_the_cap_are_named(monkeypatch):
    """启用全表、上限 3 家：被挡住的那些必须点名，否则与「本来就没启用」同形。"""
    from fusion.news import collector, platforms

    grown = _grown_platforms(2)
    monkeypatch.setattr(platforms, "PLATFORMS", grown)
    monkeypatch.setattr(collector, "MAX_PLATFORMS_PER_RUN", 3)

    enabled = platforms.enabled_keys()

    assert collector.platform_cap() == 3
    assert collector.platform_unrun(None) == enabled[3:]
    assert len(collector.platform_unrun(None)) == len(enabled) - 3


def test_item_06_round_leaves_a_warning_for_every_blocked_platform(monkeypatch, caplog):
    """一轮采集的日志里要读得出「上限 3 家、另有几家到不了、它们是谁」。"""
    from fusion.news import collector, platforms

    grown = _grown_platforms(2)
    monkeypatch.setattr(platforms, "PLATFORMS", grown)
    monkeypatch.setattr(collector, "MAX_PLATFORMS_PER_RUN", 3)

    dropped = collector.platform_unrun(None)
    caplog.set_level("WARNING", logger=collector.logger.name)
    targets = collector.NewsCollector(FusionConfig({}))._targets(None)

    assert targets == platforms.enabled_keys()[:3]
    text = caplog.text
    assert "上限 3 家" in text
    assert f"本轮到不了 {len(dropped)} 家" in text
    for key in dropped:
        assert key in text


def test_item_06_without_an_explicit_ceiling_nothing_is_blocked(monkeypatch):
    """口径锁：没配上限时上限就是启用家数，没有「被挡住」这一说。"""
    from fusion.news import collector, platforms

    monkeypatch.setattr(platforms, "PLATFORMS", _grown_platforms(2))
    monkeypatch.setattr(collector, "MAX_PLATFORMS_PER_RUN", None)

    assert collector.platform_cap() == len(platforms.enabled_keys())
    assert collector.platform_unrun(None) == []


# ---------------------------------------------------------------------------
# 条目 7：降级段起不来时，缺口仍然要分成「没补到」与「没有这个口径」
# ---------------------------------------------------------------------------

def test_item_07_fallback_that_cannot_start_still_splits_the_gap(monkeypatch):
    """早退分支原先两张清单都空着：机器侧分不出哪条没试、哪条根本没口径。"""
    from fusion.macro import scheduler as macro_scheduler

    def _boom(*args, **kwargs):
        raise RuntimeError("依赖缺失")

    monkeypatch.setattr(macro_scheduler, "_fallback_legs", _boom)

    filled = macro_scheduler._fill_missing_series(["pmi", "lpr_1y"])

    assert filled["rows"] == []
    assert filled["unfilled"] == ["pmi"], "有降级口径的缺口没进 unfilled"
    assert filled["unfillable"] == ["lpr_1y"], "没有降级口径的缺口没进 unfillable"


def test_item_07_receipt_keeps_the_gap_kinds_when_the_fallback_cannot_start(
    monkeypatch, mysql_scratch
):
    """端到端：主源残缺 + 降级段起不来，回执仍要给出两张缺口清单。"""
    from fusion.macro import scheduler as macro_scheduler
    from macro_data import series_row

    def _boom(*args, **kwargs):
        raise RuntimeError("依赖缺失")

    monkeypatch.setattr(macro_scheduler, "_fallback_legs", _boom)

    def _official() -> Dict[str, Any]:
        return {
            "source": "macro_official",
            "series": [series_row("pmi", value=49.5)],
            "errors": [{"series": "pmi"}],
            "missing_series": ["pmi", "lpr_1y"],
            "degraded": True,
        }

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official,
        engine=mysql_scratch("item07-gap"),
    )

    assert result["missing_series"] == ["pmi", "lpr_1y"]
    assert result["unfilled"] == ["pmi"]
    assert result["unfillable"] == ["lpr_1y"]


# ---------------------------------------------------------------------------
# 条目 8：统计局腿的取数窗口不是 12 期，与其余官方腿的多年历史对齐
# ---------------------------------------------------------------------------

def _window_months(dts: str) -> int:
    """``202501MM-202610MM`` → 这个窗口覆盖多少个期间（窗口长度就是当初要的期数）。"""
    start, end = str(dts or "").split("-", 1)

    def _index(code: str) -> int:
        year, second, suffix = int(code[:4]), int(code[4:6]), code[6:]
        return year * (4 if suffix == "SS" else 12) + (second - 1)

    return _index(end) - _index(start) + 1


class _PeriodRecordingSession:
    """统计局直连的假会话：记下每次请求的期间窗口长度，按长度决定回行还是报错。

    取数端点已换成「国家数据」新版 ``esData``：窗口在请求体的 ``dts`` 里（``202501MM-202610MM``），
    不再是旧接口的 ``dfwds`` + ``LAST24``。这里记的是**窗口长度**（月数 / 季度数），
    断言的是同一件事：统计局这条腿要的比 12 期长。
    """

    def __init__(self, *, reject: Sequence[int] = (), value: float = 49.5) -> None:
        self.reject = tuple(reject)
        self.value = value
        self.periods: List[str] = []
        self.windows: List[int] = []

    def post(self, url, json=None, params=None, headers=None, timeout=None):
        from fusion.adapters import FusionError, FusionErrorCode

        body = json or {}
        dts = str((body.get("dts") or [""])[0])
        window = _window_months(dts)
        self.periods.append(dts)
        self.windows.append(window)
        if window in self.reject:
            raise FusionError(FusionErrorCode.UPSTREAM_ERROR, "窗口不被接受", provider="nbs")
        payload = {
            "data": [
                {
                    "code": dts.split("-")[-1],
                    "name": "2026年2月",
                    "values": [{"value": str(self.value)}],
                }
            ]
        }
        return SimpleNamespace(
            status_code=200, raise_for_status=lambda: None, json=lambda: payload
        )


def test_item_08_nbs_leg_asks_for_more_than_twelve_periods():
    """默认窗口只取 12 期时，统计局口径的序列与其余官方腿的多年历史对不齐。"""
    from fusion.macro import official_api

    session = _PeriodRecordingSession()

    official_api.fetch_nbs(official_api.SERIES_MAP["pmi"], fetcher=session)

    assert session.windows != [12], "统计局腿仍然只向上游要 12 期"
    assert session.windows == [24]  # NBS_HISTORY_PERIODS = LAST24


def test_item_08_dispatch_passes_the_history_window_through():
    """``fetch_series`` 分派统计局腿时不许把这个窗口丢掉（原先只有默认值可用）。"""
    from fusion.macro import official_api

    session = _PeriodRecordingSession()
    spec = dict(official_api.SERIES_MAP["pmi"], source=official_api.PROVIDER_NBS)

    official_api.fetch_series(spec, nbs_fetcher=session)

    assert session.windows == [24]  # NBS_HISTORY_PERIODS = LAST24


def test_item_08_rejected_window_falls_back_to_the_short_one(caplog):
    """上游不认宽窗口：退回 12 期接着取，序列不因为「想看久一点」整条丢掉。"""
    from fusion.macro import official_api

    session = _PeriodRecordingSession(reject=(24,))
    caplog.set_level("WARNING", logger=official_api.logger.name)

    rows = official_api.fetch_nbs(official_api.SERIES_MAP["pmi"], fetcher=session)

    assert [row["series_code"] for row in rows] == ["pmi"]
    assert session.windows == [24, 12]
    assert "退回" in caplog.text


def test_item_08_empty_wide_window_also_falls_back():
    """宽窗口回空表（不报错）同样按不成立处理：空表不是「这条序列没有读数」。"""
    from fusion.macro import official_api

    class _EmptyWideThenRows(_PeriodRecordingSession):
        def post(self, url, json=None, params=None, headers=None, timeout=None):
            response = super().post(url, json=json, params=params, headers=headers, timeout=timeout)
            if self.windows[-1] != 12:
                return SimpleNamespace(
                    status_code=200, raise_for_status=lambda: None, json=lambda: {"data": []}
                )
            return response

    session = _EmptyWideThenRows()

    rows = official_api.fetch_nbs(official_api.SERIES_MAP["pmi"], fetcher=session)

    assert [row["series_code"] for row in rows] == ["pmi"]
    assert session.windows == [24, 12]


def test_item_08_programming_error_is_not_retried_with_another_window(monkeypatch):
    """换窗口重试只对上游 / 网络失败有意义：适配器写错的错换个窗口还是同一个错。"""
    from fusion.macro import official_api

    windows: List[str] = []

    def _broken(nbs_spec, *, periods, fetcher):
        windows.append(periods)
        raise TypeError("解析层写错了")

    monkeypatch.setattr(official_api, "_nbs_raw_rows", _broken)

    with pytest.raises(TypeError):
        official_api.fetch_nbs(official_api.SERIES_MAP["pmi"])

    assert windows == ["LAST24"], "编程错误被当成「宽窗口不成立」又换窗口重试了一次"


def test_item_08_upstream_refusal_still_switches_the_window(monkeypatch):
    """口径锁：上游不认宽窗口（FusionError）时照旧换到短窗口取回读数。"""
    from fusion.adapters import FusionError, FusionErrorCode
    from fusion.macro import official_api

    windows: List[str] = []

    def _refuse_wide(nbs_spec, *, periods, fetcher):
        windows.append(periods)
        if periods != "LAST12":
            raise FusionError(FusionErrorCode.UPSTREAM_ERROR, "窗口不被接受", provider="nbs")
        return [{"period_code": "202602", "value": 49.5}]

    monkeypatch.setattr(official_api, "_nbs_raw_rows", _refuse_wide)

    rows = official_api.fetch_nbs(official_api.SERIES_MAP["pmi"])

    assert [row["series_code"] for row in rows] == ["pmi"]
    assert windows == ["LAST24", "LAST12"]
