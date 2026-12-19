"""D3-FIX20：r33 判红的八条逐条落地。

约定与 D3-FIX18/19 同：每条用例的名字以 ``test_item_<编号>_`` 开头，定性表
（``docs/D3-FIX20-定性表.md``）逐条引用这些名字，并贴上退回修前代码跑出的反证读数。
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from macro_data import series_row


def _row(dataset: str, period: str, key: str = "", value: Any = 1.0) -> Dict[str, Any]:
    """宏观序列行：行形状与字段一律取自公共夹具 ``macro_data.series_row``。"""
    return series_row(key or f"{dataset}_series", dataset, value, period=period)


# ---------------------------------------------------------------------------
# 条目 1：统计局那一份 ``_numeric`` 也滤 inf（与 akshare 同一把尺子）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw", ["inf", "Infinity", "-inf", "nan"])
def test_item_01_a_non_finite_value_never_becomes_a_reading(raw):
    """上游回 ``"inf"`` / ``"Infinity"`` / ``"nan"``：这条值按缺值处理，不落成读数。

    修前统计局那一份只滤 NaN：``float("inf")`` 原样进 ``value``，页头与九维读数里
    就出现一个「无穷大」，与 akshare 那一份的口径也不一致。
    """
    from fusion.macro import nbs_api

    spec = nbs_api.SERIES_MAP["pmi"]
    payload = {
        "data": [
            {"code": "202610MM", "values": [{"_id": spec["indicator_id"], "value": raw}]},
            {"code": "202609MM", "values": [{"_id": spec["indicator_id"], "value": "49.6"}]},
        ]
    }

    rows = nbs_api.parse_payload(payload, spec)

    assert [row["period_code"] for row in rows] == ["202609"], f"{raw} 不许落成读数"
    assert all(row["value"] == 49.6 for row in rows)


def test_item_01_both_sources_read_values_through_one_implementation():
    """口径锁：两个取数源取数值走同一份实现，不各留一份会各自漂移的私有函数。"""
    from fusion.macro import akshare_api, collect, nbs_api

    assert collect.finite_number("inf") is None
    assert collect.finite_number("nan") is None
    assert collect.finite_number(" 49.6 ") == 49.6
    # 统计局那一份已删掉私有副本：模块里不许再有一份只滤 NaN 的同名函数。
    assert not hasattr(nbs_api, "_numeric")
    assert not hasattr(akshare_api, "_numeric")


# ---------------------------------------------------------------------------
# 条目 2：标题按「先认判别词、再从判别词起截」取，长前缀不许吃掉判别词
# ---------------------------------------------------------------------------

#: 真实版式里的长前缀：发布机构 + 表名 + 年份 + 口径 + 单位，全是标题块里真会出现的字。
LONG_PREFIX = "中国人民银行调查统计司　社会融资规模统计表（2026年）　全国口径　含分省汇总　表一　单位：亿元人民币　发布日期：2026年1月15日　"


def test_item_02_a_long_title_prefix_does_not_eat_the_discriminator_word():
    """判别词被长前缀推到 60 字外：两张表仍要分得出来，取的是增量表。

    修前按固定长度盲截，两张表的标题都截在判别词之前（都不认增量、不认存量），
    于是「按同年取页面靠后的一份」生效，取到的是存量表。
    """
    from fusion.macro import official_api

    assert len(LONG_PREFIX) > official_api.ATTACHMENT_TITLE_LIMIT, "前缀要真的越过长度上限"
    topic = (
        f'<div class="titp20"> {LONG_PREFIX}社会融资规模增量统计表 </div>'
        '<a href="/x/20260101.xlsx">xls</a>'
        f'<div class="titp20"> {LONG_PREFIX}社会融资规模存量统计表 </div>'
        '<a href="/x/20260102.xlsx">xls</a>'
    )

    titles = official_api._attachment_titles(topic)

    assert official_api.PBC_FLOW_MARK in titles["/x/20260101.xlsx"]
    assert official_api.PBC_TOPIC_STOCK_MARK in titles["/x/20260102.xlsx"]
    assert official_api.pick_social_financing_attachment(topic, year=2026) == "/x/20260101.xlsx"


def test_item_02_a_long_suffix_after_the_discriminator_is_cut_off_not_the_word():
    """判别词之后的说明文字再长也只是被截掉：标题从判别词起截，词本身永远留得住。"""
    from fusion.macro import official_api

    block = (
        '<div class="titp20"> 社会融资规模增量统计表 说明：本表按月编制，'
        + "口径与调查统计司发布的一致，附注与修订说明见附表与历次公告，" * 3
        + "</div>"
    )

    title = official_api._attachment_title(block)

    assert title.startswith(official_api.PBC_FLOW_MARK)
    assert len(title) == official_api.ATTACHMENT_TITLE_LIMIT


def test_item_02_a_block_without_any_discriminator_is_still_short():
    """口径锁：没有任何判别词的块仍按长度收尾，不因为本条改动变成长文本。"""
    from fusion.macro import official_api

    title = official_api._attachment_title('<div class="titp20"> ' + "统计表说明" * 40 + " </div>")

    assert title == ("统计表说明" * 40)[: official_api.ATTACHMENT_TITLE_LIMIT]


# ---------------------------------------------------------------------------
# 条目 3：没有标题的附件不许被「只留增量表」筛掉
# ---------------------------------------------------------------------------

def test_item_03_an_attachment_outside_every_title_block_is_kept():
    """页级下载（在任何 ``titp20`` 区块之前）认不出增量 / 存量：按「不动」保留。

    修前它落成空串，被「只留增量表」静默丢掉——与本函数「认不出时一个字都不动」相反。
    """
    from fusion.macro import official_api

    matches = [("/x/page.xlsx", "整本下载"), ("/x/flow.xlsx", "xls"), ("/x/stock.xlsx", "xls")]
    titles = {
        "/x/flow.xlsx": "社会融资规模增量统计表",
        "/x/stock.xlsx": "社会融资规模存量统计表",
    }

    kept = official_api._flow_attachments(matches, titles)

    assert [href for href, _ in kept] == ["/x/page.xlsx", "/x/flow.xlsx"], "无标题的那份不许丢；存量表仍要筛掉"


def test_item_03_an_attachment_whose_title_block_sits_after_it_is_kept():
    """标题块排在附件之后：附件认不出标题，同样按「不动」保留，不静默丢。"""
    from fusion.macro import official_api

    topic = (
        '<a href="/x/20260109.xlsx">整本下载</a>'
        '<div class="titp20"> 社会融资规模增量统计表 </div>'
        '<a href="/x/20260101.xlsx">xls</a>'
        '<div class="titp20"> 社会融资规模存量统计表 </div>'
        '<a href="/x/20260102.xlsx">xls</a>'
    )

    titles = official_api._attachment_titles(topic)

    assert "/x/20260109.xlsx" not in titles, "这一份不在任何标题块里"
    picked = official_api.pick_social_financing_attachment(topic, year=2026)
    # 同年多份取页面靠后的一份：无标题的页级下载排在第一位，所以取到的仍是增量表。
    assert picked == "/x/20260101.xlsx"


def test_item_03_the_old_layout_without_any_title_block_is_unchanged():
    """口径锁：整页没有标题块时（老版式）一个字都不动，不因为本条改动被筛。"""
    from fusion.macro import official_api

    matches = [("/x/a.xls", "2025年社会融资规模增量统计表"), ("/x/b.xls", "2025年存量表")]

    assert official_api._flow_attachments(matches, {}) == matches


# ---------------------------------------------------------------------------
# 条目 4：期数按数据集逐个别判（口径在 D3-FIX22 条目 3 改过一次，见下面两条）
# ---------------------------------------------------------------------------

def _stored_row(periods: Dict[str, Any], series: List[Dict[str, Any]]) -> Dict[str, Any]:
    """一份快照行：raw 里同时带上一轮存下的期表与这一轮的序列。"""
    return {
        "data_date": "",
        "dataset_periods": periods,
        "series": series,
        "datasets": [],
    }


def test_item_04_a_dataset_without_rows_this_round_borrows_the_stored_period():
    """这一轮一条行都没有的数据集，期数回落到快照里存的那份（D3-FIX22 条目 3 改的口径）。

    本用例在 D3-FIX20 里钉的是相反的行为（「没采到 → None」）。两者区别在「没采到」与
    「这一轮压根没有它的行」：部分回填/重放时只有少数数据集有行，其余几格的 ``None``
    不是结论；照旧报 ``None`` 会把一份还在的快照说成四个数据集全空。
    **有行**的数据集仍不许借旧期，见下面那条 ``..._keeps_its_own_none``。
    """
    from fusion.macro import snapshot

    row = _stored_row({"pmi": "2026-10", "gdp": "2026Q3"}, [_row("trade", "202609")])

    periods = snapshot.dataset_periods(row)

    assert periods["trade"] == "2026-09"
    assert periods["gdp"] == "2026Q3", f"没有行的那一格回落到存的那份，实际：{periods['gdp']!r}"
    assert periods["pmi"] == "2026-10"


def test_item_04_a_dataset_with_rows_keeps_its_own_none():
    """有行的那一格不许借旧期：现算出的 ``None`` 就是结论（D3-FIX20 条目 4 的原意）。"""
    from fusion.macro import snapshot

    blank = _row("gdp", "2026Q3")
    blank["period_code"] = ""

    periods = snapshot.dataset_periods(_stored_row({"gdp": "2025Q3"}, [_row("trade", "202609"), blank]))

    assert periods["gdp"] is None, periods
    assert periods["trade"] == "2026-09", periods


def test_item_04_the_computed_period_wins_over_a_stale_stored_one():
    """口径锁：两者都在时以序列为准——旧快照存的那份不许盖住这一轮的现算值。"""
    from fusion.macro import snapshot

    row = _stored_row({"pmi": "2025-01"}, [_row("pmi", "202610")])

    assert snapshot.dataset_periods(row)["pmi"] == "2026-10"


def test_item_04_a_snapshot_without_series_still_reads_the_stored_table():
    """口径锁：整份快照没有序列时（老快照）仍按存的那份，不凭空造期数。"""
    from fusion.macro import snapshot

    row = _stored_row({"pmi": "2026-10", "trade": "2025-05"}, [])

    assert snapshot.dataset_periods(row) == {
        "pmi": "2026-10",
        "cpi_ppi": None,
        "social_financing_m2": None,
        "gdp": None,
        "trade": "2025-05",
    }


def test_item_04_the_dataset_rows_borrow_the_stored_period_for_a_dataset_without_rows():
    """同一条口径在直连清单的每一行上也成立：这一轮没行的数据集显示存的那份期数。

    有行的那一行仍按现算（这里是 trade 的 2026-09），不拿存的那份顶掉。
    """
    from fusion.macro import snapshot

    row = _stored_row({"pmi": "2026-10", "gdp": "2026Q3"}, [_row("trade", "202609")])

    view = snapshot.stat_view(row, include_series=False)

    rows = {item["key"]: item for item in view["datasets"]}
    assert rows["gdp"]["period"] == "2026Q3", f"没有行的那一行回落到存的那份，实际：{rows['gdp']['period']!r}"
    assert rows["trade"]["period"] == "2026-09"


# ---------------------------------------------------------------------------
# 条目 5：数据集要求与这一级口径是两件事（口径裁决见定性表 §条目 5）
# ---------------------------------------------------------------------------

def _leg(source: str, rows: List[Dict[str, Any]] = (), errors: List[Dict[str, Any]] = ()) -> Dict[str, Any]:
    return {"source": source, "live": True, "series": list(rows), "errors": list(errors), "missing": []}


def _statistics_rows_without(*missing: str) -> List[Dict[str, Any]]:
    """统计局的全覆盖行：除 ``missing`` 里点名的序列，其余每条都有一条。"""
    from fusion.macro import nbs_api

    return [
        _row(spec["dataset"], "202610", key=spec["key"])
        for spec in nbs_api.NBS_SERIES
        if spec["key"] not in missing
    ]


def test_item_05_the_dataset_requirement_still_counts_the_series_no_source_has():
    """``social_financing_m2`` 要求 3 条：统计局登记的缺口那一条仍是这个数据集要的。

    把社融从要求条数里剔掉（「统计局口径下声明的条数，排除 UNAVAILABLE」）会让统计局
    那两条序列直接把数据集判成「满了」，a-stock-data 再也不会被请求——社融凭空消失，
    而回执写着五个数据集都齐。定性表 §条目 5 有这条的实测读数。
    """
    from fusion.macro import nbs_api
    from fusion.macro import scheduler as macro_scheduler

    assert "social_financing" in {item["series"] for item in nbs_api.UNAVAILABLE}
    assert macro_scheduler._dataset_min_rows()["social_financing_m2"] == 3
    # 这一级真能产出的是 2 条：两个读数分开表达，互不顶替。
    assert macro_scheduler._declared_dataset_series(nbs_api)["social_financing_m2"] == (
        "m2_yoy",
        "sales_area_yoy",
    )


def test_item_05_a_leg_that_supplies_everything_it_can_still_leaves_the_dataset_short():
    """统计局把能供的两条都供上，社融这一格仍然缺：下一级必须被请求，社融要真的进结果。"""
    from fusion.macro import scheduler as macro_scheduler

    asked: List[str] = []

    def _akshare() -> Dict[str, Any]:
        asked.append("akshare")
        return _leg("akshare", rows=[_row("social_financing_m2", "202610", key="social_financing")])

    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: _leg("nbs", rows=_statistics_rows_without("social_financing")),
        ak_fetcher=_akshare,
        astock_fetcher=lambda: pytest.fail("社融已被二级补齐，三级不该再打"),
        live_fallback=False,
    )

    assert asked == ["akshare"]
    assert "social_financing" in {row["series_code"] for row in chain["series"]}
    assert chain["source"] == "nbs+akshare"


def test_item_05_the_requirement_count_and_the_gap_note_read_one_source():
    """要求条数与缺口原因的分母同源：改造其一，另一处跟着变，不许各算一份。"""
    from fusion.macro import scheduler as macro_scheduler

    note = macro_scheduler._dataset_reason(
        "social_financing_m2",
        [],
        declared=("social_financing_m2",),
        caliber=("m2_yoy", "sales_area_yoy"),
        produced=True,
    )

    total = macro_scheduler._dataset_min_rows()["social_financing_m2"]
    assert f"2/{total}" in note, f"分母要与要求条数同一个来源，实际：{note!r}"
    assert "social_financing" in note


# ---------------------------------------------------------------------------
# 条目 7：回执的供数条数按实际采纳记，与 providers / sources 同一把尺子
# ---------------------------------------------------------------------------

def test_item_07_a_leg_whose_rows_are_all_duplicates_supplies_nothing_in_the_receipt():
    """所有期都已存在：这一级的条数是 0，来源标签里也没有它——两边不许各说各的。

    修前 ``series`` 按 ``len(produced)`` 记：回执写着「a-stock-data 2 条」，
    ``providers`` / ``sources`` 里却没有 a-stock-data，同一份回执自相矛盾。
    """
    from fusion.macro import scheduler as macro_scheduler

    #: 统计局这三条只覆盖 2 条不同序列（m2_yoy 两期 + social_financing 一期）：
    #: 要求 3 条，仍差一条，数据集会落到下一级。
    nbs_rows = [
        _row("social_financing_m2", "202609", key="m2_yoy"),
        _row("social_financing_m2", "202610", key="m2_yoy"),
        _row("social_financing_m2", "202610", key="social_financing"),
    ]
    duplicate = [
        _row("social_financing_m2", "202609", key="m2_yoy"),
        _row("social_financing_m2", "202610", key="social_financing"),
    ]

    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: _leg("nbs", rows=nbs_rows),
        astock_fetcher=lambda: _leg("astock", rows=duplicate),
        ak_fetcher=lambda: _leg("akshare"),
        live_fallback=False,
    )

    astock = [item for item in chain["attempts"] if item["provider"] == "astock"]
    assert astock and all(item["series"] == 0 for item in astock), astock
    assert "astock" not in chain["provider"] and "astock" not in chain["source"]
    assert "a-stock-data 0 条" in chain["message"], chain["message"]


def test_item_07_a_leg_that_fills_a_gap_is_counted_and_named():
    """口径锁：真补上缺口的这一级，条数与来源标签一起出现，条数等于采纳的行数。"""
    from fusion.macro import scheduler as macro_scheduler

    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: _leg("nbs", rows=_statistics_rows_without("social_financing")),
        astock_fetcher=lambda: _leg(
            "astock", rows=[_row("social_financing_m2", "202610", key="social_financing")]
        ),
        ak_fetcher=lambda: _leg("akshare"),
        live_fallback=False,
    )

    astock = [item for item in chain["attempts"] if item["provider"] == "astock"]
    social = [item for item in astock if item["dataset"] == "social_financing_m2"]
    assert social and social[0]["series"] == 1
    assert "astock" in chain["provider"] and "astock" in chain["source"]
    assert "a-stock-data 1 条" in chain["message"], chain["message"]


def test_item_07_the_reason_still_says_whether_the_leg_returned_rows():
    """口径锁：``produced`` 的用法不变——回执条数按采纳记，原因仍按「这一级有没有交回行」判。

    两者答的不是同一个问题：交回了行但全是库里已有的期，原因是「本级缺哪几条口径」，
    不是「返回空表」。
    """
    from fusion.macro import scheduler as macro_scheduler

    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: _leg("nbs", rows=_statistics_rows_without("social_financing")),
        astock_fetcher=lambda: _leg(
            "astock", rows=[_row("social_financing_m2", "202610", key="social_financing")]
        ),
        ak_fetcher=lambda: _leg("akshare"),
        live_fallback=False,
    )

    social = [
        item
        for item in chain["attempts"]
        if item["provider"] == "astock" and item["dataset"] == "social_financing_m2"
    ]
    assert social and "返回空表" not in social[0]["reason"]
    assert "m2_yoy" in social[0]["reason"]


# ---------------------------------------------------------------------------
# 条目 6：顶层给了空串就是「这一轮解析不出」，不回头吃 raw 里的嵌套旧值
# ---------------------------------------------------------------------------

def _data_date_column(engine: Any, day: str) -> Any:
    """直接读库里的 ``data_date`` 列：``None`` 与空串在库里是两件事。"""
    from sqlalchemy import text

    from fusion.macro import snapshot

    with engine.begin() as conn:
        return conn.execute(
            text(f"SELECT data_date FROM {snapshot.TABLE} WHERE snapshot_date = :day"),
            {"day": day},
        ).scalar()


def test_item_06_an_empty_top_level_period_never_eats_the_nested_old_one(macro_engine):
    """顶层空串 + raw 里带同一天早先那份的期数：落库记 NULL，不拿嵌套旧值顶上。

    修前 ``stated`` 置真之后仍继续看 ``nested``，嵌套有值就返回它：等于拿旧期冒充
    本轮的解析结果，与函数自己的 docstring（「给了空串……落库记 NULL」）相反。
    """
    from fusion.macro import snapshot

    day = "2026-05-06"
    snapshot.save({"snapshot_date": day, "data_date": "2026-05"}, engine=macro_engine)
    assert _data_date_column(macro_engine, day) == "2026-05"

    snapshot.save(
        {"snapshot_date": day, "data_date": "", "raw": {"data_date": "2026-05"}},
        engine=macro_engine,
    )

    assert _data_date_column(macro_engine, day) is None, "顶层空串＝这一轮解析不出，不许回头吃旧期"


def test_item_06_the_nested_value_is_still_used_when_the_top_level_says_nothing(macro_engine):
    """口径锁：顶层没给这个键（``None``）时，raw 里的同名项仍是合法来源。"""
    from fusion.macro import snapshot

    day = "2026-05-07"
    snapshot.save(
        {"snapshot_date": day, "raw": {"data_date": "2026-05"}}, engine=macro_engine
    )

    assert _data_date_column(macro_engine, day) == "2026-05"


def test_item_06_a_partial_write_without_the_key_still_keeps_the_stored_value(macro_engine):
    """口径锁：两处都没表态（局部合并）仍保留库里原值，本条的改法不碰这一支。"""
    from fusion.macro import snapshot

    day = "2026-05-08"
    snapshot.save({"snapshot_date": day, "data_date": "2026-05"}, engine=macro_engine)
    snapshot.save({"snapshot_date": day, "source": "akshare"}, engine=macro_engine)

    assert _data_date_column(macro_engine, day) == "2026-05"


# ---------------------------------------------------------------------------
# 条目 8：期码按形态归一后再比，混形态时不许按字符串序挑最新期
# ---------------------------------------------------------------------------

def test_item_08_a_future_quarter_never_outranks_the_latest_month():
    """``gdp`` 同时有季度码与月码：最新期要按时点比，不按字符串序。

    修前 ``code > latest[key]`` 是纯字符串序：同年里 ``'Q' > '1'``，还没发布的 ``2026Q4``
    盖住 ``202611``，页头与直连清单于是显示一个还没到的季度，而十一月的月码已经入库。
    """
    from fusion.macro import nbs_api

    rows = [
        _row("gdp", "202611", key="gdp_monthly_like"),
        _row("gdp", "2026Q4", key="gdp_yoy"),
    ]

    periods = nbs_api.dataset_periods(rows)

    assert periods["gdp"] == "2026-11", f"实际：{periods['gdp']!r}"


@pytest.mark.parametrize(
    "codes,expected",
    [
        (["2025Q4", "2026Q1"], "2026Q1"),  # 季度之间：后一个季度更晚
        (["2026Q1", "2025Q4"], "2026Q1"),  # 页面顺序不影响
        (["202609", "202610"], "2026-10"),  # 月码之间：后一个月更晚
        (["2026Q3", "202609"], "2026-09"),  # 混形态：9 月晚于三季度末
        (["2026Q4", "202609"], "2026Q4"),  # 混形态：四季度晚于 9 月
    ],
)
def test_item_08_periods_are_compared_as_points_in_time(codes, expected):
    from fusion.macro import nbs_api

    rows = [_row("gdp", code, key=f"gdp_{index}") for index, code in enumerate(codes)]

    assert nbs_api.dataset_periods(rows)["gdp"] == expected


def test_item_08_a_year_code_counts_as_the_end_of_the_year():
    """年份码（``2026``）按年末算：它对这一年里任何一期都是更晚的时点，不排到年头。"""
    from fusion.macro import collect, nbs_api

    assert collect.period_order("2026") == (2026 * 12 + 11, "2026")
    assert collect.period_order("2026Q4") < collect.period_order("2026")
    rows = [_row("gdp", "2026", key="gdp_year"), _row("gdp", "202611", key="gdp_month")]
    assert nbs_api.dataset_periods(rows)["gdp"] == "2026"


def test_item_08_the_label_of_the_chosen_period_is_unchanged():
    """口径锁：挑出来的期码怎么显示是另一件事——季度码仍原样显示，月码仍是 ``YYYY-MM``。"""
    from fusion.macro import nbs_api

    quarter = nbs_api.dataset_periods([_row("gdp", "2026Q3", key="a"), _row("gdp", "202606", key="b")])
    month = nbs_api.dataset_periods([_row("gdp", "202609", key="a")])

    assert quarter["gdp"] == "2026Q3"
    assert month["gdp"] == "2026-09"
