"""D3 需求 3/6：按数据集的三级取数链（统计局 → a-stock-data → akshare）与 ``attempts`` 可观测性。

口径来源：设计文档 §2.5「『补缺』判定口径：**按数据集**判——一级没拿到该数据集的任何一行，
或行数少于该数据集的最低可展示条数，才落到二级；一级有数就用一级的数，不为了『更新』
去混两个源的同一条序列」。
"""

from __future__ import annotations

from typing import Any, Dict, List, Sequence

import pytest

from fusion.macro import astock_api, nbs_api
from fusion.macro import scheduler as macro_scheduler


def _row(key: str, dataset: str, value: float = 50.1, period: str = "202610") -> Dict[str, Any]:
    return {
        "series_code": key,
        "nbs_code": "",
        "name": key,
        "dataset": dataset,
        "indicator": "",
        "period_code": period,
        "period": period,
        "value": value,
        "unit": "",
        "transform": "none",
    }


def _leg(source: str, rows: Sequence[Dict[str, Any]] = (), errors: Sequence[Dict[str, Any]] = ()) -> Dict[str, Any]:
    return {"source": source, "live": True, "series": list(rows), "errors": list(errors), "missing": []}


def _nbs_rows() -> List[Dict[str, Any]]:
    """统计局的全覆盖行：五个数据集每一条序列都有。"""
    return [
        _row(spec["key"], spec["dataset"])
        for spec in nbs_api.NBS_SERIES
        if spec["key"] != "social_financing"  # 统计局没有社融口径
    ]


def test_chain_order_is_the_card_order():
    assert macro_scheduler.DATASET_CHAIN == ("nbs", "astock", "akshare")
    assert macro_scheduler.DATASET_ORDER == ("pmi", "cpi_ppi", "social_financing_m2", "gdp", "trade")


def test_min_rows_follow_the_statistics_bureau_series_per_dataset():
    """最低可展示条数 = 该数据集在统计局口径下声明的序列条数（少一条就不算有数）。"""
    assert macro_scheduler._dataset_min_rows() == {
        "pmi": 2,
        "cpi_ppi": 4,
        "social_financing_m2": 3,
        "gdp": 3,
        "trade": 1,
    }


def test_reverse_case_statistics_down_falls_back_to_astock():
    """完成判据 3：统计局失败 → a-stock-data 出数，``attempts`` 里两级记录都在。"""
    def _nbs_down() -> Dict[str, Any]:
        raise RuntimeError("统计局 503")

    chain = macro_scheduler.collect_chain(
        nbs_fetcher=_nbs_down,
        astock_fetcher=lambda: _leg(
            "astock",
            rows=[_row("social_financing", "social_financing_m2", 4.62)],
        ),
        ak_fetcher=lambda: _leg("akshare"),
        live_fallback=False,
    )

    attempts = chain["attempts"]
    assert [item["provider"] for item in attempts[:5]] == ["nbs"] * 5
    # 一级那五条记录逐数据集写明失败原因（不是一句「统计局挂了」）。
    assert {item["reason"] for item in attempts[:5]} == {"RuntimeError"}
    astock = [item for item in attempts if item["provider"] == "astock"]
    assert astock and astock[0]["dataset"] == "pmi"
    assert any(item["dataset"] == "social_financing_m2" and item["series"] == 1 for item in astock)
    assert chain["source"] == "astock"
    assert [row["series_code"] for row in chain["series"]] == ["social_financing"]


def test_attempts_record_provider_dataset_series_and_reason():
    """完成判据 6：``attempts`` 逐数据集记 provider / series / reason。"""
    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: _leg("nbs", rows=[_row("pmi", "pmi")]),  # 只供 1 条，PMI 需要 2 条
        astock_fetcher=lambda: _leg("astock"),
        ak_fetcher=lambda: _leg("akshare"),
        live_fallback=False,
    )
    for item in chain["attempts"]:
        assert {"provider", "dataset", "series", "reason"} <= set(item)
    pmi = [item for item in chain["attempts"] if item["dataset"] == "pmi"]
    assert pmi[0]["provider"] == "nbs" and pmi[0]["series"] == 1
    assert pmi[0]["reason"] == ""  # 一级在这一数据集有数，只是不够最低条数


