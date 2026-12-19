"""市价单风控：后端取实时价计价，取不到即拒单，单笔与日累计两道闸不因价格为 0 而失效。"""

from __future__ import annotations

import json

import pytest
from fastapi import HTTPException

from fusion import db as fusion_db
from fusion.config import registry, reload_config
from fusion.trading import audit
from fusion.trading import broker as broker_module
from fusion.trading.order import TradingService

#: 一笔市价买单：价格框在前端是禁用的，提交上来就是 0。
MARKET_BUY = {
    "symbol": "600519.SH",
    "side": "buy",
    "qty": 100,
    "price": 0.0,
    "price_type": "market",
    "confirm_token": "market-token-0001",
}


def _payload(**overrides):
    payload = dict(MARKET_BUY)
    payload.update(overrides)
    return payload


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
def quote(monkeypatch):
    """把底座行情通道换成固定读数；``quote(None)`` 表示行情不可用。"""
    def _install(price):
        def _hit(method, *args, **kwargs):
            assert method == "get_realtime_quotes"
            return json.dumps({item: {"price": price} for item in args[0]})

        def _miss(method, *args, **kwargs):
            raise RuntimeError("No available vendor for method 'get_realtime_quotes'")

        monkeypatch.setattr(
            "tradingagents.dataflows.interface.route_to_vendor",
            _miss if price is None else _hit,
        )

    return _install


def _place(service, **overrides):
    return service.submit("u1", _payload(**overrides))


def _trades(engine):
    return audit.list_trades("u1", engine=engine)


def test_market_order_prices_risk_amount_by_realtime_quote(trading_engine, gate_config, quote):
    gate_config(FUSION_ENABLE_TRADING="true", FUSION_TRADE_MAX_ORDER="100000",
                FUSION_TRADE_MAX_DAILY="100000")
    quote(50.0)
    service = TradingService(engine=trading_engine)
    result = _place(service)
    trade = result["trade"]
    assert result["status"] == "success"
    assert trade["status"] == "filled"
    assert trade["amount"] == 5000.0
    assert result["gate"]["risk_price"] == 50.0
    assert result["gate"]["amount"] == 5000.0
    held = {item["symbol"]: item for item in service.account("u1")["positions"]}
    assert held["600519"]["cost_price"] == 50.0


def test_market_order_over_max_order_is_blocked_by_amount_gate(trading_engine, gate_config, quote):
    """单笔上限按实时价折算后真实生效：100 股 × 50 元 = 5000 元 > 1000 元上限。"""
    gate_config(FUSION_ENABLE_TRADING="true", FUSION_TRADE_MAX_ORDER="1000",
                FUSION_TRADE_MAX_DAILY="100000")
    quote(50.0)
    service = TradingService(engine=trading_engine)
    with pytest.raises(HTTPException) as caught:
        _place(service)
    detail = caught.value.detail
    assert caught.value.status_code == 403
    assert "闸门③ 金额上限" in detail
    assert "单笔金额 ¥5,000.00 超出上限 ¥1,000.00" in detail
    assert "日累计" not in detail
    rows = _trades(trading_engine)
    assert [row["status"] for row in rows] == ["rejected"]
    assert "单笔金额" in rows[0]["error_msg"]
    assert broker_module.sim_channel("u1").get_orders() == []


def test_market_order_over_daily_limit_is_blocked_by_daily_gate(trading_engine, gate_config, quote):
    """日累计按实时价折算后真实生效：先落一笔 4000 元，再来一笔 5000 元就顶穿 6000 元。"""
    gate_config(FUSION_ENABLE_TRADING="true", FUSION_TRADE_MAX_ORDER="100000",
                FUSION_TRADE_MAX_DAILY="6000")
    quote(50.0)
    service = TradingService(engine=trading_engine)
    first = service.submit(
        "u1",
        {
            "symbol": "600519.SH",
            "side": "buy",
            "qty": 100,
            "price": 40.0,
            "price_type": "limit",
            "confirm_token": "daily-token-0001",
        },
    )
    assert first["trade"]["amount"] == 4000.0
    with pytest.raises(HTTPException) as caught:
        _place(service, confirm_token="daily-token-0002")
    detail = caught.value.detail
    assert caught.value.status_code == 403
    assert "日累计金额将达 ¥9,000.00，超出上限 ¥6,000.00" in detail
    assert "单笔金额" not in detail
    statuses = [row["status"] for row in _trades(trading_engine)]
    assert statuses == ["rejected", "filled"]


