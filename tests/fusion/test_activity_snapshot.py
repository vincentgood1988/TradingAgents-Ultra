"""资金活跃度快照：建表约束、按 (scope, trade_date) 覆盖、指纹字段、降级口径。"""

from __future__ import annotations

import re

import pytest
from conftest import table_columns

from activity_data import values as _values

from fusion.activity import snapshot


def test_fields_cover_three_indicators():
    assert set(snapshot.FIELDS) == {
        "limit_up_count",
        "limit_down_count",
        "lianban_dist",
        "margin_balance",
        "short_balance",
        "margin_change_pct",
        "turnover_rate",
        "turnover_ma5",
    }


def test_ddl_keeps_scope_date_symbol_unique_constraint():
    ddl = " ".join(snapshot.DDL)
    assert "CREATE TABLE IF NOT EXISTS fusion_activity_snapshot" in ddl
    assert "UNIQUE(scope, trade_date, symbol)" in ddl
    # 快照与用户无关：表里没有 user 维度，唯一键第一列是口径
    assert "user_id" not in ddl
    # 类型在 C-1 里换成了 MySQL 原生的 ``VARCHAR(191)``；判的三件事没变：非空、默认值、键第一列。
    assert re.search(r"scope\s+VARCHAR\(191\)\s+NOT NULL DEFAULT 'market'", ddl), ddl
    assert re.search(r"symbol\s+VARCHAR\(191\)\s+NOT NULL DEFAULT ''", ddl), ddl
    assert "stale" in ddl


def test_schema_is_created_on_demand(activity_engine):
    columns = table_columns(activity_engine, "fusion_activity_snapshot")
    assert "stale" in columns
    assert "turnover_ma5" in columns


def test_save_and_load_roundtrip(activity_engine):
    snapshot.save({"trade_date": "2026-10-16", **_values()}, engine=activity_engine)
    row = snapshot.load("2026-10-16", engine=activity_engine)
    assert row["limit_up_count"] == 42
    assert row["lianban_dist"] == {"1": 30, "2": 8, "3": 2}
    assert row["stale"] is False


def test_same_scope_and_date_overwrites_instead_of_appending(activity_engine):
    snapshot.save({"trade_date": "2026-10-16", **_values()}, engine=activity_engine)
    snapshot.save(
        {"trade_date": "2026-10-16", **_values(limit_up_count=51)},
        engine=activity_engine,
    )
    rows = snapshot.db.fetch_all(
        "SELECT COUNT(*) AS n FROM fusion_activity_snapshot WHERE scope = 'market'",
        engine=activity_engine,
    )
    assert rows[0]["n"] == 1
    assert snapshot.load("2026-10-16", engine=activity_engine)["limit_up_count"] == 51


def test_snapshot_row_carries_the_market_scope(activity_engine):
    """落库行带 scope='market'：全市场一份就是唯一口径，没有第二个维度可写。"""
    snapshot.save(
        {"scope": "private", "trade_date": "2026-10-16", **_values()}, engine=activity_engine
    )
    stored = snapshot.load("2026-10-16", engine=activity_engine)
    assert stored["scope"] == snapshot.MARKET_SCOPE == "market"
    rows = snapshot.db.fetch_all(
        "SELECT DISTINCT scope FROM fusion_activity_snapshot", engine=activity_engine
    )
    assert [row["scope"] for row in rows] == ["market"]


def test_record_fills_turnover_average_from_history(activity_engine):
    for day, rate in (("2026-10-13", 1.8), ("2026-10-14", 1.9), ("2026-10-15", 2.0)):
        snapshot.record(
            trade_date=day,
            values=_values(turnover_rate=rate),
            engine=activity_engine,
        )
    row = snapshot.record(
        trade_date="2026-10-16",
        values=_values(turnover_rate=2.4),
        engine=activity_engine,
    )
    # 当日 + 前三个交易日共 4 个读数，按已有交易日求均值
    assert row["turnover_ma5"] == pytest.approx(round((2.4 + 2.0 + 1.9 + 1.8) / 4, 2))


