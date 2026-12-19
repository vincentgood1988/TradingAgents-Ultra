"""B8-FIX8：第九轮复盘意见的回归用例。

每条用例对应一条意见：退回修前实现必须变红，修好之后才绿。
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Sequence

import pytest
from conftest import temporary_mysql_database
from macro_data import series_row


@pytest.fixture
def macro_db():
    """每条用例一个空的真 MySQL 库：宏观快照自己建表，用完删库。"""
    with temporary_mysql_database("macro-b8fix8", install_schema=False) as engine:
        yield engine

# ---------------------------------------------------------------------------
# 条目 1：``±inf`` 与 NaN 一样不算数，不许进快照
# ---------------------------------------------------------------------------

def _qt_row(prev_close: Any = "1452.00", turnover: Any = "0.34", ratio: Any = "0.65") -> List[Any]:
    """按实测位次拼一份 ``qt`` 报价数组（4 昨收 / 38 换手率 / 49 量比）。"""
    row: List[Any] = [""] * 60
    row[0] = "1"
    row[1] = "贵州茅台"
    row[2] = "600519"
    row[3] = "1453.00"
    row[4] = prev_close
    row[38] = turnover
    row[49] = ratio
    return row


def _minute_payload(
    last_row: str = "1500 1453.00 42848 6199528289",
    *,
    prev_close: Any = "1452.00",
    turnover: Any = "0.34",
    ratio: Any = "0.65",
) -> Dict[str, Any]:
    return {
        "code": 0,
        "msg": "",
        "data": {
            "sh600519": {
                "data": {"data": ["0930 1450.00 1561 226345000.00", last_row], "date": "20261106"},
                "qt": {"sh600519": _qt_row(prev_close, turnover, ratio)},
            }
        },
    }


def test_item_01_non_finite_quote_fields_are_not_numbers():
    """``1e999`` 读出来是 ``inf``：旧实现只挡 NaN，会把它当有效读数放行。"""
    from fusion.monitor import quotes

    assert quotes._number("inf") is None
    assert quotes._number("-inf") is None
    assert quotes._number("1e999") is None
    assert quotes._number("nan") is None
    assert quotes._number("1453.00") == 1453.0


def test_item_01_infinite_price_leaves_no_snapshot_instead_of_inf():
    """价格是 ``inf`` 时这一行不能当读数：旧实现会给出 ``price=inf`` 的行情。"""
    from fusion.monitor import quotes

    assert quotes.parse_minute(_minute_payload("1500 1e999 42848 6199528289"), "sh600519") is None


@pytest.mark.parametrize(
    "last_row,prev_close",
    [
        ("1500 1453.00 42848 1e999", "1452.00"),  # 成交额 inf → 均价 inf
        ("1500 1453.00 1e999 6199528289", "1452.00"),  # 成交量 inf → 均价 0
        ("1500 1453.00 42848 6199528289", "1e999"),  # 昨收 inf → 涨跌幅 -100
    ],
)
def test_item_01_snapshot_never_holds_a_non_finite_number(last_row, prev_close):
    """快照里任何一个值是 ``inf`` 都会顺着判定层放大：一个都不许留。"""
    from fusion.monitor import quotes

    quote = quotes.parse_minute(_minute_payload(last_row, prev_close=prev_close), "sh600519")

    assert quote is not None
    for key, value in quote.items():
        if isinstance(value, float):
            assert math.isfinite(value), f"{key} 是 {value}"


def test_item_01_tick_records_drop_non_finite_fields():
    """逐笔记录同一把尺子：价 / 量 / 额 读成 ``inf`` 时按缺值处理。"""
    from fusion.monitor import quotes

    body = "0=[0,\"0/09:30/1e999/0.00/1e999/1e999/B\"];"
    records = quotes.parse_ticks(body)

    assert records is not None and len(records) == 1
    assert records[0]["price"] is None
    assert records[0]["volume"] is None
    assert records[0]["amount"] is None


# ---------------------------------------------------------------------------
# 条目 2：社融表的金额列按列序取，整表错位要报错而不是把相邻列写成社融
# ---------------------------------------------------------------------------

def _pbc_frame(rows: Sequence[Sequence[Any]] | None = None) -> List[List[Any]]:
    from fusion.macro.official_api import PBC_COLUMNS

    if rows is not None:
        return [list(row) for row in rows]
    head = ["月份"] + [""] * (len(PBC_COLUMNS) - 1)
    full = ["2026.09", 31300] + [0] * (len(PBC_COLUMNS) - 2)
    return [head, full]


def test_item_02_amount_column_is_located_by_the_declared_column_order():
    """金额取 ``PBC_COLUMNS`` 里 ``afre_total`` 的位次，不写字面 ``row[1]``。"""
    from fusion.macro.official_api import PBC_AMOUNT_INDEX, PBC_COLUMNS, PBC_MONTH_INDEX

    assert PBC_COLUMNS[PBC_AMOUNT_INDEX] == "afre_total"
    assert PBC_COLUMNS[PBC_MONTH_INDEX] == "month"


def test_item_02_leading_extra_column_is_a_structural_error_not_data():
    """整表多一列后列数照样够、月份照样读得出：旧实现把相邻列当金额静默落库。"""
    from fusion.macro.official_api import PBC_COLUMNS, parse_social_financing

    shifted_head = ["序号", "月份"] + [""] * (len(PBC_COLUMNS) - 1)
    shifted_row = ["1", "2026.09", "社会融资规模增量", 31300] + [0] * (len(PBC_COLUMNS) - 3)

    with pytest.raises(ValueError) as caught:
        parse_social_financing([shifted_head, shifted_row])

    assert "列位错位" in str(caught.value)


def test_item_02_month_header_gives_the_amount_its_column():
    """月列表头仍认出、金额按同一份列序取：正常版式照旧解析。"""
    from fusion.macro.official_api import parse_social_financing

    assert parse_social_financing(_pbc_frame()) == [
        {"period_code": "202609", "value": 31300.0}
    ]


def test_item_02_numeric_neighbour_column_is_not_taken_for_the_amount():
    """月份后面插一列序号：列数够、月份读得出，旧实现把序号当社融落库且不报错。"""
    from fusion.macro.official_api import PBC_COLUMNS, parse_social_financing

    head = ["月份", "序号", "社会融资规模增量"] + [""] * (len(PBC_COLUMNS) - 3)
    data = ["2026.09", 1, 31300] + [0] * (len(PBC_COLUMNS) - 3)

    with pytest.raises(ValueError) as caught:
        parse_social_financing([head, data])

    assert "列位错位" in str(caught.value)


# ---------------------------------------------------------------------------
# 条目 6：整轮取空时逐序列原因要累加，不许被下一级覆盖
# ---------------------------------------------------------------------------

def _macro_leg(source: str, *, rows: Sequence[Mapping[str, Any]] = (), errors: Sequence[Mapping[str, Any]] = ()) -> Dict[str, Any]:
    return {
        "source": source,
        "series": [dict(row) for row in rows],
        "errors": [dict(item) for item in errors],
        "missing": [],
    }


def test_item_06_every_legs_series_errors_are_kept_per_provider():
    """akshare 挂三条、统计局挂一条：只留统计局那一条就是丢证据。"""
    from fusion.macro import scheduler as macro_scheduler

    ak_errors = [
        {"series": "cpi_yoy", "error": "RateLimited"},
        {"series": "ppi_yoy", "error": "RateLimited"},
        {"series": "pmi", "error": "RateLimited"},
    ]
    nbs_errors = [{"series": "social_financing", "error": "Timeout"}]

    chain = macro_scheduler.collect_chain(
        ak_fetcher=lambda: _macro_leg("akshare", errors=ak_errors),
        nbs_fetcher=lambda: _macro_leg("nbs", errors=nbs_errors),
        live_fallback=False,
    )

    assert chain["series"] == []
    assert [(item["provider"], item["series"]) for item in chain["errors_by_provider"]["akshare"]] == [
        ("akshare", "cpi_yoy"),
        ("akshare", "ppi_yoy"),
        ("akshare", "pmi"),
    ]
    assert [(item["provider"], item["series"]) for item in chain["errors_by_provider"]["nbs"]] == [
        ("nbs", "social_financing")
    ]


def test_item_06_empty_receipt_carries_the_per_provider_detail(macro_db):
    """整轮取空的回执要带逐级明细：顶层计数口径不变，明细按 provider 分开给。"""
    from fusion.macro import scheduler as macro_scheduler

    ak_errors = [{"series": "cpi_yoy", "error": "RateLimited"}, {"series": "pmi", "error": "RateLimited"}]

    result = macro_scheduler.run_daily(
        live=True,
        ak_fetcher=lambda: _macro_leg("akshare", errors=ak_errors),
        nbs_fetcher=lambda: _macro_leg("nbs", errors=[{"series": "social_financing", "error": "Timeout"}]),
        engine=macro_db,
    )

    assert result["status"] == "empty"
    # 顶层计数是整轮的序列级失败条数（2 + 1），逐级明细另走 errors_by_provider。
    assert result["errors"] == 3
    assert [item["series"] for item in result["errors_by_provider"]["akshare"]] == ["cpi_yoy", "pmi"]
    assert [item["series"] for item in result["errors_by_provider"]["nbs"]] == ["social_financing"]
    # 逐级条数照旧按 provider 的分组报：按数据集记之后同一级有多条，取该级第一条即可。
    by_provider: Dict[str, int] = {}
    for item in result["attempts"]:
        by_provider.setdefault(item["provider"], item["errors"])
    assert by_provider["nbs"] == 1 and by_provider["akshare"] == 2


# ---------------------------------------------------------------------------
# 条目 5：缺口补齐按序列问、按序列记谁供的数；没注入的降级级不许回落到真实取数
# ---------------------------------------------------------------------------

#: 宏观序列行的公共夹具：与其它批次的用例共用同一份行形状。
_series_row = series_row


def _official_partial(missing: Sequence[str], rows: Sequence[Mapping[str, Any]]) -> Any:
    def _fetch() -> Dict[str, Any]:
        return {
            "source": "macro_official",
            "series": [dict(row) for row in rows],
            "errors": [{"series": key} for key in missing],
            "missing_series": list(missing),
            "degraded": True,
        }

    return _fetch


@pytest.mark.parametrize(
    "missing,rows",
    [
        (["social_financing"], ["pmi"]),
        (["pmi", "social_financing"], ["cpi_yoy"]),
    ],
)
def test_item_05_injected_primary_never_reaches_the_real_fallback_fetchers(macro_db, monkeypatch, missing, rows):
    """只注入主源时，降级段那两级一律不许打到真实的 akshare / 统计局取数。"""
    from fusion.macro import akshare_api, nbs_api, scheduler as macro_scheduler

    monkeypatch.setattr(
        akshare_api, "fetch_all", lambda **_kwargs: pytest.fail("离线复现不许打 akshare")
    )
    monkeypatch.setattr(nbs_api, "fetch_all", lambda **_kwargs: pytest.fail("离线复现不许打统计局"))

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official_partial(missing, [_series_row(key) for key in rows]),
        engine=macro_db,
    )

    assert result["status"] == "success"
    assert result["degraded"] is True
    reasons = [
        (item["provider"], item["reason"])
        for item in result["attempts"]
        if item["provider"] != "macro_official"
    ]
    assert reasons
    allowed = {
        macro_scheduler.FALLBACK_OFFLINE_REASON,  # 这一级没注入、按离线复现跳过
        macro_scheduler.FALLBACK_NO_SERIES_REASON,  # 这一级没有缺口那条口径
    }
    assert {reason for _, reason in reasons} <= allowed
    # 至少有一级是「按离线复现跳过」：该打的那几级一条都没打，不是打了没成。
    assert any(reason == macro_scheduler.FALLBACK_OFFLINE_REASON for _, reason in reasons)


def test_item_05_a_leg_without_the_gap_series_does_not_stop_the_next_leg(macro_db):
    """akshare 只供了别的序列：旧实现拿到「有行」的结果就停，缺口永远补不上。"""
    from fusion.macro import snapshot as macro_snapshot, scheduler as macro_scheduler

    engine = macro_db
    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official_partial(["pmi", "social_financing"], [_series_row("cpi_yoy")]),
        # 一级只供 PMI、三级只供别的口径：社融这条缺口只有二级 a-stock-data 有。
        nbs_fetcher=lambda: _macro_leg("nbs", rows=[_series_row("pmi", "pmi", 50.1)]),
        astock_fetcher=lambda: _macro_leg(
            "astock", rows=[_series_row("social_financing", "social_financing_m2", 3.1)]
        ),
        ak_fetcher=lambda: _macro_leg("akshare", rows=[_series_row("cpi_mom", "cpi_ppi")]),
        engine=engine,
    )

    assert result["status"] == "success"
    assert result["source_used"] == "macro_official+nbs+astock"
    snapshot = macro_snapshot.load_latest(engine=engine)
    rows = {row["series_code"]: row["value"] for row in snapshot["series"]}
    assert rows["pmi"] == 50.1 and rows["social_financing"] == 3.1
    assert "已用降级源补 2 条" in result["message"]


def test_item_05_fill_records_the_provider_that_actually_supplied_the_rows():
    """供数的级按实际写的记：akshare 空、统计局给数时不许记成 akshare。"""
    from fusion.macro import scheduler as macro_scheduler

    filled = macro_scheduler._fill_missing_series(
        ["pmi"],
        ak_fetcher=lambda: _macro_leg("akshare"),
        nbs_fetcher=lambda: _macro_leg("nbs", rows=[_series_row("pmi", "pmi", 49.5)]),
    )

    assert filled["provider"] == "nbs"
    assert filled["providers"] == ["nbs"]
    assert [row["series_code"] for row in filled["rows"]] == ["pmi"]


# ---------------------------------------------------------------------------
# 条目 3：缺口里只有官方口径才有的序列，不许报成「降级链也没补到」
# ---------------------------------------------------------------------------

def test_item_03_gap_only_the_official_source_has_is_reported_as_no_fallback_series():
    """lpr_1y / bond_yield_10y 两家降级源都没有口径：旧实现永远说「降级链也没有补到」。"""
    from fusion.macro import scheduler as macro_scheduler

    filled = macro_scheduler._fill_missing_series(
        ["lpr_1y", "bond_yield_10y"],
        ak_fetcher=lambda: pytest.fail("没有口径的序列不该打 akshare"),
        nbs_fetcher=lambda: pytest.fail("没有口径的序列不该打统计局"),
    )

    assert filled["rows"] == []
    assert filled["unfillable"] == ["lpr_1y", "bond_yield_10y"]
    assert filled["unfilled"] == []
    # 三级都登记了，谁都没有 lpr_1y / bond_yield_10y 的口径：每条都报「没有口径」。
    assert [item["reason"] for item in filled["attempts"]] == [
        macro_scheduler.FALLBACK_NO_SERIES_REASON
    ] * len(macro_scheduler.DATASET_CHAIN)


def test_item_03_receipt_says_no_fallback_caliber_instead_of_not_filled(macro_db):
    """回执措辞按缺口分口径：没有降级口径的序列要写成「没有口径」。"""
    from fusion.macro import scheduler as macro_scheduler

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official_partial(["lpr_1y", "bond_yield_10y"], [_series_row("pmi", "pmi")]),
        ak_fetcher=lambda: pytest.fail("没有口径的序列不该打 akshare"),
        nbs_fetcher=lambda: pytest.fail("没有口径的序列不该打统计局"),
        engine=macro_db,
    )

    assert result["status"] == "success"
    assert result["degraded"] is True
    assert "降级链没有 lpr_1y、bond_yield_10y 的口径" in result["message"]
    assert "降级链也没有补到" not in result["message"]


def test_item_03_mixed_gap_names_both_the_filled_and_the_unreachable_series(macro_db):
    """一半能补、一半没口径时，两件事分行写清楚，别只报「没补到」。"""
    from fusion.macro import scheduler as macro_scheduler

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official_partial(
            ["social_financing", "bond_yield_10y"], [_series_row("pmi", "pmi")]
        ),
        ak_fetcher=lambda: _macro_leg(
            "akshare", rows=[_series_row("social_financing", "social_financing_m2", 3.1)]
        ),
        nbs_fetcher=lambda: pytest.fail("缺口已被 akshare 补齐，不该再打统计局"),
        engine=macro_db,
    )

    assert result["source_used"] == "macro_official+akshare"
    assert "已用降级源补 1 条" in result["message"]
    assert "降级链没有 bond_yield_10y 的口径" in result["message"]


# ---------------------------------------------------------------------------
# 条目 4：缺口没补上时不许把运行态写成「降级在跑」
# ---------------------------------------------------------------------------

def test_item_04_unfilled_gap_records_a_partial_primary_not_a_running_fallback(macro_db):
    """降级链一条也没补上：运行态里的 provider 仍是主源，fallback_in_use 不许为真。"""
    from fusion.adapters import module_state
    from fusion.macro import scheduler as macro_scheduler

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official_partial(
            ["social_financing", "pmi"],
            [_series_row("cpi_yoy", "cpi_ppi")],
        ),
        ak_fetcher=lambda: _macro_leg("akshare"),
        nbs_fetcher=lambda: _macro_leg("nbs"),
        engine=macro_db,
    )

    assert result["status"] == "success"
    assert result["degraded"] is True
    state = module_state("macro")
    assert state["primary_ok"] is False, "缺口没补上，主源这一级不算全绿"
    assert state["fallback_in_use"] is False, "没有任何降级源在供数"
    assert state["last_provider"] == "macro_official"
    assert state["last_source"] == "macro_official"


def test_item_04_filled_gap_still_records_the_degraded_leg(macro_db):
    """口径锁：降级源真的补上了数时，运行态照旧记降级在跑。"""
    from fusion.adapters import module_state
    from fusion.macro import scheduler as macro_scheduler

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official_partial(["pmi"], [_series_row("cpi_yoy", "cpi_ppi")]),
        # 一级（统计局）这一轮这条腿取空，缺口在三级 akshare 补上。
        nbs_fetcher=lambda: _macro_leg("nbs"),
        ak_fetcher=lambda: _macro_leg("akshare", rows=[_series_row("pmi", "pmi", 50.1)]),
        engine=macro_db,
    )

    assert result["source_used"] == "macro_official+akshare"
    state = module_state("macro")
    assert state["primary_ok"] is False and state["fallback_in_use"] is True
    assert state["last_provider"] == "akshare"


# ---------------------------------------------------------------------------
# 条目 7：降级成功的 message 不带主源那一条的原因（口径锁）
# ---------------------------------------------------------------------------

def test_item_07_degraded_message_does_not_repeat_the_primary_legs_reason(macro_db):
    """``chain["message"]`` 只由降级段两级自己的尝试记录拼出，不含主源那一条。

    主源失败原因在 ``attempts`` 里按 provider 各留一行，message 再抄一遍只是重复；
    这条用例钉住「message 走 collect_chain 自己的 attempts」这个事实。
    """
    from fusion.macro import scheduler as macro_scheduler

    def _official() -> Dict[str, Any]:
        raise RuntimeError("官方口径 502")

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official,
        ak_fetcher=lambda: _macro_leg("akshare", rows=[_series_row("pmi", "pmi", 50.1)]),
        nbs_fetcher=lambda: _macro_leg("nbs"),
        engine=macro_db,
    )

    assert result["status"] == "success"
    assert "macro_official" not in result["message"]
    assert "官方口径 502" not in result["message"]
    assert "akshare 1 条" in result["message"]
    # 原因没有丢：它在 attempts 的第一行，按 provider 分开记。
    assert result["attempts"][0]["provider"] == "macro_official"
    assert result["attempts"][0]["reason"] == "官方口径 502"

    chain = macro_scheduler.collect_chain(
        ak_fetcher=lambda: _macro_leg("akshare", rows=[_series_row("pmi", "pmi", 50.1)]),
        nbs_fetcher=lambda: _macro_leg("nbs"),
        live_fallback=False,
    )
    providers = [item["provider"] for item in chain["attempts"]]
    # 级序按十位链：统计局 → akshare → a-stock-data；akshare 供了 pmi，astock 少问一条。
    assert providers == [
        *(["nbs"] * len(macro_scheduler.DATASET_ORDER)),
        *(["akshare"] * len(macro_scheduler.DATASET_ORDER)),
        *(["astock"] * len(macro_scheduler.DATASET_ORDER)),
    ]
    assert "macro_official" not in chain["message"]
