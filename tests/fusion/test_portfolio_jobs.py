"""持仓定时任务：cron 校验与命中、任务增删改查、手动运行与自动执行持仓账。"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from fusion.portfolio import job


def _utc(hour, minute, day=22):
    return datetime(2026, 10, day, hour, minute, tzinfo=timezone.utc)


def _submitter(ok=True):
    calls = []

    def _run(user_id, symbols, trade_date=None):
        calls.append({"user_id": user_id, "symbols": list(symbols), "trade_date": trade_date})
        status = "submitted" if ok else "failed"
        return {symbol: {"job_id": f"job-{symbol}", "status": status} for symbol in symbols}

    _run.calls = calls
    return _run


@pytest.mark.parametrize("expr", ["30 15 * * 1-5", "*/15 9-15 * * *", "0 8 1,15 * *", "30 15 * * *"])
def test_validate_cron_accepts_five_fields(expr):
    assert job.validate_cron(expr) == expr


@pytest.mark.parametrize(
    "expr",
    ["", "30 15 * *", "75 15 * * *", "30 25 * * *", "30 15 32 * *", "30 15 * 13 *", "30 15 * * 9"],
)
def test_validate_cron_rejects_out_of_range(expr):
    with pytest.raises(ValueError):
        job.validate_cron(expr)


def test_cron_matches_only_at_configured_minute():
    thursday = _utc(7, 30)
    assert thursday.weekday() == 3
    assert job.cron_matches("30 15 * * 1-5", thursday) is True
    assert job.cron_matches("30 15 * * 1-5", _utc(7, 31)) is False
    assert job.cron_matches("30 15 * * 1-5", _utc(7, 30, day=25)) is False
    assert job.cron_matches("garbage", thursday) is False


def test_market_time_shifts_eight_hours():
    assert job.market_time(_utc(7, 30)).strftime("%H:%M") == "15:30"


def test_create_list_patch_delete_job(portfolio_engine):
    created = job.create_job("u1", "30 15 * * 1-5", engine=portfolio_engine)
    assert created["schedule_cron"] == "30 15 * * 1-5"
    assert created["enabled"] is False
    assert [item["id"] for item in job.list_jobs("u1", engine=portfolio_engine)] == [created["id"]]

    same = job.create_job("u1", "30 15 * * 1-5", enabled=True, engine=portfolio_engine)
    assert same["id"] == created["id"]
    assert same["enabled"] is True

    patched = job.update_job("u1", created["id"], {"schedule_cron": "0 16 * * *"}, engine=portfolio_engine)
    assert patched["schedule_cron"] == "0 16 * * *"
    assert job.update_job("u1", created["id"], {}, engine=portfolio_engine)["id"] == created["id"]
    assert job.delete_job("u1", created["id"], engine=portfolio_engine) is True
    assert job.list_jobs("u1", engine=portfolio_engine) == []


def test_update_missing_job_returns_none(portfolio_engine):
    assert job.update_job("u1", 999, {"enabled": True}, engine=portfolio_engine) is None


def test_run_job_submits_each_holding(portfolio_engine, monkeypatch):
    created = job.create_job("u1", job.DEFAULT_CRON, enabled=True, engine=portfolio_engine)
    monkeypatch.setattr(job, "holdings", lambda user_id, engine=None: [{"symbol": "600519.SH"}, {"symbol": "300750"}])
    submitter = _submitter()
    outcome = job.run_job("u1", created["id"], submitter=submitter, engine=portfolio_engine, now=_utc(7, 30))
    assert outcome["status"] == "success"
    assert outcome["total"] == 2
    assert submitter.calls[0]["symbols"] == ["600519", "300750"]
    stored = job.get_job("u1", created["id"], engine=portfolio_engine)
    assert stored["last_status"] == "success"
    assert stored["last_run_at"].startswith("2026-10-22")


def test_run_job_without_holdings_marks_empty(portfolio_engine, monkeypatch):
    created = job.create_job("u1", job.DEFAULT_CRON, engine=portfolio_engine)
    monkeypatch.setattr(job, "holdings", lambda user_id, engine=None: [])
    outcome = job.run_job("u1", created["id"], engine=portfolio_engine)
    assert outcome["status"] == "empty"
    assert job.get_job("u1", created["id"], engine=portfolio_engine)["last_status"] == "empty"


def test_run_job_submitter_failure_is_recorded(portfolio_engine, monkeypatch):
    created = job.create_job("u1", job.DEFAULT_CRON, engine=portfolio_engine)
    monkeypatch.setattr(job, "holdings", lambda user_id, engine=None: [{"symbol": "600519"}])

    def _boom(user_id, symbols, trade_date=None):
        raise RuntimeError("upstream down")

    outcome = job.run_job("u1", created["id"], submitter=_boom, engine=portfolio_engine)
    assert outcome["status"] == "failed"
    assert job.get_job("u1", created["id"], engine=portfolio_engine)["last_status"] == "failed"


def test_run_job_all_business_failures_still_record_failed(portfolio_engine, monkeypatch):
    """执行器正常返回、每一条都失败：仍是业务失败，记 failed（契约没变）。"""
    created = job.create_job("u1", job.DEFAULT_CRON, engine=portfolio_engine)
    monkeypatch.setattr(job, "holdings", lambda user_id, engine=None: [{"symbol": "600519"}])
    outcome = job.run_job("u1", created["id"], submitter=_submitter(ok=False), engine=portfolio_engine)
    assert outcome["status"] == "failed"
    assert job.get_job("u1", created["id"], engine=portfolio_engine)["last_status"] == "failed"


@pytest.mark.parametrize(
    "bogus",
    [
        {"600519": None},
        {"600519": "submitted"},
        {"600519": ["submitted"]},
        None,
        ["submitted"],
    ],
    ids=["value-none", "value-str", "value-list", "returns-none", "returns-list"],
)
def test_run_job_submitter_contract_violation_is_not_a_business_failure(
    portfolio_engine, monkeypatch, bogus
):
    """执行器返回值不合契约 → 抛 TypeError，不许被折成一条 failed 运行记录。

    旧口径在 ``item.get(...)`` 上抛 ``AttributeError``，被外层的 ``except Exception``
    吞掉，于是执行器写坏与上游真失败写进台账的读数完全一样（都是 failed）。
    """
    created = job.create_job("u1", job.DEFAULT_CRON, engine=portfolio_engine)
    monkeypatch.setattr(job, "holdings", lambda user_id, engine=None: [{"symbol": "600519"}])
    before = job.get_job("u1", created["id"], engine=portfolio_engine)["last_status"]

    def _bogus(user_id, symbols, trade_date=None):
        return bogus

    with pytest.raises(TypeError):
        job.run_job("u1", created["id"], submitter=_bogus, engine=portfolio_engine)
    # 这条运行根本没发生：last_status / last_run_at 都不许被改写
    stored = job.get_job("u1", created["id"], engine=portfolio_engine)
    assert stored["last_status"] == before
    assert stored["last_run_at"] is None


def test_run_daily_surfaces_submitter_contract_violation_as_error(portfolio_engine, monkeypatch):
    """run_daily 按单条任务失败记 error=TypeError，其余任务照常跑（违约不被伪装）。"""
    created = job.create_job("u1", job.DEFAULT_CRON, enabled=True, engine=portfolio_engine)
    monkeypatch.setattr(job, "holdings", lambda user_id, engine=None: [{"symbol": "600519"}])

    def _bogus(user_id, symbols, trade_date=None):
        return {"600519": None}

    result = job.run_daily(moment=_utc(7, 30), submitter=_bogus, engine=portfolio_engine)
    assert result["due"] == 1
    assert result["results"][0]["job_id"] == created["id"]
    assert result["results"][0]["status"] == "failed"
    assert result["results"][0]["error"] == "TypeError"


def test_run_job_missing_task(portfolio_engine):
    assert job.run_job("u1", 999, engine=portfolio_engine)["status"] == "missing"


def test_due_jobs_skips_already_run_today(portfolio_engine, monkeypatch):
    job.create_job("u1", job.DEFAULT_CRON, enabled=True, engine=portfolio_engine)
    job.create_job("u1", "0 9 * * *", enabled=False, engine=portfolio_engine)
    due = job.due_jobs(_utc(7, 30), engine=portfolio_engine)
    assert len(due) == 1
    monkeypatch.setattr(job, "holdings", lambda user_id, engine=None: [{"symbol": "600519"}])
    job.run_job("u1", due[0]["id"], submitter=_submitter(), engine=portfolio_engine, now=_utc(7, 30))
    assert job.due_jobs(_utc(7, 30), engine=portfolio_engine) == []


def test_run_daily_reports_due_count(portfolio_engine, monkeypatch):
    created = job.create_job("u1", job.DEFAULT_CRON, enabled=True, engine=portfolio_engine)
    monkeypatch.setattr(job, "holdings", lambda user_id, engine=None: [{"symbol": "600519"}])
    result = job.run_daily(moment=_utc(7, 30), submitter=_submitter(), engine=portfolio_engine)
    assert result["status"] == "success"
    assert result["due"] == 1
    assert result["results"][0]["job_id"] == created["id"]


def test_upsert_position_weights_cost(portfolio_engine):
    first = job.upsert_position(
        "u1", {"symbol": "600519", "quantity": 100, "price": 1800.0, "name": "贵州茅台"}, engine=portfolio_engine
    )
    assert first["quantity"] == 100 and first["cost_price"] == 1800.0
    second = job.upsert_position(
        "u1", {"symbol": "600519", "quantity": 100, "price": 1900.0}, engine=portfolio_engine
    )
    assert second["quantity"] == 200
    assert second["cost_price"] == 1850.0
    assert second["buy_date"]


def test_upsert_position_rejects_bad_quantity(portfolio_engine):
    with pytest.raises(ValueError):
        job.upsert_position("u1", {"symbol": "600519", "quantity": 0, "price": 10}, engine=portfolio_engine)


def test_mark_to_market_and_close(portfolio_engine):
    job.upsert_position("u1", {"symbol": "600519", "quantity": 100, "price": 1800.0}, engine=portfolio_engine)
    marked = job.mark_to_market("u1", "600519", 1932.0, engine=portfolio_engine)
    assert marked["profit_loss"] == 13200.0
    assert marked["profit_loss_pct"] == 7.33
    closed = job.close_position("u1", "600519", engine=portfolio_engine)
    assert closed["status"] == "closed"
    assert closed["quantity"] == 0
    assert job.list_positions("u1", status="holding", engine=portfolio_engine) == []
    assert len(job.list_positions("u1", engine=portfolio_engine)) == 1


def test_portfolio_task_type_is_registered():
    import scheduler

    assert scheduler.get_task_handler(job.TASK_TYPE) is job.run_daily


# ── T+1 超卖回归：加仓不许把当天新买的仓位算成可卖 ──────────────────────
#
# 缺陷链（C-2k）：``order._apply_fill`` 买入时传 ``can_sell=0`` / ``buy_date=今天``，
# 但加仓分支只按白名单回写四列，两项都被丢掉 → ``buy_date`` 停在建仓那天，
# ``_sellable`` 里 ``buy_date < 今天`` 成立 ⇒ 把当天新买的数量也算成可卖，T+1 被绕过。


def _market_day_shift(days, base):
    """``base``（北京时间自然日，与 ``audit.market_day`` 同口径）偏移若干天的日期串。

    ``base`` 由使用者取一次传进来，不在用例里反复问时钟：跨午夜跑一次也不会出现
    「喂进去是昨天、断言要今天」这种自己跟自己对不上的抖动。
    """
    return (date.fromisoformat(base) + timedelta(days=days)).isoformat()


def _sellable(engine, monkeypatch, symbol="600519", user_id="u1"):
    """走真实可卖计算：``TradingService._sellable`` 是 T+1 判据的唯一出处，用例不另抄一份。

    底座持仓那一路显式给空集合：临时库里没有 ``imported_portfolio_positions`` 表，
    ``base_positions`` 会抛错后静默降级，并把原因写进 ``fusion/monitor/watch.py`` 的进程级
    ``_LAST_BASE_ERROR``。这里只验融合持仓表，不该顺带在别人的全局状态上留痕，也不该
    让本用例依赖「缺表降级」这条容错路径。
    """
    from fusion.trading import order as order_module

    monkeypatch.setattr(order_module, "base_positions", lambda user_id, engine=None: [])
    return order_module.TradingService(engine=engine)._sellable(user_id, symbol)


def _hold_yesterday_then_add_today(engine, today):
    """昨天 1000 股（可卖 1000）→ ``today`` 当天按成交回写的原样参数加仓 500 股（``can_sell=0``）。"""
    job.upsert_position(
        "u1",
        {
            "symbol": "600519",
            "quantity": 1000,
            "price": 10.0,
            "can_sell": 1000,
            "buy_date": _market_day_shift(-1, today),
        },
        engine=engine,
    )
    added = job.upsert_position(
        "u1",
        {
            "symbol": "600519",
            "quantity": 500,
            "price": 12.0,
            "can_sell": 0,
            "buy_date": today,
        },
        engine=engine,
    )
    return added


def test_add_on_position_refreshes_buy_date_and_keeps_old_sellable(portfolio_engine, monkeypatch):
    """加仓当天：买入日刷到今天、可卖量保持加仓前的 1000，可卖查询也只给 1000。"""
    from fusion.trading import audit

    today = audit.market_day()  # 与 _sellable 同口径的「今天」，一条用例只取一次
    added = _hold_yesterday_then_add_today(portfolio_engine, today)
    assert added["quantity"] == 1500
    assert added["buy_date"] == today
    assert added["can_sell"] == 1000
    assert _sellable(portfolio_engine, monkeypatch) == 1000


def test_add_on_keeps_yesterday_lot_sellable_today(portfolio_engine, monkeypatch):
    """生产真实序列：昨天买 1000（成交回写记 ``can_sell=0``）→ 今天加仓 500。

    账上 ``can_sell`` 从来不会自己滚到 ``quantity``（解锁只发生在 ``_sellable`` 里），
    所以加仓时必须按「旧仓是否已过 T+1」现算一次旧仓可卖量：今天该能卖 1000，
    既不是 0（把昨天的仓一起冻住），也不是 1500（把今天买的也算进去）。
    """
    from fusion.trading import audit

    today = audit.market_day()  # 与 _sellable 同口径的「今天」，一条用例只取一次
    job.upsert_position(
        "u1",
        {
            "symbol": "600519",
            "quantity": 1000,
            "price": 10.0,
            "can_sell": 0,
            "buy_date": _market_day_shift(-1, today),
        },
        engine=portfolio_engine,
    )
    added = job.upsert_position(
        "u1",
        {
            "symbol": "600519",
            "quantity": 500,
            "price": 12.0,
            "can_sell": 0,
            "buy_date": today,
        },
        engine=portfolio_engine,
    )
    assert added["quantity"] == 1500
    assert added["buy_date"] == today
    assert _sellable(portfolio_engine, monkeypatch) == 1000


def test_fill_writeback_path_keeps_t_plus_one(portfolio_engine, monkeypatch):
    """走真实成交回写（``TradingService._apply_fill``）：昨天买 1000 → 今天再买 500，今天只能卖 1000。

    上面的用例是直接喂 ``upsert_position`` 的参数；这条钉住链路上游——成交回写实际传的
    就是 ``can_sell=0`` / ``buy_date=今天``，参数一旦被改，这条先红。
    """
    from fusion import db as fusion_db
    from fusion.trading import audit, order as order_module

    today = audit.market_day()  # 与 _sellable 同口径的「今天」，一条用例只取一次
    monkeypatch.setattr(order_module, "base_positions", lambda user_id, engine=None: [])
    service = order_module.TradingService(engine=portfolio_engine)
    service._apply_fill("u1", {"symbol": "600519", "side": "buy"}, 1000, 10.0)
    held = job.position("u1", "600519", engine=portfolio_engine)
    # 这笔买入是昨天成交的：买入日退回一天，模拟「昨天买、今天加仓」。
    fusion_db.update_row(
        job.POSITION_TABLE,
        {"buy_date": _market_day_shift(-1, today)},
        {"id": held["id"]},
        engine=portfolio_engine,
    )
    service._apply_fill("u1", {"symbol": "600519", "side": "buy"}, 500, 12.0)
    added = job.position("u1", "600519", engine=portfolio_engine)
    assert added["quantity"] == 1500
    assert added["buy_date"] == today
    assert service._sellable("u1", "600519") == 1000


def test_position_is_fully_sellable_on_next_trading_day(portfolio_engine, monkeypatch):
    """下一交易日：加仓日已过去，T+1 解锁全部 1500（``can_sell`` 列本身没变）。"""
    from fusion import db as fusion_db
    from fusion.trading import audit

    today = audit.market_day()
    added = _hold_yesterday_then_add_today(portfolio_engine, today)
    fusion_db.update_row(
        job.POSITION_TABLE,
        {"buy_date": _market_day_shift(-1, today)},
        {"id": added["id"]},
        engine=portfolio_engine,
    )
    assert job.position("u1", "600519", engine=portfolio_engine)["can_sell"] == 1000
    assert _sellable(portfolio_engine, monkeypatch) == 1500