def test_every_step_reaches_the_whole_group_gap_branch():
    """整组为空的判定必须对每一组都可达：派生字段不进分母，否则带派生字段的组永远凑不满。"""
    for step, names in snapshot.STEP_FIELDS.items():
        judged = snapshot.judged_fields(names)
        assert judged, f"{step} 组的字段全是派生读数，无从判定整组为空"
        row = {name: None for name in judged}
        gaps = snapshot._value_gaps(row, [], (step,))
        assert gaps == [{"step": step, "item": "读数缺失", "error": "empty"}], step


def test_whole_group_gap_is_reached_when_all_judged_fields_are_blank():
    gaps = snapshot._value_gaps({}, [], tuple(snapshot.STEP_FIELDS))
    assert [item["step"] for item in gaps] == list(snapshot.STEP_FIELDS)
    assert {item["item"] for item in gaps} == {"读数缺失"}
    assert {item["error"] for item in gaps} == {"empty"}


def test_derived_reading_does_not_hide_a_blank_group():
    """派生读数有值、本组余额全空时仍算整组为空：环比脱离余额没有意义。"""
    row = {"margin_balance": None, "short_balance": None, "margin_change_pct": 0.31}
    assert snapshot._value_gaps(row, [], ("margin",)) == [
        {"step": "margin", "item": "读数缺失", "error": "empty"}
    ]


def test_partial_group_names_only_the_blank_field():
    row = {"margin_balance": 1.7e12, "short_balance": None, "margin_change_pct": 0.31}
    assert snapshot._value_gaps(row, [], ("margin",)) == [
        {"step": "margin", "item": "融券余额缺失", "error": "empty"}
    ]


def test_whole_group_gap_is_not_repeated_when_the_step_was_already_named():
    row = {"margin_balance": None, "short_balance": None}
    reported = [{"step": "margin", "item": "融资融券汇总通道", "error": "ConnectionError: reset"}]
    assert snapshot._value_gaps(row, reported, ("margin",)) == []


def test_field_gap_is_not_repeated_when_the_channel_already_named_it():
    row = {"margin_balance": 1.7e12, "short_balance": None}
    named = [{"step": "margin", "item": "融券余额", "error": "明细通道缺融券余额列"}]
    assert snapshot._value_gaps(row, named, ("margin",)) == []
    named_missing = [{"step": "margin", "item": "融券余额缺失", "error": "empty"}]
    assert snapshot._value_gaps(row, named_missing, ("margin",)) == []


def test_group_that_did_not_run_is_not_named():
    """只点名本次真跑过的组：``steps`` 之外的组没被要求取数，不算缺口。"""
    assert snapshot._value_gaps({}, [], ("turnover",)) == [
        {"step": "turnover", "item": "读数缺失", "error": "empty"}
    ]
    assert snapshot._value_gaps({}, [], ()) == []
    assert [item["step"] for item in snapshot._value_gaps({}, [], None)] == list(snapshot.STEP_FIELDS)


def _ok_fetchers():
    return {
        "limit_up_down": lambda day, **_: {"limit_up_count": 42, "limit_down_count": 6, "lianban_dist": {"1": 30}},
        "margin": lambda day, **_: {"margin_balance": 1.7e12, "short_balance": 8.2e10, "margin_change_pct": 0.31},
        "turnover": lambda day, **_: {"turnover_rate": 2.05},
    }


def test_build_writes_snapshot_and_reports_ok(activity_engine):
    body = snapshot.build(
        trade_date="2026-10-16",
        engine=activity_engine,
        fetchers=_ok_fetchers(),
    )
    assert body["status"] == "ok"
    assert body["stale"] is False
    assert body["limit_up"]["count"] == 42
    assert body["limit_down"]["count"] == 6
    assert body["margin"]["balance"] == 1.7e12
    assert body["turnover"]["current"] == 2.05
    stored = snapshot.load("2026-10-16", engine=activity_engine)
    assert stored["stale"] is False
    assert stored["turnover_rate"] == 2.05


