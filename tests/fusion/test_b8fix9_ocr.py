"""OCR 复验意见的逐条钉住用例：每条以意见里的稳定事实为准，退回修前代码必须红。"""

from __future__ import annotations

import ast
import pathlib
from types import SimpleNamespace

import pytest

from fusion.adapters.base import FusionAdapter
from fusion.config import FusionConfig
from macro_data import series_row

FUSION_DIR = pathlib.Path(__file__).resolve().parent.parent.parent / "fusion"


def _module_source(relative: str) -> str:
    return (FUSION_DIR / relative).read_text(encoding="utf-8")


def _definitions(relative: str, name: str):
    """模块里同名的函数定义节点：多于一个就是后一个静默遮蔽前一个。"""
    tree = ast.parse(_module_source(relative))
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    ]


# ---------------------------------------------------------------------------
# 条目 1：同名函数定义两遍，后一个静默遮蔽前一个
# ---------------------------------------------------------------------------

def test_item_01_tag_errors_is_defined_once():
    """两处定义字节相同：改一处不会改另一处，迟早漂移成两套行为。"""
    definitions = _definitions("macro/scheduler.py", "_tag_errors")

    assert len(definitions) == 1, [node.lineno for node in definitions]


def test_item_01_tag_errors_still_tags_every_item():
    """口径锁：定义归一之后仍然给每条明细补 provider，非映射项按 error 落一条。"""
    from fusion.macro.scheduler import _tag_errors

    tagged = _tag_errors("akshare", [{"series": "pmi", "error": "Timeout"}, RuntimeError("断了")])

    assert tagged[0] == {"series": "pmi", "error": "Timeout", "provider": "akshare"}
    assert tagged[1] == {"provider": "akshare", "error": "断了"}


def test_item_01_tag_errors_keeps_a_provider_the_item_already_carries():
    from fusion.macro.scheduler import _tag_errors

    tagged = _tag_errors("akshare", [{"series": "pmi", "provider": "nbs"}])

    assert tagged[0]["provider"] == "nbs"


# ---------------------------------------------------------------------------
# 条目 7：新闻通道的正文解码与已发布的实现不一致
# ---------------------------------------------------------------------------

class _FakeResponse:
    """最小响应替身：只带正文三件套，``content`` 可为 ``str`` / ``bytes`` / 缺失。"""

    def __init__(self, content=None, *, text: str = "", encoding=None, apparent=None) -> None:
        if content is not None:
            self.content = content
        self.text = text
        self.encoding = encoding
        self.apparent_encoding = apparent


def test_item_07_str_body_is_used_as_is():
    """整段正文已经是 ``str`` 时不再走 ``bytes()``：那一转会抛 TypeError，正文直接丢。"""
    from fusion.news.collector import _response_text

    html = "<html>新闻联播 20260210</html>"

    assert _response_text(_FakeResponse(html)) == html


def test_item_07_undecodable_bytes_keep_a_replacement_char():
    """全解不出来时报替换字符，不拿 ``errors="ignore"`` 把字节静默抹掉。"""
    from fusion.news.collector import _response_text

    decoded = _response_text(_FakeResponse(b"\xff\xfeabc"))

    assert "abc" in decoded
    assert "\ufffd" in decoded


def test_item_07_news_and_macro_decode_the_same_bytes_the_same_way():
    """两条通道同一份正文必须解出同一个字符串：两份实现各改一处就会分叉。"""
    from fusion.macro.official_api import _text
    from fusion.news.collector import _response_text

    bodies = [
        _FakeResponse("<html>标题</html>"),
        _FakeResponse("中文标题".encode("utf-8")),
        _FakeResponse(b"\xff\xfeabc"),
        _FakeResponse("正文".encode("gb18030"), encoding="gb18030"),
        _FakeResponse(b"", apparent="x-not-a-codec"),
    ]

    assert [_response_text(item) for item in bodies] == [_text(item) for item in bodies]


# ---------------------------------------------------------------------------
# 条目 5：统计局腿的注入对象契约与降级段的同名入参不一致
# ---------------------------------------------------------------------------

