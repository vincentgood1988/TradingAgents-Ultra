"""九道闸门：可枚举、默认全关、双开关串联、强制项不可关闭、截断与熔断口径。"""

from __future__ import annotations

from fusion.trading.gates import DEFAULT_STATE, GATES, describe, evaluate, state_from_config

#: 一笔人工限价单（含满足④ 的一次性确认凭据）。
MANUAL_ORDER = {
    "symbol": "600519",
    "side": "buy",
    "qty": 100,
    "price": 10.0,
    "confirm_token": "confirm-token-0001",
}

#: 一笔盯盘触发的自动单（带 ⑨ 要求的溯源字段）。
AUTO_ORDER = {
    "symbol": "600519",
    "side": "buy",
    "qty": 100,
    "price": 10.0,
    "source": "auto",
    "watch_id": 11,
    "event_id": 22,
}

#: 两个开关都打开、且已显式选择实盘的状态。
LIVE_STATE = {
    "live_enabled": True,
    "mode": "live",
    "auto_execute": True,
}


def _failed_codes(decision) -> set:
    return {item.code for item in decision.checks if not item.passed}


def test_nine_gates_enumerable():
    assert len(GATES) == 9
    assert [item["code"] for item in GATES] == ["①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨"]
    assert len({item["key"] for item in GATES}) == 9


def test_default_state_closed_and_sim():
    assert DEFAULT_STATE["live_enabled"] is False
    assert DEFAULT_STATE["mode"] == "sim"
    assert DEFAULT_STATE["auto_execute"] is False
    assert DEFAULT_STATE["position_pct_max"] == 20


def test_forced_gates_are_confirm_and_audit():
    forced = {item["code"] for item in GATES if item["force"]}
    assert forced == {"④", "⑨"}


def test_default_config_rejects_every_order():
    decision = evaluate(MANUAL_ORDER)
    assert decision.allowed is False
    assert decision.is_sim is True
    assert _failed_codes(decision) == {"①"}
    assert decision.reason.startswith("闸门①")


def test_dual_switch_auto_rejected_when_live_switch_off():
    decision = evaluate(AUTO_ORDER, {"auto_execute": True}, {})
    assert decision.allowed is False
    assert "①" in _failed_codes(decision)
    assert decision.mode == "sim"


def test_dual_switch_auto_rejected_when_auto_switch_off():
    decision = evaluate(AUTO_ORDER, {"live_enabled": True}, {})
    assert decision.allowed is False
    assert _failed_codes(decision) == {"⑤"}
    assert decision.mode == "sim"


def test_auto_order_allowed_only_with_both_switches():
    decision = evaluate(AUTO_ORDER, LIVE_STATE, {})
    assert decision.allowed is True
    assert decision.mode == "live"
    assert decision.is_sim is False


def test_confirmation_cannot_be_disabled():
    state = dict(DEFAULT_STATE, live_enabled=True, confirm_required=False)
    missing = dict(MANUAL_ORDER)
    missing.pop("confirm_token")
    decision = evaluate(missing, state, {})
    assert decision.allowed is False
    assert _failed_codes(decision) == {"④"}
    assert "不可关闭" in next(item.detail for item in decision.checks if item.code == "④")


def test_confirm_token_cannot_be_reused():
    decision = evaluate(MANUAL_ORDER, {"live_enabled": True}, {"confirm_token_used": True})
    assert decision.allowed is False
    assert _failed_codes(decision) == {"④"}


def test_amount_over_max_order_rejected():
    # 60 万 > 默认单笔上限 50 万：拒单文案里要带出当前上限值，只说「超限」判断不了该调哪个数。
    decision = evaluate(dict(MANUAL_ORDER, qty=100, price=6000.0), {"live_enabled": True}, {})
    assert decision.allowed is False
    assert _failed_codes(decision) == {"③"}
    assert "单笔金额" in decision.reason
    assert "500,000.00" in decision.reason


