"""T-05 佣金自动闭环：支付即记入、重复回调不重复、调度自动结算幂等且不发通知。"""

from __future__ import annotations

import asyncio

from sqlalchemy import text

from admin import commission_store, order_store
from scheduler import main as scheduler_main

from admin_account_fixture import insert_user
from admin_wallet_fixture import (  # noqa: F401 - billing_engine 是 wallet_engine 的上游夹具
    billing_engine,
    days,
    insert_commission,
    insert_invite,
    insert_order,
    insert_plan,
    ledger_rows,
    wallet_engine,
    wallet_row,
)


def commission_rows(engine, order_id):
    with engine.begin() as conn:
        return [
            dict(row._mapping)
            for row in conn.execute(
                text("SELECT * FROM commission_record WHERE order_id = :order_id"),
                {"order_id": order_id},
            ).fetchall()
        ]


def pending_paid_order(engine, *, trade_id: str, amount_cents: int = 99900):
    inviter = insert_user(engine, email=f"{trade_id.lower()}@inviter.example.com")
    invitee = insert_user(engine, email=f"{trade_id.lower()}@invitee.example.com")
    plan = insert_plan(engine)
    insert_invite(engine, inviter, invitee)
    order_id = insert_order(
        engine,
        user_id=invitee,
        plan_id=plan,
        trade_id=trade_id,
        amount_cents=amount_cents,
        status="pending",
    )
    return inviter, invitee, order_id


def test_mark_paid_writes_a_pending_commission_without_the_manual_endpoint(wallet_engine):
    inviter, _invitee, order_id = pending_paid_order(wallet_engine, trade_id="PAY-ALIPAY-AUTO-000001")
    item = order_store.mark_paid("PAY-ALIPAY-AUTO-000001", engine=wallet_engine)
    assert item["status"] == "paid"
    rows = commission_rows(wallet_engine, order_id)
    assert len(rows) == 1
    assert rows[0]["status"] == "pending"
    assert str(rows[0]["inviter_user_id"]) == str(inviter)
    assert int(rows[0]["order_amount_cents"]) == 99900


def test_replayed_callback_keeps_a_single_pending_commission(wallet_engine):
    _inviter, _invitee, order_id = pending_paid_order(wallet_engine, trade_id="PAY-ALIPAY-AUTO-000002")
    first = order_store.mark_paid("PAY-ALIPAY-AUTO-000002", engine=wallet_engine)
    after_first = commission_rows(wallet_engine, order_id)
    second = order_store.mark_paid("PAY-ALIPAY-AUTO-000002", engine=wallet_engine)
    after_second = commission_rows(wallet_engine, order_id)
    assert (first["idempotent"], second["idempotent"]) == (False, True)
    assert (len(after_first), len(after_second)) == (1, 1)
    assert after_second[0]["status"] == "pending"


def test_accrual_absorbs_the_unique_conflict_instead_of_erroring(wallet_engine):
    _inviter, _invitee, order_id = pending_paid_order(wallet_engine, trade_id="PAY-ALIPAY-AUTO-000003")
    order_store.mark_paid("PAY-ALIPAY-AUTO-000003", engine=wallet_engine)
    assert len(commission_rows(wallet_engine, order_id)) == 1
    assert commission_store.accrue_paid_order(order_id, engine=wallet_engine) is None
    assert len(commission_rows(wallet_engine, order_id)) == 1


def test_scheduler_settles_a_due_commission_once(wallet_engine):
    inviter = insert_user(wallet_engine, email="auto-settle-inviter@example.com")
    invitee = insert_user(wallet_engine, email="auto-settle-invitee@example.com")
    record_id = insert_commission(
        wallet_engine,
        inviter_user_id=inviter,
        invitee_user_id=invitee,
        order_id="ORD-AUTO-SETTLE",
        amount_cents=12345,
        unlock_at=days(-1),
        status="pending",
    )
    scheduler_main.reset_commission_settlement_state()
    assert wallet_row(wallet_engine, inviter) is None

    asyncio.run(scheduler_main._run_commission_settlement())
    first_balance = wallet_row(wallet_engine, inviter)
    assert first_balance == {"balance_cents": 12345, "frozen_cents": 0}

    scheduler_main.reset_commission_settlement_state()  # 模拟次日再跑一遍
    asyncio.run(scheduler_main._run_commission_settlement())
    assert wallet_row(wallet_engine, inviter) == first_balance
    assert [row["kind"] for row in ledger_rows(wallet_engine, inviter)] == ["commission_in"]
    with wallet_engine.begin() as conn:
        status = conn.execute(
            text("SELECT status FROM commission_record WHERE id = :id"), {"id": record_id}
        ).scalar()
    assert status == "settled"


def test_retry_after_settlement_failure_does_not_rescan_accrual(monkeypatch):
    calls = []

    def fake_accrue(engine=None):
        calls.append("accrue")
        return []

    def flaky_settle(engine=None):
        calls.append("settle")
        raise RuntimeError("模拟结算失败")

    monkeypatch.setattr(commission_store, "accrue_pending", fake_accrue)
    monkeypatch.setattr(commission_store, "settle_due", flaky_settle)
    scheduler_main.reset_commission_settlement_state()
    asyncio.run(scheduler_main._run_commission_settlement())
    asyncio.run(scheduler_main._run_commission_settlement())
    assert calls == ["accrue", "settle", "settle"]
