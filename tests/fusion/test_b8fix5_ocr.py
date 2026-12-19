"""B8-FIX5：第五轮 OCR 9 条意见的逐条回归用例。

每条用例对应一条意见，名字带条目号；真问题那条在修好之前的代码上会红，
误报与「与既定口径冲突」两类是口径锁，钉住已登记的读法。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from macro_data import series_row

import fusion.config as config_module
from fusion.adapters import (
    FusionAdapter,
    FusionAdapterRegistry,
    FusionError,
    FusionErrorCode,
    SourceChain,
    run_chain,
)
from fusion.config import FusionConfig


def _patch_config(monkeypatch, **values: str) -> FusionConfig:
    """把进程级配置换成这份快照：非凭据键只认覆盖层，这里直接给快照更省事。"""
    config = FusionConfig(values)
    monkeypatch.setattr(config_module, "get_config", lambda *args, **kwargs: config)
    return config


class _StubAdapter(FusionAdapter):
    """可控桩：返回预置载荷或抛预置异常，名字由用例指定。"""

    module = "longhubang"
    name = "stub"

    def __init__(self, name: str, payload: Any = None) -> None:
        super().__init__(FusionConfig({}), backoff_base=0.0)
        self.name = name
        self.payload = payload

    def _fetch(self, *args: Any, **kwargs: Any) -> Any:
        if isinstance(self.payload, BaseException):
            raise self.payload
        return self.payload


def _registry(*adapters: FusionAdapter) -> FusionAdapterRegistry:
    registry = FusionAdapterRegistry()
    for adapter in adapters:
        registry.register(adapter)
    return registry


DAY = "2025-06-10"


# ---------------------------------------------------------------------------
# 条目 1：注册表没有 get() 是调用方契约错误，不是「全部数据源不可用」
# ---------------------------------------------------------------------------


def test_item_01_registry_without_get_is_a_contract_error():
    """旧实现按「这个源未注册」逐级跳过，最后报整条链全部失败，真正原因被抹掉。"""
    chain = SourceChain(module="longhubang", primary="lhb_exchange", fallbacks=("lhb_akshare",))

    with pytest.raises(FusionError) as excinfo:
        run_chain(object(), chain, DAY, 20, True)

    assert excinfo.value.code == FusionErrorCode.INVALID_PARAM.code
    assert "get()" in excinfo.value.message
    assert excinfo.value.details["registry"] == "object"


def test_item_01_registry_with_get_but_missing_provider_still_reports_the_chain_failure():
    """口径锁：注册表合规、只是某个 provider 没注册时，仍是「整条链全部失败」。"""
    chain = SourceChain(module="longhubang", primary="lhb_exchange", fallbacks=("lhb_akshare",))

    with pytest.raises(FusionError) as excinfo:
        run_chain(_registry(), chain, DAY, 20, True)

    assert excinfo.value.code == FusionErrorCode.PROVIDER_UNAVAILABLE.code
    codes = [item["code"] for item in excinfo.value.details["attempts"]]
    assert codes == ["FUSION_PROVIDER_NOT_REGISTERED", "FUSION_PROVIDER_NOT_REGISTERED"]


def test_item_01_mapping_registry_is_accepted():
    """注册表只要求 ``get(name) -> adapter``：普通字典同样能用，不改调用方形态。"""
    adapter = _StubAdapter("lhb_exchange", {"source": "lhb_exchange"})
    chain = SourceChain(module="longhubang", primary="lhb_exchange")

    outcome = run_chain({"lhb_exchange": adapter}, chain, DAY, 20, True)

    assert outcome.provider_used == "lhb_exchange"
    assert outcome.degraded is False


# ---------------------------------------------------------------------------
# 条目 3：沪市席位行的金额要认千分位，与 _amount / 榜单行同口径
# ---------------------------------------------------------------------------

#: 沪市每日交易信息片段：席位金额写成千分位，榜单行与席位行各一条。
SSE_COMMA_TEXT = [
    "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
    "(1) 600569 安阳钢铁 10.18% 113800476 20849.10",
    "证券代码: 600569 证券简称: 安阳钢铁",
    "买入营业部名称",
    "(1) 某证券营业部          1,234.56",
    "卖出营业部名称",
    "(1) 另一证券营业部          567.00",
]


def test_item_03_seat_amount_accepts_thousands_separators():
    r"""旧实现按 ``[\d.]+`` 匹配：带逗号的席位行取不到，这一块连记录都没有。"""
    from fusion.longhubang.exchange import parse_sse_file

    blocks = parse_sse_file(SSE_COMMA_TEXT)

    assert [block["symbol"] for block in blocks] == ["600569"]
    seats = blocks[0]["records"]
    assert [row["seat"] for row in seats] == ["某证券营业部", "另一证券营业部"]
    assert seats[0]["buy_amt"] == 1234.56
    assert blocks[0]["buy_amt"] == 1234.56
    assert blocks[0]["sell_amt"] == 567.0


def test_item_03_seat_amount_without_separators_is_unchanged():
    """口径锁：不带逗号的席位行读出来的数与改前一样。"""
    from fusion.longhubang.exchange import parse_sse_file

    blocks = parse_sse_file([line.replace("1,234.56", "1234.56") for line in SSE_COMMA_TEXT])

    assert blocks[0]["records"][0]["buy_amt"] == 1234.56


# ---------------------------------------------------------------------------
# 条目 2：沪市标的席位解析失败时,这一行仍要留在榜上并留痕
# ---------------------------------------------------------------------------

#: 沪市片段：榜单行正常,证券代码块里的席位行是认不出的乱码。
SSE_SEATS_UNPARSABLE = [
    "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
    "(1) 600569 安阳钢铁 10.18% 113800476 20849.10",
    "证券代码: 600569 证券简称: 安阳钢铁",
    "买入营业部名称",
    "营业部名称（版式调整后的一行）",
    "卖出营业部名称",
    "——",
]

SSE_SEATS_PARSABLE = [
    "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
    "(1) 600569 安阳钢铁 10.18% 113800476 20849.10",
    "证券代码: 600569 证券简称: 安阳钢铁",
    "买入营业部名称",
    "(1) 某证券营业部          1234.00",
]


class _SseOnlyHttp:
    """深交所给空榜单、沪市给一段 JSONP 正文：用例只验沪市这一条路。"""

    def __init__(self, lines: List[str]) -> None:
        self.lines = lines
        self.calls: List[str] = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append(url)
        if "showTradePublicFile" in url:
            body = json.dumps({"fileContents": self.lines}, ensure_ascii=False)
            text = f"cb({body})"
            return SimpleNamespace(status_code=200, text=text, content=text.encode("utf-8"))
        payload = json.dumps([{"metadata": {"tabkey": "tab1"}, "data": []}])
        return SimpleNamespace(status_code=200, text=payload, content=payload.encode("utf-8"))


def _exchange_payload(lines: List[str], *, include_seats: bool = True) -> Dict[str, Any]:
    from fusion.longhubang.exchange import ExchangeLhbAdapter

    adapter = ExchangeLhbAdapter(
        FusionConfig({"FUSION_ENABLE_LONGHUBANG": "true"}),
        http=_SseOnlyHttp(lines),
        interval_sec=0.0,
    )
    adapter.max_retries = 0
    return adapter.fetch(DAY, 5, include_seats)


def test_item_02_unparsable_seat_lines_keep_the_stock_on_the_board():
    """旧实现按「没有记录就不留」:席位解析失败等于这只票从榜单上消失,且不留痕。"""
    payload = _exchange_payload(SSE_SEATS_UNPARSABLE)

    assert [item["symbol"] for item in payload["stocks"]] == ["600569"]
    stock = payload["stocks"][0]
    assert stock["amount_missing"] is True
    assert stock["seats_missing"] is True
    assert payload["records"] == []
    assert [item["symbol"] for item in payload["seat_warnings"]] == ["600569"]
    assert payload["missing_markets"] == []


def test_item_02_parsed_seats_are_not_reported_as_missing():
    """口径锁:席位解析成功时不带缺值标记、不进 ``seat_warnings``。"""
    payload = _exchange_payload(SSE_SEATS_PARSABLE)

    stock = payload["stocks"][0]
    assert stock["seats_missing"] is False
    assert stock["amount_missing"] is False
    assert payload["seat_warnings"] == []
    assert [row["buy_amt"] for row in payload["records"]] == [1234.0]


def test_item_02_skipping_seats_altogether_is_not_a_missing_seat():
    """口径锁:``include_seats=False`` 本来就不取席位,不标缺值、也不发警告。"""
    payload = _exchange_payload(SSE_SEATS_UNPARSABLE, include_seats=False)

    assert [item["symbol"] for item in payload["stocks"]] == ["600569"]
    assert payload["stocks"][0]["seats_missing"] is False
    assert payload["seat_warnings"] == []


# ---------------------------------------------------------------------------
# 条目 8：降级与「缺半个市场」同时成立时,提示语要把两件事都说出来
# ---------------------------------------------------------------------------


def _degraded_outcome(provider: str = "lhb_akshare") -> SimpleNamespace:
    return SimpleNamespace(degraded=True, provider_used=provider)


def test_item_08_degrade_message_names_the_missing_exchange():
    """旧实现先判降级就 return:调用方传进来的 ``missing_markets`` 一句都没用上。"""
    from fusion.longhubang import fetch as lhb_fetch

    message = lhb_fetch._message(
        lhb_fetch.STATUS_SUCCESS, _degraded_outcome(), ("sse",)
    )

    assert "已降级到 lhb_akshare" in message
    assert "上交所" in message


def test_item_08_month_end_message_keeps_the_plain_degrade_wording():
    """口径锁:没有缺市场时,降级那句与改前逐字相同。"""
    from fusion.longhubang import fetch as lhb_fetch

    assert (
        lhb_fetch._message(lhb_fetch.STATUS_SUCCESS, _degraded_outcome(), ())
        == "主源未取到数，已降级到 lhb_akshare"
    )


def test_item_08_partial_market_message_is_unchanged_without_degrade():
    """口径锁:没降级、只缺一家交易所时,提示语与改前逐字相同。"""
    from fusion.longhubang import fetch as lhb_fetch

    outcome = SimpleNamespace(degraded=False, provider_used="lhb_exchange")

    assert lhb_fetch._message(lhb_fetch.STATUS_SUCCESS, outcome, ("sse",)) == (
        "抓取完成，但上交所取数失败，本次只覆盖另一家交易所"
    )


# ---------------------------------------------------------------------------
# 条目 4：统计局那一腿的 `nbs_code` 要与另外三条官方通道同一种写法
# ---------------------------------------------------------------------------

#: 统计局直连解析出来的原始行:``nbs_code`` 写的是该层的内部指标码。
NBS_RAW_ROW = {
    "series_code": "cpi_yoy",
    "nbs_code": "A010101",
    "name": "CPI 当月同比",
    "dataset": "cpi_ppi",
    "indicator": "cpi",
    "period_code": "202609",
    "period": "2026-09",
    "value": 0.4,
    "unit": "%",
    "transform": "none",
}


def test_item_04_nbs_leg_uses_the_official_series_key_as_nbs_code(monkeypatch):
    """旧实现原样透传统计局那一层的内部指标码:同一条序列按码取数会对不上。"""
    from fusion.macro import official_api

    monkeypatch.setattr(
        official_api.nbs_api, "fetch_series", lambda spec, **kwargs: [dict(NBS_RAW_ROW)]
    )

    rows = official_api.fetch_nbs(official_api.SERIES_MAP["cpi_yoy"])

    assert rows[0]["nbs_code"] == "cpi_yoy"


def test_item_04_nbs_leg_row_matches_the_other_official_channels(monkeypatch):
    """口径锁:统计局那一腿与 ``_row`` 造出来的行字段逐项相同。"""
    from fusion.macro import official_api

    monkeypatch.setattr(
        official_api.nbs_api, "fetch_series", lambda spec, **kwargs: [dict(NBS_RAW_ROW)]
    )
    spec = official_api.SERIES_MAP["cpi_yoy"]

    row = official_api.fetch_nbs(spec)[0]
    expected = official_api._row(spec, "202609", 0.4)

    assert row == expected


# ---------------------------------------------------------------------------
# 条目 6：社融附件要按年份挑当年那份，不按页面顺序拿第一份
# ---------------------------------------------------------------------------

PBC_INDEX_HTML = """
<ul>
  <li><a href="/diaochatongjisi/116219/116319/2026/index.html">2026年统计数据</a></li>
  <li><a href="/diaochatongjisi/116219/116319/2025/index.html">2025年统计数据</a></li>
