"""宏观取数降级链：统计局首选、a-stock-data 补缺、akshare 兜底、缺口不冒充、行格式契约。

级序与判定口径见 ``fusion/macro/scheduler.py`` 的 :data:`DATASET_CHAIN`：按**数据集**
逐条判「够不够最低可展示条数」，不够才落到下一级，只补缺的那几条序列。

全部用例禁网：akshare 函数与三级 fetcher 都注入假实现，
`time.sleep` 也被钉成异常，跑完必须远小于 2 秒。
"""

from __future__ import annotations

import time
from dataclasses import replace

import pytest

from conftest import temporary_mysql_database

from fusion.macro import akshare_api, nbs_api
from fusion.macro import scheduler as macro_scheduler

#: ``parse_payload`` / ``compose`` 的输入契约：行必须含这 10 个键。
ROW_KEYS = (
    "series_code",
    "nbs_code",
    "name",
    "dataset",
    "indicator",
    "period_code",
    "period",
    "value",
    "unit",
    "transform",
)

#: 金十风格的一期数据（日期 + 今值），值已经是百分点。
JIN10_ROWS = [
    {"商品": "中国官方制造业PMI", "日期": "2026-08-31", "今值": 49.4, "预测值": 49.5, "前值": 49.3},
    {"商品": "中国官方制造业PMI", "日期": "2026-09-30", "今值": 50.1, "预测值": 49.9, "前值": 49.4},
]


def _jin10(name):
    """假 akshare 函数：任何金十口径函数都返回同一份两期数据。"""

    def _fake():
        return JIN10_ROWS

    _fake.__name__ = name
    return _fake


#: 社融口径的一期数据（月份 + 亿元增量）。
SHRZGM_ROWS = [{"月份": 202604, "社会融资规模增量": 6245}]


def _universe_fetcher(name):
    """假 akshare 函数解析器：按函数名给出该类序列的原始表（禁网）。"""
    if name == "macro_china_shrzgm":
        return SHRZGM_ROWS
    return JIN10_ROWS


def _ak_payload(rows=None, errors=None, missing=None):
    return {
        "source": "akshare",
        "live": True,
        "series": list(rows if rows is not None else _ak_rows()),
        "errors": list(errors or []),
        "missing": list(missing or []),
        "message": "",
    }


def _nbs_payload(rows=None, errors=None):
    return {"source": "nbs", "live": True, "series": list(rows or []), "errors": list(errors or [])}


def _ak_rows():
    """一条 akshare 口径的现行格式行（PMI）。"""
    return [
        {
            "series_code": "pmi",
            "nbs_code": "",
            "name": "制造业 PMI",
            "dataset": "pmi",
            "indicator": "pmi",
            "period_code": "202609",
            "period": "2026年9月",
            "value": 50.1,
            "unit": "",
            "transform": "none",
        }
    ]


def _with_source(source, rows):
    return {"source": source, "live": True, "series": list(rows), "errors": []}


class _Recorder:
    """记录被调用的级数，便于断言「该降级的降级、不该调的不调」。"""

    def __init__(self, outcome):
        self._outcome = outcome
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome


def _nbs_full_rows(value=50.1):
    """统计局口径的**全覆盖**行：五个数据集的每一条序列都有（条数够最低可展示条数）。

    条数按 :data:`fusion.macro.nbs_api.NBS_SERIES` 现算，不另抄一份清单：
    少抄一条，这里就不再是「全覆盖」，用例会把「补缺」误当成「降级」。
    """
    return [
        {
            "series_code": spec["key"],
            "nbs_code": "",
            "name": spec["name"],
            "dataset": spec["dataset"],
            "indicator": spec["indicator"],
            "period_code": "202610",
            "period": "2026-10",
            "value": value,
            "unit": spec["unit"],
            "transform": spec["transform"],
        }
        for spec in nbs_api.NBS_SERIES
    ]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """禁网禁睡：任何真睡都直接判失败。"""

    def _boom(*args, **kwargs):
        raise AssertionError("测试里不允许 sleep")

    monkeypatch.setattr(time, "sleep", _boom)


