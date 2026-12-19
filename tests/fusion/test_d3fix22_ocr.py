"""D3-FIX22：r35 判红的六条逐条落地。

约定与 D3-FIX18/19/20/21 同：用例名一律 ``test_item_<编号>_`` 开头，定性表
（``docs/D3-FIX22-定性表.md``）逐条引用这些名字，并贴上退回修前代码跑出的读数。
"""

from __future__ import annotations

import inspect
import logging
from typing import Any, Dict, List

import pytest

from macro_data import series_row


def _row(dataset: str, period: str, key: str = "", value: Any = 1.0) -> Dict[str, Any]:
    """宏观序列行：行形状与字段一律取自公共夹具 ``macro_data.series_row``。"""
    return series_row(key or f"{dataset}_series", dataset, value, period=period)


# ---------------------------------------------------------------------------
# 条目 1：``period_format`` 是死参数——删掉它，让文档与实现一致
# ---------------------------------------------------------------------------

def test_item_01_the_period_parser_has_no_declaration_knob():
    """期间码解析只剩一个入参：那个「声明格式」从来没参与分支，留着只会让调用方以为能改。

    修前 ``period_code_of(raw, period_format)`` 的实现一次都没读 ``period_format``，
    规格表里 13 条序列却都写着它。
    """
    from fusion.macro import akshare_api

    parameters = list(inspect.signature(akshare_api.period_code_of).parameters)
    assert parameters == ["raw"], f"解析入参只剩单元格本身，实际：{parameters}"
    assert [item["key"] for item in akshare_api.AK_SERIES if "period_format" in item] == []
    assert not hasattr(akshare_api, "PERIOD_DATE")
    assert not hasattr(akshare_api, "PERIOD_YYYYMM")


def test_item_01_the_dropped_row_warning_names_no_phantom_parameter(caplog):
    """丢行告警不许报一个不存在的参数：修前那句写着 ``period_format=date``。

    参数删了、日志还印它，等于把「有个旋钮能改解析」这件事再讲一遍。
    """
    from fusion.macro import akshare_api

    with caplog.at_level(logging.WARNING, logger="fusion.macro.akshare_api"):
        akshare_api.parse_frame(
            [{"日期": "n/a", "今值": 49.8}], akshare_api.SERIES_MAP["pmi"]
        )

    messages = [item.getMessage() for item in caplog.records]
    assert messages, "丢行必须留痕"
    assert all("period_format" not in item for item in messages), messages


# ---------------------------------------------------------------------------
# 条目 2：重复供数被记成缺口——``_dataset_reason`` 不看「采纳了几条」
# ---------------------------------------------------------------------------

def _leg(source: str, rows: List[Dict[str, Any]] | None = None, errors: Any = ()) -> Dict[str, Any]:
    """一级降级源的返回：形状与 ``collect_series`` 的出参一致。"""
    return {
        "source": source,
        "live": True,
        "series": list(rows or []),
        "errors": list(errors),
        "missing": [],
    }


def test_item_02_a_leg_whose_rows_are_all_duplicates_is_not_a_gap():
    """这一级交回的行全是库里已有的期：``series=0`` 但**不挂原因**，也不进失败清单。

    修前 ``_dataset_reason`` 只看 ``produced``：重复供数也被写成「本级对该数据集只有 1/3 条
    口径，缺 m2_yoy、sales_area_yoy」，``_count_message`` 把它算进失败清单——运维按这句话
    去查一条根本不缺的数。
    """
    from fusion.macro import scheduler as macro_scheduler

    #: 统计局这三行只覆盖 2 条不同序列（m2_yoy 两期 + social_financing 一期）：要求 3 条，
    #: 仍差一条，数据集会落到下一级。
    nbs_rows = [
        _row("social_financing_m2", "202609", key="m2_yoy"),
        _row("social_financing_m2", "202610", key="m2_yoy"),
        _row("social_financing_m2", "202610", key="social_financing"),
    ]

    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: _leg("nbs", nbs_rows),
        # a-stock-data 交回的就是统计局那两期：一行都采纳不了。
        astock_fetcher=lambda: _leg("astock", [dict(row) for row in nbs_rows]),
        ak_fetcher=lambda: _leg("akshare"),
        live_fallback=False,
    )

    astock = [item for item in chain["attempts"] if item["provider"] == "astock"]
    assert astock, chain["attempts"]
    assert all(item["series"] == 0 for item in astock), astock
    assert [item["reason"] for item in astock if item["dataset"] == "social_financing_m2"] == [
        ""
    ], f"重复供数不是缺口，实际原因：{astock}"
    assert "social_financing_m2@astock" not in chain["message"], chain["message"]


