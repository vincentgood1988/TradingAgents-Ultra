"""下单通道入口守卫：市价单没有有效保护价时，委托在离开本服务前就被拒，通道一次都不调用。

守卫不是主判据（主判据在 ``_normalize_order``），它是出服务前的最后一道安全网：
触发时必须同时做到三件事——抛 400、留一条 ``status='rejected'`` 的拒单审计、通道一次都不调用。
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from fusion.config import registry, reload_config
from fusion.trading import audit
from fusion.trading import broker as broker_module
from fusion.trading.order import (
    _PROTECTION_PRICE_MISSING,
    TradingService,
    _has_protection_price,
)

#: 守卫用例统一使用的账户：拒单审计行必须记在这个 user_id 上。
GUARD_USER = "u-guard"


class StubChannel:
    """只数调用次数的通道桩：任何一次 buy_stock / sell_stock 都会被记下来。"""

    def __init__(self):
        self.buy_calls = []
        self.sell_calls = []

    def buy_stock(self, symbol, qty, price, price_type="limit"):
        self.buy_calls.append({"symbol": symbol, "qty": qty, "price": price, "price_type": price_type})
        return {"status": "submitted", "order_id": "stub-buy-1"}

    def sell_stock(self, symbol, qty, price, price_type="limit"):
        self.sell_calls.append({"symbol": symbol, "qty": qty, "price": price, "price_type": price_type})
        return {"status": "submitted", "order_id": "stub-sell-1"}


def _market_order(**overrides):
    order = {
        "symbol": "600519.SH",
        "side": "buy",
        "qty": 100,
        "price": 0.0,
        "price_type": "market",
        "source": "manual",
    }
    order.update(overrides)
    return order


def _limit_order(**overrides):
    order = {
        "symbol": "600519.SH",
        "side": "buy",
        "qty": 100,
        "price": 12.5,
        "price_type": "limit",
        "source": "manual",
    }
    order.update(overrides)
    return order


def _place(channel, order):
    """直调出口：账户随委托一起传入，守卫触发时这条拒单才落得到审计表里。"""
    return TradingService()._place(GUARD_USER, channel, order, order["qty"])


@pytest.fixture
def channel():
    return StubChannel()


def test_market_order_without_risk_price_is_rejected(channel):
    """市价单没带 risk_price：直接调 _place 也拒单，错误码沿用下单拒绝的 400。"""
    with pytest.raises(HTTPException) as caught:
        _place(channel, _market_order())
    assert caught.value.status_code == 400
    assert "保护价缺失" in caught.value.detail


def test_market_order_without_risk_price_never_reaches_the_channel(channel):
    """拒单不能只体现在异常上：通道的买入与卖出都必须一次都没被调用。"""
    with pytest.raises(HTTPException):
        _place(channel, _market_order())
    assert channel.buy_calls == []
    assert channel.sell_calls == []


def test_market_sell_without_risk_price_never_reaches_the_channel(channel):
    """卖出方向同样守：没有保护价就不许调 sell_stock。"""
    with pytest.raises(HTTPException) as caught:
        _place(channel, _market_order(side="sell"))
    assert caught.value.status_code == 400
    assert "保护价缺失" in caught.value.detail
    assert channel.sell_calls == []
    assert channel.buy_calls == []


def test_market_order_with_zero_risk_price_never_reaches_the_channel(channel):
    """risk_price = 0 就是一笔 0 价委托，必须在出服务前拦住。"""
    with pytest.raises(HTTPException) as caught:
        _place(channel, _market_order(risk_price=0.0))
    assert caught.value.status_code == 400
    assert "保护价缺失" in caught.value.detail
    assert channel.buy_calls == []


@pytest.mark.parametrize(
    "risk_price",
    [
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="inf"),
        pytest.param(-8.0, id="negative"),
        pytest.param("not-a-number", id="text"),
        pytest.param(None, id="none"),
    ],
)
def test_market_order_with_invalid_risk_price_never_reaches_the_channel(channel, risk_price):
    """NaN、无穷、负数、非数字、空值一律按「没有保护价」处理。"""
    with pytest.raises(HTTPException) as caught:
        _place(channel, _market_order(risk_price=risk_price))
    assert caught.value.status_code == 400
    assert "保护价缺失" in caught.value.detail
    assert "行情" not in caught.value.detail
    assert channel.buy_calls == []
    assert channel.sell_calls == []


def test_market_order_with_valid_risk_price_reaches_the_channel(channel):
    """有有效保护价就照旧下单，通道拿到的价格就是这个参考价。"""
    result = _place(channel, _market_order(risk_price=48.6))
    assert result["status"] == "submitted"
    assert len(channel.buy_calls) == 1
    assert channel.sell_calls == []
    call = channel.buy_calls[0]
    assert call["symbol"] == "600519.SH"
    assert call["qty"] == 100
    assert call["price"] == 48.6
    assert call["price_type"] == "market"


def test_market_sell_with_valid_risk_price_reaches_the_channel(channel):
    """卖出同理：保护价原样传给卖出通道。"""
    result = _place(channel, _market_order(side="sell", risk_price=48.6))
    assert result["status"] == "submitted"
    assert len(channel.sell_calls) == 1
    assert channel.buy_calls == []
    call = channel.sell_calls[0]
    assert call["price"] == 48.6
    assert call["price_type"] == "market"


def test_limit_order_still_forwards_the_order_price_verbatim(channel):
    """限价单价格原样传给通道，价格类型字段也原样传。"""
    result = _place(channel, _limit_order(price=12.5))
    assert result["status"] == "submitted"
    assert len(channel.buy_calls) == 1
    call = channel.buy_calls[0]
    assert call["price"] == 12.5
    assert call["price_type"] == "limit"


def test_limit_order_ignores_risk_price_like_before(channel):
    """限价单不读 risk_price：即便带着 0，传给通道的仍是委托价，与改前一致。"""
    result = _place(channel, _limit_order(price=7.0, risk_price=0.0))
    assert result["status"] == "submitted"
    assert len(channel.buy_calls) == 1
    assert channel.buy_calls[0]["price"] == 7.0
    assert channel.buy_calls[0]["price_type"] == "limit"


def test_guard_applies_when_market_type_is_uppercase_or_padded(channel):
    """price_type 写成 ``MARKET`` 或带空格，同样按市价单守。"""
    for price_type in ("MARKET", " market "):
        with pytest.raises(HTTPException) as caught:
            _place(channel, _market_order(price_type=price_type))
        assert "保护价缺失" in caught.value.detail
    assert channel.buy_calls == []
    assert channel.sell_calls == []


def test_guard_holds_for_orders_built_outside_submit(channel):
    """结构守卫的口径：order 不是 _normalize_order 造的，一样到不了通道。"""
    bare = {"symbol": "600519.SH", "side": "buy", "qty": 100, "price_type": "market"}
    with pytest.raises(HTTPException) as caught:
        _place(channel, bare)
    assert "保护价缺失" in caught.value.detail
    assert channel.buy_calls == []
    assert channel.sell_calls == []


def test_protection_price_predicate_accepts_only_positive_finite_numbers():
    """守卫的唯一判据：只有正的有限数算有效保护价。"""
    assert _has_protection_price(0.01) is True
    assert _has_protection_price(0.0) is False
    assert _has_protection_price(-1.0) is False
    assert _has_protection_price(float("nan")) is False
    assert _has_protection_price(float("inf")) is False
    assert _has_protection_price(float("-inf")) is False


# ---------------------------------------------------------------- 拒单审计（B7-FIX2）


@pytest.fixture(autouse=True)
def clean_sim_channel():
    broker_module.reset_sim_channels()
    yield
    broker_module.reset_sim_channels()


@pytest.fixture
def gate_config():
    """按需写闸门配置键；用例结束清空覆盖层，不留跨用例状态。"""
    def _apply(**values):
        registry.save_overrides({key: str(value) for key, value in values.items()})
        reload_config()

    yield _apply
    registry.clear_overrides()
    reload_config()


@pytest.fixture
def service(trading_engine):
    """带临时库的服务：拒单审计写进 trading_engine，不落开发库。"""
    return TradingService(engine=trading_engine)


def _rejected_rows(engine, user_id=GUARD_USER):
    return [row for row in audit.list_trades(user_id, engine=engine) if row["status"] == "rejected"]


def _assert_guard_rejection(service, channel, engine, order):
    """守卫触发必须同时满足：400、恰好一条拒单审计、通道零调用。"""
    with pytest.raises(HTTPException) as caught:
        service._place(GUARD_USER, channel, order, order["qty"])
    assert caught.value.status_code == 400
    assert caught.value.detail == _PROTECTION_PRICE_MISSING
    assert channel.buy_calls == []
    assert channel.sell_calls == []
    rows = _rejected_rows(engine)
    assert len(rows) == 1
    row = rows[0]
    assert row["user_id"] == GUARD_USER
    assert row["status"] == "rejected"
    assert row["error_msg"] == _PROTECTION_PRICE_MISSING
    assert row["order_id"] is None
    assert row["price"] == 0.0
    assert row["price_type"] == "market"
    assert row["gates"] == []
    return row


def test_market_without_risk_price_is_audited_as_a_rejection(service, channel, trading_engine):
    """第 1 条：市价 + 无 risk_price，拒单留痕且通道零调用。"""
    _assert_guard_rejection(service, channel, trading_engine, _market_order())


def test_market_with_zero_risk_price_is_audited_as_a_rejection(service, channel, trading_engine):
    """第 2 条：risk_price = 0 同样拒单留痕、通道零调用。"""
    _assert_guard_rejection(service, channel, trading_engine, _market_order(risk_price=0.0))


@pytest.mark.parametrize(
    "risk_price",
    [
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="inf"),
        pytest.param(float("-inf"), id="negative-inf"),
    ],
)
def test_market_with_non_finite_risk_price_is_audited_as_a_rejection(
    service, channel, trading_engine, risk_price
):
    """第 3 条：保护价非有限数（NaN / inf / -inf）同样拒单留痕、通道零调用。"""
    _assert_guard_rejection(service, channel, trading_engine, _market_order(risk_price=risk_price))


def test_market_with_valid_risk_price_leaves_no_rejection_record(service, channel, trading_engine):
    """第 4 条：正常保护价照旧下单，一条拒单记录都不该有。"""
    result = service._place(GUARD_USER, channel, _market_order(risk_price=48.6), 100)
    assert result["status"] == "submitted"
    assert len(channel.buy_calls) == 1
    assert channel.buy_calls[0]["price"] == 48.6
    assert _rejected_rows(trading_engine) == []


def test_limit_order_keeps_its_behaviour_and_leaves_no_rejection_record(service, channel, trading_engine):
    """第 5 条：限价单不读 risk_price、价格原样透传，也不因守卫多出拒单记录。"""
    result = service._place(GUARD_USER, channel, _limit_order(price=7.0, risk_price=0.0), 100)
    assert result["status"] == "submitted"
    assert len(channel.buy_calls) == 1
    assert channel.buy_calls[0]["price"] == 7.0
    assert channel.buy_calls[0]["price_type"] == "limit"
    assert channel.sell_calls == []
    assert _rejected_rows(trading_engine) == []


def test_submit_threads_its_user_id_into_the_guard_rejection(
    service, trading_engine, monkeypatch, gate_config
):
    """第 6 条：submit 必须把真实下单账户交给 _place，守卫拒单才记在对的人名下。

    闸门③ 会先拦住「市价单没有参考价」，所以这里在调用点把参考价换成 0 —— 模拟将来
    某个新增调用点绕过校验、带着 0 价委托进到出口的形态（闸门按原价放行，守卫必须兜住）。
    """
    gate_config(
        FUSION_ENABLE_TRADING="true",
        FUSION_TRADE_MAX_ORDER="100000",
        FUSION_TRADE_MAX_DAILY="100000",
    )
    monkeypatch.setattr("fusion.trading.order.realtime_price", lambda symbol: 50.0)
    seen = {}
    real_place = TradingService._place

    def _spy(self, user_id, channel, order, qty):
        seen["user_id"] = user_id
        return real_place(self, user_id, channel, dict(order, risk_price=0.0), qty)

    monkeypatch.setattr(TradingService, "_place", _spy)
    with pytest.raises(HTTPException) as caught:
        service.submit(
            GUARD_USER,
            {
                "symbol": "600519.SH",
                "side": "buy",
                "qty": 100,
                "price": 0.0,
                "price_type": "market",
                "confirm_token": "guard-bypass-token-0001",
            },
        )
    assert seen["user_id"] == GUARD_USER
    assert caught.value.status_code == 400
    assert caught.value.detail == _PROTECTION_PRICE_MISSING
    rows = audit.list_trades(GUARD_USER, engine=trading_engine)
    assert [row["status"] for row in rows] == ["rejected"]
    assert rows[0]["user_id"] == GUARD_USER
    assert rows[0]["error_msg"] == _PROTECTION_PRICE_MISSING
    assert broker_module.sim_channel(GUARD_USER).get_orders() == []


def test_guard_docstring_says_it_is_the_last_safety_net():
    """守卫是安全网而不是死代码：注释必须写明定位与主判据，避免被后人删掉。"""
    doc = TradingService._place.__doc__ or ""
    assert "安全网" in doc
    assert "主判据" in doc
    assert "_normalize_order" in doc
    assert "0 价委托" in doc