def _nbs_worker_row(**overrides) -> dict:
    """零参取数函数返回的那个载荷里的行：统计局直连的行格式。"""
    row = {
        "series_code": "cpi_yoy",
        "nbs_code": "A010101",
        "name": "CPI 当月同比",
        "dataset": "cpi_ppi",
        "indicator": "cpi",
        "period_code": "202609",
        "period": "2026-09",
        "value": 0.4,
        "unit": "%",
        "transform": "index_minus_100",
    }
    row.update(overrides)
    return row


def test_item_05_zero_arg_fetch_function_is_accepted_as_the_nbs_leg():
    """降级段的 ``nbs_fetcher`` 是零参取数函数，同一个名字喂进主源就该照样能用。

    旧实现把它当 requests 式 session 用（``client.post``），函数没有 ``post``：
    统计局这条腿每次都静默失败，注入了一份能用的取数函数等于没注入。
    """
    from fusion.macro import official_api

    calls: list = []

    def _nbs_fetch() -> dict:
        calls.append(1)
        return {"source": "nbs", "series": [_nbs_worker_row()], "errors": []}

    rows = official_api.fetch_nbs(official_api.SERIES_MAP["cpi_yoy"], fetcher=_nbs_fetch)

    assert calls, "注入的取数函数一次都没被调用"
    assert [row["series_code"] for row in rows] == ["cpi_yoy"]
    assert rows[0]["value"] == 0.4
    assert rows[0]["nbs_code"] == "cpi_yoy"


def test_item_05_fetch_all_does_not_swallow_the_injected_fetcher_as_an_error(monkeypatch):
    """经 ``fetch_all`` 注入时同理：统计局那几条序列要出行，不许进 ``errors``。"""
    from fusion.macro import official_api

    monkeypatch.setattr(official_api, "live_enabled", lambda value=None: True)
    specs = [dict(official_api.SERIES_MAP["cpi_yoy"])]

    payload = official_api.fetch_all(
        specs, live=True, nbs_fetcher=lambda: {"series": [_nbs_worker_row()], "errors": []}
    )

    assert payload["errors"] == [], payload["errors"]
    assert [row["series_code"] for row in payload["series"]] == ["cpi_yoy"]


def test_item_05_an_object_that_is_neither_a_session_nor_a_function_fails_loud():
    """两种形态都不是时当场报契约错：静默当成「这条序列没取到」会让注入错误永远看不见。"""
    from fusion.macro import official_api

    with pytest.raises(ValueError) as caught:
        official_api.fetch_nbs(official_api.SERIES_MAP["cpi_yoy"], fetcher=object())

    assert "契约" in str(caught.value)


def test_item_05_requests_like_session_still_reaches_the_session_parameter(monkeypatch):
    """口径锁：requests 式对象照旧当 session 用，与已发布的用例同一个契约。"""
    from fusion.macro import official_api

    seen: dict = {}

    def _fetch_series(spec, **kwargs):
        seen["session"] = kwargs.get("session")
        return [dict(_nbs_worker_row())]

    monkeypatch.setattr(official_api.nbs_api, "fetch_series", _fetch_series)
    session = SimpleNamespace(post=lambda *a, **k: None)

    official_api.fetch_nbs(official_api.SERIES_MAP["cpi_yoy"], fetcher=session)

    assert seen["session"] is session


# ---------------------------------------------------------------------------
# 条目 2：单标的失败的两种异常被吞成同一条 warning
# ---------------------------------------------------------------------------

MINUTE_OK_PAYLOAD = (
    '{"data":{"sh600519":{"data":{"data":["0930 1688.00 100 16880000","0931 1689.50 300 50685000"]}}}}'
)


class _MinuteHttp:
    """分钟线通道的 HTTP 替身：只让 ``fail_code`` 那一只失败，其余照常返回正文。"""

    def __init__(self, fail_code: str = "", *, raises: BaseException | None = None) -> None:
        self.fail_code = fail_code
        self.raises = raises
        self.calls: List[str] = []

    def get(self, url, params=None, headers=None, timeout=None):
        code = str((params or {}).get("code") or "")
        self.calls.append(code)
        if self.fail_code and code == self.fail_code and self.raises is not None:
            raise self.raises
        body = MINUTE_OK_PAYLOAD.replace("sh600519", code)
        return SimpleNamespace(status_code=200, text=body, content=body.encode("utf-8"))


