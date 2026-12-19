"""B7-FIX：订单价格有限性 —— NaN / Inf 不得穿透下单校验、出口守卫与风控闸门。

三层口径（与实现一一对应）：

1. 入口模型 ``OrderRequest.price`` 用 ``allow_inf_nan=False`` 拒绝非有限数，不做任何降级；
2. ``_normalize_order`` 的限价分支用 ``_has_protection_price``（有限且 > 0）判定，
   文案沿用既有的「价格必须大于 0」；
3. 出口守卫 ``_place`` 对**所有**价格类型都做保护价判定；
4. 闸门③ 不依赖调用方守卫：金额非有限时必须明确拒单并给出可读原因，
   既不静默按 0 放行，也不把非有限值降级成 0 / 上次价 / 昨收价。
"""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api.fusion import deps
from api.fusion.router import router as fusion_router
from api.fusion.trading import OrderRequest, get_trading_service
from fusion.config import registry, reload_config
from fusion.trading import audit
from fusion.trading import broker as broker_module
from fusion.trading.gates import evaluate
from fusion.trading.order import _PROTECTION_PRICE_MISSING, TradingService, _as_float

#: 一笔人工限价单：价格按用例覆盖。
LIMIT_PAYLOAD = {
    "symbol": "600519.SH",
    "side": "buy",
    "qty": 100,
    "price": 12.34,
    "price_type": "limit",
    "confirm_token": "finite-token-0001",
}

#: 一笔人工市价单：价格框提交上来就是 0，风控价取实时参考价。
MARKET_PAYLOAD = {
    "symbol": "600519.SH",
    "side": "buy",
    "qty": 100,
    "price": 0.0,
    "price_type": "market",
    "confirm_token": "finite-token-0002",
}

#: 闸门状态：① 打开、③ 上限放到足够大，好让用例只验「价格有限性」这一件事。
OPEN_STATE = {"live_enabled": True, "max_order": 1e9, "max_daily": 1e9}


def _payload(base, **overrides):
    payload = dict(base)
    payload.update(overrides)
    return payload


def _trades(engine, user_id="u1"):
    return audit.list_trades(user_id, engine=engine)


def _rejected(engine, user_id="u1"):
    return [row for row in _trades(engine, user_id) if row["status"] == "rejected"]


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
def trading_on(gate_config):
    """① 实盘开关打开，③ 单笔与日累计上限放到 1e9：只有价格会成为拒单原因。"""
    gate_config(
        FUSION_ENABLE_TRADING="true",
        FUSION_TRADE_MAX_ORDER="1000000000",
        FUSION_TRADE_MAX_DAILY="1000000000",
    )


@pytest.fixture
def service(trading_engine):
    return TradingService(engine=trading_engine)


def _client(engine):
    app = FastAPI()
    app.include_router(fusion_router)
    app.dependency_overrides[get_trading_service] = lambda: TradingService(engine=engine)
    app.dependency_overrides[deps.require_user] = lambda: SimpleNamespace(id="u1")
    return TestClient(app)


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


NON_FINITE = (
    pytest.param(float("nan"), id="nan"),
    pytest.param(float("inf"), id="inf"),
    pytest.param(float("-inf"), id="negative-inf"),
)


# ---------------------------------------------------------------- ① 入口模型


@pytest.mark.parametrize("price", NON_FINITE)
def test_order_request_model_rejects_non_finite_price(price):
    """入口模型直接拒绝：NaN / inf / -inf 都进不了 OrderRequest，也不换成任何默认价。"""
    with pytest.raises(ValidationError) as caught:
        OrderRequest.model_validate(_payload(LIMIT_PAYLOAD, price=price))
    errors = caught.value.errors()
    assert [error["loc"] for error in errors] == [("price",)]
    assert errors[0]["type"] == "finite_number"


def test_order_request_model_still_accepts_finite_price():
    """反向断言：合法价照旧通过，模型不接受非有限数不等于收紧正常单。"""
    request = OrderRequest.model_validate(_payload(LIMIT_PAYLOAD, price=12.34))
    assert request.price == 12.34
    assert request.price_type == "limit"


@pytest.mark.parametrize("price", NON_FINITE)
def test_order_endpoint_refuses_non_finite_price(trading_engine, trading_on, price):
    """端点同样拒绝：请求在进入服务层之前就被挡下，不留审计行、不碰通道。"""
    response = _client(trading_engine).post(
        "/v1/fusion/trading/order", json=_payload(LIMIT_PAYLOAD, price=repr(price))
    )
    assert response.status_code >= 400
    assert response.status_code < 500
    assert _trades(trading_engine) == []
    assert broker_module.sim_channel("u1").get_orders() == []


