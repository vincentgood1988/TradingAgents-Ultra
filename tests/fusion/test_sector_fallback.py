"""板块字段级降级链验收：涨跌幅 / 换手率 / 净流入各自换源，全程不联网。

旧的板块槽三级链（东财→同花顺→新浪）已随私有链删除；现在的降级单位是「字段 × 源」，
所以这里逐个字段注入假 loader，断言「哪一列从哪一级取到」，不再断言整槽的装配顺序。
"""

from __future__ import annotations

import asyncio

import pytest

from fusion.adapters import FusionError
from fusion.sector import heat
from fusion.sector.rotation import SectorService

DAY = "2026-11-28"


def _boom(message="源断连"):
    def _raise(*args, **kwargs):
        raise RuntimeError(message)

    return _raise


def _board_row(name="半导体", code="pt01801120"):
    return {
        "sector_code": code,
        "sector_name": name,
        "change_pct": 5.59,
        "turnover": 4.2,
        "turnover_source": "sector_board_tencent_pt",
        "up_count": None,
        "down_count": None,
        "leader": "",
        "leader_pct": None,
        "source": "sector_board_tencent_pt",
    }


def _sina_row(name="半导体"):
    return {
        "sector_code": name,
        "sector_name": name,
        "change_pct": 5.59,
        "turnover": None,
        "up_count": None,
        "down_count": None,
        "leader": "华海诚科",
        "leader_pct": 20.0,
        "source": "sector_board_sina",
    }


def _ths_row(name="半导体", inflow=1.327e9):
    return {
        "sector_name": name,
        "net_inflow": inflow,
        "net_inflow_unit": heat.UNIT_YUAN,
        "source": heat.THS_FLOW_SOURCE,
        "align_by_name": True,
    }


def _ctx(loader=None, **extra):
    ctx = {
        "trade_date": DAY,
        "loader": loader,
        "engine": None,
        "composite_loader": None,
        "skip_local": True,
    }
    ctx.update(extra)
    return ctx


def _board(fake):
    adapter = heat.SectorBoardAdapter(loader=fake)
    adapter.enabled = lambda: True
    return adapter


def _flow(fake):
    adapter = heat.SectorFlowAdapter(loader=fake)
    adapter.enabled = lambda: True
    return adapter


# ---------------------------------------------------------------------------
# 字段链声明
# ---------------------------------------------------------------------------

def test_field_chains_are_declared_per_field():
    assert heat.get_field(heat.FIELD_CHANGE_PCT).sources == (
        heat.SOURCE_TENCENT_RANK,
        heat.SOURCE_TENCENT_PT,
        heat.SOURCE_SINA_SECTOR,
    )
    assert heat.get_field(heat.FIELD_TURNOVER).sources == (
        heat.SOURCE_TENCENT_RANK,
        heat.SOURCE_TENCENT_PT,
        heat.SOURCE_SINA_MEMBERS,
    )
    assert heat.get_field(heat.FIELD_NET_INFLOW).sources == (
        heat.SOURCE_TENCENT_RANK,
        heat.SOURCE_THS_FLOW,
    )


# ---------------------------------------------------------------------------
# 行情槽：腾讯一挂 → 腾讯二接管；两路都挂 → 新浪只补涨跌幅
# ---------------------------------------------------------------------------

def test_board_adapter_records_failed_level_and_uses_tencent_pt(monkeypatch):
    monkeypatch.setattr(heat, "_load_board_tencent", _boom("腾讯一断连"))
    monkeypatch.setattr(heat, "_load_board_tencent_pt", lambda engine=None: [_board_row()])
    adapter = _board(object())

    rows = adapter.fetch()

    assert rows[0]["source"] == "sector_board_tencent_pt"
    assert rows[0]["change_pct"] == pytest.approx(5.59)
    assert rows[0]["turnover"] == pytest.approx(4.2)
    messages = [item["message"] for item in adapter.last_attempts]
    assert any(heat.SOURCE_TENCENT_RANK in message and "RuntimeError" in message for message in messages)
    assert all(item["provider"] == "sector_board" for item in adapter.last_attempts)