def test_build_keeps_fresh_readings_when_one_channel_fails(activity_engine):
    """单项失败只丢那一项：新取到的涨跌停照常落库，缺项在 missing / errors 里点名。"""
    snapshot.save({"trade_date": "2026-10-15", **_values(limit_up_count=33)}, engine=activity_engine)
    body = snapshot.build(
        trade_date="2026-10-16",
        engine=activity_engine,
        fetchers={
            "limit_up_down": lambda day, **_: {"limit_up_count": 42},
            "margin": lambda day, **_: (_ for _ in ()).throw(snapshot.DataUnavailable("no margin")),
        },
    )
    assert body["stale"] is False
    assert body["partial"] is True
    assert body["limit_up"]["count"] == 42
    assert body["status"] == "ok"
    assert body["message"]
    assert [item["step"] for item in body["errors"]] == ["margin"]
    assert "margin" in [item["step"] for item in body["missing"]]
    stored = snapshot.load("2026-10-16", engine=activity_engine)
    assert stored["limit_up_count"] == 42
    assert stored["margin_balance"] is None


def test_build_falls_back_to_previous_only_when_nothing_is_fetched(activity_engine):
    snapshot.save({"trade_date": "2026-10-15", **_values(limit_up_count=33)}, engine=activity_engine)

    def _boom(day, **_):
        raise snapshot.DataUnavailable("数据源不可用")

    body = snapshot.build(
        trade_date="2026-10-16",
        engine=activity_engine,
        fetchers={"limit_up_down": _boom, "margin": _boom, "turnover": _boom},
    )
    assert body["stale"] is True
    assert body["status"] == "ok"
    assert body["trade_date"] == "2026-10-15"
    assert body["limit_up"]["count"] == 33
    assert len(body["errors"]) == 3
    assert snapshot.load("2026-10-16", engine=activity_engine) is None


def test_build_without_any_snapshot_returns_empty_not_zero(activity_engine):
    body = snapshot.build(trade_date="2026-10-16", engine=activity_engine, force_fail=True)
    assert body["stale"] is True
    assert body["status"] == "empty"
    assert body["limit_up"]["count"] is None
    assert body["margin"]["balance"] is None
    assert body["turnover"]["ma5"] is None
    assert body["trade_date"] is None


def test_demo_force_fail_returns_previous_snapshot_with_stale_flag():
    body = snapshot.build(demo=True, force_fail=True)
    assert body["stale"] is True
    assert body["demo"] is True
    assert body["status"] == "ok"
    assert body["trade_date"] == snapshot.DEMO_PREVIOUS_DAY
    assert body["limit_up"]["count"] == snapshot.DEMO_PREVIOUS["limit_up_count"]


def test_demo_contract_matches_console_card():
    body = snapshot.build(demo=True)
    assert body["stale"] is False
    assert body["trade_date"] == snapshot.DEMO_DAY
    assert body["limit_up"]["count"] == 42
    assert body["limit_down"]["count"] == 6
    assert body["limit_up"]["lianban_dist"]["5"] == 1
    assert body["margin"]["change_pct"] == 0.43
    assert body["turnover"]["current"] == 2.14
    assert body["turnover"]["ma5"] == 1.97
    assert body["source"] == "demo"


def test_is_stale_flags_older_trade_date_and_explicit_flag():
    fresh = {"trade_date": "2026-10-16", "stale": False}
    assert snapshot.is_stale(fresh, expected="2026-10-16") is False
    assert snapshot.is_stale(fresh, expected="2026-10-19") is True
    assert snapshot.is_stale({**fresh, "stale": True}, expected="2026-10-16") is True


def test_view_does_not_invent_missing_readings():
    body = snapshot.view_for({"trade_date": "2026-10-16", "limit_up_count": 3, "lianban_dist": ""})
    assert body["status"] == "ok"
    assert body["limit_up"]["count"] == 3
    assert body["margin"]["balance"] is None
    assert body["margin"]["change_pct"] is None
    assert body["turnover"]["current"] is None


def test_empty_view_keeps_none_and_message():
    body = snapshot.empty_view("无快照")
    assert body["status"] == "empty"
    assert body["stale"] is False
    assert body["message"] == "无快照"
    assert body["turnover"]["current"] is None


def test_normalize_and_resolve_trade_date():
    assert snapshot.normalize_trade_date("20261016") == "2026-10-16"
    assert snapshot.normalize_trade_date("2026-10-16") == "2026-10-16"
    assert snapshot.normalize_trade_date("坏值") == ""
    assert len(snapshot.resolve_trade_date("2026-10-16")) == 10