# ---------------------------------------------------------------- ② 下单校验（限价分支）


@pytest.mark.parametrize("price", NON_FINITE)
def test_limit_order_with_non_finite_price_is_rejected(service, trading_engine, trading_on, price):
    """限价单价格必须「有限且大于 0」：NaN 与 ±Inf 一律拒单，文案沿用既有那句。"""
    with pytest.raises(HTTPException) as caught:
        service.submit("u1", _payload(LIMIT_PAYLOAD, price=price))
    assert caught.value.status_code == 400
    assert caught.value.detail == "价格必须大于 0"
    rows = _trades(trading_engine)
    assert [row["status"] for row in rows] == ["rejected"]
    assert rows[0]["error_msg"] == "价格必须大于 0"
    assert broker_module.sim_channel("u1").get_orders() == []


def test_limit_order_with_finite_price_is_still_accepted(service, trading_engine, trading_on):
    """反向断言：合法限价单必须仍然放行，金额按委托价折算，一位小数都不许走样。"""
    result = service.submit("u1", _payload(LIMIT_PAYLOAD, price=12.34))
    assert result["status"] == "success"
    assert result["trade"]["status"] == "filled"
    assert result["trade"]["price"] == 12.34
    assert result["trade"]["amount"] == 1234.0
    assert result["gate"]["amount"] == 1234.0
    assert math.isfinite(result["gate"]["amount"])
    assert _rejected(trading_engine) == []


def test_market_order_with_realtime_price_is_still_accepted(service, trading_engine, trading_on, monkeypatch):
    """反向断言：市价单正常取价路径不受影响，参考价与金额照旧落库。"""
    monkeypatch.setattr("fusion.trading.order.realtime_price", lambda symbol: 48.6)
    result = service.submit("u1", _payload(MARKET_PAYLOAD))
    assert result["status"] == "success"
    assert result["trade"]["amount"] == 4860.0
    assert result["gate"]["risk_price"] == 48.6
    assert result["gate"]["amount"] == 4860.0
    assert _rejected(trading_engine) == []


# ---------------------------------------------------------------- ③ 出口守卫（全价格类型）


@pytest.mark.parametrize("price", NON_FINITE)
def test_place_guard_rejects_non_finite_limit_price(service, trading_engine, price):
    """出口守卫覆盖全部价格类型：限价单带非有限价，直接调 _place 也到不了通道。"""
    channel = StubChannel()
    order = _payload(LIMIT_PAYLOAD, price=price)
    order.pop("confirm_token")
    with pytest.raises(HTTPException) as caught:
        service._place("u1", channel, order, order["qty"])
    assert caught.value.status_code == 400
    assert caught.value.detail == _PROTECTION_PRICE_MISSING
    assert channel.buy_calls == []
    assert channel.sell_calls == []
    rows = _trades(trading_engine)
    assert [row["status"] for row in rows] == ["rejected"]
    assert rows[0]["error_msg"] == _PROTECTION_PRICE_MISSING


def test_place_guard_still_forwards_a_finite_limit_price(service, trading_engine):
    """反向断言：限价单价格合法时守卫不误伤，价格原样透传、不留拒单记录。"""
    channel = StubChannel()
    order = _payload(LIMIT_PAYLOAD, price=12.34)
    order.pop("confirm_token")
    result = service._place("u1", channel, order, order["qty"])
    assert result["status"] == "submitted"
    assert channel.buy_calls[0]["price"] == 12.34
    assert channel.buy_calls[0]["price_type"] == "limit"
    assert _rejected(trading_engine) == []


# ---------------------------------------------------------------- ④ 风控闸侧


def _market_order(**overrides):
    order = {
        "symbol": "600519",
        "side": "buy",
        "qty": 100,
        "price": 0.0,
        "price_type": "market",
        "confirm_token": "confirm-token-0001",
    }
    order.update(overrides)
    return order


def _limit_order(**overrides):
    order = {
        "symbol": "600519",
        "side": "buy",
        "qty": 100,
        "price": 10.0,
        "confirm_token": "confirm-token-0001",
    }
    order.update(overrides)
    return order


def _failed_codes(decision):
    return {item.code for item in decision.checks if not item.passed}


@pytest.mark.parametrize("price", NON_FINITE)
def test_gate_three_rejects_non_finite_limit_price(price):
    """限价单风控价非有限时，闸门③ 必须明确拒单：不能按 0 算金额就静默放行。"""
    decision = evaluate(_limit_order(price=price), OPEN_STATE, {})
    assert decision.allowed is False
    assert _failed_codes(decision) == {"③"}
    assert "有限" in decision.reason
    assert decision.rejections[0]["code"] == "③"