@pytest.fixture
def macro_db():
    """每条用例一个空的真 MySQL 库：降级链自己建表，用完删库。"""
    with temporary_mysql_database("macro-fallback", install_schema=False) as engine:
        yield engine


# ---------------------------------------------------------------------------
# 1~5：降级链的状态机
# ---------------------------------------------------------------------------

def test_nbs_full_coverage_skips_the_later_legs(macro_db):
    """一级（统计局）把五个数据集都供全了：二、三级一条都不许打。"""
    engine = macro_db
    astock = _Recorder(_with_source("astock", []))
    akshare = _Recorder(_ak_payload())
    result = macro_scheduler.run_daily(
        live=True,
        nbs_fetcher=_Recorder(_nbs_payload(rows=_nbs_full_rows())),
        astock_fetcher=astock,
        ak_fetcher=akshare,
        engine=engine,
    )
    assert result["status"] == "success"
    assert result["series"] == len(nbs_api.NBS_SERIES)
    assert astock.calls == 0 and akshare.calls == 0
    assert {item["provider"] for item in result["attempts"]} == {"nbs"}
    assert f"统计局 {len(nbs_api.NBS_SERIES)} 条" in result["message"]


def test_missing_dataset_falls_back_through_akshare_then_astock(macro_db):
    """统计局只缺社融：先问 akshare（无这一条），再落 a-stock-data 补这一条。"""
    engine = macro_db
    nbs_rows = [row for row in _nbs_full_rows() if row["series_code"] != "social_financing"]
    akshare = _Recorder(_ak_payload())
    result = macro_scheduler.run_daily(
        live=True,
        nbs_fetcher=_Recorder(_nbs_payload(rows=nbs_rows)),
        astock_fetcher=_Recorder(
            {
                "source": "astock",
                "live": True,
                "series": [
                    {
                        "series_code": "social_financing",
                        "nbs_code": "",
                        "name": "社会融资规模增量",
                        "dataset": "social_financing_m2",
                        "indicator": "social_financing",
                        "period_code": "202610",
                        "period": "2026-10",
                        "value": 4.62,
                        "unit": "万亿",
                        "transform": "yi_to_wanyi",
                    }
                ],
                "errors": [],
            }
        ),
        ak_fetcher=akshare,
        engine=engine,
    )
    assert result["status"] == "success"
    assert akshare.calls == 1  # 先问到 akshare，但它没有社融这一条
    providers = [(item["provider"], item["dataset"]) for item in result["attempts"]]
    assert providers == [
        *[("nbs", key) for key in macro_scheduler.DATASET_ORDER],
        ("akshare", "social_financing_m2"),
        ("astock", "social_financing_m2"),
    ]
    assert result["attempts"][-1]["series"] == 1
    assert result["source_used"] == "nbs+astock"


def test_nbs_empty_falls_back_to_akshare_then_astock(macro_db):
    """一级整级取空：二级 akshare 出数，缺的数据集继续落三级；两级记录都留在 attempts 里。"""
    engine = macro_db
    result = macro_scheduler.run_daily(
        live=True,
        nbs_fetcher=_Recorder(_nbs_payload(rows=[])),
        astock_fetcher=_Recorder({"source": "astock", "live": True, "series": [], "errors": []}),
        ak_fetcher=_Recorder(_ak_payload()),
        engine=engine,
    )
    assert result["status"] == "success"
    assert result["series"] == 1  # akshare 那条 PMI
    assert [(item["provider"], item["dataset"]) for item in result["attempts"]] == [
        ("nbs", "pmi"),
        ("nbs", "cpi_ppi"),
        ("nbs", "social_financing_m2"),
        ("nbs", "gdp"),
        ("nbs", "trade"),
        ("akshare", "pmi"),
        ("akshare", "cpi_ppi"),
        ("akshare", "social_financing_m2"),
        ("akshare", "gdp"),
        ("akshare", "trade"),
        ("astock", "pmi"),
        ("astock", "cpi_ppi"),
        ("astock", "social_financing_m2"),
        ("astock", "gdp"),
        ("astock", "trade"),
    ]
    assert result["attempts"][0]["reason"] == "返回空表，无逐条失败"
    assert "akshare 1 条" in result["message"]