def test_item_02_a_leg_that_supplies_some_rows_still_names_its_caliber_gap():
    """口径锁：真交回并采纳了新行的这一级，缺口原因照旧写「缺哪几条」。"""
    from fusion.macro import scheduler as macro_scheduler

    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: _leg(
            "nbs",
            [
                _row("social_financing_m2", "202609", key="m2_yoy"),
                _row("social_financing_m2", "202610", key="sales_area_yoy"),
            ],
        ),
        astock_fetcher=lambda: _leg(
            "astock", [_row("social_financing_m2", "202610", key="social_financing")]
        ),
        ak_fetcher=lambda: _leg("akshare"),
        live_fallback=False,
    )

    social = [
        item
        for item in chain["attempts"]
        if item["provider"] == "astock" and item["dataset"] == "social_financing_m2"
    ]
    assert social and social[0]["series"] == 1
    assert "m2_yoy" in social[0]["reason"], social[0]


# ---------------------------------------------------------------------------
# 条目 3：``dataset_periods`` 要按数据集逐个别判，不是「有序列就整表用现算」
# ---------------------------------------------------------------------------

def _snapshot_row(**overrides: Any) -> Dict[str, Any]:
    """一份从库里读出来的快照行：形状与 ``snapshot._row_to_dict`` 的出参一致。"""
    row: Dict[str, Any] = {
        "snapshot_date": "2026-11-10",
        "data_date": "",
        "cycle": {},
        "kondratiev": {},
        "policy": {},
        "indicators": [],
        "industry_map": [],
        "series": [],
        "datasets": [],
        "dataset_periods": {},
        "raw": {},
        "source": "nbs",
        "stale": False,
        "updated_at": "2026-11-10T00:00:00",
    }
    row.update(overrides)
    return row


#: 五个数据集在快照里存下的上一次期数：部分回填时没有行的那几格就该回落到这份。
STORED_PERIODS: Dict[str, str] = {
    "pmi": "2026-02",
    "cpi_ppi": "2026-01",
    "social_financing_m2": "2025-12",
    "gdp": "2025Q4",
    "trade": "2025-11",
}


def test_item_03_a_round_that_collected_every_dataset_reads_the_series():
    """全采到：五格都按这一轮的行现算，存的那份不参与。"""
    from fusion.macro import snapshot

    series = [_row(key, "202610", key=f"{key}_series") for key in STORED_PERIODS]

    periods = snapshot.dataset_periods(
        _snapshot_row(series=series, dataset_periods=dict(STORED_PERIODS))
    )

    assert set(periods.values()) == {"2026-10"}, periods


def test_item_03_a_round_without_any_series_reads_the_stored_periods():
    """全没采到：一格现算都没有，五格都按存的那份。"""
    from fusion.macro import snapshot

    periods = snapshot.dataset_periods(
        _snapshot_row(series=[], dataset_periods=dict(STORED_PERIODS))
    )

    assert periods == STORED_PERIODS, periods


def test_item_03_a_partial_backfill_falls_back_per_dataset_not_per_table():
    """只采到一个：PMI 按这一轮的行现算，其余四格回落到存的上一次期数。

    修前「只要 ``series`` 非空，五个键全取现算」：其余四格被写成 ``None``——那不是
    「这一轮没采到」的结论，而是「这一轮没有这些数据集的行」，接口于是把一份还在的快照
    说成四个数据集全空。
    """
    from fusion.macro import snapshot

    periods = snapshot.dataset_periods(
        _snapshot_row(
            series=[_row("pmi", "202610", key="pmi_series")],
            dataset_periods=dict(STORED_PERIODS),
        )
    )

    assert periods["pmi"] == "2026-10", periods
    assert {key: periods[key] for key in STORED_PERIODS if key != "pmi"} == {
        key: STORED_PERIODS[key] for key in STORED_PERIODS if key != "pmi"
    }, periods


def test_item_03_a_dataset_with_rows_keeps_its_none():
    """有行的数据集里现算出的 ``None`` 仍是结论：不许拿存的上一次期数顶上。"""
    from fusion.macro import snapshot

    #: trade 这一轮有行但期码是空串：现算给 None，存的那份写着 2025-11。
    blank = _row("trade", "202609", key="export_yoy")
    blank["period_code"] = ""
    periods = snapshot.dataset_periods(
        _snapshot_row(series=[blank], dataset_periods=dict(STORED_PERIODS))
    )

    assert periods["trade"] is None, periods