@pytest.mark.parametrize("price", NON_FINITE)
def test_gate_three_rejects_non_finite_market_reference_price(price):
    """市价单参考价非有限时同理：不再按「超出上限」这种读不清的原因放过去。"""
    decision = evaluate(_market_order(risk_price=price), OPEN_STATE, {})
    assert decision.allowed is False
    assert _failed_codes(decision) == {"③"}
    assert "有限" in decision.reason


def test_gate_three_still_allows_a_finite_limit_amount():
    """反向断言：合法限价单闸门③ 仍然放行，金额与参考价一字不差。"""
    decision = evaluate(_limit_order(price=12.34), OPEN_STATE, {})
    assert decision.allowed is True
    assert decision.amount == 1234.0
    assert decision.risk_price == 12.34
    assert _failed_codes(decision) == set()


def test_gate_three_still_allows_a_market_order_with_a_finite_reference_price():
    """反向断言：市价单取到有限参考价时闸门③ 照旧放行。"""
    decision = evaluate(_market_order(risk_price=48.6), OPEN_STATE, {})
    assert decision.allowed is True
    assert decision.amount == 4860.0
    assert decision.risk_price == 48.6


def test_gate_three_keeps_the_zero_signal_for_a_market_order_without_reference_price():
    """既有语义不许改：市价单缺参考价仍返回 0，并据此拒单、risk_price 记 None。"""
    decision = evaluate(_market_order(), OPEN_STATE, {})
    assert decision.allowed is False
    assert _failed_codes(decision) == {"③"}
    assert decision.amount == 0.0
    assert "实时参考价" in decision.reason
    assert decision.risk_price is None


# ---------------------------------------------------------------- ⑤ 拒单审计的非有限值


@pytest.mark.parametrize("value", NON_FINITE)
def test_as_float_turns_non_finite_into_zero(value):
    """``_as_float`` 是公共取值口：非有限值按「没有值」落 0，非数字照旧落 0。"""
    assert _as_float(value) == 0.0
    assert math.isfinite(_as_float(value))


def test_as_float_keeps_finite_numbers_untouched():
    """反向断言：正常价一位小数都不许动，改的是非有限值那一支。"""
    assert _as_float(100.5) == 100.5
    assert _as_float("100.5") == 100.5
    assert _as_float(0) == 0.0
    assert _as_float(None) == 0.0
    assert _as_float("not-a-number") == 0.0


@pytest.mark.parametrize("price", NON_FINITE)
def test_market_order_reject_audit_lands_with_zero_amount(service, trading_engine, price):
    """市价单参考价非有限：拒单审计必须真的落库，金额写 0.0 而不是 NaN / Inf。

    ``qty × NaN = NaN`` 会被 pymysql 拒绝绑定（``nan can not be used with MySQL``），
    而 ``_reject`` 外层吞掉异常——不拦住非有限值，这条拒单审计就是静默丢失。
    """
    channel = StubChannel()
    order = {
        "symbol": "600519",
        "side": "buy",
        "qty": 100,
        "price": 0.0,
        "price_type": "market",
        "risk_price": price,
        "source": "manual",
    }
    with pytest.raises(HTTPException) as caught:
        service._place("u1", channel, order, order["qty"])
    assert caught.value.status_code == 400
    assert caught.value.detail == _PROTECTION_PRICE_MISSING
    rows = _rejected(trading_engine)
    assert len(rows) == 1
    row = rows[0]
    assert row["error_msg"] == _PROTECTION_PRICE_MISSING
    assert row["price_type"] == "market"
    assert row["qty"] == 100
    assert row["amount"] == 0.0
    assert math.isfinite(row["amount"])
    assert channel.buy_calls == [] and channel.sell_calls == []


@pytest.mark.parametrize("price", NON_FINITE)
def test_limit_order_reject_audit_lands_with_zero_amount(service, trading_engine, trading_on, price):
    """限价单同理：非有限委托价被拒后，审计行照样落库、金额 0.0、委托价也写 0.0。"""
    with pytest.raises(HTTPException):
        service.submit("u1", _payload(LIMIT_PAYLOAD, price=price))
    rows = _rejected(trading_engine)
    assert len(rows) == 1
    assert rows[0]["amount"] == 0.0
    assert rows[0]["price"] == 0.0
    assert math.isfinite(rows[0]["amount"])