def test_all_levels_empty_returns_empty(macro_db):
    from sqlalchemy import text

    from fusion.macro import snapshot as macro_snapshot

    engine = macro_db
    result = macro_scheduler.run_daily(
        live=True,
        nbs_fetcher=_Recorder(_nbs_payload(rows=[], errors=[{"series": "pmi", "error": "Timeout"}])),
        astock_fetcher=_Recorder({"source": "astock", "live": True, "series": [], "errors": []}),
        ak_fetcher=_Recorder(_ak_payload(rows=[])),
        engine=engine,
    )
    assert result["status"] == "empty"
    assert result["series"] == 0
    assert result["snapshot_date"] is None
    assert result["errors"] == 1
    assert "akshare 0 条" in result["message"] and "统计局 0 条" in result["message"]
    macro_snapshot.ensure_schema(engine=engine)
    with engine.begin() as conn:
        assert conn.execute(text(f"SELECT COUNT(*) FROM {macro_snapshot.TABLE}")).scalar() == 0


def test_all_levels_raise_returns_empty_without_crash(macro_db):
    engine = macro_db
    result = macro_scheduler.run_daily(
        live=True,
        nbs_fetcher=_Recorder(RuntimeError("timeout")),
        astock_fetcher=_Recorder(ImportError("no module")),
        ak_fetcher=_Recorder(ValueError("dns")),
        engine=engine,
    )
    assert result["status"] == "empty"
    assert result["series"] == 0 and result["snapshot_date"] is None
    assert [item["reason"] for item in result["attempts"][:5]] == ["RuntimeError"] * 5
    assert [item["reason"] for item in result["attempts"][5:10]] == ["ValueError"] * 5
    assert [item["reason"] for item in result["attempts"][10:]] == ["ImportError"] * 5
    for text in ("RuntimeError", "ImportError", "ValueError"):
        assert text in result["message"]


# ---------------------------------------------------------------------------
# 6~8：行格式契约、口径变换、缺口不冒充
# ---------------------------------------------------------------------------

def test_row_contract_has_all_ten_keys():
    result = akshare_api.fetch_all(
        live=True,
        fetch_one=lambda spec: akshare_api.fetch_series(spec, fetcher=_universe_fetcher),
    )
    rows = result["series"]
    assert result["errors"] == []
    assert len(rows) == 8 * len(JIN10_ROWS) + 1  # 8 条金十口径 + 社融 1 期
    assert {row["series_code"] for row in rows} == {
        item["key"] for item in akshare_api.AK_SERIES if item["fetch"]
    }
    for row in rows:
        for key in ROW_KEYS:  # 逐键断言，缺一个就红
            assert key in row, f"行缺字段 {key}"
        assert isinstance(row["series_code"], str)
        assert isinstance(row["nbs_code"], str) and row["nbs_code"] == ""
        assert isinstance(row["period_code"], str) and len(row["period_code"]) == 6
        assert isinstance(row["value"], float)
        assert row["period"].endswith("月")
    # 九维覆盖表能直接吃这些行（compose 的输入契约不变）
    overrides = nbs_api.indicator_overrides(rows)
    assert overrides["pmi"] == 50.1 and overrides["cpi"] == 50.1
    assert overrides["social_financing"] == 0.6245


def test_index_minus_100_transform_converts_index_to_points():
    spec = dict(akshare_api.SERIES_MAP["pmi"])
    spec.update({"transform": "index_minus_100", "column": "当月"})
    rows = akshare_api.parse_frame([{"日期": "2026-09-01", "当月": 101.9}], spec)
    assert rows[0]["value"] == 1.9
    assert rows[0]["transform"] == "index_minus_100"
    # 反例：口径为 none 时原样保留，不会被误减 100
    rows = akshare_api.parse_frame([{"日期": "2026-09-01", "今值": 101.9}], akshare_api.SERIES_MAP["pmi"])
    assert rows[0]["value"] == 101.9


