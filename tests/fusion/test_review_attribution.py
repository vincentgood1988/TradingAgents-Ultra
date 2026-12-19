"""三维归因：维度清单、方向归一、四值判定与逐分析师对照。"""

from __future__ import annotations

from fusion.review import attribution

REPORT_BULL = {
    "decision": "BUY",
    "direction": "看多",
    "confidence": 80,
    "target_price": 12.0,
    "stop_loss_price": 9.0,
    "analyst_traces": [
        {"agent": "市场分析", "verdict": "看多", "key_finding": "放量"},
        {"agent": "基本面分析", "verdict": "看空", "key_finding": "毛利下滑"},
    ],
}


def _row(ret, report=None, **extra):
    row = {
        "trade_id": 11,
        "symbol": "600519",
        "price": 12.0,
        "cost_price": 10.0,
        "return_pct": ret,
        "holding_days": 3,
        "close_date": "2026-09-06",
        "report": report,
        "pool": None,
        "event": None,
        "market_phase": None,
    }
    row.update(extra)
    return row


def test_three_dimensions_are_declared():
    assert sorted(attribution.DIMENSIONS) == ["analyst", "market_phase", "strategy"]
    assert attribution.DIMENSIONS["strategy"]["label"] == "按选股策略"


def test_stance_normalisation():
    assert attribution.stance_of("看多") == "bull"
    assert attribution.stance_of("偏多") == "bull"
    assert attribution.stance_of("看空") == "bear"
    assert attribution.stance_of("中性") == "neutral"
    assert attribution.stance_of("HOLD") == "neutral"
    assert attribution.stance_of("") is None


def test_verdict_right_when_direction_and_result_agree():
    detail = attribution.verdict_of(_row(20.0, REPORT_BULL))
    assert detail["verdict"] == "right"
    assert "+20.00%" in detail["reason"]
    assert "看多" in detail["expected"]
    assert "12.00" in detail["expected"]


def test_verdict_wrong_when_direction_and_result_oppose():
    assert attribution.verdict_of(_row(-10.0, REPORT_BULL))["verdict"] == "wrong"


def test_verdict_partial_inside_flat_band():
    detail = attribution.verdict_of(_row(0.2, REPORT_BULL))
    assert detail["verdict"] == "partial"
    assert "持平" in detail["reason"]


def test_verdict_unknown_without_report():
    detail = attribution.verdict_of(_row(8.0, None))
    assert detail["verdict"] == "unknown"
    assert "手动下单" in detail["reason"]
    assert detail["expected"] == "无分析来源（手动下单）"


def test_verdict_unknown_when_return_cannot_be_computed():
    detail = attribution.verdict_of(_row(None, REPORT_BULL))
    assert detail["verdict"] == "unknown"
    assert "在先买入" in detail["reason"]


def test_analyst_traces_are_matched_individually():
    detail = attribution.verdict_of(_row(20.0, REPORT_BULL))
    matched = {item["agent"]: item["matched"] for item in detail["analyst_json"]}
    assert matched == {"市场分析": "right", "基本面分析": "wrong"}


def test_market_phase_groups_keep_fixed_order():
    rows = [
        _row(5.0, market_phase="衰退"),
        _row(-5.0, market_phase="复苏"),
        _row(1.0, market_phase=None),
    ]
    groups = attribution.group_summary("market_phase", rows)
    assert [item["key"] for item in groups] == ["复苏", "衰退", "未识别"]


def test_strategy_groups_carry_pool_labels():
    rows = [
        _row(5.0, pool={"id": 1, "strategy_id": "main_force", "strategy_name": "主力选股"}),
        _row(-2.0, pool={"id": 2, "strategy_id": "main_force", "strategy_name": "主力选股"}),
        _row(1.0),
    ]
    groups = {item["label"]: item for item in attribution.group_summary("strategy", rows)}
    assert groups["主力选股"]["trade_count"] == 2
    assert groups["无候选池来源"]["trade_count"] == 1


def test_analyst_group_reports_stance_hit_rate():
    rows = [_row(5.0, REPORT_BULL), _row(-5.0, REPORT_BULL)]
    group = {item["key"]: item for item in attribution.group_summary("analyst", rows)}["市场分析"]
    assert group["stance_decided"] == 2
    assert group["stance_hit_rate"] == 50.0


def test_build_attributions_stays_traceable():
    rows = [_row(20.0, REPORT_BULL), _row(-8.0, None)]
    items = attribution.build_attributions(rows)
    assert [item["trade_id"] for item in items] == [11, 11]
    assert [item["verdict"] for item in items] == ["right", "unknown"]
    assert isinstance(items[0]["analyst_json"], list)


def test_unknown_dimension_is_rejected():
    try:
        attribution.group_summary("symbol", [])
    except KeyError as exc:
        assert "symbol" in str(exc)
    else:  # pragma: no cover - 不允许静默通过
        raise AssertionError("未知维度应抛错")
