"""D3 需求 1/2/5：数据截止按数据集各算、单数据集停更判定、缺数留空不报错。

口径来源：设计文档 §2.5（``docs/个人投研系统-运营端设计文档-prime-2026-11-07.md``）：
``data_date`` 由「全部序列 period_code 的最大值」改成「按数据集各自算最新期」，
页头取主指标（PMI）；任一数据集最新期落后当月 > 2 个月即 ``source_stale=true``；
某一数据集三级源都取不到时，它在 ``dataset_periods`` 里是 ``None``、页面上是「—」，
接口 ``status`` 不因此变成 error。
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List

import pytest

from fusion.macro import nbs_api, snapshot


def _row(dataset: str, period: str, key: str = "", value: Any = 1.0) -> Dict[str, Any]:
    return {
        "series_code": key or f"{dataset}_series",
        "nbs_code": "",
        "name": dataset,
        "dataset": dataset,
        "indicator": "",
        "period_code": period,
        "period": period,
        "value": value,
        "unit": "",
        "transform": "none",
    }


#: 线上 6401 实测的那份「社融盖住四路」的数据形状：社融 202604，其余四路 202508。
LIVE_SHAPE: List[Dict[str, Any]] = [
    _row("gdp", "202507"),
    _row("cpi_ppi", "202508"),
    _row("pmi", "202508"),
    _row("trade", "202508"),
    _row("social_financing_m2", "202604"),
]


def test_data_date_never_lets_one_dataset_cover_the_others():
    """旧口径取全局最大值：社融的 2026-04 把四路的 2025-08 盖住。"""
    payload = snapshot.compose(series=LIVE_SHAPE, source="nbs")
    assert payload["data_date"] == "2025-08", payload["data_date"]


def test_dataset_periods_lists_all_five_datasets_each_on_its_own_period():
    payload = snapshot.compose(series=LIVE_SHAPE, source="nbs")
    assert payload["dataset_periods"] == {
        "pmi": "2025-08",
        "cpi_ppi": "2025-08",
        "social_financing_m2": "2026-04",
        "gdp": "2025-07",
        "trade": "2025-08",
    }


def test_cycle_view_carries_five_dataset_periods():
    """完成判据 1：``GET /v1/fusion/macro/cycle`` 的响应体里五项齐全。"""
    payload = snapshot.compose(series=LIVE_SHAPE, source="nbs")
    view = snapshot.cycle_view(payload)
    assert list(view["dataset_periods"]) == ["pmi", "cpi_ppi", "social_financing_m2", "gdp", "trade"]
    assert view["data_date"] == view["dataset_periods"]["pmi"]
    # 明细（逐条列出其余数据集）在直连清单里：那一份带 period 与 source_stale。
    rows = {item["key"]: item for item in snapshot.stat_view(payload)["datasets"]}
    assert rows["pmi"]["period"] == "2025-08"
    assert rows["social_financing_m2"]["period"] == "2026-04"


def test_quarter_dataset_period_is_labelled_as_a_quarter():
    payload = snapshot.compose(series=[_row("gdp", "2026Q3"), _row("pmi", "2026-10")], source="nbs")
    assert payload["dataset_periods"]["gdp"] == "2026Q3"
    assert payload["data_date"] == "2026-10"


def test_missing_main_indicator_leaves_the_header_empty():
    """主指标没有期数：页头留空（前端显示「—」），不拿别的数据集的最新期顶上去。"""
    payload = snapshot.compose(series=[_row("trade", "2026-09")], source="nbs")
    assert payload["data_date"] == ""
    assert payload["dataset_periods"]["trade"] == "2026-09"
    assert payload["dataset_periods"]["pmi"] is None
    view = snapshot.cycle_view(payload)
    assert view["data_date"] == ""
    assert view["stale"] is True  # 所属期未知：不宣称新鲜


@pytest.mark.parametrize(
    "period,today,stale",
    [
        ("2026-10", date(2026, 11, 10), False),  # 落后 1 个月
        ("2026-09", date(2026, 11, 10), False),  # 落后 2 个月：仍不算停更
        ("2026-08", date(2026, 11, 10), True),  # 落后 3 个月：停更
        ("2025-05", date(2026, 11, 10), True),  # 18 个月前：停更
        ("", date(2026, 11, 10), False),  # 读不出所属期：不标停更，也不宣称新鲜
    ],
)
def test_source_stale_follows_two_months(period, today, stale):
    assert snapshot.source_stale(period, today) is stale


def test_eighteen_month_old_dataset_is_flagged_while_the_others_are_not():
    """完成判据 2 的后端读数：把某个数据集的最新期挪到 18 个月前。"""
    rows = [
        _row("pmi", "202610"),
        _row("cpi_ppi", "202609"),
        _row("trade", "202505"),  # 18 个月前
        _row("gdp", "2026Q3"),
        _row("social_financing_m2", "202609"),
    ]
    view = snapshot.stat_view(snapshot.compose(series=rows, source="nbs"))
    stale = {item["key"]: item["source_stale"] for item in view["datasets"]}
    assert stale == {
        "pmi": False,
        "cpi_ppi": False,
        "social_financing_m2": False,
        "gdp": False,
        "trade": True,
    }


def test_missing_dataset_is_null_and_does_not_break_the_others():
    """三级源都取不到：该项置 null、该行计数为 0，其它数据集照常渲染。"""
    rows = [_row("pmi", "202610"), _row("cpi_ppi", "202609")]
    view = snapshot.stat_view(snapshot.compose(series=rows, source="nbs"))
    assert view["dataset_periods"]["gdp"] is None
    assert view["dataset_periods"]["trade"] is None
    assert view["status"] == "ok"  # 个别数据集缺数不许把整轮状态打成 error
    rows_by_key = {item["key"]: item for item in view["datasets"]}
    assert rows_by_key["gdp"]["count"] == 0 and rows_by_key["gdp"]["period"] is None
    assert rows_by_key["pmi"]["count"] == 1


def test_stat_view_also_carries_dataset_periods():
    rows = [_row("pmi", "202610"), _row("trade", "202505")]
    view = snapshot.stat_view(snapshot.compose(series=rows, source="nbs"), include_series=False)
    assert view["dataset_periods"]["pmi"] == "2026-10"
    rows_by_key = {item["key"]: item for item in view["datasets"]}
    assert rows_by_key["trade"]["source_stale"] is True


def test_stored_periods_are_used_when_a_snapshot_has_no_series():
    """旧快照可能只有 dataset_periods 没有序列：以存的那份为准，不凭空造期数。"""
    row = {
        "data_date": "2026-10",
        "dataset_periods": {"pmi": "2026-10", "trade": "2025-05"},
        "series": [],
        "datasets": nbs_api.dataset_counts([]),
    }
    view = snapshot.cycle_view(row)
    assert view["dataset_periods"] == {
        "pmi": "2026-10",
        "cpi_ppi": None,
        "social_financing_m2": None,
        "gdp": None,
        "trade": "2025-05",
    }


def test_demo_sample_never_claims_a_source_is_stale():
    """演示样例的期数是视觉稿钉死的 2026-02：不判停更，否则页面会拿一排假告警盖住口径。"""
    payload = snapshot.compose(series=nbs_api.demo_series(), source="nbs", demo=True)
    view = snapshot.stat_view(payload, demo=True)
    assert set(view["dataset_periods"].values()) == {nbs_api.DEMO_PERIOD}
    assert [item["source_stale"] for item in view["datasets"]] == [False] * 5


def test_empty_views_still_carry_the_five_keys():
    empty = snapshot.empty_cycle("还没有快照")
    assert empty["dataset_periods"] == {
        "pmi": None,
        "cpi_ppi": None,
        "social_financing_m2": None,
        "gdp": None,
        "trade": None,
    }
    stat = snapshot.empty_stat("还没有快照")
    assert stat["dataset_periods"] == empty["dataset_periods"]
    assert {item["key"]: item["period"] for item in stat["datasets"]} == empty["dataset_periods"]


def test_cycle_endpoint_returns_five_dataset_periods(macro_engine, monkeypatch):
    """完成判据 1 的端点读数：``GET /v1/fusion/macro/cycle`` 带齐五项，页头取 PMI 最新期。"""
    from conftest import authed_fusion_client

    from api.fusion.macro import MacroService, get_macro_service

    monkeypatch.setattr(nbs_api, "live_enabled", lambda: True)
    rows = [
        _row("pmi", "202610", "pmi", 49.3),
        _row("non_pmi", "202610", "non_pmi", 49.7),
        _row("cpi_yoy", "202609", "cpi_yoy", 0.9),
        _row("trade", "202609", "export_yoy", 36.3),
        _row("gdp", "2026Q3", "gdp_yoy", 4.5),
        # 社融一路的发布月比其余四路新：它不许再把页头的数据截止顶走。
        _row("social_financing_m2", "202611", "m2_yoy", 7.2),
    ]
    body = authed_fusion_client(
        {get_macro_service: lambda: MacroService(engine=macro_engine, fetcher=lambda: {"series": rows, "errors": []})}
    ).get("/v1/fusion/macro/stat", params={"sync": True}).json()
    assert body["status"] == "ok"

    cycle = authed_fusion_client({get_macro_service: lambda: MacroService(engine=macro_engine)}).get(
        "/v1/fusion/macro/cycle"
    ).json()
    assert list(cycle["dataset_periods"]) == [
        "pmi",
        "cpi_ppi",
        "social_financing_m2",
        "gdp",
        "trade",
    ]
    assert cycle["data_date"] == cycle["dataset_periods"]["pmi"] == "2026-10"
    assert cycle["dataset_periods"]["social_financing_m2"] == "2026-11"