# ---------------------------------------------------------------------------
# 条目 4：兜底 1 条不许变成「永不收敛」的循环条件
# ---------------------------------------------------------------------------

def _drop_dataset_from_module(monkeypatch: Any, module: Any, dataset: str) -> None:
    """把某个数据集从某一级的登记表里删掉：那一级从此没有它的口径。

    登记表与由它派生的 ``SERIES_MAP`` 一起改：读侧用的是 ``SERIES_MAP``，只改前者等于没改。
    """
    for name in ("NBS_SERIES", "AK_SERIES", "SERIES"):
        specs = getattr(module, name, None)
        if specs is not None:
            monkeypatch.setattr(
                module, name, tuple(spec for spec in specs if spec["dataset"] != dataset)
            )
    mapping = getattr(module, "SERIES_MAP", None)
    if mapping is not None:
        monkeypatch.setattr(
            module,
            "SERIES_MAP",
            {key: spec for key, spec in mapping.items() if spec["dataset"] != dataset},
        )


def _statistics_rows_without(*missing: str) -> List[Dict[str, Any]]:
    """统计局的全覆盖行：除 ``missing`` 里点名的序列，其余每条都有一条。"""
    from fusion.macro import nbs_api

    return [
        _row(spec["dataset"], "202610", key=spec["key"])
        for spec in nbs_api.NBS_SERIES
        if spec["key"] not in missing
    ]


def test_item_04_a_dataset_no_leg_can_supply_does_not_keep_the_chain_running(monkeypatch, caplog):
    """链上没有任何一级有 gdp 的口径：它不能再当「还没满足」的收敛条件，后两级不许白跑。

    修前 ``needed`` 恒含 gdp（兜底记 1 条、谁都没口径于是恒为 0 条），``if not needed: break``
    永不触发：其余四个数据集第一级就齐了，a-stock-data 与最慢的 akshare 仍然各跑一遍。
    """
    from fusion.macro import akshare_api, nbs_api
    from fusion.macro import scheduler as macro_scheduler

    _drop_dataset_from_module(monkeypatch, nbs_api, "gdp")
    _drop_dataset_from_module(monkeypatch, akshare_api, "gdp")
    asked: List[str] = []

    def _astock() -> Dict[str, Any]:
        asked.append("astock")
        return _leg("astock")

    def _akshare() -> Dict[str, Any]:
        asked.append("akshare")
        return _leg("akshare")

    with caplog.at_level(logging.WARNING, logger="fusion.macro.scheduler"):
        chain = macro_scheduler.collect_chain(
            nbs_fetcher=lambda: _leg("nbs", _statistics_rows_without()),
            astock_fetcher=_astock,
            ak_fetcher=_akshare,
            live_fallback=False,
        )

    assert asked == [], f"没人有 gdp 的口径，后两级不该被请求，实际：{asked}"
    gdp = [item for item in chain["attempts"] if item.get("dataset") == "gdp"]
    assert [item["reason"] for item in gdp] == [
        macro_scheduler.FALLBACK_NO_DATASET_ANYWHERE_REASON
    ], gdp
    assert "gdp" in chain["message"], f"谁都没口径也要在回执里看得出来，实际：{chain['message']}"
    assert any("gdp" in item.getMessage() for item in caplog.records), "必须留下可读告警"


def test_item_04_a_dataset_only_akshare_can_supply_still_reaches_that_leg(monkeypatch):
    """口径锁：只有 akshare 有 gdp 的口径时，链照旧走到 akshare 那一级，不许提前收工。"""
    from fusion.macro import nbs_api
    from fusion.macro import scheduler as macro_scheduler

    _drop_dataset_from_module(monkeypatch, nbs_api, "gdp")
    asked: List[str] = []

    def _astock() -> Dict[str, Any]:
        asked.append("astock")
        return _leg("astock")

    def _akshare() -> Dict[str, Any]:
        asked.append("akshare")
        return _leg("akshare", [_row("gdp", "202610", key="gdp_yoy")])

    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: _leg("nbs", _statistics_rows_without()),
        astock_fetcher=_astock,
        ak_fetcher=_akshare,
        live_fallback=False,
    )

    # 十位链里 akshare 排在 a-stock-data 之前：它一供上 gdp，链就收工，astock 不必再问。
    assert asked == ["akshare"], asked
    assert "gdp_yoy" in {row["series_code"] for row in chain["series"]}
    assert "akshare" in chain["source"]