def test_item_02_parse_defect_is_logged_with_a_stack(caplog, monkeypatch):
    """解析缺陷是 ``ValueError``（``int()`` / 解包 / 结构读错），必须带栈留痕。"""
    from fusion.monitor import quotes

    # 适配器读的是 ``parse_minute_detail``（带「取不到的原因」那一份）：换掉这个口子
    # 才真的把 ValueError 送进 ``_fetch``。
    real_parse = quotes.parse_minute_detail

    def _parse(body, code):
        if code == "sh600000":
            raise ValueError("分钟线字段数不对")
        return real_parse(body, code)

    monkeypatch.setattr(quotes, "parse_minute_detail", _parse)
    adapter = quotes.MonitorTencentAdapter(http=_MinuteHttp())
    adapter.max_retries = 0

    with caplog.at_level("WARNING", logger=quotes.logger.name):
        payload = adapter._fetch(["sh600519", "sh600000"])

    assert "600519" in payload
    assert payload[quotes.MISSING_KEY] == ["600000"]
    defects = [record for record in caplog.records if record.levelname == "ERROR"]
    assert defects, [(record.levelname, record.getMessage()) for record in caplog.records]
    assert defects[0].exc_info is not None, "编程错误只留了一行警告，没有栈"


def test_item_02_upstream_failure_stays_a_warning(caplog):
    """口径锁：超时 / 断连这类上游异常仍是 warning，不带栈噪声。"""
    from fusion.monitor import quotes

    adapter = quotes.MonitorTencentAdapter(
        http=_MinuteHttp("sh600000", raises=TimeoutError("read timeout"))
    )
    adapter.max_retries = 0

    with caplog.at_level("WARNING", logger=quotes.logger.name):
        payload = adapter._fetch(["sh600519", "sh600000"])

    assert "600519" in payload
    assert payload[quotes.MISSING_KEY] == ["600000"]
    assert not [record for record in caplog.records if record.levelname == "ERROR"]
    assert any("TimeoutError" in record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# 条目 3：akshare / tushare 的行没有金额标记，排序键把它们按「缺值」处置
# ---------------------------------------------------------------------------

class _Frame:
    """``pandas.DataFrame`` 的最小替身：榜单解析只读 ``empty`` 与 ``to_dict``。"""

    def __init__(self, rows: List[dict]) -> None:
        self._rows = list(rows)
        self.empty = not self._rows

    def to_dict(self, orient: str = "records") -> List[dict]:
        assert orient == "records"
        return [dict(row) for row in self._rows]


def test_item_03_stock_rows_mark_the_amount_as_known():
    """榜单行带着交易所给的买卖额：金额是已知的，不许留成缺值。"""
    from fusion.longhubang.fetch import _stock_rows

    rows = _stock_rows(
        _Frame(
            [
                {
                    "代码": "600519",
                    "名称": "贵州茅台",
                    "上榜日": "2026-02-10",
                    "龙虎榜买入额": 120000000.0,
                    "龙虎榜卖出额": 80000000.0,
                    "龙虎榜净买额": 40000000.0,
                    "龙虎榜成交额": 200000000.0,
                }
            ]
        )
    )

    assert rows[0]["amount_missing"] is False
    assert rows[0]["turnover_amount"] == 200000000.0


def test_item_03_stock_rows_fall_back_to_its_own_turnover_when_the_column_is_absent():
    """成交额列没有时用买卖合计顶上：金额仍是已知的。"""
    from fusion.longhubang.fetch import _stock_rows

    rows = _stock_rows(
        _Frame([{"代码": "600519", "龙虎榜买入额": 120.0, "龙虎榜卖出额": 80.0}])
    )

    assert rows[0]["amount_missing"] is False
    assert rows[0]["turnover_amount"] == 200.0


def test_item_03_stock_rows_without_any_amount_stay_missing():
    """两处都没有金额才是缺值：这种行照旧沉到榜尾。"""
    from fusion.longhubang.fetch import _stock_rows

    rows = _stock_rows(_Frame([{"代码": "600519"}]))

    assert rows[0]["amount_missing"] is True
    assert rows[0]["turnover_amount"] is None


def test_item_03_zero_net_row_is_not_promoted_above_a_big_net_row():
    """买卖相抵（净额 0）是**真实读数**，不许按「缺值」退到成交额去排。

    旧写法把 0 当成「没读到」，回落到这行自己的买卖合计：净额 0 的票成交额越大越靠前，
    一只净额 0 的票会排到净额 1 亿的票前面。
    """
    from fusion.longhubang.exchange import lhb_sort_key

    zero_net = {"net_amt": 0.0, "turnover_amount": 800000000.0, "amount_missing": False}
    big_net = {"net_amt": 100000000.0, "turnover_amount": 200000000.0, "amount_missing": False}

    assert sorted([zero_net, big_net], key=lhb_sort_key) == [big_net, zero_net]


def test_item_03_zero_net_row_from_akshare_sorts_below_a_big_net_row():
    """端到端：akshare 的行过一遍排序键，净额 0 的票不许顶到前面。"""
    from fusion.longhubang.exchange import lhb_sort_key
    from fusion.longhubang.fetch import _stock_rows

    rows = _stock_rows(
        _Frame(
            [
                {"代码": "600000", "龙虎榜买入额": 400000000.0, "龙虎榜卖出额": 400000000.0,
                 "龙虎榜净买额": 0.0, "龙虎榜成交额": 800000000.0},
                {"代码": "600519", "龙虎榜买入额": 60000000.0, "龙虎榜卖出额": 0.0,
                 "龙虎榜净买额": 60000000.0, "龙虎榜成交额": 60000000.0},
            ]
        )
    )

    assert [row["symbol"] for row in sorted(rows, key=lhb_sort_key)] == ["600519", "600000"]


# ---------------------------------------------------------------------------
# 条目 6：缺口的两种来源只在 message 里分开，重复的缺口键不收敛
# ---------------------------------------------------------------------------

def _macro_leg(source: str, *, rows: Sequence[dict] = (), errors: Sequence[dict] = ()) -> dict:
    return {
        "source": source,
        "series": [dict(row) for row in rows],
        "errors": [dict(item) for item in errors],
        "missing": [],
    }


def _macro_row(key: str) -> dict:
    """一条宏观序列行：与宏观用例的公共行夹具同形状（``indicator`` 留空不覆盖九维）。"""
    return series_row(key, value=49.5)


def _official_gap(missing: Sequence[str], rows: Sequence[dict]) -> Any:
    def _fetch() -> dict:
        return {
            "source": "macro_official",
            "series": [dict(row) for row in rows],
            "errors": [{"series": key} for key in missing],
            "missing_series": list(missing),
            "degraded": True,
        }

    return _fetch


def test_item_06_repeated_gap_key_is_counted_once():
    """同一个缺口键进来两次：尝试记录与「仍未补到」都只该有一条。"""
    from fusion.macro import scheduler as macro_scheduler

    filled = macro_scheduler._fill_missing_series(
        ["pmi", "pmi"],
        ak_fetcher=lambda: _macro_leg("akshare"),
        nbs_fetcher=lambda: _macro_leg("nbs"),
    )

    assert filled["unfilled"] == ["pmi"]
    assert filled["unfillable"] == []
    # 级序按十位链：统计局 → akshare → a-stock-data；三级各一条，重复的缺口键不翻倍。
    assert [item["provider"] for item in filled["attempts"]] == ["nbs", "akshare", "astock"]


def test_item_06_receipt_carries_the_two_gap_kinds(mysql_scratch):
    """没有降级口径的缺口要进回执字段：只有 message 里写一句，机器侧读不到。"""
    from fusion.macro import scheduler as macro_scheduler

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official_gap(["lpr_1y", "bond_yield_10y"], [_macro_row("pmi")]),
        ak_fetcher=lambda: _macro_leg("akshare"),
        nbs_fetcher=lambda: _macro_leg("nbs"),
        engine=mysql_scratch("item06-unfillable"),
    )

    assert result["unfillable"] == ["lpr_1y", "bond_yield_10y"]
    assert result["unfilled"] == []
    assert result["missing_series"] == ["lpr_1y", "bond_yield_10y"]


