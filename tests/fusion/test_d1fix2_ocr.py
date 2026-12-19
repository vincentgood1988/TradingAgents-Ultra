"""D1-FIX2 门禁 10 条复核意见的判别性用例：每条一个 ``test_item_NN_`` 前缀。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Sequence

import pytest

from conftest import temporary_mysql_database
from macro_data import series_row


@pytest.fixture
def macro_db():
    """每条用例一个空的真 MySQL 库：降级链自己建表，用完删库。"""
    with temporary_mysql_database("macro-d1fix2", install_schema=False) as engine:
        yield engine


# ---------------------------------------------------------------------------
# 条目 1：正文解码失败是上游问题，不许归进「适配器编程错误」
# ---------------------------------------------------------------------------

def _decode_error() -> UnicodeDecodeError:
    return UnicodeDecodeError("utf-8", b"\xff\xfe", 0, 1, "invalid start byte")


def test_item_01_undecodable_body_is_an_upstream_failure_not_a_defect():
    """``UnicodeDecodeError`` 是 ``ValueError`` 的子类：不点名就会被判成适配器缺陷。"""
    from fusion.adapters.chain import UPSTREAM_EXCEPTIONS, defect_cause
    from fusion.adapters.errors import FusionError, FusionErrorCode

    raw = _decode_error()

    assert isinstance(raw, ValueError)  # 这就是它混进缺陷组的那个身份
    assert isinstance(raw, UPSTREAM_EXCEPTIONS)
    assert defect_cause(FusionError(FusionErrorCode.UPSTREAM_ERROR, "正文解码失败", cause=raw)) is None

    try:
        try:
            raise raw
        except UnicodeDecodeError as exc:
            raise FusionError(FusionErrorCode.UPSTREAM_ERROR, "正文解码失败") from exc
    except FusionError as chained:
        assert defect_cause(chained) is None

    try:
        try:
            raise raw
        except UnicodeDecodeError:
            raise FusionError(FusionErrorCode.UPSTREAM_ERROR, "正文解码失败")
    except FusionError as implicit:
        assert defect_cause(implicit) is None


def test_item_01_chain_logs_a_bad_body_as_a_plain_degradation(caplog):
    """链上那条路同一把尺子：坏正文这次没取到就是降级，不留「编程错误」那份栈。"""
    from fusion.adapters.chain import SourceChain, run_chain, reset_state
    from fusion.adapters.errors import FusionError, FusionErrorCode

    class _BadBody:
        def fetch(self, *_args: Any, **_kwargs: Any) -> Any:
            raise FusionError(FusionErrorCode.UPSTREAM_ERROR, "正文解析失败", cause=_decode_error())

    class _Ok:
        def fetch(self, *_args: Any, **_kwargs: Any) -> Dict[str, Any]:
            return {"source": "ok", "series": []}

    reset_state()
    chain = SourceChain(module="monitor", primary="bad", fallbacks=("ok",))
    registry = {"bad": _BadBody(), "ok": _Ok()}

    with caplog.at_level("WARNING"):
        outcome = run_chain(registry, chain)

    assert outcome.provider_used == "ok"
    first = outcome.attempts[0]
    assert "unexpected" not in first, first
    assert not [record for record in caplog.records if "编程错误" in record.getMessage()]


# ---------------------------------------------------------------------------
# 条目 2：席位金额按交易所给的列记，不按买卖类别搬列
# ---------------------------------------------------------------------------

def _szse_tab2(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    return [{"metadata": {"tabkey": "tab2"}, "data": [dict(row) for row in rows]}]


def test_item_02_buy_seat_with_only_a_sell_leg_keeps_its_own_columns(caplog):
    """类别是「买入」、金额只在卖出列：这是只卖不买的席位，不是列错位。"""
    from fusion.longhubang import exchange as lhb_exchange

    stock = {"symbol": "300750", "trade_date": "2025-06-10", "name": "宁德时代", "reason": ""}
    detail = _szse_tab2(
        [{"zsmc": "某证券营业部", "mmlb": "买入", "mrje": "0", "mcje": "1200000"}]
    )

    with caplog.at_level("WARNING", logger=lhb_exchange.logger.name):
        rows = lhb_exchange._szse_seats(detail, stock)

    assert (rows[0]["buy_amt"], rows[0]["sell_amt"], rows[0]["net_amt"]) == (0.0, 1_200_000.0, -1_200_000.0)
    # 不静默：对不上的事实留在日志里。
    assert any("对不上" in record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# 条目 3：逐笔的页号是回显值，不是整页正文的结构判据
# ---------------------------------------------------------------------------

_TICK_ONE = '0/09:30/1688.00/0.01/300/506.40/B'
_TICK_ONE_ALT = '1/09:31/1689.50/0.02/200/337.90/S'


@pytest.mark.parametrize(
    "echo",
    [0, "0", 1, "1"],
    ids=["数字零", "带引号零", "1起计", "带引号1起计"],
)
def test_item_03_page_echo_never_throws_the_page_away(echo):
    """页码写成数字、带引号、按 1 起计都要照常解析：回显值不是正文结构。"""
    from fusion.monitor import quotes

    body = "detail=" + json.dumps([echo, _TICK_ONE])

    records = quotes.parse_ticks(body, page=0)

    assert records is not None and len(records) == 1
    assert records[0]["price"] == 1688.0


def test_item_03_page_echo_that_disagrees_is_logged_and_still_parsed(caplog):
    """回显第 7 页：页号对不上只留一条警告，对方给的这一页读数照样交出去。"""
    from fusion.monitor import quotes

    body = "detail=" + json.dumps([7, _TICK_ONE + "|" + _TICK_ONE_ALT])

    with caplog.at_level("WARNING", logger=quotes.logger.name):
        records = quotes.parse_ticks(body, page=0)

    assert [row["seq"] for row in records or []] == ["0", "1"]
    assert any("回显第 7 页" in record.getMessage() for record in caplog.records)


def test_item_03_broken_body_is_still_a_structure_error():
    """口径锁：真正的结构不符（不是列表、没有两段）照旧返回 ``None``。"""
    from fusion.monitor import quotes

    assert quotes.parse_ticks("detail={}") is None
    assert quotes.parse_ticks("detail=[0]") is None
    assert quotes.parse_ticks('detail=[0, ""]') == []


# ---------------------------------------------------------------------------
# 条目 4：只注入主源的一条腿时，降级段那两级不许回落到真实取数
# ---------------------------------------------------------------------------

def _partial_primary(missing: Sequence[str], rows: Sequence[str]) -> Any:
    def _fetch(*_args: Any, **_kwargs: Any) -> Dict[str, Any]:
        return {
            "ok": True,
            "skipped": False,
            "source": "macro_official",
            "series": [series_row(key) for key in rows],
            "errors": [{"series": key} for key in missing],
            "attempts": [],
            "missing_series": list(missing),
        }

    return _fetch


@pytest.mark.parametrize(
    "knob",
    ["official_http", "pbc_reader", "official_channel"],
)
def test_item_04_injected_primary_leg_keeps_the_real_fallback_legs_off(
    monkeypatch, macro_db, knob
):
    """只把主源某条腿的客户端塞进来时，主源残缺也不许让降级段去打真实接口。"""
    from fusion.macro import akshare_api, astock_api, nbs_api, scheduler as macro_scheduler

    monkeypatch.setattr(macro_scheduler, "collect_official", _partial_primary(["social_financing"], ["cpi_yoy"]))
    monkeypatch.setattr(
        akshare_api, "fetch_all", lambda **_kwargs: pytest.fail("定点复核不许打 akshare")
    )
    monkeypatch.setattr(
        astock_api, "fetch_all", lambda **_kwargs: pytest.fail("定点复核不许打 a-stock-data")
    )
    monkeypatch.setattr(
        nbs_api, "fetch_all", lambda **_kwargs: pytest.fail("定点复核不许打统计局")
    )

    result = macro_scheduler.run_daily(
        live=True,
        engine=macro_db,
        **{knob: object()},
    )

    assert result["status"] == "success"
    reasons = [item["reason"] for item in result["attempts"] if item["provider"] != "macro_official"]
    # 社融这条缺口：一级根本没有这个口径，二、三级有口径但这一轮没打。
    assert reasons == [
        macro_scheduler.FALLBACK_NO_SERIES_REASON,
        macro_scheduler.FALLBACK_OFFLINE_REASON,
        macro_scheduler.FALLBACK_OFFLINE_REASON,
    ], reasons
    assert result["untried"] == ["social_financing"], result["untried"]
    assert result["unfilled"] == [], "没打过的一级不许报成「补过没补上」"


def test_item_04_production_path_still_uses_the_real_fallback_legs(monkeypatch, macro_db):
    """口径锁：什么也不注入时降级段照旧打真实取数——这条恢复路不许被一起关掉。"""
    from fusion.macro import akshare_api, nbs_api, scheduler as macro_scheduler

    called: List[str] = []

    def _leg(provider: str, rows: Sequence[str]) -> Any:
        def _fetch(**_kwargs: Any) -> Dict[str, Any]:
            called.append(provider)
            return {"source": provider, "series": [series_row(key) for key in rows], "errors": []}

        return _fetch

    monkeypatch.setattr(macro_scheduler, "collect_official", _partial_primary(["social_financing"], ["cpi_yoy"]))
    monkeypatch.setattr(akshare_api, "fetch_all", _leg("akshare", ["social_financing"]))
    monkeypatch.setattr(nbs_api, "fetch_all", _leg("nbs", []))

    result = macro_scheduler.run_daily(
        live=True, engine=macro_db
    )

    assert called == ["akshare"], called
    assert result["source_used"] == "macro_official+akshare"


# ---------------------------------------------------------------------------
# 条目 5：日期比大小要按年月日三段比，紧凑写法不许整段当一年
# ---------------------------------------------------------------------------

def test_item_05_compact_date_is_split_into_year_month_day():
    """``20260909`` 整段当一个数字会读出「年 = 20260909」，同月里压过所有普通日期。"""
    from fusion.macro.official_api import _day_key

    assert _day_key("20260909") == (2026, 9, 9)
    assert _day_key("202609") == (2026, 9, 0)
    assert _day_key("09:30") == (9, 30, 0)  # 口径锁：不是日期的一段数字仍按原样切开


def test_item_05_compact_date_does_not_win_the_month():
    """同月两条读数：紧凑写法在前、普通写法是当月 20 号，取到的应是 20 号那条。"""
    from fusion.macro.official_api import parse_lpr, parse_yield_table

    payload = {
        "success": True,
        "result": {
            "data": [
                {"TRADE_DATE": "20260909", "LPR1Y": 3.0},
                {"TRADE_DATE": "2026-09-20", "LPR1Y": 3.1},
            ]
        },
    }

    assert parse_lpr(payload) == [{"period_code": "202609", "value": 3.1}]


def test_item_05_compact_date_on_the_bond_leg_keeps_the_last_trading_day():
    """中债那条路同一把尺子：紧凑写法与普通写法混排时仍取当月最后一个交易日。"""
    from fusion.macro.official_api import CHINABOND_HEADER, parse_yield_table

    head = "".join(f"<th>{cell}</th>" for cell in CHINABOND_HEADER)

    def _row(date: str, value: str) -> str:
        cells = ["中债国债收益率曲线", date, "1.1", "1.2", "1.3", "1.4", "1.5", "1.6", value, "2.0"]
        return "<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"

    html = (
        "<table><tr><td>x</td></tr></table><table><tr><td>y</td></tr></table><table><tr>"
        + head
        + "</tr>"
        + _row("20260909", "1.70")
        + _row("2026-09-20", "1.75")
        + "</table>"
    )

    assert parse_yield_table(html) == [{"period_code": "202609", "value": 1.75}]


# ---------------------------------------------------------------------------
# 条目 6：LPR 首页空与「翻到末页」是两件事
# ---------------------------------------------------------------------------

class _LprPages:
    """东财 LPR 报表替身：按页给 ``result.data``，没给的页按空表回。"""

    def __init__(self, pages: Mapping[int, Sequence[Mapping[str, Any]]]) -> None:
        self.pages = dict(pages)
        self.calls: List[int] = []

    def get(self, url: str, params=None, **_kwargs: Any) -> Any:
        page = int(dict(params or {}).get("pageNumber") or 1)
        self.calls.append(page)
        data = self.pages.get(page)
        body = json.dumps({"success": True, "result": {"data": list(data or [])}})
        return SimpleNamespace(status_code=200, text=body, content=body.encode("utf-8"))


def _lpr_month(month: str, value: float = 3.0) -> Dict[str, Any]:
    return {"TRADE_DATE": f"{month}-20", "LPR1Y": value}


def test_item_06_empty_first_page_is_an_upstream_failure_not_a_finished_series():
    """首页就空：不许当成「已经取全」回一份空表，序列会静默消失。"""
    from fusion.adapters.chain import defect_cause
    from fusion.adapters.errors import FusionError, FusionErrorCode
    from fusion.macro import official_api

    channel = _LprPages({})

    with pytest.raises(FusionError) as caught:
        official_api.fetch_lpr(channel=channel)

    assert caught.value.code == FusionErrorCode.UPSTREAM_ERROR.code
    assert caught.value.details == {"page": 1, "rows": 0}
    # 上游没给数据不是适配器写错了：链上按降级处理，不留「编程错误」那份栈。
    assert defect_cause(caught.value) is None
    assert channel.calls == [1]


def test_item_06_fetch_all_names_the_empty_lpr_leg():
    """整轮取数的回执里这条序列要点名：缺口有真相，不是一个没有原因的空表。"""
    from fusion.macro import official_api

    result = official_api.fetch_all(
        series_list=[official_api.SERIES_MAP["lpr_1y"]],
        live=True,
        channel=_LprPages({}),
    )

    assert result["series"] == []
    assert [item["series"] for item in result["errors"]] == ["lpr_1y"]
    assert result["missing_series"] == ["lpr_1y"]


def test_item_06_empty_page_after_the_first_still_ends_paging():
    """口径锁：第二页空仍是「没有下一页」，照常收尾，不判成失败。"""
    from fusion.macro import official_api

    channel = _LprPages({1: [_lpr_month("2026-09")]})

    rows = official_api.fetch_lpr(channel=channel)

    assert [row["period_code"] for row in rows] == ["202609"]
    assert channel.calls == [1]


# ---------------------------------------------------------------------------
# 条目 7：href-only 兜底支的年份来源要留痕
# ---------------------------------------------------------------------------

def test_item_07_href_only_attachment_names_the_year_source(caplog):
    """只有地址没有链接文字时年份只能按文件名（发布日期）推：兜底照旧，痕迹必须有。"""
    from fusion.macro import official_api

    topic = '<a href="/pbc/2026/P020260115.xlsx" title="社融表"/><a href="/pbc/2025/P020250110.xlsx"/>'

    with caplog.at_level("WARNING", logger=official_api.logger.name):
        picked = official_api.pick_social_financing_attachment(topic, year=2026)

    assert picked == "/pbc/2026/P020260115.xlsx"
    assert any("只能按文件名" in record.getMessage() for record in caplog.records)


def test_item_07_link_text_present_does_not_need_the_fallback_warning(caplog):
    """口径锁：链接文字带着年份时走不到兜底那一支，也就不该多出这条警告。"""
    from fusion.macro import official_api

    topic = '<a href="/pbc/2026/P020260115.xlsx">2026年社会融资规模增量统计表</a>'

    with caplog.at_level("WARNING", logger=official_api.logger.name):
        picked = official_api.pick_social_financing_attachment(topic, year=2026)

    assert picked == "/pbc/2026/P020260115.xlsx"
    assert not [record for record in caplog.records if "只能按文件名" in record.getMessage()]


# ---------------------------------------------------------------------------
# 条目 8：中债表里的页脚行不许作废整张表，国债行缺列才报错
# ---------------------------------------------------------------------------

def _bond_html(rows: Sequence[Sequence[str]]) -> str:
    from fusion.macro.official_api import CHINABOND_HEADER

    head = "".join(f"<th>{cell}</th>" for cell in CHINABOND_HEADER)
    body = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows
    )
    return (
        "<table><tr><td>x</td></tr></table><table><tr><td>y</td></tr></table><table><tr>"
        + head
        + "</tr>"
        + body
        + "</table>"
    )


def _treasury_cells(date: str, value: str) -> List[str]:
    return ["中债国债收益率曲线", date, "1.1", "1.2", "1.3", "1.4", "1.5", "1.6", value, "2.0"]


def test_item_08_footer_row_does_not_void_the_whole_table(caplog):
    """表尾夹一行两列的页脚：数据行照旧全部解析，跳过的行数写进日志。"""
    from fusion.macro.official_api import parse_yield_table

    html = _bond_html(
        [
            _treasury_cells("2026-09-09", "1.70"),
            _treasury_cells("2026-09-30", "1.75"),
            ["数据来源：中国债券信息网"],  # 页脚，列数与表头不同
        ]
    )

    with caplog.at_level("WARNING"):
        rows = parse_yield_table(html)

    assert rows == [{"period_code": "202609", "value": 1.75}]
    assert any("按非数据行跳过" in record.getMessage() for record in caplog.records)


def test_item_08_treasury_row_with_missing_cells_still_fails_closed():
    """口径锁：国债行自己缺列必须整表报错——按位取值会把相邻列当成 10 年期收益率。"""
    from fusion.macro.official_api import parse_yield_table

    short = _treasury_cells("2026-09-30", "1.75")[:7]
    html = _bond_html([_treasury_cells("2026-09-09", "1.70"), short])

    with pytest.raises(ValueError) as caught:
        parse_yield_table(html)

    assert "中债国债收益率行列数不对" in str(caught.value)


def test_item_08_table_without_a_treasury_row_is_a_structural_error():
    """口径锁：表里有行却一行都不是国债曲线 = 曲线名变了，不许静默变成空表。"""
    from fusion.macro.official_api import parse_yield_table

    other = ["中债商业银行普通债收益率曲线"] + _treasury_cells("2026-09-09", "2.0")[1:]
    html = _bond_html([other])

    with pytest.raises(ValueError) as caught:
        parse_yield_table(html)

    assert "没有一行国债数据" in str(caught.value)


# ---------------------------------------------------------------------------
# 条目 9：最新年页没有社融专题时往下找，不许一次读不到就丢掉整条腿
# ---------------------------------------------------------------------------

_PBC_INDEX = (
    '<a href="/pbc/2027/index.html">2027年统计数据</a>'
    '<a href="/pbc/2026/index.html">2026年统计数据</a>'
)


def test_item_09_missing_topic_on_the_newest_year_falls_back_to_the_previous_page(caplog):
    """最新年页还没挂社融专题：改用上一年那一页，并写清用的是哪一年。"""
    from fusion.macro import official_api

    pages = {
        2027: '<a href="/pbc/2027/">信贷收支表</a>',
        2026: '<a href="/pbc/2026/topic.xls.html">社会融资规模</a>',
    }
    asked: List[int] = []

    def _year_page(href: str, year: int) -> str:
        asked.append(year)
        return pages[year]

    with caplog.at_level("WARNING", logger=official_api.logger.name):
        picked, page_year = official_api.find_social_financing_xls(_PBC_INDEX, _year_page)

    assert picked == "/pbc/2026/topic.xls.html"
    assert page_year == 2026, "回退到哪一年的页，年份就要跟着专题页一起交出来"
    assert asked == [2027, 2026]
    assert any("改用 2026 年那一页" in record.getMessage() for record in caplog.records)


def test_item_09_a_year_page_that_fails_to_load_does_not_stop_the_search(monkeypatch):
    """最新年页断连：往更早一年找，不把这一年的取数失败升级成整条腿失败。"""
    from fusion.macro import official_api

    def _year_page(href: str, year: int) -> str:
        if year == 2027:
            raise OSError("connection reset")
        return '<a href="/pbc/2026/topic.html">社会融资规模</a>'

    picked, page_year = official_api.find_social_financing_xls(_PBC_INDEX, _year_page)

    assert (picked, page_year) == ("/pbc/2026/topic.html", 2026)


def test_item_09_no_year_page_has_the_topic_names_what_was_tried():
    """口径锁：翻过上限仍没有专题就报错，错误里点名试过哪几年。"""
    from fusion.macro import official_api

    with pytest.raises(ValueError) as caught:
        official_api.find_social_financing_xls(_PBC_INDEX, lambda href, year: "<html></html>")

    assert "2027,2026" in str(caught.value)


# ---------------------------------------------------------------------------
# 条目 10：金额列要按整个表头块核对，不能只看「月份」那一行
# ---------------------------------------------------------------------------

def test_item_10_second_header_line_gives_the_amount_its_column():
    """两行表头、表头词写在第二行：金额列按它核对，错位照旧整表报错。"""
    from fusion.macro.official_api import PBC_COLUMNS, parse_social_financing

    head = ["月份"] + [""] * (len(PBC_COLUMNS) - 1)
    sub = ["", "序号", "社会融资规模增量"] + [""] * (len(PBC_COLUMNS) - 3)
    data = ["2026.09", 1, 31300] + [0] * (len(PBC_COLUMNS) - 3)

    with pytest.raises(ValueError) as caught:
        parse_social_financing([head, sub, data])

    assert "列位错位" in str(caught.value)


def test_item_10_second_header_line_at_the_declared_index_still_parses():
    """口径锁：表头词写在第二行、位置正好是声明列序时照常解析，金额取那一列。"""
    from fusion.macro.official_api import PBC_COLUMNS, parse_social_financing

    head = ["月份"] + [""] * (len(PBC_COLUMNS) - 1)
    sub = ["", "社会融资规模增量"] + [""] * (len(PBC_COLUMNS) - 2)
    data = ["2026.09", 31300] + [0] * (len(PBC_COLUMNS) - 2)

    assert parse_social_financing([head, sub, data]) == [{"period_code": "202609", "value": 31300.0}]


def test_item_10_header_without_the_amount_word_is_flagged(caplog):
    """表头里完全没有这个词：按声明列序取，但「没得核对」这件事必须留日志。"""
    from fusion.macro.official_api import PBC_COLUMNS, parse_social_financing

    head = ["月份"] + [""] * (len(PBC_COLUMNS) - 1)
    data = ["2026.09", 31300] + [0] * (len(PBC_COLUMNS) - 2)

    with caplog.at_level("WARNING"):
        rows = parse_social_financing([head, data])

    assert rows == [{"period_code": "202609", "value": 31300.0}]
    assert any("无法按表头核对" in record.getMessage() for record in caplog.records)