def test_unmapped_series_produce_no_rows_and_no_substitution():
    result = akshare_api.fetch_all(
        live=True,
        fetch_one=lambda spec: akshare_api.fetch_series(spec, fetcher=lambda name: []),
    )
    keys = [item["series"] for item in result["missing"]]
    assert keys == ["gdp_second_yoy", "gdp_third_yoy", "ppi_mom", "sales_area_yoy"]
    assert {row["series_code"] for row in result["series"]} == set()
    for item in result["missing"]:
        assert item["reason"]  # 缺口必须有原因，不许静默
    assert result["errors"] == []  # 缺口不是失败，不记错误
    # `macro_china_new_house_price` 是价格指数，不得顶替销售面积
    assert "macro_china_new_house_price" not in {
        item.get("fetch") for item in akshare_api.AK_SERIES
    }


def test_social_financing_uses_wanyi_caliber():
    rows = akshare_api.parse_frame(
        [{"月份": 202604, "社会融资规模增量": 6245}], akshare_api.SERIES_MAP["social_financing"]
    )
    assert rows[0]["value"] == 0.6245  # 亿元 → 万亿元，与九维「社融增量」口径一致
    assert rows[0]["unit"] == "万亿"
    assert rows[0]["period_code"] == "202604"


def test_parse_frame_skips_blank_and_broken_rows():
    frame = [
        {"日期": "2026-09-30", "今值": float("nan")},  # 金十未发布空行
        {"日期": "no-date", "今值": 50.0},
        {"日期": "2026-08-31", "今值": "50.2"},
    ]
    rows = akshare_api.parse_frame(frame, akshare_api.SERIES_MAP["pmi"])
    assert len(rows) == 1 and rows[0]["value"] == 50.2


# ---------------------------------------------------------------------------
# 9~10：统一字段执行器的接入面（字段登记与急停开关）
# ---------------------------------------------------------------------------

def test_field_spec_is_registered_for_the_unified_executor():
    """字段登记是执行器取数的前提：名字、模块、三个源与「无本地层」都要对得上。"""
    from fusion.adapters.field_spec import get_field, registered_fields

    # 注册表是进程级的，可能被别的用例清空过：按模块自己的入口重登记一次再断言。
    macro_scheduler.register_field_spec()
    assert macro_scheduler.FIELD_FALLBACK == "macro_fallback"
    assert macro_scheduler.FIELD_FALLBACK in registered_fields()
    spec = get_field(macro_scheduler.FIELD_FALLBACK)
    assert spec is macro_scheduler._FIELD_DECL
    assert spec.module == "macro"
    assert spec.sources == ("nbs", "astock", "akshare", "macro_official")
    assert spec.local_tier is None
    assert spec.key == ("dataset", "series_code", "period_code")
    assert spec.columns == macro_scheduler.MACRO_COLUMNS


def _pin_macro_config(monkeypatch, **values):
    """把进程级配置快照换成固定取值；与 test_fusion_macro_global_chain 同一手法。"""
    from fusion import config as config_module
    from fusion.config import FusionConfig

    config = FusionConfig(values)
    monkeypatch.setattr(config_module, "get_config", lambda *args, **kwargs: config)


def test_auto_failover_switch_off_stops_at_the_first_level(monkeypatch):
    """急停开关关掉后只问第一级：配置里的降级级别一条都不记尝试。"""
    def _boom():
        raise RuntimeError("官方口径 502")

    base = {
        "FUSION_DATA_CHAIN": "macro_official,nbs,astock,akshare",
        "FUSION_MACRO_PRIMARY": "macro_official",
        "FUSION_MACRO_FALLBACKS": "nbs,akshare",
    }

    _pin_macro_config(monkeypatch, **base, FUSION_AUTO_FAILOVER="false")
    stopped = macro_scheduler.collect_official(_boom)
    assert stopped["ok"] is False
    assert [item["provider"] for item in stopped["attempts"]] == ["macro_official"]

    # 反证：同一个失败的主源，开关打开时仍按链记到配置里的降级级别（未注册）。
    _pin_macro_config(monkeypatch, **base, FUSION_AUTO_FAILOVER="true")
    running = macro_scheduler.collect_official(_boom)
    assert [item["provider"] for item in running["attempts"]] == [
        "macro_official",
        "nbs",
        "akshare",
    ]


