"""宏观降级段级序改由全局链派生的单测。

级序 = 全局链 ``FUSION_DATA_CHAIN`` ∩ 本字段支持源（``nbs`` / ``astock`` / ``akshare``；
``macro_official`` 由主源路径单独编排、不进降级段），顺序由全局链决定；交集为空时回退
:data:`fusion.macro.scheduler.DATASET_CHAIN`。
用例把进程级配置换成固定取值，不读库、不联网。
"""

from __future__ import annotations

from fusion import config as config_module
from fusion.config import FusionConfig
from fusion.macro import scheduler as macro_scheduler


def _pin_config(monkeypatch, **values: str) -> None:
    """把进程级配置快照换成固定取值，避开真实环境与库里的覆盖层。"""
    config = FusionConfig(values)
    monkeypatch.setattr(config_module, "get_config", lambda *args, **kwargs: config)


def test_unconfigured_global_chain_follows_the_ten_position_order(monkeypatch):
    """全局链未配置：降级段按十位链排，统计局 → akshare → a-stock-data。"""
    _pin_config(monkeypatch)

    assert macro_scheduler._fallback_providers() == ("nbs", "akshare", "astock")
    # 空交集时回退的常量仍是模块自己的出厂口径，不跟着全局链改。
    assert macro_scheduler.DATASET_CHAIN == ("nbs", "astock", "akshare")


def test_global_chain_reorders_the_fallback_segment(monkeypatch):
    """全局链把 a-stock-data 排到统计局之前：降级段顺序跟随全局链。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="astock,nbs,akshare")

    assert macro_scheduler._fallback_providers() == ("astock", "nbs", "akshare")
    # 出厂常量本身不跟着变，它只是空交集时的回退值。
    assert macro_scheduler.DATASET_CHAIN == ("nbs", "astock", "akshare")


def test_empty_intersection_falls_back_to_the_factory_chain(monkeypatch):
    """全局链一个宏观降级源都不含：回退常量且不报错。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="sina,eastmoney")

    assert macro_scheduler._fallback_providers() == macro_scheduler.DATASET_CHAIN


def test_official_primary_is_not_part_of_the_fallback_segment(monkeypatch):
    """``macro_official`` 是主源，由 collect_official 单独编排：不重复进降级段级序。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="macro_official,astock")

    assert macro_scheduler._fallback_providers() == ("astock",)


def test_fallback_legs_follow_the_resolved_order(monkeypatch):
    """真正逐级跑的那张腿表也按解析出的级序排列。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="akshare,nbs")

    legs = macro_scheduler._fallback_legs(live_fallback=False)

    assert [leg["provider"] for leg in legs] == ["akshare", "nbs"]


# ---------------------------------------------------------------------------
# 主源口径里没有 gdp / trade：它们不会进主源的 missing_series，必须按数据集补缺口
# ---------------------------------------------------------------------------

def test_primary_source_has_no_caliber_for_gdp_and_trade(monkeypatch):
    """主源只登记 pmi / cpi_ppi / social_financing_m2：这两个数据集压根不在它的缺口口径里。"""
    _pin_config(monkeypatch)

    from fusion.macro import official_api

    declared = {
        str(spec.get("dataset") or "")
        for spec in official_api.OFFICIAL_SERIES
        if str(spec.get("dataset") or "")
    }
    assert declared == {"pmi", "cpi_ppi", "social_financing_m2"}
    assert macro_scheduler._primary_uncovered_datasets() == ("gdp", "trade")


def test_dataset_states_keep_requested_empty_apart_from_never_requested():
    """有行 / 请求过没值 / 没请求过是三种状态：前两种在期数上都为空，不许混成一种。"""
    from fusion.macro import snapshot

    states = macro_scheduler._dataset_states(
        [{"dataset": "pmi", "period_code": "202610"}], ["pmi", "gdp"]
    )

    assert states["pmi"] == snapshot.DATASET_STATE_HAS_VALUE
    assert states["gdp"] == snapshot.DATASET_STATE_NO_VALUE
    assert states["trade"] == snapshot.DATASET_STATE_NOT_REQUESTED


def test_dataset_periods_render_no_value_instead_of_null():
    """请求过没值给「该期无值」；没请求过仍回落存的那份 / ``None``，两者不再同形。"""
    from fusion.macro import snapshot

    periods = snapshot.dataset_periods(
        {
            "series": [],
            "dataset_periods": {"pmi": "2026-10"},
            "dataset_states": {"gdp": "no_value", "trade": "not_requested"},
        }
    )

    assert periods["gdp"] == snapshot.DATASET_NO_VALUE_TEXT
    assert periods["trade"] is None
    assert periods["pmi"] == "2026-10"