def test_item_06_receipt_separates_a_failed_fallback_from_a_missing_caliber(mysql_scratch):
    """有降级口径却没供上：记进 ``unfilled``，与「没有这个口径」分开。"""
    from fusion.macro import scheduler as macro_scheduler

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official_gap(["pmi", "bond_yield_10y"], [_macro_row("cpi_yoy")]),
        ak_fetcher=lambda: _macro_leg("akshare"),
        nbs_fetcher=lambda: _macro_leg("nbs"),
        engine=mysql_scratch("item06-mixed"),
    )

    assert result["unfilled"] == ["pmi"]
    assert result["unfillable"] == ["bond_yield_10y"]


# ---------------------------------------------------------------------------
# 条目 4：``last_missing`` 的每一轮语义没有在早退分支上兑现
# ---------------------------------------------------------------------------

class _QuoteStub(FusionAdapter):
    """主源替身：按调用序号依次吐出载荷，用完之后一律空表。"""

    def __init__(self, payloads: List[dict]) -> None:
        super().__init__(
            FusionConfig({"FUSION_ENABLE_MONITOR": "true"}), max_retries=0, backoff_base=0.0
        )
        self.payloads = list(payloads)
        self.calls = 0
        self.name = "monitor_tencent"
        self.module = "monitor"

    def _fetch(self, symbols, **_kwargs):
        self.calls += 1
        return dict(self.payloads.pop(0)) if self.payloads else {}