def test_board_adapter_falls_back_to_sina_when_both_tencent_levels_fail(monkeypatch):
    """腾讯两路全挂：涨跌幅从新浪照常取到；换手率没人给就留空，不拿涨跌幅顶。"""
    monkeypatch.setattr(heat, "_load_board_tencent", _boom("腾讯一断连"))
    monkeypatch.setattr(heat, "_load_board_tencent_pt", _boom("腾讯二断连"))
    monkeypatch.setattr(heat, "_load_board_sina", lambda loader: [_sina_row()])
    adapter = _board(object())

    rows = adapter.fetch()

    assert len(rows) == 1
    assert rows[0]["source"] == "sector_board_sina"
    assert rows[0]["change_pct"] == pytest.approx(5.59)
    assert rows[0]["turnover"] is None, "新浪没有换手率列，不得用涨跌幅或成交额顶替"
    messages = "；".join(item["message"] for item in adapter.last_attempts)
    assert heat.SOURCE_SINA_MEMBERS in messages


def test_board_slot_failure_reports_every_field_level(monkeypatch):
    for name in ("_load_board_tencent", "_load_board_tencent_pt", "_load_board_sina"):
        monkeypatch.setattr(heat, name, _boom("腾讯断连"))
    adapter = _board(object())

    with pytest.raises(FusionError) as excinfo:
        adapter.fetch()

    assert isinstance(excinfo.value, FusionError), "融合层对外抛的仍是 FusionError 一族"
    messages = "；".join(item["message"] for item in adapter.last_attempts)
    for token in (
        heat.SOURCE_TENCENT_RANK,
        heat.SOURCE_TENCENT_PT,
        heat.SOURCE_SINA_SECTOR,
        heat.SOURCE_SINA_MEMBERS,
    ):
        assert token in messages, token


# ---------------------------------------------------------------------------
# 资金流槽：腾讯一挂 → 同花顺接管；两路都挂 → 抛汇总错误
# ---------------------------------------------------------------------------

def test_flow_adapter_falls_back_to_ths(monkeypatch):
    monkeypatch.setattr(heat, "_load_flow_tencent", _boom("腾讯一断连"))
    monkeypatch.setattr(heat, "_load_flow_ths", lambda loader: [_ths_row()])
    adapter = _flow(object())

    rows = adapter.fetch()

    assert rows[0]["net_inflow"] == pytest.approx(1.327e9)
    assert rows[0]["source"] == heat.THS_FLOW_SOURCE
    assert [item["provider"] for item in adapter.last_attempts] == ["sector_flow"]
    assert heat.SOURCE_TENCENT_RANK in adapter.last_attempts[0]["message"]


def test_flow_slot_failure_reports_both_levels(monkeypatch):
    monkeypatch.setattr(heat, "_load_flow_tencent", _boom("腾讯一断连"))
    monkeypatch.setattr(heat, "_load_flow_ths", _boom("同花顺超时"))
    adapter = _flow(object())

    with pytest.raises(FusionError) as excinfo:
        adapter.fetch()

    assert isinstance(excinfo.value, FusionError)
    messages = "；".join(item["message"] for item in adapter.last_attempts)
    assert heat.SOURCE_TENCENT_RANK in messages and heat.SOURCE_THS_FLOW in messages
    assert messages.count("RuntimeError") == 2


# ---------------------------------------------------------------------------
# 编排层：两个槽互不连坐，降级后仍能合并算热度
# ---------------------------------------------------------------------------

def test_fetch_from_chain_keeps_slots_independent(monkeypatch):
    """行情整槽失败不拖垮资金流：板块空表，资金流仍按字段链取到同花顺。"""
    for name in ("_load_board_tencent", "_load_board_tencent_pt", "_load_board_sina"):
        monkeypatch.setattr(heat, name, _boom("腾讯断连"))
    monkeypatch.setattr(heat, "_load_flow_tencent", _boom("腾讯一断连"))
    monkeypatch.setattr(heat, "_load_flow_ths", lambda loader: [_ths_row()])

    payload = SectorService(loader=object(), composite=False)._fetch_from_chain(DAY)

    assert payload["board"] == []
    assert len(payload["flow"]) == 1
    assert payload["flow"][0]["source"] == heat.THS_FLOW_SOURCE
    assert {item["provider"] for item in payload["attempts"]} == {"sector_board", "sector_flow"}