def _macro_row(series_code, dataset, period="202610", value=1.0):
    return {
        "series_code": series_code,
        "name": series_code,
        "dataset": dataset,
        "period_code": period,
        "value": value,
        "unit": "",
        "transform": "none",
    }


def test_run_daily_requests_gdp_and_trade_when_primary_has_no_caliber(monkeypatch):
    """主源成功但口径里没有 gdp / trade：降级段必须被请求，取到的行进入 series 与期数表。"""
    from fusion.macro import akshare_api, astock_api, nbs_api, snapshot

    _pin_config(monkeypatch)
    primary = {
        "ok": True,
        "skipped": False,
        "source": "macro_official",
        "series": [
            _macro_row("pmi", "pmi"),
            _macro_row("non_pmi", "pmi"),
            _macro_row("cpi_yoy", "cpi_ppi"),
            _macro_row("ppi_yoy", "cpi_ppi"),
            _macro_row("social_financing", "social_financing_m2"),
            _macro_row("m2_yoy", "social_financing_m2"),
        ],
        "errors": [],
        "missing": [],
        "missing_series": [],
        "degraded": False,
        "attempts": [{"provider": "macro_official", "series": 6}],
    }
    nbs_rows = [
        _macro_row("gdp_yoy", "gdp", "2026Q3", 5.2),
        _macro_row("gdp_second_yoy", "gdp", "2026Q3", 4.1),
        _macro_row("gdp_third_yoy", "gdp", "2026Q3", 5.8),
        _macro_row("export_yoy", "trade", "202610", 3.6),
    ]
    calls = []

    def _nbs(**_kwargs):
        calls.append("nbs")
        return {"source": "nbs", "series": nbs_rows, "errors": []}

    def _must_not_call(name):
        def _fetch(**_kwargs):
            calls.append(name)
            return {"source": name, "series": [], "errors": []}

        return _fetch

    captured = {}

    def _record(payload, engine=None):
        captured["payload"] = dict(payload)
        return dict(payload)

    monkeypatch.setattr(macro_scheduler, "collect_official", lambda *a, **k: primary)
    monkeypatch.setattr(macro_scheduler, "_fallback_providers", lambda: ("nbs", "astock", "akshare"))
    monkeypatch.setattr(macro_scheduler, "remember_degraded", lambda *a, **k: None)
    monkeypatch.setattr(nbs_api, "fetch_all", _nbs)
    monkeypatch.setattr(astock_api, "fetch_all", _must_not_call("astock"))
    monkeypatch.setattr(akshare_api, "fetch_all", _must_not_call("akshare"))
    monkeypatch.setattr(snapshot, "record", _record)
    monkeypatch.setattr(macro_scheduler, "_store_stat_snapshot", lambda *a, **k: None)

    result = macro_scheduler.run_daily(live=True)

    assert result["status"] == macro_scheduler.STATUS_SUCCESS
    assert calls == ["nbs"], calls
    rows = captured["payload"]["series"]
    assert sum(1 for row in rows if row.get("dataset") == "gdp") == 3
    assert sum(1 for row in rows if row.get("dataset") == "trade") == 1
    periods = snapshot.dataset_periods(captured["payload"])
    assert periods["gdp"] == "2026Q3"
    assert periods["trade"] == "2026-10"
    assert captured["payload"]["dataset_states"]["gdp"] == snapshot.DATASET_STATE_HAS_VALUE
    assert captured["payload"]["dataset_states"]["trade"] == snapshot.DATASET_STATE_HAS_VALUE


def test_stored_snapshot_keeps_dataset_states_for_the_read_path():
    """状态表随 raw 落库、按行读回后仍在：期数表据此把「无值」与「没请求」分开。"""
    from fusion import db
    from fusion.macro import snapshot

    row = {
        "snapshot_date": "2026-11-30",
        "raw_json": db.dump_json(
            {
                "series": [],
                "dataset_periods": {},
                "dataset_states": {"gdp": "no_value", "trade": "not_requested"},
            }
        ),
    }
    mapped = snapshot._row_to_dict(row)

    assert mapped["dataset_states"] == {"gdp": "no_value", "trade": "not_requested"}
    periods = snapshot.dataset_periods(mapped)
    assert periods["gdp"] == snapshot.DATASET_NO_VALUE_TEXT
    assert periods["trade"] is None
