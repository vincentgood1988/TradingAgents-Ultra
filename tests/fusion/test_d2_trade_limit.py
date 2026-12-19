"""D2 需求 6：下单门禁单笔上限 50 万（日累计不低于单笔），股数规则不动。

读数口径：18 万单笔在默认上限下过 ③ 闸；运营端把上限改成 1000 后同一单被拒且文案带出
当前上限值；1 股仍被 100 股整数倍挡回、文案不变。
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from fusion.trading import gates
from fusion.trading.order import TradingService

#: 一笔人工限价买单（贵州茅台 100 股 @1800 = 18 万，与需求 6 的实际场景同一个数）。
BIG_BUY = {
    "symbol": "600519",
    "side": "buy",
    "qty": 100,
    "price": 1800.0,
    "confirm_token": "confirm-token-0001",
}


def test_default_caps_are_five_hundred_thousand():
    """五处默认值同步：③ 的 default、DEFAULT_STATE、registry、loader 都是 50 万。"""
    from fusion.config import loader, registry

    spec = next(item for item in gates.GATES if item["code"] == "③")
    assert spec["default"]["max_order"] == 500000.0
    assert gates.DEFAULT_STATE["max_order"] == 500000.0
    assert registry.CONFIG_ITEMS["FUSION_TRADE_MAX_ORDER"]["default"] == 500000
    assert loader.DEFAULT_ENV["FUSION_TRADE_MAX_ORDER"] == "500000"


def test_daily_cap_is_not_below_the_single_order_cap():
    """日累计不得小于单笔：日累计更小时，单笔上限永远轮不到生效（配大了也是假的）。"""
    spec = next(item for item in gates.GATES if item["code"] == "③")
    assert gates.DEFAULT_STATE["max_daily"] >= gates.DEFAULT_STATE["max_order"]
    assert spec["default"]["max_daily"] >= spec["default"]["max_order"]


def test_a_180000_order_passes_the_amount_gate():
    """茅台 100 股 ≈ 18 万：默认上限 50 万下过 ③ 闸。"""
    decision = gates.evaluate(BIG_BUY, {"live_enabled": True}, {})
    assert decision.amount == 180000.0
    assert decision.allowed is True
    assert decision.mode == "sim"


def test_operator_lowering_the_cap_rejects_the_same_order():
    """运营端把上限改成 1000 后，同一笔 18 万立刻被拒，文案带出当前上限值。"""
    from fusion.config import registry, reload_config

    registry.save_overrides({"FUSION_TRADE_MAX_ORDER": "1000"})
    try:
        state = gates.state_from_config(reload_config())
        decision = gates.evaluate(BIG_BUY, dict(state, live_enabled=True), {})
    finally:
        registry.clear_overrides()
        reload_config()
    assert state["max_order"] == 1000.0
    assert decision.allowed is False
    assert {item.code for item in decision.checks if not item.passed} == {"③"}
    assert "单笔金额 ¥180,000.00 超出上限 ¥1,000.00" in decision.reason


def test_one_share_is_still_refused_by_the_lot_size_rule(trading_engine):
    """1 股仍被拒，文案不变：本批只动金额上限，不动 100 股整数倍这条规则。"""
    service = TradingService(engine=trading_engine)
    with pytest.raises(HTTPException) as caught:
        service.submit("u1", dict(BIG_BUY, qty=1))
    assert caught.value.status_code == 400
    assert caught.value.detail == "数量需为 100 股的整数倍"
