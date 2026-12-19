"""F5：下单成功时后端按 ``user_id + symbol + 时间窗`` 反查复盘因果键（report_id / pool_id）。

口径依据任务清单 §13.1 D-7「后端反查」：前端不传因果键，下单成功时后端反查最近一条
report / pool 补上；payload 传值的优先（向后兼容）；反查不到保持 ``None``。

真库用例：无 ``MYSQL_TEST_URL`` 时由 ``temporary_mysql_database`` 夹具整条跳过，不假装通过。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from fusion.config import reload_config
from fusion.review import snapshot as review_snapshot
from fusion.trading import audit
from fusion.trading import broker as broker_module
from fusion.trading import order as order_module
from fusion.trading.order import TradingService

#: 一笔满足闸门的人工限价买单；因果键留空，交给后端反查。
BUY_ORDER = {
    "symbol": "600519.SH",
    "side": "buy",
    "qty": 100,
    "price": 10.0,
    "confirm_token": "f5-confirm-token-0001",
}

REPORT_ID = "r-f5-600519"
SYMBOL = "600519"

#: 反查真正用到的两列：报告表要 ``user_id`` + ``created_at``，候选池表要自增 ``id`` + ``created_at``。
#: conftest 的 ``review_engine`` 报告表没有 ``user_id`` / ``created_at``，故这里按反查口径自建一份。
REPORTS_DDL = (
    "CREATE TABLE IF NOT EXISTS reports ("
    "id VARCHAR(36) NOT NULL, user_id VARCHAR(64), symbol VARCHAR(20), trade_date VARCHAR(10), "
    "decision VARCHAR(50), direction VARCHAR(50), confidence INTEGER, target_price DOUBLE, "
    "stop_loss_price DOUBLE, analyst_traces TEXT, created_at DATETIME(6), PRIMARY KEY (id))"
)
POOL_DDL = (
    "CREATE TABLE IF NOT EXISTS fusion_stock_pool ("
    "id INTEGER NOT NULL AUTO_INCREMENT, strategy_id VARCHAR(191) NOT NULL, "
    "symbol VARCHAR(191) NOT NULL, name TEXT, report_id TEXT, "
    "created_at TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6), PRIMARY KEY (id))"
)


@pytest.fixture(autouse=True)
def clean_sim_channel():
    """每个用例重置模拟盘通道缓存，避免挂单互相串场（与 test_trading_order 同口径）。"""
    broker_module.reset_sim_channels()
    yield
    broker_module.reset_sim_channels()


@pytest.fixture
def trading_on():
    """临时打开① 实盘交易全局开关（仍走模拟盘）；非凭据键只认数据库覆盖层。"""
    from fusion.config import registry

    registry.save_overrides({"FUSION_ENABLE_TRADING": "true"})
    reload_config()
    yield
    registry.clear_overrides()
    reload_config()


@pytest.fixture
def causal_engine(trading_engine):
    """在交易临时库里补上反查要读的报告表与候选池表。"""
    with trading_engine.begin() as conn:
        conn.execute(text(REPORTS_DDL))
        conn.execute(text(POOL_DDL))
    yield trading_engine


def _add_report(engine, created_at, user_id="u1", symbol=SYMBOL):
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO reports (id, user_id, symbol, trade_date, decision, direction, "
                "confidence, created_at) VALUES (:id, :user_id, :symbol, :trade_date, :decision, "
                ":direction, :confidence, :created_at)"
            ),
            {
                "id": REPORT_ID,
                "user_id": user_id,
                "symbol": symbol,
                "trade_date": "2026-11-20",
                "decision": "BUY",
                "direction": "看多",
                "confidence": 80,
                "created_at": created_at,
            },
        )


def _add_pool(engine, created_at, symbol=SYMBOL):
    with engine.begin() as conn:
        result = conn.execute(
            text(
                "INSERT INTO fusion_stock_pool (strategy_id, symbol, name, report_id, created_at) "
                "VALUES (:strategy_id, :symbol, :name, :report_id, :created_at)"
            ),
            {
                "strategy_id": "s-f5",
                "symbol": symbol,
                "name": symbol,
                "report_id": REPORT_ID,
                "created_at": created_at,
            },
        )
        return int(result.lastrowid)


def _now_utc() -> datetime:
    """报告表的 ``created_at`` 是去时区的 UTC 墙上时间，这里按同一口径造值。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _submit(service, **overrides):
    payload = dict(BUY_ORDER)
    payload.update(overrides)
    return service.submit("u1", payload)


def test_order_success_fills_causal_keys_from_recent_report(causal_engine, trading_on):
    """① 下单成功：窗口内最近一条 report / pool 被反查出来，两格因果键都非空。"""
    _add_report(causal_engine, _now_utc())
    pool_id = _add_pool(causal_engine, _now_utc())

    service = TradingService(engine=causal_engine)
    trade = _submit(service)["trade"]
    assert trade["report_id"] == REPORT_ID
    assert trade["pool_id"] == pool_id


def test_payload_value_wins_over_lookup(causal_engine, trading_on):
    """payload 传了因果键就以 payload 为准，反查不覆盖（向后兼容）。"""
    _add_report(causal_engine, _now_utc())
    _add_pool(causal_engine, _now_utc())

    service = TradingService(engine=causal_engine)
    trade = _submit(service, report_id="payload-report", pool_id=999)["trade"]
    assert trade["report_id"] == "payload-report"
    assert trade["pool_id"] == 999


def test_no_recent_report_leaves_keys_none(causal_engine, trading_on):
    """反查不到（报告落在 7 天窗口之外）时保持 ``None``，不拿旧报告顶替。"""
    stale = _now_utc() - timedelta(days=8)
    _add_report(causal_engine, stale)

    service = TradingService(engine=causal_engine)
    trade = _submit(service)["trade"]
    assert trade["report_id"] is None
    assert trade["pool_id"] is None


def test_attribution_finds_order_by_report_id(causal_engine, trading_on, monkeypatch):
    """② 归因接口能按反查出的 ``report_id`` 查出该笔成交。"""
    monkeypatch.setattr(order_module, "realtime_price", lambda symbol: 12.0)
    _add_report(causal_engine, _now_utc())
    _add_pool(causal_engine, _now_utc())
    review_snapshot.ensure_schema(engine=causal_engine)

    service = TradingService(engine=causal_engine)
    # 市价买单立即成交，反查到的 report_id 落进该笔审计行。
    buy = _submit(service, price=12.0, price_type="market")["trade"]
    assert buy["report_id"] == REPORT_ID

    # 配一笔平仓卖出（镜像 review_data 的直写方式），report_id 与该笔一致。
    sell_id = audit.record(
        {
            "user_id": "u1",
            "symbol": SYMBOL,
            "side": "sell",
            "qty": 100,
            "price": 13.0,
            "amount": 1300.0,
            "status": "filled",
            "is_sim": True,
            "source": "manual",
            "report_id": REPORT_ID,
            "created_at": (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat(),
        },
        engine=causal_engine,
    )
    review_snapshot.run("u1", engine=causal_engine)
    body = review_snapshot.attributions("u1", engine=causal_engine)
    matched = [item for item in body["items"] if item["report_id"] == REPORT_ID]
    assert matched, body
    assert any(item["trade_id"] == int(sell_id) for item in matched)