# ---------------------------------------------------------------------------
# 11~12：字段级缝合（数据集 / 序列补缺、重叠序列去重）
# ---------------------------------------------------------------------------

class _PayloadSource:
    """宏观源替身：``fetch()`` 直接交回一份载荷（与 MacroOfficialAdapter 同接口）。"""

    module = "macro"

    def __init__(self, name: str, series, errors=()) -> None:
        self.name = name
        self._series = list(series)
        self._errors = list(errors)

    def fetch(self):
        return {
            "source": self.name,
            "live": True,
            "series": [dict(row) for row in self._series],
            "errors": list(self._errors),
            "missing": [],
        }


def _macro_row(series_code, dataset, period_code, value):
    return {
        "series_code": series_code,
        "nbs_code": "",
        "name": series_code,
        "dataset": dataset,
        "indicator": series_code,
        "period_code": period_code,
        "period": period_code,
        "value": value,
        "unit": "",
        "transform": "none",
    }


def test_macro_field_stitches_missing_dataset_and_series():
    """统计局缺社融这一条序列：akshare 按数据集 + 序列补出来，已有期不动。"""
    import asyncio

    from fusion.adapters.field_executor import fetch_field
    from fusion.adapters.field_spec import get_field, register_field

    register_field(macro_scheduler._FIELD_DECL)
    registry = {
        "nbs": _PayloadSource("nbs", [_macro_row("pmi", "pmi", "202609", 50.1)]),
        "akshare": _PayloadSource(
            "akshare",
            [
                _macro_row("pmi", "pmi", "202609", 88.8),
                _macro_row("social_financing", "social_financing_m2", "202610", 4.62),
            ],
        ),
    }
    spec = replace(
        get_field(macro_scheduler.FIELD_FALLBACK), sources=("nbs", "akshare")
    )
    outcome = asyncio.run(fetch_field(spec, {"registry": registry}))

    assert outcome.ok is True
    by_series = {}
    for row in outcome.rows:
        by_series.setdefault(row["series_code"], []).append(row)
    assert [row["value"] for row in by_series["pmi"]] == [50.1], "重叠期保留先到的源"
    assert by_series["social_financing"][0]["value"] == pytest.approx(4.62)
    assert by_series["social_financing"][0]["dataset"] == "social_financing_m2"
    assert outcome.stitched_from == ("nbs", "akshare")


def test_macro_field_keeps_the_first_source_for_overlapping_series():
    """同一 (series_code, period_code) 只留先到的源；后面的源只能补新期。"""
    import asyncio

    from fusion.adapters.field_executor import fetch_field
    from fusion.adapters.field_spec import get_field, register_field

    register_field(macro_scheduler._FIELD_DECL)
    registry = {
        "nbs": _PayloadSource("nbs", [_macro_row("pmi", "pmi", "202609", 50.1)]),
        "akshare": _PayloadSource(
            "akshare",
            [
                _macro_row("pmi", "pmi", "202609", 88.8),
                _macro_row("pmi", "pmi", "202610", 50.5),
            ],
        ),
    }
    spec = replace(
        get_field(macro_scheduler.FIELD_FALLBACK), sources=("nbs", "akshare")
    )
    outcome = asyncio.run(fetch_field(spec, {"registry": registry}))

    values = {
        row["period_code"]: row["value"]
        for row in outcome.rows
        if row["series_code"] == "pmi"
    }
    assert values == {"202609": 50.1, "202610": 50.5}
    assert outcome.stitched_from == ("nbs", "akshare")