def test_daily_amount_limit_rejected():
    decision = evaluate(MANUAL_ORDER, {"live_enabled": True}, {"today_amount": 499500.0})
    assert decision.allowed is False
    assert _failed_codes(decision) == {"③"}


def test_position_cap_truncates_to_lot_aligned_qty():
    order = dict(AUTO_ORDER, qty=50000, price=10.0)
    state = dict(LIVE_STATE, max_order=1000000.0, max_daily=1000000.0)
    decision = evaluate(order, state, {"total_assets": 100000.0})
    assert decision.allowed is True
    assert decision.qty == 2000
    assert decision.qty % 100 == 0
    assert decision.adjustments[0]["gate"] == "⑦"
    assert decision.adjustments[0]["from_qty"] == 50000


def test_auto_order_requires_trace_fields():
    order = dict(AUTO_ORDER)
    order.pop("watch_id")
    decision = evaluate(order, LIVE_STATE, {})
    assert decision.allowed is False
    assert _failed_codes(decision) == {"⑨"}


def test_daily_auto_order_limit_rejects():
    decision = evaluate(AUTO_ORDER, LIVE_STATE, {"auto_orders_today": 10})
    assert decision.allowed is False
    assert _failed_codes(decision) == {"⑧"}


def test_manual_order_ignores_auto_counters():
    decision = evaluate(MANUAL_ORDER, {"live_enabled": True}, {"auto_orders_today": 10})
    assert decision.allowed is True


def test_describe_lists_nine_rows_in_order():
    rows = describe(DEFAULT_STATE)
    assert len(rows) == 9
    assert [row["code"] for row in rows] == ["①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨"]
    assert [row["code"] for row in rows if row["force"]] == ["④", "⑨"]
    assert rows[1]["value"] == "模拟盘"
    # 批次 2A 删掉 ④ 的配置项之后，这道闸的上屏读数一个字都不能变（T2-8 验收 2）。
    assert rows[3]["config_key"] == ""
    assert rows[3]["value"] == "强制开启，不可关闭"


def test_state_from_config_keeps_forced_items_on():
    # B19 配置分层：开关键只认数据库覆盖层，不再读环境变量，故改用 save_overrides 喂值。
    from fusion.config import registry, reload_config

    registry.save_overrides({"FUSION_ENABLE_TRADING": "true"})
    try:
        state = state_from_config(reload_config())
    finally:
        registry.clear_overrides()
        reload_config()
    assert state["live_enabled"] is True
    assert state["confirm_required"] is True
    assert state["audit"] is True


def test_market_order_amount_uses_reference_price():
    """市价单委托价为 0 时，风控金额按实时参考价折算，闸门③ 不漏判。"""
    order = dict(MANUAL_ORDER, price=0.0, price_type="market", risk_price=6000.0)
    decision = evaluate(order, {"live_enabled": True}, {})
    assert decision.allowed is False
    assert _failed_codes(decision) == {"③"}
    assert decision.amount == 600000.0
    assert decision.risk_price == 6000.0
    assert "单笔金额 ¥600,000.00" in decision.reason


def test_market_order_without_reference_price_is_rejected():
    """没有参考价的市价单不放行：金额恒为 0 会让单笔与日累计两道闸静默失效。"""
    order = dict(MANUAL_ORDER, price=0.0, price_type="market")
    decision = evaluate(order, {"live_enabled": True}, {"today_amount": 0.0})
    assert decision.allowed is False
    assert _failed_codes(decision) == {"③"}
    assert decision.amount == 0.0
    assert "实时参考价" in decision.reason
    assert decision.risk_price is None


def test_limit_order_amount_still_uses_the_order_price():
    """限价单口径不变：仍按委托价算金额，快照里记的参考价就是委托价本身。"""
    order = dict(MANUAL_ORDER, price=10.0)
    decision = evaluate(order, {"live_enabled": True}, {})
    assert decision.allowed is True
    assert decision.amount == 1000.0
    assert decision.risk_price == 10.0