def test_degraded_board_still_merges_with_flow_and_scores(monkeypatch):
    monkeypatch.setattr(heat, "_load_board_tencent", _boom("腾讯一断连"))
    monkeypatch.setattr(
        heat,
        "_load_board_tencent_pt",
        lambda engine=None: [_board_row("半导体"), _board_row("银行", "pt01801121")],
    )
    monkeypatch.setattr(heat, "_load_flow_tencent", _boom("腾讯一断连"))
    monkeypatch.setattr(
        heat,
        "_load_flow_ths",
        lambda loader: [_ths_row("半导体"), _ths_row("银行", -2.11e8)],
    )

    merged = heat.merge_cross_section(
        _board(object()).fetch(), _flow(object()).fetch()
    )
    scored = heat.compute_heat(merged)

    assert len(merged) == 2
    by_name = {item["sector_name"]: item for item in merged}
    assert by_name["半导体"]["net_inflow"] == pytest.approx(1.327e9)
    assert by_name["银行"]["net_inflow"] == pytest.approx(-2.11e8)
    assert len(scored) == 2 and scored[0]["rank"] == 1
    assert 0.0 <= scored[0]["heat"] <= 100.0


def test_each_field_declares_a_real_key_and_its_numeric_column():
    """行键是跨源共用的板块名，列集是该字段自己的数值列（都取自实际返回列）。"""
    for name, column in (
        (heat.FIELD_CHANGE_PCT, "change_pct"),
        (heat.FIELD_TURNOVER, "turnover"),
        (heat.FIELD_NET_INFLOW, "net_inflow"),
    ):
        spec = heat.get_field(name)
        assert spec.key == ("sector_name",)
        assert column in spec.columns, f"{name} 的列集必须含自己的数值列"
        assert spec.local_tier is not None, "板块三字段共用既有本地层"


def test_change_pct_is_filled_from_the_next_source_by_sector_name(monkeypatch):
    """腾讯一只有板块名与代码、没给涨跌幅：腾讯二按板块名补这一列。"""
    from fusion.adapters.field_executor import fetch_field

    monkeypatch.setattr(
        heat,
        "_load_board_tencent",
        lambda: [{"sector_code": "BK1", "sector_name": "半导体", "change_pct": None}],
    )
    monkeypatch.setattr(
        heat,
        "_load_board_tencent_pt",
        lambda engine=None: [{"sector_code": "pt01801120", "sector_name": "半导体", "change_pct": 5.59}],
    )
    monkeypatch.setattr(heat, "_load_board_sina", _boom("新浪不该被请求"))

    outcome = asyncio.run(fetch_field(heat.get_field(heat.FIELD_CHANGE_PCT), _ctx()))

    assert outcome.ok is True
    assert [row["change_pct"] for row in outcome.rows] == [5.59]
    assert outcome.column_sources == {"change_pct": heat.SOURCE_TENCENT_PT}


def test_turnover_is_filled_from_the_next_source_by_sector_name(monkeypatch):
    """腾讯一没给换手率：腾讯二按板块名补 turnover，已有列不覆盖。"""
    from fusion.adapters.field_executor import fetch_field

    monkeypatch.setattr(
        heat,
        "_load_board_tencent",
        lambda: [{"sector_code": "BK1", "sector_name": "半导体", "turnover": None}],
    )
    monkeypatch.setattr(
        heat,
        "_load_board_tencent_pt",
        lambda engine=None: [
            {"sector_code": "pt01801120", "sector_name": "半导体", "turnover": 4.2}
        ],
    )
    monkeypatch.setattr(heat, "_load_turnover_composite", _boom("合成级不该被请求"))

    outcome = asyncio.run(fetch_field(heat.get_field(heat.FIELD_TURNOVER), _ctx()))

    assert outcome.ok is True
    assert [row["turnover"] for row in outcome.rows] == [4.2]
    assert outcome.column_sources == {"turnover": heat.SOURCE_TENCENT_PT}