def test_a_dataset_that_is_short_of_the_minimum_falls_to_the_next_leg():
    """统计局只给了 M2：「社融与货币供应」这条数据集按缺口落到下一级，补的是缺的那条序列。"""
    rows = [row for row in _nbs_rows() if row["series_code"] != "social_financing"]
    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: _leg("nbs", rows=rows),
        astock_fetcher=lambda: _leg("astock", rows=[_row("social_financing", "social_financing_m2", 4.6)]),
        # 十位链里 akshare 排在 a-stock-data 之前：先问它，它没有社融这一条，再落 astock。
        ak_fetcher=lambda: _leg("akshare"),
        live_fallback=False,
    )
    codes = [row["series_code"] for row in chain["series"]]
    assert "m2_yoy" in codes and "social_financing" in codes
    assert chain["source"] == "nbs+astock"


def test_primary_rows_are_never_overwritten_by_a_later_leg():
    """一级有数就用一级的数：同一序列已有行时，二级的同名读数一律不采纳。"""
    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: _leg("nbs", rows=[_row("pmi", "pmi", 50.1), _row("non_pmi", "pmi", 49.0)]),
        astock_fetcher=lambda: _leg("astock", rows=[_row("pmi", "pmi", 99.9)]),
        ak_fetcher=lambda: _leg("akshare", rows=[_row("pmi", "pmi", 88.8)]),
        live_fallback=False,
    )
    pmi_rows = [row for row in chain["series"] if row["series_code"] == "pmi"]
    assert [row["value"] for row in pmi_rows] == [50.1]


def test_datasets_that_do_not_need_a_leg_do_not_call_it():
    """一级把五个数据集供全了：后面两级一条都不打。"""
    calls: List[str] = []

    def _astock() -> Dict[str, Any]:
        calls.append("astock")
        return _leg("astock")

    def _akshare() -> Dict[str, Any]:
        calls.append("akshare")
        return _leg("akshare")

    chain = macro_scheduler.collect_chain(
        nbs_fetcher=lambda: _leg("nbs", rows=[*_nbs_rows(), _row("social_financing", "social_financing_m2", 4.6)]),
        astock_fetcher=_astock,
        ak_fetcher=_akshare,
        live_fallback=False,
    )
    assert calls == []
    assert chain["source"] == "nbs"


def test_astock_adapter_maps_the_pbc_leg_to_the_social_financing_dataset():
    """a-stock-data 这一级只承接口径确实不同的那条：央行社融。"""
    result = astock_api.fetch_all(
        live=True,
        fetch_one=lambda spec: [
            {
                "series_code": spec["key"],
                "nbs_code": "",
                "name": spec["name"],
                "dataset": spec["dataset"],
                "indicator": spec["indicator"],
                "period_code": "202609",
                "period": "2026-09",
                "value": 4.62,
                "unit": spec["unit"],
                "transform": spec["transform"],
            }
        ],
    )
    assert result["source"] == "astock"
    assert [(row["series_code"], row["dataset"]) for row in result["series"]] == [
        ("social_financing", "social_financing_m2")
    ]


def test_astock_adapter_records_series_without_a_same_caliber_as_missing():
    """其余四个数据集在 a-stock-data 里与一级同源：登记成缺口，不重复取一次。"""
    result = astock_api.fetch_all(
        live=True,
        series_list=[
            {"key": "pmi", "name": "制造业 PMI", "dataset": "pmi", "reason": "与一级同源"},
        ],
        fetch_one=lambda spec: pytest.fail("没有同口径的序列不许取数"),
    )
    assert result["series"] == [] and result["errors"] == []
    assert [(item["series"], item["reason"]) for item in result["missing"]] == [
        ("pmi", "与一级同源")
    ]


def test_astock_adapter_never_touches_the_network_without_the_live_switch():
    result = astock_api.fetch_all(live=False, fetch_one=lambda spec: pytest.fail("未开实采"))
    assert result["live"] is False and result["series"] == []
    assert "实采开关未开启" in result["message"]


def test_astock_adapter_collects_per_series_errors():
    def _boom(spec):
        raise RuntimeError("pbc 502")

    result = astock_api.fetch_all(live=True, fetch_one=_boom)
    assert result["series"] == []
    assert [item["series"] for item in result["errors"]] == ["social_financing"]