def _chained_source(payloads: List[dict]):
    from fusion.adapters import FusionAdapterRegistry
    from fusion.adapters.chain import SourceChain
    from fusion.monitor.tick import ChainedQuoteSource

    registry = FusionAdapterRegistry()
    registry.register(_QuoteStub(payloads))
    return ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="monitor_tencent", fallbacks=("tdx",)),
        registry=registry,
        fallback=SimpleNamespace(fetch=lambda symbols: {}),
    )


def test_item_04_empty_symbol_list_does_not_keep_the_previous_round():
    """空标的清单是「这一轮没取」，不是「沿用上一轮」：三个字段都要清干净。"""
    from fusion.monitor import quotes

    source = _chained_source([{"600519": {"price": 1688.0}, quotes.MISSING_KEY: ["000002"]}])
    source.fetch(["600519", "000002"])
    assert source.last_missing == ["000002"]

    payload = source.fetch([])

    assert payload == {}
    assert source.last_missing == []
    assert source.last_source == ""
    assert source.last_degraded is False


def test_item_04_round_marks_are_documented_as_per_round():
    """口径锁：字段说明写明是「这一轮」的读数，调用方据此判断不许跨轮沿用。"""
    from fusion.monitor import tick

    source = tick.ChainedQuoteSource()
    assert source.last_missing == []
    assert "每一轮" in (tick.ChainedQuoteSource.__doc__ or "")


def test_item_02_tick_parse_defect_is_logged_with_a_stack(caplog, monkeypatch):
    """逐笔摘要那条解析路径同理：``parse_ticks`` 抛的 ``ValueError`` 也是缺陷，不许只留 warning。"""
    from fusion.monitor import quotes

    def _broken(text, page=0):
        raise ValueError("逐笔字段数不对")

    monkeypatch.setattr(quotes, "parse_ticks", _broken)
    adapter = quotes.MonitorTencentAdapter(http=_MinuteHttp(), with_ticks=True)
    adapter.max_retries = 0

    with caplog.at_level("WARNING", logger=quotes.logger.name):
        summary = adapter._tick_summary("sh600519")

    assert summary == {"count": 0, "buy_amount": 0.0, "sell_amount": 0.0, "missing": True}
    defects = [record for record in caplog.records if record.levelname == "ERROR"]
    assert defects, [(record.levelname, record.getMessage()) for record in caplog.records]
    assert defects[0].exc_info is not None, "编程错误只留了一行警告，没有栈"


def test_item_03_thousand_separators_are_read_not_dropped():
    """榜单页把金额写成 ``"1,200,000"`` 一类：读不成数就会把已知金额降级成缺值。"""
    from fusion.longhubang.fetch import _optional, _stock_rows

    rows = _stock_rows(
        _Frame(
            [
                {
                    "代码": "600519",
                    "龙虎榜买入额": "1,200,000",
                    "龙虎榜卖出额": "200,000",
                    "龙虎榜成交额": "1,400,000",
                    "涨跌幅": "10.02%",
                }
            ]
        )
    )

    assert _optional("1,234.5") == 1234.5
    assert rows[0]["turnover_amount"] == 1400000.0
    assert rows[0]["amount_missing"] is False
    assert rows[0]["pct_chg"] is None, "带百分号的读数不许被当成数"