def test_net_inflow_is_filled_from_the_next_source_by_sector_name(monkeypatch):
    """腾讯一没给主力净流入：同花顺按板块名补 net_inflow。"""
    from fusion.adapters.field_executor import fetch_field

    monkeypatch.setattr(
        heat,
        "_load_flow_tencent",
        lambda: [{"sector_code": "BK1", "sector_name": "半导体", "net_inflow": None}],
    )
    monkeypatch.setattr(heat, "_load_flow_ths", lambda loader: [_ths_row()])

    outcome = asyncio.run(fetch_field(heat.get_field(heat.FIELD_NET_INFLOW), _ctx()))

    assert outcome.ok is True
    assert outcome.rows[0]["net_inflow"] == pytest.approx(1.327e9)
    assert outcome.column_sources == {"net_inflow": heat.SOURCE_THS_FLOW}


def test_refresh_stitches_columns_before_persisting(monkeypatch, sector_engine):
    """刷新路径按列缝合后落库：涨跌幅来自腾讯二、换手率来自腾讯一、净流入来自同花顺。"""
    from fusion.config import registry, reload_config

    monkeypatch.setattr(
        heat,
        "_load_board_tencent",
        lambda: [
            {
                "sector_code": "BK1",
                "sector_name": "半导体",
                "change_pct": None,
                "turnover": 4.2,
                "turnover_source": heat.BOARD_SOURCE_LABEL[heat.SOURCE_TENCENT_RANK],
                "up_count": None,
                "down_count": None,
                "leader": "",
                "leader_pct": None,
                "net_inflow": None,
                "net_inflow_unit": heat.UNIT_YUAN,
                "source": heat.BOARD_SOURCE_LABEL[heat.SOURCE_TENCENT_RANK],
            }
        ],
    )
    monkeypatch.setattr(
        heat,
        "_load_board_tencent_pt",
        lambda engine=None: [
            {
                "sector_code": "pt01801120",
                "sector_name": "半导体",
                "change_pct": 5.59,
                "turnover": 99.0,
                "turnover_source": heat.BOARD_SOURCE_LABEL[heat.SOURCE_TENCENT_PT],
                "source": heat.BOARD_SOURCE_LABEL[heat.SOURCE_TENCENT_PT],
            }
        ],
    )
    monkeypatch.setattr(heat, "_load_board_sina", _boom("新浪不该被请求"))
    monkeypatch.setattr(heat, "_load_turnover_composite", _boom("合成级不该被请求"))
    monkeypatch.setattr(
        heat,
        "_load_flow_tencent",
        lambda: [{"sector_code": "BK1", "sector_name": "半导体", "net_inflow": None}],
    )
    monkeypatch.setattr(heat, "_load_flow_ths", lambda loader: [_ths_row()])

    registry.save_overrides({"FUSION_ENABLE_SECTOR": "true", "FUSION_SECTOR_LIVE": "true"})
    reload_config()
    try:
        result = SectorService(loader=object(), composite=False, engine=sector_engine).refresh(DAY)
    finally:
        registry.clear_overrides()
        reload_config()

    assert result["status"] == heat.STATUS_SUCCESS
    assert result["stored"] == 1
    stored = heat.load_day(DAY, engine=sector_engine)
    assert stored[0]["change_pct"] == pytest.approx(5.59)
    assert stored[0]["turnover"] == pytest.approx(4.2), "已有列不被后到源覆盖"
    assert stored[0]["net_inflow"] == pytest.approx(1.327e9)


def test_refresh_calls_the_three_field_fetchers_instead_of_slot_adapters(monkeypatch):
    """槽位刷新旁路已删：刷新只经三个字段的 fetch_field，不再查 sector_board/sector_flow。"""
    calls = []

    async def _counting(spec, ctx, *, breaker=None):
        calls.append(spec.name)
        from fusion.adapters.field_executor import FieldOutcome

        return FieldOutcome(ok=False, attempts=[{"provider": "stub", "ok": False, "reason": "empty"}])

    class _ExplodingRegistry:
        def get(self, name):
            raise AssertionError(f"刷新路径不许再查槽位适配器 {name}")

    monkeypatch.setattr(heat, "fetch_field", _counting)
    service = SectorService(registry=_ExplodingRegistry(), loader=object(), composite=False)

    payload = service._fetch_from_chain(DAY)

    assert calls == [heat.FIELD_CHANGE_PCT, heat.FIELD_TURNOVER, heat.FIELD_NET_INFLOW]
    assert payload["board"] == [] and payload["flow"] == []
