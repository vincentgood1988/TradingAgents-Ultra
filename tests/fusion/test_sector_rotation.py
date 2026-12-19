"""板块轮动：方向 / 轮动状态 / 趋势条宽度 / 资金榜 / 信号解读与上一日名次。"""

from __future__ import annotations

import pytest

from fusion.sector import heat, rotation


def _rows(*items):
    scored = heat.compute_heat(list(items))
    return rotation.enrich(scored)


def _row(name, change, inflow, flow_5d, turnover=3.0, up=50, down=20, leader=""):
    return {
        "sector_name": name,
        "change_pct": change,
        "net_inflow": inflow,
        "net_inflow_5d": flow_5d,
        "turnover": turnover,
        "up_count": up,
        "down_count": down,
        "leader_pct": 4.0,
        "leader": leader,
        "theme": "",
    }


def test_direction_needs_same_sign():
    assert rotation.direction_of(2.0, 1.0e8) == rotation.DIRECTION_BULL
    assert rotation.direction_of(-2.0, -1.0e8) == rotation.DIRECTION_BEAR
    assert rotation.direction_of(2.0, -1.0e8) == rotation.DIRECTION_NEUTRAL
    assert rotation.direction_of(-2.0, 1.0e8) == rotation.DIRECTION_NEUTRAL
    assert rotation.direction_of(None, 1.0e8) == rotation.DIRECTION_NEUTRAL


def test_rotation_states_cover_four_cases():
    assert rotation.rotation_state(1, -1, 80.0, 1.0e8) == rotation.STATE_MAIN
    assert rotation.rotation_state(6, -2, 55.0, 1.0e8) == rotation.STATE_RELAY
    assert rotation.rotation_state(9, 2, 55.0, -1.0e8) == rotation.STATE_FADE
    assert rotation.rotation_state(9, 0, 55.0, -1.0e8) == rotation.STATE_WATCH


def test_rotation_score_is_bounded_and_monotonic():
    low = rotation.rotation_score(20.0, -5.0e8, 20.0, 2, 1.0e9)
    high = rotation.rotation_score(80.0, 5.0e8, 80.0, -2, 1.0e9)
    assert 0.0 <= low <= 100.0 and 0.0 <= high <= 100.0
    assert high > low
    assert rotation.rotation_score(None, None, None, None, 1.0) == pytest.approx(
        0.45 * 0 + 0.25 * 50 + 0.15 * 50 + 0.15 * 50, abs=0.1
    )


def test_rank_delta_direction():
    assert rotation.rank_delta(2, 6) == -4
    assert rotation.rank_delta(6, 2) == 4
    assert rotation.rank_delta(None, 2) is None


def test_enrich_uses_previous_ranks():
    current = _rows(_row("半导体", 2.0, 1.0e8, 1.0e8), _row("银行", 0.5, 1.0e7, 1.0e7))
    previous = [{"sector_name": "半导体", "rank": 5}, {"sector_name": "银行", "rank": 1}]
    enriched = {item["sector_name"]: item for item in rotation.enrich(current, previous)}
    assert enriched["半导体"]["prev_rank"] == 5
    assert enriched["半导体"]["rank_delta"] == -4
    assert enriched["银行"]["rank_delta"] == 1


def test_trend_rows_width_matches_mock_scale():
    bars = rotation.trend_rows(rotation.demo_rows())
    widths = {bar["sector_name"]: bar["width"] for bar in bars}
    assert widths["计算机"] == pytest.approx(46.0)
    assert widths["半导体"] == pytest.approx(38.0)
    assert widths["有色金属"] == pytest.approx(24.0)
    assert widths["房地产"] == pytest.approx(31.5)
    assert all(bar["width"] <= rotation.TREND_MAX_WIDTH for bar in bars)
    assert [bar["side"] for bar in bars[:5]] == ["up"] * 5
    assert [bar["side"] for bar in bars[5:]] == ["down"] * 3


def test_flow_ranking_has_three_up_and_three_down():
    ranking = rotation.flow_ranking(rotation.demo_rows())
    assert len(ranking) == 6
    assert [item["sector_name"] for item in ranking[:3]] == ["计算机", "半导体", "有色金属"]
    assert all(item["net_inflow_5d"] < 0 for item in ranking[3:])
    assert ranking[0]["driver"].startswith("领涨")
    assert "走弱" in ranking[3]["driver"]


def test_signals_group_by_theme_and_sum_members():
    signals = rotation.signals(rotation.demo_rows())
    assert [item["title"] for item in signals] == ["科技成长接棒", "金融地产资金外流"]
    assert signals[0]["direction"] == rotation.DIRECTION_BULL
    assert signals[1]["direction"] == rotation.DIRECTION_BEAR
    assert signals[0]["amount"] == pytest.approx(4.17e9)
    assert signals[1]["amount"] == pytest.approx(-6.8e8)
    assert signals[0]["tone"] == "rose" and signals[1]["tone"] == "emerald"


def test_signals_fall_back_to_sector_names_without_theme():
    rows = _rows(_row("半导体", 2.0, 1.0e8, 1.0e8), _row("银行", -2.0, -1.0e8, -1.0e8))
    signals = rotation.signals(rows)
    assert signals[0]["title"] == "半导体资金净流入居前"
    assert signals[1]["title"] == "银行资金净流出"


def test_summarize_counts_directions_and_levels():
    summary = rotation.summarize(rotation.demo_rows())
    assert summary["total"] == 18
    assert summary["bull"] + summary["bear"] + summary["neutral"] == 18
    assert summary["up"] + summary["down"] <= 18
    assert sum(summary["levels"].values()) == 18
    assert 0.0 <= summary["average_heat"] <= 100.0


def test_sector_card_keeps_none_for_missing_values():
    card = rotation.sector_card(
        {
            "sector_name": "缺值板块",
            "sector_code": "BK9999",
            "change_pct": None,
            "net_inflow": None,
            "heat": 50.0,
            "detail": {"heat_level": "温和"},
        }
    )
    assert card["change_pct"] is None and card["net_inflow_5d"] is None
    assert card["heat_level"] == "温和"
    assert card["direction"] == rotation.DIRECTION_NEUTRAL


def test_build_payload_orders_sectors_by_heat_rank():
    rows = rotation.demo_rows()
    payload = rotation.build_payload("2026-03-03", rows)
    assert payload["status"] == heat.STATUS_SUCCESS
    assert [item["rank"] for item in payload["sectors"]] == list(range(1, 19))
    assert payload["sectors"][0]["sector_name"] == "计算机"
    assert len(payload["rotation_trend"]) == 8
    assert len(payload["flow_ranking"]) == 6
    assert payload["weights"]["change_pct"] == pytest.approx(0.47)
    assert len(payload["levels"]) == 5


def test_empty_payload_has_no_numbers():
    payload = rotation.empty_payload("", "无数据")
    assert payload["status"] == heat.STATUS_EMPTY
    assert payload["sectors"] == [] and payload["rotation_trend"] == []
    assert payload["summary"]["total"] == 0


def test_demo_payload_is_deterministic():
    first = rotation.demo_payload()
    second = rotation.demo_payload()
    assert first == second
    assert first["demo"] is True
    assert first["trade_date"] == rotation.DEMO_TRADE_DATE