# ---------------------------------------------------------------------------
# 条目 5：逐序列的缺口原因不许在链上被吞掉
# ---------------------------------------------------------------------------

def test_item_05_every_legs_per_series_gap_survives_the_chain():
    """每一级登记的逐序列缺口都留在回执里，并带上来源：修前 ``collect_chain`` 恒回空列表。

    运维只看得到数据集级那一句话（「这一级没有该数据集的口径」），看不到是哪条序列、
    因为什么没供上。
    """
    from fusion.macro import scheduler as macro_scheduler

    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: {
            **_leg("nbs", [_row("pmi", "202610", key="pmi")]),
            "missing": [{"series": "social_financing", "name": "社会融资规模增量", "reason": "统计局无此口径"}],
        },
        astock_fetcher=lambda: {
            **_leg("astock"),
            "missing": [{"series": "sales_area_yoy", "name": "商品房销售面积同比", "reason": "a-stock-data 无此口径"}],
        },
        ak_fetcher=lambda: _leg("akshare"),
        live_fallback=False,
    )

    gaps = chain["missing"]
    assert [(item["provider"], item["series"]) for item in gaps] == [
        ("nbs", "social_financing"),
        ("astock", "sales_area_yoy"),
    ], f"缺口要按来源逐条留下，实际：{gaps}"
    assert [item["reason"] for item in gaps] == ["统计局无此口径", "a-stock-data 无此口径"]


def test_item_05_the_task_receipt_carries_the_same_per_series_gaps(mysql_scratch):
    """回执里也有同一份缺口：任务体不把链上汇总的顺序丢掉。"""
    from fusion.macro import scheduler as macro_scheduler

    result = macro_scheduler.run_daily(
        live=True,
        nbs_fetcher=lambda: {
            **_leg("nbs", [_row("pmi", "202610", key="pmi")]),
            "missing": [{"series": "social_financing", "name": "", "reason": "统计局无此口径"}],
        },
        astock_fetcher=lambda: _leg("astock"),
        ak_fetcher=lambda: _leg("akshare"),
        engine=mysql_scratch("item05"),
    )

    assert result["status"] == "success", result
    assert [(item["provider"], item["series"]) for item in result["missing"]] == [
        ("nbs", "social_financing")
    ], result["missing"]


# ---------------------------------------------------------------------------
# 条目 6：康波的锚年取数据自己的年份，不拿写入日冒充
# ---------------------------------------------------------------------------

def test_item_06_a_backfilled_snapshot_is_anchored_by_its_data_not_the_write_day():
    """写入日是今天、数据属于 2019 年（``data_date`` 还空着）：锚年要落在 2019。

    修前 ``_row_year`` 先看 ``snapshot_date``：回填/重放一份往年数据的快照，写入日永远是
    今天，康波于是报「萧条末期」，页面把 2019 年的数据说成本轮读数。
    """
    from fusion.macro import snapshot

    view = snapshot.cycle_view(
        _snapshot_row(
            snapshot_date="2026-11-10",
            data_date="",
            series=[_row("pmi", "201906", key="pmi"), _row("cpi_ppi", "201905", key="cpi")],
        )
    )

    wave = view["kondratiev"]
    assert wave["year"] == 2019, wave
    assert wave["phase"] == "衰退末期", wave


def test_item_06_without_any_data_year_the_stage_stays_undetermined():
    """数据时间一处都读不出：不判定阶段，不拿今天冒充（``phase`` 留空、无当前阶段）。"""
    from fusion.macro import snapshot

    view = snapshot.cycle_view(_snapshot_row(snapshot_date="2026-11-10", data_date=""))

    wave = view["kondratiev"]
    assert wave["year"] is None, wave
    assert wave["phase"] == "", wave
    assert [item["stage"] for item in wave["stages"] if item["active"]] == [], wave


def test_item_06_the_stored_dataset_periods_anchor_the_year_too():
    """没有 ``data_date``、没有序列，只剩存下的逐数据集最新期时，也用它的年份锚定。"""
    from fusion.macro import snapshot

    view = snapshot.cycle_view(
        _snapshot_row(
            snapshot_date="2026-11-10",
            data_date="",
            dataset_periods={"gdp": "2019Q4", "pmi": "2019-11"},
        )
    )

    assert view["kondratiev"]["year"] == 2019, view["kondratiev"]