def test_market_order_rejected_when_quote_unavailable(trading_engine, gate_config, quote):
    """行情取不到就拒单：文案指向行情不可用，不留任何委托（只有一条拒单审计）。"""
    gate_config(FUSION_ENABLE_TRADING="true", FUSION_TRADE_MAX_ORDER="100000",
                FUSION_TRADE_MAX_DAILY="100000")
    quote(None)
    service = TradingService(engine=trading_engine)
    with pytest.raises(HTTPException) as caught:
        _place(service)
    detail = caught.value.detail
    assert caught.value.status_code == 400
    assert "市价单实时行情不可用" in detail
    assert "价格必须大于 0" not in detail
    rows = _trades(trading_engine)
    assert [row["status"] for row in rows] == ["rejected"]
    assert "市价单实时行情不可用" in rows[0]["error_msg"]
    assert rows[0]["price"] == 0.0
    assert broker_module.sim_channel("u1").get_orders() == []


def test_limit_order_with_zero_price_keeps_the_old_rejection(trading_engine, gate_config):
    gate_config(FUSION_ENABLE_TRADING="true")
    service = TradingService(engine=trading_engine)
    with pytest.raises(HTTPException) as caught:
        service.submit("u1", _payload(price=0.0, price_type="limit"))
    assert caught.value.status_code == 400
    assert caught.value.detail == "价格必须大于 0"
    rows = _trades(trading_engine)
    assert [row["status"] for row in rows] == ["rejected"]
    assert rows[0]["error_msg"] == "价格必须大于 0"


def test_limit_order_with_negative_price_keeps_the_old_rejection(trading_engine, gate_config):
    gate_config(FUSION_ENABLE_TRADING="true")
    service = TradingService(engine=trading_engine)
    with pytest.raises(HTTPException) as caught:
        service.submit("u1", _payload(price=-3.0, price_type="limit"))
    assert caught.value.status_code == 400
    assert caught.value.detail == "价格必须大于 0"


def test_limit_order_never_reads_the_quote_channel(trading_engine, gate_config, quote):
    """限价单仍按委托价计价：行情通道整个不可用也不影响限价单，金额一字不差。"""
    gate_config(FUSION_ENABLE_TRADING="true", FUSION_TRADE_MAX_ORDER="100000",
                FUSION_TRADE_MAX_DAILY="100000")
    quote(None)
    service = TradingService(engine=trading_engine)
    result = service.submit(
        "u1",
        {
            "symbol": "600519.SH",
            "side": "buy",
            "qty": 100,
            "price": 10.0,
            "price_type": "limit",
            "confirm_token": "limit-token-0001",
        },
    )
    assert result["trade"]["amount"] == 1000.0
    assert result["trade"]["price"] == 10.0
    assert result["gate"]["risk_price"] == 10.0


def test_market_order_keeps_both_raw_price_and_reference_price(trading_engine, gate_config, quote):
    """落库行里同时能查到：用户原样提交的 price（0）与风控用的实时参考价。"""
    gate_config(FUSION_ENABLE_TRADING="true", FUSION_TRADE_MAX_ORDER="100000",
                FUSION_TRADE_MAX_DAILY="100000")
    quote(50.0)
    trade = _place(TradingService(engine=trading_engine))["trade"]
    row = fusion_db.fetch_one(
        "SELECT price, amount, price_type, gate_snapshot FROM fusion_trade_log WHERE id = :id",
        {"id": trade["id"]},
        engine=trading_engine,
    )
    assert float(row["price"]) == 0.0
    assert float(row["amount"]) == 5000.0
    assert row["price_type"] == "market"
    snapshot = json.loads(row["gate_snapshot"])
    assert snapshot["risk_price"] == 50.0
    assert snapshot["amount"] == 5000.0
    assert trade["price"] == 0.0
    assert trade["price_type_label"] == "市价"
