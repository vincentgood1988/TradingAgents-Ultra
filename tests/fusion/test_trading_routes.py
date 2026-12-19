"""实盘交易端点：路由清单、默认拒单、模拟盘下单与撤单契约、模拟盘资金的每用户隔离。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.fusion import deps
from api.fusion.router import router as fusion_router
from api.fusion.trading import get_trading_service
from fusion.config import reload_config
from fusion.trading import audit
from fusion.trading import broker as broker_module
from fusion.trading.order import TradingService


def _client(engine, user_id: str = "u1", with_user: bool = True):
    """已登录客户端；``with_user=False`` 时不覆盖鉴权依赖，用于验未登录一律 401。"""
    app = FastAPI()
    app.include_router(fusion_router)
    app.dependency_overrides[get_trading_service] = lambda: TradingService(engine=engine)
    if with_user:
        app.dependency_overrides[deps.require_user] = lambda: SimpleNamespace(id=user_id)
    return TestClient(app)


@pytest.fixture(autouse=True)
def clean_sim_channel():
    broker_module.reset_sim_channels()
    yield
    broker_module.reset_sim_channels()


@pytest.fixture
def trading_on(isolated_news_engine):
    # B19 配置分层：非凭据键只认数据库覆盖层，故开关写进本用例的临时库。
    from fusion.config import registry

    registry.save_overrides({"FUSION_ENABLE_TRADING": "true"})
    reload_config()
    yield
    registry.clear_overrides()
    reload_config()


def test_only_five_trading_endpoints(endpoint_pairs):
    """T4-3 起多出模拟盘资金的 GET / PUT；既有三个端点一条没动。"""
    assert endpoint_pairs("/trading/") == {
        ("/v1/fusion/trading/account", "GET"),
        ("/v1/fusion/trading/order", "POST"),
        ("/v1/fusion/trading/cancel", "POST"),
        ("/v1/fusion/trading/sim-capital", "GET"),
        ("/v1/fusion/trading/sim-capital", "PUT"),
    }


def test_account_is_readable_while_module_disabled(trading_engine):
    # B22：未配置即开启；这里显式关掉闸门①再验证账户仍可读（关断不影响读）。
    from fusion.config import registry

    registry.save_overrides({"FUSION_ENABLE_TRADING": "false"})
    reload_config()
    try:
        body = _client(trading_engine).get("/v1/fusion/trading/account").json()
    finally:
        registry.clear_overrides()
        reload_config()
    assert body["status"] == "success"
    assert body["live_enabled"] is False
    assert body["mode"] == "sim"
    assert body["count"] == 0
    assert [row["code"] for row in body["gates"]] == ["①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨"]
    assert body["limits"]["max_order"] == 500000.0


def test_order_rejected_when_live_switch_off(trading_engine):
    """闸门① 显式关闭时拒单（B22 后默认是开，所以必须显式关来验这条红线）。"""
    from fusion.config import registry

    registry.save_overrides({"FUSION_ENABLE_TRADING": "false"})
    reload_config()
    try:
        response = _client(trading_engine).post(
            "/v1/fusion/trading/order",
            json={"symbol": "600519", "side": "buy", "qty": 100, "price": 10.0, "confirm_token": "confirm-token-0001"},
        )
    finally:
        registry.clear_overrides()
        reload_config()
    assert response.status_code == 403
    assert "闸门①" in response.json()["detail"]


def test_order_requires_confirm_token(trading_engine, trading_on):
    response = _client(trading_engine).post(
        "/v1/fusion/trading/order",
        json={"symbol": "600519", "side": "buy", "qty": 100, "price": 10.0},
    )
    assert response.status_code == 403
    assert "闸门④" in response.json()["detail"]


def test_sim_order_fills_and_cannot_be_cancelled(trading_engine, trading_on):
    """本机通道下单即成交：下单成功即 filled，已成交的委托撤单是 400、审计行不动。"""
    client = _client(trading_engine)
    placed = client.post(
        "/v1/fusion/trading/order",
        json={"symbol": "600519", "side": "buy", "qty": 100, "price": 10.0, "confirm_token": "confirm-token-0001"},
    )
    assert placed.status_code == 200
    body = placed.json()
    assert body["trade"]["is_sim"] is True
    assert body["trade"]["status"] == "filled"
    assert body["gate"]["mode"] == "sim"
    assert len(body["trade"]["gates"]) == 9

    order_id = body["trade"]["order_id"]
    cancelled = client.post("/v1/fusion/trading/cancel", json={"order_id": order_id})
    assert cancelled.status_code == 400
    assert "不能撤单" in cancelled.json()["detail"]

    listed = client.get("/v1/fusion/trading/account").json()
    assert listed["count"] == 1
    assert listed["trades"][0]["status"] == "filled"
    # 账户接口的 trades[] 带可选 name；池子与持仓都没名字时为 null，不是缺字段。
    assert "name" in listed["trades"][0]
    assert listed["trades"][0]["name"] is None


def test_order_rejects_bad_lot_size(trading_engine, trading_on):
    response = _client(trading_engine).post(
        "/v1/fusion/trading/order",
        json={"symbol": "600519", "side": "buy", "qty": 150, "price": 10.0, "confirm_token": "confirm-token-0001"},
    )
    assert response.status_code == 400
    assert "100 股" in response.json()["detail"]


def test_cancel_missing_order_returns_404(trading_engine, trading_on):
    response = _client(trading_engine).post("/v1/fusion/trading/cancel", json={"order_id": "NOPE"})
    assert response.status_code == 404


# ---------------------------------------------------------------- 模拟盘资金（每用户一份）

SIM_DEFAULT = broker_module.SIM_INITIAL_CASH


def _sim_rows(engine, user_id=None):
    """表里落了几行（可按用户过滤）：判「put 真落库」与「一人一行」读的都是这张表。"""
    from sqlalchemy import text

    sql = f"SELECT user_id, initial_cash FROM {audit.SIM_ACCOUNT_TABLE}"
    params = {}
    if user_id is not None:
        sql += " WHERE user_id = :user_id"
        params["user_id"] = str(user_id)
    with engine.begin() as conn:
        return [dict(row._mapping) for row in conn.execute(text(sql), params)]


def test_get_sim_capital_without_a_row_is_200_with_the_default(trading_engine):
    """判据：未设置回 200 + 出厂默认 + ``is_default: true``，不是 404。"""
    response = _client(trading_engine).get("/v1/fusion/trading/sim-capital")
    assert response.status_code == 200
    assert response.json() == {"initial_cash": SIM_DEFAULT, "is_default": True}
    assert _sim_rows(trading_engine) == []


def test_put_sim_capital_round_trips_and_lands_one_row(trading_engine):
    """PUT 20 万 → 200，GET 回读同一个数，表里恰好一行，且不再标成默认值。"""
    client = _client(trading_engine)
    saved = client.put("/v1/fusion/trading/sim-capital", json={"initial_cash": 200000})
    assert saved.status_code == 200
    assert saved.json() == {"initial_cash": 200000.0, "is_default": False}

    assert client.get("/v1/fusion/trading/sim-capital").json() == saved.json()
    rows = _sim_rows(trading_engine, "u1")
    assert len(rows) == 1
    assert float(rows[0]["initial_cash"]) == 200000.0


def test_sim_capital_is_isolated_between_users(trading_engine):
    """用户隔离两条：A 设 20 万后 B 的 GET 仍是默认值；B 设 5 万不影响 A 的回读。"""
    user_a = _client(trading_engine, user_id="user-a")
    user_b = _client(trading_engine, user_id="user-b")

    assert user_a.put("/v1/fusion/trading/sim-capital", json={"initial_cash": 200000}).status_code == 200
    assert user_b.get("/v1/fusion/trading/sim-capital").json() == {
        "initial_cash": SIM_DEFAULT,
        "is_default": True,
    }

    assert user_b.put("/v1/fusion/trading/sim-capital", json={"initial_cash": 50000}).status_code == 200
    assert user_a.get("/v1/fusion/trading/sim-capital").json() == {
        "initial_cash": 200000.0,
        "is_default": False,
    }
    assert sorted(row["user_id"] for row in _sim_rows(trading_engine)) == ["user-a", "user-b"]


def test_put_ignores_a_user_id_in_the_body(trading_engine):
    """``user_id`` 只能来自登录态：请求体里塞别人的 id 也不会写到别人名下。"""
    victim = _client(trading_engine, user_id="user-b")
    attacker = _client(trading_engine, user_id="user-a")
    response = attacker.put(
        "/v1/fusion/trading/sim-capital",
        json={"initial_cash": 200000, "user_id": "user-b"},
    )
    assert response.status_code == 200
    # 写的是登录用户自己那一行；被点名的用户一个字都没变
    assert [row["user_id"] for row in _sim_rows(trading_engine)] == ["user-a"]
    assert victim.get("/v1/fusion/trading/sim-capital").json() == {
        "initial_cash": SIM_DEFAULT,
        "is_default": True,
    }


@pytest.mark.parametrize("bad", [0, -1, -0.01, "abc", None])
def test_put_sim_capital_rejects_non_positive(trading_engine, bad):
    """非法值一律 422，且一行都不写（0 与负数不是「不限额」的意思）。"""
    response = _client(trading_engine).put(
        "/v1/fusion/trading/sim-capital", json={"initial_cash": bad}
    )
    assert response.status_code == 422
    assert _sim_rows(trading_engine) == []


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_put_sim_capital_rejects_non_finite_literals(trading_engine, literal):
    """NaN / ±inf 走原始 JSON 字面量：这类值能过 JSON 解析，必须在服务层被拦下（422）。"""
    response = _client(trading_engine).put(
        "/v1/fusion/trading/sim-capital",
        content='{"initial_cash": %s}' % literal,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert _sim_rows(trading_engine) == []


def test_put_sim_capital_requires_the_field(trading_engine):
    assert _client(trading_engine).put("/v1/fusion/trading/sim-capital", json={}).status_code == 422


def test_sim_capital_requires_login(trading_engine):
    """未登录：GET 与 PUT 都是 401，不落库也不回默认值。"""
    anonymous = _client(trading_engine, with_user=False)
    assert anonymous.get("/v1/fusion/trading/sim-capital").status_code == 401
    assert (
        anonymous.put("/v1/fusion/trading/sim-capital", json={"initial_cash": 200000}).status_code
        == 401
    )
    assert _sim_rows(trading_engine) == []


def test_account_cash_follows_the_user_setting(trading_engine, trading_on):
    """账户快照里的可用资金来自该用户设的初始资金（默认 100 万 → 改成 30 万）。"""
    client = _client(trading_engine)
    assert client.get("/v1/fusion/trading/account").json()["account"]["cash"] == SIM_DEFAULT
    client.put("/v1/fusion/trading/sim-capital", json={"initial_cash": 300000})
    body = client.get("/v1/fusion/trading/account").json()
    assert body["account"]["cash"] == 300000.0
    assert body["account"]["total_assets"] == 300000.0
