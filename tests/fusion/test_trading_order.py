"""模拟盘下单全链路：审计落库带闸门快照、成交同步持仓、T+1 拦截与撤单口径。"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi import HTTPException

from fusion.config import reload_config
from fusion.portfolio import job as portfolio_job
from fusion.trading import audit
from fusion.trading import broker as broker_module
from fusion.trading import order as order_module
from fusion.trading.order import TradingService

#: 一笔满足④ 的人工限价买单。
BUY_ORDER = {
    "symbol": "600519.SH",
    "side": "buy",
    "qty": 100,
    "price": 10.0,
    "confirm_token": "confirm-token-0001",
}


@pytest.fixture(autouse=True)
def clean_sim_channel():
    """每个用例重置模拟盘通道缓存，避免挂单互相串场。"""
    broker_module.reset_sim_channels()
    yield
    broker_module.reset_sim_channels()


@pytest.fixture
def trading_on(isolated_news_engine):
    """临时打开① 实盘交易全局开关（仍走模拟盘，② 默认 sim）。

    B19 配置分层：非凭据键只认数据库覆盖层，故开关写进本用例的临时库。
    """
    from fusion.config import registry

    registry.save_overrides({"FUSION_ENABLE_TRADING": "true"})
    reload_config()
    yield
    registry.clear_overrides()
    reload_config()


def _submit(service, **overrides):
    payload = dict(BUY_ORDER)
    payload.update(overrides)
    return service.submit("u1", payload)


def test_limit_order_lands_in_audit_with_gate_snapshot(trading_engine, trading_on):
    service = TradingService(engine=trading_engine)
    result = _submit(service)
    trade = result["trade"]
    assert result["status"] == "success"
    assert trade["status"] == "filled"
    assert trade["is_sim"] is True
    assert trade["source"] == "manual"
    assert trade["amount"] == 1000.0
    assert len(trade["gates"]) == 9
    assert all(item["passed"] for item in trade["gates"])
    assert trade["gates"][3]["code"] == "④"


def test_switch_off_rejects_and_still_audits(trading_engine):
    """运营层显式关掉闸门① → 拒单且仍然落审计（§13.2 后出厂即为关，这里显式写关固定状态）。"""
    from fusion.config import registry

    registry.save_overrides({"FUSION_ENABLE_TRADING": "false"})
    reload_config()
    try:
        service = TradingService(engine=trading_engine)
        with pytest.raises(HTTPException) as caught:
            _submit(service)
    finally:
        registry.clear_overrides()
        reload_config()
    assert caught.value.status_code == 403
    assert "闸门①" in caught.value.detail
    rows = audit.list_trades("u1", engine=trading_engine)
    assert len(rows) == 1
    assert rows[0]["status"] == "rejected"
    assert rows[0]["source"] == "manual"
    assert "闸门①" in rows[0]["error_msg"]
    assert len(rows[0]["gates"]) == 9


def test_market_buy_fills_and_syncs_position(trading_engine, trading_on, monkeypatch):
    # 市价单按实时参考价计价，这里把取价口换成固定读数（不打真实行情源）
    monkeypatch.setattr(order_module, "realtime_price", lambda symbol: 20.0)
    service = TradingService(engine=trading_engine)
    result = _submit(service, symbol="300750", price=20.0, price_type="market")
    assert result["trade"]["status"] == "filled"
    account = service.account("u1")
    held = {item["symbol"]: item for item in account["positions"]}
    assert held["300750"]["quantity"] == 100
    assert held["300750"]["cost_price"] == 20.0
    assert account["account"]["cash"] == 998000.0


def _unlock_yesterday(engine, symbol: str, quantity: int) -> None:
    """把当日买入的持仓推到昨日：T+1 解锁靠日期事实，不改判定本身。"""
    from fusion import db as fusion_db

    yesterday = (date.fromisoformat(audit.market_day()) - timedelta(days=1)).isoformat()
    fusion_db.update_row(
        portfolio_job.POSITION_TABLE,
        {"buy_date": yesterday, "can_sell": quantity},
        {"user_id": "u1", "symbol": symbol},
        engine=engine,
    )


def test_limit_buy_fills_and_syncs_t_plus_one_position(trading_engine, trading_on):
    """验收①+②：限价单在本机通道直接成交，fusion_position 落一条可卖 0 的 T+1 持仓。"""
    service = TradingService(engine=trading_engine)
    trade = _submit(service)["trade"]
    assert trade["status"] == "filled"
    assert trade["amount"] == 1000.0

    held = portfolio_job.position("u1", "600519", engine=trading_engine)
    assert held is not None
    assert held["quantity"] == 100
    assert held["cost_price"] == 10.0
    assert held["can_sell"] == 0
    assert held["buy_date"] == audit.market_day()
    assert held["status"] == "holding"
    assert service.account("u1")["account"]["cash"] == 999000.0


def _seed_picker_snapshot(engine, symbol: str, name: str, trade_date: str = "2026-12-03") -> None:
    """建选股快照表并写一行，供名称反查用例使用。"""
    from api.database import PickerSnapshotDB

    table = PickerSnapshotDB.__table__
    table.create(engine, checkfirst=True)
    with engine.begin() as conn:
        conn.execute(table.insert(), {"trade_date": trade_date, "symbol": symbol, "name": name})


def test_buy_fill_writes_resolved_name(trading_engine, trading_on):
    """成交落 ``fusion_position`` 前按代码反查，查到名称就写进持仓。"""
    _seed_picker_snapshot(trading_engine, "600519", "贵州茅台")
    service = TradingService(engine=trading_engine)
    trade = _submit(service)["trade"]
    assert trade["status"] == "filled"

    held = portfolio_job.position("u1", "600519", engine=trading_engine)
    assert held["name"] == "贵州茅台"


def test_buy_fill_without_snapshot_table_keeps_name_empty(trading_engine, trading_on):
    """反查表不存在：下单照常成交，name 留 NULL，不因名称缺失失败。"""
    service = TradingService(engine=trading_engine)
    trade = _submit(service)["trade"]
    assert trade["status"] == "filled"

    held = portfolio_job.position("u1", "600519", engine=trading_engine)
    assert held is not None
    assert held["name"] is None


def test_repeat_buy_weights_cost_and_accumulates_quantity(trading_engine, trading_on):
    """验收③：同一标的重复买入，数量累加、成本取加权均价。"""
    service = TradingService(engine=trading_engine)
    _submit(service, confirm_token="repeat-token-0001")
    _submit(service, qty=200, price=13.0, confirm_token="repeat-token-0002")

    held = portfolio_job.position("u1", "600519", engine=trading_engine)
    assert held["quantity"] == 300
    assert held["cost_price"] == 12.0
    assert held["can_sell"] == 0


def test_partial_sell_reduces_quantity_and_records_pnl(trading_engine, trading_on):
    """验收④：卖出部分 → 数量减少，盈亏按成本与成交价算。"""
    service = TradingService(engine=trading_engine)
    _submit(service, qty=200, price=10.0, confirm_token="sell-part-token-0001")
    _unlock_yesterday(trading_engine, "600519", 200)

    sold = _submit(
        service, side="sell", qty=100, price=12.0, confirm_token="sell-part-token-0002"
    )["trade"]
    assert sold["status"] == "filled"

    held = portfolio_job.position("u1", "600519", engine=trading_engine)
    assert held["quantity"] == 100
    assert held["can_sell"] == 100
    assert held["profit_loss"] == 200.0
    assert held["profit_loss_pct"] == 20.0
    assert held["status"] == "holding"


def test_full_sell_closes_the_position(trading_engine, trading_on):
    """验收④：全部卖出 → 平仓，status 离开 holding，账户持仓里不再有这只。"""
    service = TradingService(engine=trading_engine)
    _submit(service, qty=200, price=10.0, confirm_token="sell-all-token-0001")
    _unlock_yesterday(trading_engine, "600519", 200)

    _submit(service, side="sell", qty=200, price=9.0, confirm_token="sell-all-token-0002")

    closed = portfolio_job.position("u1", "600519", engine=trading_engine)
    assert closed["status"] == "closed"
    assert closed["quantity"] == 0
    assert closed["closed_at"]
    assert service.account("u1")["positions"] == []


def test_simulator_limit_order_fills_immediately_and_cannot_be_cancelled():
    """通道层判据：限价单返回 filled、内存持仓同步，且没有再可撤的挂单。"""
    channel = broker_module.SimulatorBroker(account_id="SIM-FILL")
    channel.connect("SIM-FILL")
    result = channel.buy_stock("600519", 100, 10.0, price_type="limit")
    assert result["status"] == "filled"
    assert result["filled_qty"] == 100
    assert channel.get_position("600519")["quantity"] == 100
    assert channel.cancel_order(result["order_id"]) is False


def test_live_submitted_order_does_not_sync_position(trading_engine, monkeypatch):
    """验收⑤：实盘通道回 submitted 就照旧只落「已提交」，一行持仓都不写。"""
    from fusion.config import registry

    monkeypatch.setattr(
        broker_module.MiniQMTBroker,
        "probe",
        staticmethod(lambda: {"available": True, "reason": "xtquant 可用"}),
    )
    monkeypatch.setattr(broker_module.MiniQMTBroker, "connect", lambda self, account_id: True)
    monkeypatch.setattr(
        broker_module.MiniQMTBroker,
        "buy_stock",
        lambda self, code, qty, price, price_type="limit": {
            "status": "submitted",
            "order_id": "FX-live-stub",
        },
    )
    registry.save_overrides({"FUSION_ENABLE_TRADING": "true", "FUSION_TRADE_MODE": "live"})
    reload_config()
    try:
        trade = _submit(TradingService(engine=trading_engine))["trade"]
    finally:
        registry.clear_overrides()
        reload_config()

    assert trade["status"] == "submitted"
    assert trade["is_sim"] is False
    assert portfolio_job.position("u1", "600519", engine=trading_engine) is None


def test_sell_is_blocked_by_t_plus_one(trading_engine, trading_on, monkeypatch):
    monkeypatch.setattr(order_module, "realtime_price", lambda symbol: 20.0)
    service = TradingService(engine=trading_engine)
    _submit(service, symbol="300750", price=20.0, price_type="market")
    with pytest.raises(HTTPException) as caught:
        _submit(
            service,
            symbol="300750",
            side="sell",
            price=21.0,
            confirm_token="confirm-token-0002",
        )
    assert caught.value.status_code == 400
    assert "T+1 限制" in caught.value.detail
    rejected = audit.list_trades("u1", engine=trading_engine)[0]
    assert rejected["status"] == "rejected"
    assert rejected["side"] == "sell"


def test_confirm_token_cannot_be_replayed(trading_engine, trading_on):
    service = TradingService(engine=trading_engine)
    _submit(service)
    with pytest.raises(HTTPException) as caught:
        _submit(service, price=9.0)
    assert caught.value.status_code == 403
    assert "闸门④" in caught.value.detail


def test_filled_order_cannot_be_cancelled(trading_engine, trading_on):
    """本机通道下单即成交：已成交的委托再撤是 400，审计行状态不动。"""
    service = TradingService(engine=trading_engine)
    order_id = _submit(service)["trade"]["order_id"]
    with pytest.raises(HTTPException) as caught:
        service.cancel("u1", {"order_id": order_id})
    assert caught.value.status_code == 400
    assert "不能撤单" in caught.value.detail
    assert audit.find_by_order(order_id, "u1", engine=trading_engine)["status"] == "filled"


def test_cancel_unknown_order_reports_404(trading_engine, trading_on):
    service = TradingService(engine=trading_engine)
    with pytest.raises(HTTPException) as caught:
        service.cancel("u1", {"order_id": "NOPE"})
    assert caught.value.status_code == 404


def _insert_submitted(engine, *, order_id, is_sim):
    """直接落一张 ``submitted`` 审计单：模拟盘内存里没有它，模拟的就是容器重启后的现场。"""
    audit.record(
        {
            "user_id": "u1",
            "symbol": "600519",
            "side": "buy",
            "qty": 100,
            "price": 10.0,
            "status": "submitted",
            "order_id": order_id,
            "is_sim": is_sim,
        },
        engine=engine,
    )
    return order_id


def test_cancel_marks_audit_cancelled_when_sim_memory_lost_the_order(trading_engine):
    """模拟通道查不到挂单（进程重启清空内存）时，按审计表撤回而不是报「通道未接受撤单」。"""
    service = TradingService(engine=trading_engine)
    order_id = _insert_submitted(trading_engine, order_id="SIM000001", is_sim=True)
    # 前置：这张单确实不在模拟通道里（每个用例都重置过进程级通道缓存）
    assert broker_module.sim_channel("u1").orders == {}

    removed = service.cancel("u1", {"order_id": order_id})
    assert removed["cancelled"] is True
    assert removed["trade"]["status"] == "cancelled"
    assert "不在模拟通道内存中" in removed["notice"]["message"]
    assert audit.find_by_order(order_id, "u1", engine=trading_engine)["status"] == "cancelled"


def test_live_cancel_refusal_stays_400_and_keeps_audit_status(trading_engine, monkeypatch):
    """实盘通道明确拒撤仍是 400：不按审计表假装撤单成功，库里状态不动。"""
    cancelled = []
    monkeypatch.setattr(
        broker_module.MiniQMTBroker,
        "probe",
        staticmethod(lambda: {"available": True, "reason": "xtquant 可用"}),
    )
    monkeypatch.setattr(
        broker_module.MiniQMTBroker,
        "connect",
        lambda self, account_id: setattr(self, "connected", True) or True,
    )
    monkeypatch.setattr(
        broker_module.MiniQMTBroker,
        "cancel_order",
        lambda self, order_id: cancelled.append(order_id) or False,
    )
    order_id = _insert_submitted(trading_engine, order_id="FX00000000000000000001", is_sim=False)

    with pytest.raises(HTTPException) as caught:
        TradingService(engine=trading_engine).cancel("u1", {"order_id": order_id})
    assert caught.value.status_code == 400
    assert "通道未接受撤单" in caught.value.detail
    assert cancelled == [order_id]
    assert audit.find_by_order(order_id, "u1", engine=trading_engine)["status"] == "submitted"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(1, "sim"), (True, "sim"), (None, "sim"), ("", "sim"), (0, "live"), (False, "live")],
)
def test_channel_mode_judges_is_sim_by_truthiness(raw, expected):
    """``is_sim`` 来自数据库 0/1：真值与空值走模拟盘，只有显式假值走实盘，不用身份比较。"""
    assert order_module._trade_channel_mode(raw) == expected


def test_simulator_order_ids_do_not_repeat_across_process_restarts():
    """单号前缀仍是 ``SIM``，但两个「进程」（两个新实例）不会发出同一个号。"""
    first = broker_module.SimulatorBroker(account_id="SIM-R1")
    first.connect("SIM-R1")
    second = broker_module.SimulatorBroker(account_id="SIM-R1")
    second.connect("SIM-R1")

    left = first.buy_stock("600519", 100, 10.0)["order_id"]
    right = second.buy_stock("600519", 100, 10.0)["order_id"]
    assert left.startswith("SIM")
    assert right.startswith("SIM")
    assert left != right


def test_account_snapshot_reports_gates_and_limits(trading_engine):
    from fusion.config import registry

    service = TradingService(engine=trading_engine)
    account = service.account("u1")
    assert account["mode"] == "sim"
    assert account["is_sim"] is True
    # §13.2：实盘通道出厂即开启，自动执行是唯一的高危关闭项；模式仍默认 sim
    assert account["live_enabled"] is True
    assert account["auto_enabled"] is False
    # 运营端显式关闭后快照如实转关（开关没有变成常量）
    registry.save_overrides({"FUSION_ENABLE_TRADING": "false"})
    reload_config()
    try:
        off = TradingService(engine=trading_engine).account("u1")
    finally:
        registry.clear_overrides()
        reload_config()
    assert off["live_enabled"] is False
    assert len(account["gates"]) == 9
    assert account["limits"]["daily_order_limit"] == 10
    assert account["limits"]["position_pct_max"] == 20
    assert account["account"]["account_label"] == "模拟盘"
    assert account["notice"]["degraded"] is False


def test_account_reports_xtquant_degrade_when_live_requested(trading_engine):
    # B19 配置分层：非凭据键只认数据库覆盖层，故开关写进本用例的临时库。
    from fusion.config import registry

    registry.save_overrides({"FUSION_ENABLE_TRADING": "true", "FUSION_TRADE_MODE": "live"})
    reload_config()
    try:
        account = TradingService(engine=trading_engine).account("u1")
    finally:
        registry.clear_overrides()
        reload_config()
    assert account["is_sim"] is True
    assert account["notice"]["degraded"] is True
    assert "模拟盘" in account["notice"]["message"]


def test_auto_order_sizes_by_position_cap(trading_engine):
    """自动单按 ⑦ 折算股数：标的 50% 被全局 20% 截断，股数对齐 100 股。"""
    # B19 配置分层：非凭据键只认数据库覆盖层，故开关写进本用例的临时库。
    from fusion.config import registry

    registry.save_overrides(
        {
            "FUSION_ENABLE_TRADING": "true",
            "FUSION_AUTO_EXECUTE": "true",
            "FUSION_TRADE_MAX_ORDER": "1000000",
            "FUSION_TRADE_MAX_DAILY": "1000000",
        }
    )
    reload_config()
    try:
        result = TradingService(engine=trading_engine).submit_from_event(
            "u1",
            {"id": 22, "symbol": "600519", "price": 10.0, "trigger_type": "entry"},
            {"id": 11, "position_size_pct": 50, "auto_execute": True},
        )
    finally:
        registry.clear_overrides()
        reload_config()
    trade = result["trade"]
    assert trade["source"] == "auto"
    assert trade["qty"] == 20000
    assert trade["qty"] % 100 == 0
    assert trade["amount"] == 200000.0
    assert trade["watch_id"] == 11 and trade["event_id"] == 22
    assert all(item["passed"] for item in trade["gates"])


def test_auto_order_rejected_when_auto_switch_off(trading_engine, trading_on):
    """① 开、⑤ 显式关：自动单被拒并落审计，不产生委托。"""
    from fusion.config import registry

    registry.save_overrides({"FUSION_AUTO_EXECUTE": "false"})
    reload_config()
    service = TradingService(engine=trading_engine)
    try:
        with pytest.raises(HTTPException) as caught:
            service.submit_from_event(
                "u1",
                {"id": 22, "symbol": "600519", "price": 10.0, "trigger_type": "entry"},
                {"id": 11, "position_size_pct": 10, "auto_execute": True},
            )
    finally:
        registry.save_overrides({"FUSION_AUTO_EXECUTE": "true"})
        reload_config()
    assert caught.value.status_code == 403
    assert "闸门⑤" in caught.value.detail
    rows = audit.list_trades("u1", engine=trading_engine)
    assert len(rows) == 1
    assert rows[0]["status"] == "rejected"
    assert rows[0]["source"] == "auto"
    assert rows[0]["order_id"] is None


def test_bad_lot_size_leaves_rejected_audit(trading_engine):
    """参数校验失败也要留痕：400 与 rejected 审计同时成立，原因写明是哪条参数。"""
    service = TradingService(engine=trading_engine)
    with pytest.raises(HTTPException) as caught:
        _submit(service, qty=150)
    assert caught.value.status_code == 400
    assert "数量需为 100 股的整数倍" in caught.value.detail
    rows = audit.list_trades("u1", engine=trading_engine)
    assert len(rows) == 1
    assert rows[0]["status"] == "rejected"
    assert "数量需为 100 股的整数倍" in (rows[0]["error_msg"] or "")
    assert rows[0]["qty"] == 150
    assert rows[0]["symbol"] == "600519"
    assert rows[0]["side"] == "buy"
    assert rows[0]["order_id"] is None


def test_empty_symbol_leaves_rejected_audit(trading_engine):
    service = TradingService(engine=trading_engine)
    with pytest.raises(HTTPException) as caught:
        _submit(service, symbol="  ")
    assert caught.value.status_code == 400
    assert caught.value.detail == "标的不能为空"
    rows = audit.list_trades("u1", engine=trading_engine)
    assert len(rows) == 1
    assert rows[0]["status"] == "rejected"
    assert rows[0]["error_msg"] == "标的不能为空"
    assert rows[0]["qty"] == 100


def test_audit_failure_keeps_the_bad_request(trading_engine, monkeypatch):
    """审计写失败只记日志：下单仍然返回原来的 400，不升级成 500。"""
    attempts = []

    def boom(*args, **kwargs):
        attempts.append(kwargs.get("engine"))
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(audit, "record", boom)
    service = TradingService(engine=trading_engine)
    with pytest.raises(HTTPException) as caught:
        _submit(service, qty=150)
    assert caught.value.status_code == 400
    assert "数量需为 100 股的整数倍" in caught.value.detail
    assert len(attempts) == 1
    monkeypatch.undo()
    assert audit.list_trades("u1", engine=trading_engine) == []


# ---------------------------------------------------------------- 实盘连不上：如实报不可用

LIVE_PROBE_OK = {"available": True, "reason": "xtquant 可用"}
CONNECT_ERROR = "XtQuantTrader 连接被拒（测试桩）"


def _live_connect_fails(monkeypatch):
    """把实盘通道钉成「依赖在、connect 却抛 BrokerUnavailable」这一态。"""

    def broken_connect(self, account_id):
        raise broker_module.BrokerUnavailable(CONNECT_ERROR)

    monkeypatch.setattr(
        broker_module.MiniQMTBroker,
        "probe",
        staticmethod(lambda: dict(LIVE_PROBE_OK)),
    )
    monkeypatch.setattr(broker_module.MiniQMTBroker, "connect", broken_connect)


def test_a_failed_live_connect_reports_unavailable_instead_of_pretending(monkeypatch):
    """判据自证核心：connect 抛 BrokerUnavailable → 仍是实盘通道，但 notice 明说不可用。

    修前这条必红：旧实现吞掉异常后返回 ``degraded=False`` + 「实盘通道已接通」。
    这里同时钉住「不降级」的三项：``mode`` 仍是 live、``is_sim`` 仍是 False、实例还是
    :class:`MiniQMTBroker`（不是模拟盘通道）。
    """
    _live_connect_fails(monkeypatch)
    built = broker_module.build_broker("live", account_id="u1", broker_name="miniqmt")
    assert built["mode"] == "live"
    assert built["is_sim"] is False
    assert isinstance(built["broker"], broker_module.MiniQMTBroker)
    notice = built["notice"]
    assert notice["degraded"] is True
    assert notice["code"] == "broker_connect_failed"
    assert CONNECT_ERROR in notice["message"], notice
    assert "实盘通道已接通" not in notice["message"], notice


def test_probe_unavailable_still_degrades_to_the_simulator(monkeypatch):
    """回归：依赖缺失那一态照旧降级模拟盘（线上 Linux 走的就是这条），一个字没变。"""
    monkeypatch.setattr(
        broker_module.MiniQMTBroker,
        "probe",
        staticmethod(lambda: {"available": False, "reason": "xtquant 不可用（ModuleNotFoundError）"}),
    )
    built = broker_module.build_broker("live", account_id="u2", broker_name="miniqmt")
    assert built["mode"] == "sim"
    assert built["is_sim"] is True
    assert isinstance(built["broker"], broker_module.SimulatorBroker)
    assert built["notice"]["degraded"] is True
    assert built["notice"]["code"] == "xtquant_unavailable"
    assert "已降级为模拟盘" in built["notice"]["message"]


def test_submit_refuses_the_order_when_the_live_channel_cannot_connect(
    trading_engine, monkeypatch
):
    """守卫：拿到 ``broker_connect_failed`` 就不许往下单走，``buy_stock`` 一次都不许调。"""
    from fusion.config import registry

    _live_connect_fails(monkeypatch)
    placed = []
    monkeypatch.setattr(
        broker_module.MiniQMTBroker,
        "buy_stock",
        lambda self, code, qty, price, price_type="limit": placed.append(code) or {},
    )
    registry.save_overrides({"FUSION_ENABLE_TRADING": "true", "FUSION_TRADE_MODE": "live"})
    reload_config()
    try:
        service = TradingService(engine=trading_engine)
        with pytest.raises(HTTPException) as caught:
            _submit(service)
    finally:
        registry.clear_overrides()
        reload_config()
    assert caught.value.status_code == 503
    assert "实盘不可用" in caught.value.detail
    assert CONNECT_ERROR in caught.value.detail
    assert placed == []
    rows = audit.list_trades("u1", engine=trading_engine)
    assert len(rows) == 1
    assert rows[0]["status"] == "rejected"
    assert "实盘不可用" in (rows[0]["error_msg"] or "")


def test_account_reports_live_unavailable_when_the_channel_cannot_connect(trading_engine, monkeypatch):
    """账户快照：实盘连不上时返回 503 与原因，不拿 0 值顶真实资金、也不出通用 500。

    判别点在前端提示链上：交易页下单失败后立刻 ``reloadAccount()``，账户接口若 500，
    通用文案「服务暂时不可用，请稍后重试」会把刚上屏的「券商连接失败，实盘不可用」盖掉。
    """
    from fusion.config import registry

    _live_connect_fails(monkeypatch)
    registry.save_overrides({"FUSION_ENABLE_TRADING": "true", "FUSION_TRADE_MODE": "live"})
    reload_config()
    try:
        with pytest.raises(HTTPException) as caught:
            TradingService(engine=trading_engine).account("u1")
    finally:
        registry.clear_overrides()
        reload_config()
    assert caught.value.status_code == 503
    assert "实盘不可用" in caught.value.detail
    assert CONNECT_ERROR in caught.value.detail


def test_cancel_reports_live_unavailable_when_the_channel_cannot_connect(trading_engine, monkeypatch):
    """撤单：实盘连不上时同样报 503，不谎称「通道未接受撤单」，也不去调通道。"""
    _live_connect_fails(monkeypatch)
    cancelled = []
    monkeypatch.setattr(
        broker_module.MiniQMTBroker,
        "cancel_order",
        lambda self, order_id: cancelled.append(order_id) or True,
    )
    order_id = broker_module.new_client_order_id()
    audit.record(
        {"user_id": "u1", "symbol": "600519", "side": "buy", "qty": 100, "price": 10.0,
         "status": "submitted", "order_id": order_id, "is_sim": False},
        engine=trading_engine,
    )
    with pytest.raises(HTTPException) as caught:
        TradingService(engine=trading_engine).cancel("u1", {"order_id": order_id})
    assert caught.value.status_code == 503
    assert "实盘不可用" in caught.value.detail
    assert cancelled == []
    assert audit.find_by_order(order_id, "u1", engine=trading_engine)["status"] == "submitted"


# ---------------------------------------------------------------- 模拟盘资金：每用户一份

SIM_DEFAULT = broker_module.SIM_INITIAL_CASH


def _sim_rows(engine, user_id=None):
    """表里落了几行（可按用户过滤）；判「每用户一行」与「隔离」读的都是这张表本身。"""
    from sqlalchemy import text

    sql = f"SELECT user_id, initial_cash FROM {audit.SIM_ACCOUNT_TABLE}"
    params = {}
    if user_id is not None:
        sql += " WHERE user_id = :user_id"
        params["user_id"] = str(user_id)
    with engine.begin() as conn:
        return [dict(row._mapping) for row in conn.execute(text(sql), params)]


def test_sim_capital_defaults_to_the_factory_value_without_a_row(trading_engine):
    """没设置过不是错误：答出厂默认资金 + ``is_default=True``，库里也不因此长出空行。"""
    capital = TradingService(engine=trading_engine).sim_capital("u1")
    assert capital == {"initial_cash": SIM_DEFAULT, "is_default": True}
    assert _sim_rows(trading_engine) == []


def test_saved_sim_capital_is_what_build_broker_gets(trading_engine, monkeypatch):
    """接线判据：保存 20 万后，``build_broker`` 的 ``cash`` 实参就是这 20 万。

    钉的是「调用点传了什么」：桩只记入参，照常调真实现，所以通道、闸门、审计全都照老路走。
    """
    service = TradingService(engine=trading_engine)
    assert service.save_sim_capital("u1", 200000) == {"initial_cash": 200000.0, "is_default": False}

    seen = []
    real = order_module.build_broker

    def spy(*args, **kwargs):
        seen.append(kwargs.get("cash"))
        return real(*args, **kwargs)

    monkeypatch.setattr(order_module, "build_broker", spy)
    account = service.account("u1")
    assert seen == [200000.0]
    # 资金真的进了账户快照：可用资金 = 该用户初始资金 - 成交净额（这里没有成交）
    assert account["account"]["cash"] == 200000.0
    assert account["account"]["total_assets"] == 200000.0


def test_sim_capital_is_isolated_per_user(trading_engine):
    """A 设 20 万后 B 仍是默认值；B 设 5 万不影响 A 的回读。

    这两条是 Boss 更正「每个用户一份资金」的判别力所在：一条守「看不到别人的」，
    一条守「改不动别人的」。
    """
    service = TradingService(engine=trading_engine)
    service.save_sim_capital("user-a", 200000)

    assert service.sim_capital("user-b") == {"initial_cash": SIM_DEFAULT, "is_default": True}
    assert service._cash("user-b") == SIM_DEFAULT

    service.save_sim_capital("user-b", 50000)
    assert service.sim_capital("user-a") == {"initial_cash": 200000.0, "is_default": False}
    assert service.sim_capital("user-b") == {"initial_cash": 50000.0, "is_default": False}
    assert service._cash("user-a") == 200000.0
    # 一人一行：两次保存只写各自那一行，没有第三条记录
    assert sorted(row["user_id"] for row in _sim_rows(trading_engine)) == ["user-a", "user-b"]


def test_saving_twice_keeps_one_row_per_user(trading_engine):
    """重复保存改的是同一行（主键 ``user_id``），不是「每次保存长一行、后写的被先写的盖住」。"""
    service = TradingService(engine=trading_engine)
    service.save_sim_capital("u1", 200000)
    service.save_sim_capital("u1", 300000)
    rows = _sim_rows(trading_engine, "u1")
    assert len(rows) == 1
    assert float(rows[0]["initial_cash"]) == 300000.0
    assert service.sim_capital("u1")["initial_cash"] == 300000.0


@pytest.mark.parametrize("bad", [0, -1, -0.01, float("nan"), float("inf"), float("-inf"), "abc", None])
def test_sim_capital_rejects_non_positive_or_non_finite(trading_engine, bad):
    """非法值 422 且一行都不写：0、负数、NaN、±inf、非数字都不许进库。"""
    service = TradingService(engine=trading_engine)
    with pytest.raises(HTTPException) as caught:
        service.save_sim_capital("u1", bad)
    assert caught.value.status_code == 422
    assert "大于 0 的有限数" in caught.value.detail
    assert _sim_rows(trading_engine) == []
    assert service.sim_capital("u1") == {"initial_cash": SIM_DEFAULT, "is_default": True}


def test_written_cash_survives_a_fill(trading_engine, trading_on, monkeypatch):
    """成交后可用资金从「用户设的那份」里扣：初始资金不是常量，台账口径也没变。"""
    monkeypatch.setattr(order_module, "realtime_price", lambda symbol: 20.0)
    service = TradingService(engine=trading_engine)
    service.save_sim_capital("u1", 300000)
    _submit(service, symbol="300750", price=20.0, price_type="market")
    assert service._cash("u1") == 298000.0


def test_a_stub_row_falls_back_to_the_same_factory_default(trading_engine):
    """库里有一行、金额那一列没写时，读到的仍是出厂本金。

    判据：同一个用户不该因为「库里恰好有一行」而看到两个不同的本金 —— 建表语句里的
    ``initial_cash`` 默认值与 ``SIM_INITIAL_CASH`` 必须是同一个数。改小那个默认值，这条必红。
    """
    from sqlalchemy import text

    from fusion import db as fusion_db

    with trading_engine.begin() as conn:
        conn.execute(
            text(f"INSERT INTO {audit.SIM_ACCOUNT_TABLE} (user_id, updated_at) VALUES (:user_id, :at)"),
            {"user_id": "u-stub", "at": fusion_db.now_iso()},
        )
    assert TradingService(engine=trading_engine).sim_capital("u-stub") == {
        "initial_cash": SIM_DEFAULT,
        "is_default": False,
    }