</ul>
"""

PBC_YEAR_HTML = """
<ul><li><a href="/diaochatongjisi/116219/116319/2026/topic.html">社会融资规模</a></li></ul>
"""

#: 专题页：旧年份的表排在前面（页面顺序不保证新的在前）。
PBC_TOPIC_HTML = """
<ul>
  <li><a href="/pbc/2025/P020250101.xls">2025年社会融资规模增量统计表</a></li>
  <li><a href="/pbc/2026/P020260101.xls">2026年社会融资规模增量统计表</a></li>
</ul>
"""

PBC_FRAME = [
    ["月份", "afre_total", "rmb_loans", "fx_loans", "entrusted_loans", "trust_loans",
     "undiscounted_acceptance", "corporate_bonds", "government_bonds", "equity_financing",
     "abs_by_depository", "loans_written_off"],
    ["2026年9月", 31300, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0],
]


class _PbcHttp:
    """人民银行三级跳的替身：索引页 / 年度页 / 专题页 / 附件都从本对象取。"""

    def __init__(self, topic_html: str = PBC_TOPIC_HTML) -> None:
        self.topic_html = topic_html
        self.books: List[str] = []

    def get(self, url: str, **kwargs: Any) -> SimpleNamespace:
        if url.endswith(".xls") or url.endswith(".xlsx"):
            self.books.append(url)
            return SimpleNamespace(status_code=200, content=b"", text="")
        if "2026/index.html" in url:
            return SimpleNamespace(status_code=200, content=PBC_YEAR_HTML.encode("utf-8"), text=PBC_YEAR_HTML)
        if "index.html" in url:
            return SimpleNamespace(status_code=200, content=PBC_INDEX_HTML.encode("utf-8"), text=PBC_INDEX_HTML)
        return SimpleNamespace(status_code=200, content=self.topic_html.encode("utf-8"), text=self.topic_html)


def _read_pbc_frame(content: Any) -> Any:
    return PBC_FRAME


def test_item_06_social_financing_picks_the_current_year_attachment():
    """旧实现取 ``books[0]``：专题页把旧表排在前面时，解析的是去年的社融表。"""
    from fusion.macro import official_api

    http = _PbcHttp()

    rows = official_api.fetch_pbc_social_financing(http=http, reader=_read_pbc_frame)

    assert http.books == ["https://www.pbc.gov.cn/pbc/2026/P020260101.xls"]
    assert rows[0]["period_code"] == "202609"


def test_item_06_attachment_year_prefers_the_link_text_over_the_file_name():
    """文件名带的是发布日期，链接文字写的是数据年份：两者不一致时按文字走。"""
    from fusion.macro import official_api

    assert official_api.attachment_year("2025年社会融资规模增量统计表", "/x/P020260101.xls") == 2025
    assert official_api.attachment_year("统计表", "/x/P020260101.xls") == 2026


def test_item_06_attachment_without_any_year_is_flagged(caplog):
    """整页读不出年份时取第一份，但必须留下「无法确认是不是当年报表」。"""
    from fusion.macro import official_api

    topic = '<a href="/x/a.xls">社会融资规模增量统计表</a>'

    with caplog.at_level("WARNING", logger=official_api.logger.name):
        picked = official_api.pick_social_financing_attachment(topic, year=2026)

    assert picked == "/x/a.xls"
    assert any("无法确认" in record.getMessage() for record in caplog.records)


def test_item_06_topic_page_with_only_older_tables_is_flagged(caplog):
    """当年表还没挂出来时取最新的旧表，日志里点名「没有哪一年、取的是哪一年」。"""
    from fusion.macro import official_api

    topic = '<a href="/x/old.xls">2025年社会融资规模增量统计表</a>'

    with caplog.at_level("WARNING", logger=official_api.logger.name):
        picked = official_api.pick_social_financing_attachment(topic, year=2026)

    assert picked == "/x/old.xls"
    assert any("2026" in record.getMessage() and "2025" in record.getMessage() for record in caplog.records)


def test_item_06_flow_table_wins_over_the_stock_table_by_its_title_block():
    """专题页把「增量表 / 存量表」写成两个 titp20 标题、链接文字只剩「xls」：按标题挑增量表。

    2026 起的版式里两张表同页、附件文字都是「xls」，年份也都在路径里（同为当年）；
    只按「同年取页面靠后的一份」会选到存量表，解析随即报「没有独立的月份表头单元格」。
    """
    from fusion.macro import official_api

    topic = (
        '<div class="titp20"> 社会融资规模增量统计表 <br> Flow </div>'
        '<a href="/x/20260101.xlsx">xls</a><a href="/x/flow.htm">htm</a>'
        '<div class="titp20"> 社会融资规模存量统计表 <br> Stock </div>'
        '<a href="/x/20260102.xlsx">xls</a><a href="/x/stock.htm">htm</a>'
    )

    picked = official_api.pick_social_financing_attachment(topic, year=2026)

    assert picked == "/x/20260101.xlsx"


def test_item_06_old_layout_without_title_blocks_keeps_the_previous_choice():
    """老版式没有标题块：一个字都不改，仍按「同年取页面靠后的一份」。"""
    from fusion.macro import official_api

    topic = '<a href="/x/20260101.xlsx">2026年社会融资规模增量统计表</a>'

    assert official_api.pick_social_financing_attachment(topic, year=2026) == "/x/20260101.xlsx"


# ---------------------------------------------------------------------------
# 条目 5：三天回退的请求量不该被基类整轮重试再乘一遍
# ---------------------------------------------------------------------------


class _EmptyCctvPage:
    """三天都是 HTTP 200、正文里一条都没有：当日页还没发布的样子。"""

    def __init__(self) -> None:
        self.calls: List[str] = []

    def get(self, url: str, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(url)
        body = b"<html><body><ul></ul></body></html>"
        return SimpleNamespace(status_code=200, content=body, text=body.decode("utf-8"))


def _cctv_adapter(http: Any) -> Any:
    from fusion.news import collector
    from fusion.news import platforms as platform_mod

    config = FusionConfig({"FUSION_ENABLE_NEWSFLOW": "true", "FUSION_NEWS_LIVE": "true"})
    adapter = collector.CctvAdapter(
        platform_mod.platform("cctv"), http=http, interval_sec=0.0, config=config
    )
    # 基类默认 max_retries=1：本用例要量的正是「整轮重试会不会把三天再发一遍」
    adapter.max_retries = 1
    return adapter


def test_item_05_three_day_fallback_is_not_replayed_by_the_base_retry():
    """旧实现抛可重试的 UPSTREAM_ERROR：三天回退跑两遍，6 次请求而不是 3 次。"""
    from fusion.news import collector

    http = _EmptyCctvPage()
    adapter = _cctv_adapter(http)

    with pytest.raises(FusionError) as excinfo:
        adapter.fetch(10)

    assert len(http.calls) == collector.CCTV_LOOKBACK_DAYS
    assert excinfo.value.code == FusionErrorCode.UPSTREAM_ERROR.code
    assert excinfo.value.retryable is False


# ---------------------------------------------------------------------------
# 条目 7 / 9：主源只取到一部分序列要算降级，且缺口走降级链补
# ---------------------------------------------------------------------------


#: 宏观序列行的公共夹具：与其它批次的用例共用同一份行形状。
_series_row = series_row


def test_item_07_fetch_all_reports_the_missing_series_instead_of_folding_them_into_errors():
    """旧实现只把失败折进 ``errors``：三条腿挂两条、三条统计局序列回来就算全绿。"""
    from fusion.macro import official_api

    def _fetch_one(spec: Mapping[str, Any]) -> List[Dict[str, Any]]:
        if str(spec.get("source")) != official_api.PROVIDER_NBS:
            raise RuntimeError("上游 502")
        return [_series_row(str(spec.get("key")))]

    result = official_api.fetch_all(live=True, fetch_one=_fetch_one)

    assert result["degraded"] is True
    assert result["missing_series"] == ["social_financing", "lpr_1y", "bond_yield_10y"]
    assert len(result["errors"]) == 3


def test_item_07_fetch_all_stays_success_when_every_series_came_back():
    """口径锁：七条都回来时不算降级、缺口为空。"""
    from fusion.macro import official_api

    result = official_api.fetch_all(
        live=True, fetch_one=lambda spec: [_series_row(str(spec.get("key")))]
    )

    assert result["degraded"] is False
    assert result["missing_series"] == []


def test_item_09_collect_official_marks_a_partial_primary_run_as_degraded():
    """旧实现只看 ``series`` 非空：缺两条腿也报 ``ok=True, degraded=False``。"""
    from fusion.macro import scheduler as macro_scheduler

    payload = {
        "source": "macro_official",
        "series": [_series_row("pmi", "pmi")],
        "errors": [{"series": "social_financing"}, {"series": "bond_yield_10y"}],
        "missing_series": ["social_financing", "bond_yield_10y"],
        "degraded": True,
    }

    result = macro_scheduler.collect_official(lambda: payload)

    assert result["ok"] is True
    assert result["degraded"] is True
    assert result["missing_series"] == ["social_financing", "bond_yield_10y"]


def _partial_primary_payload() -> Dict[str, Any]:
    return {
        "source": "macro_official",
        "series": [_series_row("pmi", "pmi"), _series_row("cpi_yoy", "cpi_ppi", 0.4)],
        "errors": [{"series": "social_financing"}, {"series": "bond_yield_10y"}],
        "missing_series": ["social_financing", "bond_yield_10y"],
        "degraded": True,
    }


def test_item_09_partial_primary_fills_the_gap_from_the_fallback_chain(mysql_scratch):
    """旧实现不跑降级链：社融与国债收益率两条序列整轮缺失，快照按主源全绿落库。"""
    from fusion.adapters import module_state
    from fusion.macro import scheduler as macro_scheduler

    engine = mysql_scratch("b8fix5-partial")

    def _ak() -> Dict[str, Any]:
        return {
            "source": "akshare",
            "series": [
                # 主源已有的序列：不许拿降级源的读数覆盖
                _series_row("pmi", "pmi", 49.0),
                _series_row("social_financing", "social_financing_m2", 3.1),
            ],
            "errors": [],
            "missing": [],
        }

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_partial_primary_payload,
        ak_fetcher=_ak,
        nbs_fetcher=lambda: pytest.fail("akshare 有行就不该再打统计局"),
        engine=engine,
    )

    assert result["status"] == "success"
    assert result["degraded"] is True
    assert "macro_official" in result["source_used"] and "akshare" in result["source_used"]
    assert "social_financing" in result["message"] and "bond_yield_10y" in result["message"]
    state = module_state("macro")
    assert state["primary_ok"] is False and state["fallback_in_use"] is True

    from fusion.macro import snapshot as macro_snapshot

    snapshot = macro_snapshot.load_latest(engine=engine)
    rows = {row["series_code"]: row for row in snapshot["series"]}
    assert rows["social_financing"]["value"] == 3.1  # 缺口由降级源补上
    assert rows["pmi"]["value"] == 50.0  # 主源读数优先，没被降级源的 49.0 顶掉


def test_item_09_partial_primary_without_any_fill_still_reports_degraded(mysql_scratch):
    """缺口降级源也没补到时，返回体仍是降级态、消息点名缺哪几条。"""
    from fusion.macro import scheduler as macro_scheduler

    engine = mysql_scratch("b8fix5-partial-empty")

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_partial_primary_payload,
        ak_fetcher=lambda: {"source": "akshare", "series": [], "errors": [], "missing": []},
        nbs_fetcher=lambda: {"source": "nbs", "series": [], "errors": [], "missing": []},
        engine=engine,
    )

    assert result["status"] == "success"
    assert result["degraded"] is True
    # 社融这条口径只有二级 a-stock-data 有：这一轮它没打，回执按「本次没打」报，
    # 不写成「补过又没补上」（两者处置不同：前者要补跑，后者要查上游）。
    assert "降级段本次没打" in result["message"]
    assert "降级链没有" in result["message"]


def test_item_06_href_only_markup_still_finds_the_attachment(caplog):
    """自闭合标签没有链接文字：按 href 兜底取附件，年份退回文件名，不判成「没有附件」。"""
    from fusion.macro import official_api

    topic = '<a href="/pbc/2026/P020260101.xls" title="社融表"/>'

    with caplog.at_level("WARNING", logger=official_api.logger.name):
        picked = official_api.pick_social_financing_attachment(topic, year=2026)

    assert picked == "/pbc/2026/P020260101.xls"


def test_item_09_partial_primary_survives_a_broken_fallback_leg(monkeypatch, mysql_scratch):
    """降级段起不来时不许把主源已取到的行一起丢掉：缺口照报、返回体仍成功。"""
    from fusion.macro import scheduler as macro_scheduler

    engine = mysql_scratch("b8fix5-partial-broken")

    def _boom(**kwargs: Any) -> Dict[str, Any]:
        raise ImportError("akshare 未安装")

    monkeypatch.setattr(macro_scheduler, "collect_chain", _boom)

    result = macro_scheduler.run_daily(
        live=True, official_fetcher=_partial_primary_payload, engine=engine
    )

    assert result["status"] == "success"
    assert result["series"] == 2
    assert result["degraded"] is True
    # 这条用例里降级段一级都没注入：缺口是「没打」，不是「补过没补上」。
    assert "降级段本次没打 social_financing" in result["message"], result["message"]


def test_item_02_empty_receipt_carries_the_same_warning_fields(monkeypatch, mysql_scratch):
    """非交易日回执少三个键：无条件读 `seat_warnings` / `warnings` 的调用方会 KeyError。"""
    from fusion.longhubang import fetch as lhb_fetch

    monkeypatch.setattr(lhb_fetch, "is_trade_day", lambda day: False)
    engine = mysql_scratch("b8fix5-closed")
    service = lhb_fetch.LonghubangService(
        registry=lhb_fetch.build_registry(), chain="lhb_exchange", engine=engine
    )

    body = service.fetch(DAY)

    assert body["status"] == lhb_fetch.STATUS_CLOSED
    assert body["missing_markets"] == []
    assert body["warnings"] == []
    assert body["seat_warnings"] == []
