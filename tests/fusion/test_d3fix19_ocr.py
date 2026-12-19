"""D3-FIX19（r32 第 2 条）：非数据集行要逐级合并去重，不是只收第一级。

``collect_chain`` 里 ``others`` 那一格收的是「不属于五个数据集的行」——只作序列展示，
例如没有 ``dataset`` 标签的 ``lpr_1y`` 一类。旧实现写成 ``if not others:``：第一个给出
这类行的级别把格子占住之后，后续级别再给出的一律静默丢弃（回执少行），而这恰恰与代码
自己对数据集「缺的才补、不取先到者」的口径相反。

修后口径：逐级并入，去重键与 ``_adopt_rows`` 相同 —— ``(series_code, period_code)``；
真正收到新行的那一级才记进 ``source`` / ``provider``。
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Sequence

from macro_data import series_row


def _leg(source: str, *, rows: Sequence[Mapping[str, Any]] = ()) -> Dict[str, Any]:
    """一级取数源的返回体：与真实 ``fetch_all`` 同形状。"""
    return {
        "source": source,
        "series": [dict(row) for row in rows],
        "errors": [],
        "missing": [],
    }


def _chain(**legs):
    """跑一轮三级链：五个数据集哪一级都不给，走完三级，只看 ``others`` 这一格。"""
    from fusion.macro import scheduler as macro_scheduler

    return macro_scheduler.collect_chain(
        nbs_fetcher=lambda: legs.get("nbs", _leg("nbs")),
        astock_fetcher=lambda: legs.get("astock", _leg("astock")),
        ak_fetcher=lambda: legs.get("akshare", _leg("akshare")),
        live_fallback=False,
    )


def _codes(result: Mapping[str, Any]):
    return [(row["series_code"], row["period_code"]) for row in result["series"]]


def test_each_leg_contributes_its_own_non_dataset_rows():
    """两级各给一条不同的无 dataset 行：回执里两条都在，来源记到两级。

    修前：``others`` 被统计局的那一条占住，``bond_yield_10y`` 整条丢失（回执只剩 1 条，
    ``source`` 也只有 ``nbs``）。
    """
    result = _chain(
        nbs=_leg("nbs", rows=[series_row("lpr_1y", period="202609")]),
        astock=_leg("astock", rows=[series_row("bond_yield_10y", period="202609")]),
    )

    assert _codes(result) == [("lpr_1y", "202609"), ("bond_yield_10y", "202609")]
    assert result["source"] == "nbs+astock"
    assert result["provider"] == "nbs+astock"


def test_the_same_non_dataset_row_from_two_legs_is_kept_once():
    """两级给同一条：去重后只剩一条，来源记在真正给出行的那一级上。"""
    row = series_row("lpr_1y", period="202609", value=3.1)
    result = _chain(
        nbs=_leg("nbs", rows=[row]),
        astock=_leg("astock", rows=[{**row, "value": 9.9}]),
    )

    assert _codes(result) == [("lpr_1y", "202609")]
    # 先到的那一份读数留在原地，后一级的同名读数不覆盖（与数据集同一口径）。
    assert [item["value"] for item in result["series"]] == [3.1]
    # 二级一条新行都没供上：来源标签里不该出现它。
    assert result["source"] == "nbs"
    assert result["provider"] == "nbs"


def test_dedup_key_is_series_plus_period_not_series_alone():
    """同一条序列两个期各来自一级：两期都留着，别把「同一序列」当成「同一条行」。"""
    result = _chain(
        nbs=_leg("nbs", rows=[series_row("lpr_1y", period="202608")]),
        astock=_leg("astock", rows=[series_row("lpr_1y", period="202609")]),
    )

    assert _codes(result) == [("lpr_1y", "202608"), ("lpr_1y", "202609")]
    assert result["source"] == "nbs+astock"


def test_leg_that_only_repeats_does_not_take_over_the_source_label():
    """后一级只重复前一级的行、数据集一条没供：来源仍是真正出数的那一级，不被它顶掉。"""
    result = _chain(
        nbs=_leg("nbs", rows=[series_row("lpr_1y", period="202609"), series_row("pmi", "pmi")]),
        astock=_leg("astock", rows=[series_row("lpr_1y", period="202609")]),
    )

    assert [row["series_code"] for row in result["series"]] == ["pmi", "lpr_1y"]
    assert result["source"] == "nbs"