def test_item_06_the_anchor_follows_the_primary_dataset_not_the_newest_publish_month():
    """锚年跟页头的「数据截止」同一个定义：社融那一路的发布月不许把真实所属期顶走。

    只按「全部序列里最大的期码」取年份时，社融 2026-04 的发布月会把 PMI 的 2019-06 盖掉，
    一份 2019 年的回填快照被判成 2026 年那一轮。页头早就不这么算了（主指标优先）。
    """
    from fusion.macro import snapshot

    view = snapshot.cycle_view(
        _snapshot_row(
            snapshot_date="",
            data_date="",
            series=[
                _row("pmi", "201906", key="pmi"),
                _row("social_financing_m2", "202604", key="social_financing"),
            ],
        )
    )

    assert view["kondratiev"]["year"] == 2019, view["kondratiev"]
    assert view["kondratiev"]["phase"] == "衰退末期", view["kondratiev"]


def test_item_05_an_empty_round_still_carries_the_per_series_gaps():
    """整轮取空那一支同样带缺口：两条出口一条有、一条没有，读侧就得按「有没有行」分叉。"""
    from fusion.macro import scheduler as macro_scheduler

    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: {
            **_leg("nbs"),
            "missing": [{"series": "pmi", "name": "", "reason": "统计局取数失败，无口径"}],
        },
        astock_fetcher=lambda: _leg("astock"),
        ak_fetcher=lambda: _leg("akshare"),
        live_fallback=False,
    )

    assert chain["series"] == []
    assert [(item["provider"], item["series"]) for item in chain["missing"]] == [
        ("nbs", "pmi")
    ], chain["missing"]


def test_item_03_the_cycle_route_keeps_the_other_periods_on_a_partial_backfill(macro_engine):
    """接口层同一口径：快照只有 PMI 的行、存下的期表是整份时，响应里其余四格照旧有期。

    这一格是运维真正看到的地方：逐格判错在视图里，导出的仍是「四个数据集全空」。
    """
    from conftest import authed_fusion_client

    from api.fusion.macro import MacroService, get_macro_service
    from fusion.macro import snapshot

    payload = snapshot.compose(series=[_row("pmi", "202610", key="pmi")], source="nbs")
    #: 部分回填的形状：序列只剩 PMI，存下的期表仍是上一轮那整份。
    payload["dataset_periods"] = dict(STORED_PERIODS)
    snapshot.record(payload, engine=macro_engine)

    client = authed_fusion_client({get_macro_service: lambda: MacroService(engine=macro_engine)})
    body = client.get("/v1/fusion/macro/cycle").json()

    assert body["dataset_periods"]["pmi"] == "2026-10", body["dataset_periods"]
    assert {
        key: body["dataset_periods"][key] for key in STORED_PERIODS if key != "pmi"
    } == {key: STORED_PERIODS[key] for key in STORED_PERIODS if key != "pmi"}, body[
        "dataset_periods"
    ]


def test_item_04_an_unregistered_leg_stops_the_reachability_verdict(monkeypatch):
    """链上登记了未接入的源时不预付「谁都没口径」：那一级本来可能有口径。

    提前下这个结论会把它的缺口从 ``attempts`` 里抹掉——「这一级没接进来」与「没有任何一级
    有这个数据集的口径」是两件事。
    """
    from fusion.macro import akshare_api, nbs_api
    from fusion.macro import scheduler as macro_scheduler

    _drop_dataset_from_module(monkeypatch, nbs_api, "gdp")
    _drop_dataset_from_module(monkeypatch, akshare_api, "gdp")
    monkeypatch.setattr(
        macro_scheduler, "_fallback_providers", lambda: ("nbs", "not_wired", "astock", "akshare")
    )
    asked: List[str] = []

    def _track(name: str) -> Any:
        def _fetch() -> Dict[str, Any]:
            asked.append(name)
            return _leg(name)

        return _fetch

    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: _leg("nbs", _statistics_rows_without()),
        astock_fetcher=_track("astock"),
        ak_fetcher=_track("akshare"),
        live_fallback=False,
    )

    #: 只按字符串比：这一条是口径锁，修前也要能跑（那时还没有这个常量）。
    reasons = [item["reason"] for item in chain["attempts"]]
    assert "取数链上没有任何一级有这个数据集的口径，未取数" not in reasons, reasons
    assert any(item["provider"] == "not_wired" for item in chain["attempts"]), chain["attempts"]
    assert asked == ["astock", "akshare"], asked
