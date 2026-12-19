"""Q-02 待支付订单超时关单：建单写 expires_at、调度关单幂等、过期订单支付回调被拒。

覆盖三件事：

1. 下单时 ``expires_at`` 就是 ``created_at + 30 分钟``（常量口径，不做配置项）；
2. ``order_store.close_expired`` 只关 ``status='pending' AND expires_at < now`` 的单，
   连跑第二次无变更、不报错；扫描后已被支付的那一条按 ``rowcount = 0`` 跳过；
3. 过期订单走支付成功路径（``mark_paid`` / 支付宝回调）必须被拒绝，不能重新激活成已支付。

真库用例依赖 ``MYSQL_TEST_URL``；没有配置时整条跳过，不假装通过。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from admin import billing_store, order_store
from admin.billing_store import InvalidPayload

from admin_account_fixture import insert_user
from user_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    USER_A,
    billing_engine,
    build_client,
    insert_order,
    insert_plan,
    wallet_engine,
)


def at(minutes: int) -> str:
    """相对当前时刻的 ISO 串（固定 6 位微秒）：负数表示已经过去。"""
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat(
        timespec="microseconds"
    )


def row_of(engine, order_id: str):
    with engine.begin() as conn:
        return conn.execute(
            text("SELECT status, paid_at, expires_at FROM payment_order WHERE id = :id"),
            {"id": order_id},
        ).fetchone()


def subscription_count(engine, user_id: str) -> int:
    with engine.begin() as conn:
        return conn.execute(
            text("SELECT COUNT(*) FROM user_subscription WHERE user_id = :user_id"),
            {"user_id": user_id},
        ).scalar()


# ── 一、下单写 expires_at ─────────────────────────────────────

def test_new_order_writes_expires_at_thirty_minutes_after_created_at(wallet_engine):
    plan_id = insert_plan(wallet_engine, price_cents=99900)
    response = build_client(USER_A).post("/v1/billing/subscription/order", json={"plan_id": plan_id})
    assert response.status_code == 200, response.text[:200]

    body = response.json()
    order_id = body["order"]["id"]
    with wallet_engine.begin() as conn:
        raw = conn.execute(
            text("SELECT created_at, expires_at FROM payment_order WHERE id = :id"),
            {"id": order_id},
        ).fetchone()
    created_at = datetime.fromisoformat(raw[0])
    expires_at = datetime.fromisoformat(raw[1])
    assert expires_at - created_at == timedelta(minutes=30)
    assert order_store.ORDER_TTL_MINUTES == 30
    # 对外契约同样带截止时刻：客户端无需知道 30 分钟这个常量也能展示有效期。
    assert body["order"]["expires_at"] == raw[1]
    assert body["payment"]["expires_at"] == raw[1]


# ── 二、关单任务：只关到期的待支付单，幂等 ────────────────────

def test_close_expired_closes_past_due_pending_orders_and_is_idempotent(billing_engine):
    user_id = insert_user(billing_engine, email="expiry-sweep@example.com")
    stale = insert_order(billing_engine, user_id=user_id, status="pending", expires_at=at(-60))
    future = insert_order(billing_engine, user_id=user_id, status="pending", expires_at=at(60))
    paid_past = insert_order(billing_engine, user_id=user_id, status="paid", expires_at=at(-60))

    first = order_store.close_expired(engine=billing_engine)
    assert first == {"scanned": 1, "closed": 1, "skipped": 0}
    assert row_of(billing_engine, stale)[0] == "expired"
    assert row_of(billing_engine, future)[0] == "pending"
    assert row_of(billing_engine, paid_past)[0] == "paid"

    # 连跑第二次：候选为空，不产生变更，也不报错
    second = order_store.close_expired(engine=billing_engine)
    assert second == {"scanned": 0, "closed": 0, "skipped": 0}


def test_close_expired_skips_an_order_paid_between_scan_and_update(billing_engine, monkeypatch):
    """扫描后用户刚好支付：条件更新 rowcount=0，按跳过处理，不当成错误。"""
    user_id = insert_user(billing_engine, email="expiry-race@example.com")
    past = at(-60)
    stale = insert_order(billing_engine, user_id=user_id, status="pending", expires_at=past)
    already_paid = insert_order(billing_engine, user_id=user_id, status="paid", expires_at=past)

    # 把「扫描」结果固定成两条：一条待支付、一条已被支付，模拟两次动作之间的竞态。
    monkeypatch.setattr(
        billing_store,
        "fetch_all",
        lambda sql, params=None, engine=None: [
            {"id": stale, "expires_at": past},
            {"id": already_paid, "expires_at": past},
        ],
    )
    result = order_store.close_expired(engine=billing_engine)

    assert result == {"scanned": 2, "closed": 1, "skipped": 1}
    assert row_of(billing_engine, stale)[0] == "expired"
    assert row_of(billing_engine, already_paid)[0] == "paid"


def test_close_expired_judges_the_second_boundary_by_time_not_string_order(billing_engine):
    """同一秒内微秒位数不同：字符串序会把已过期判断成未过期，关单必须按时间比。"""
    user_id = insert_user(billing_engine, email="expiry-boundary@example.com")
    past = insert_order(
        billing_engine,
        user_id=user_id,
        status="pending",
        expires_at="2026-11-27T01:20:00.900000+00:00",
    )
    future = insert_order(
        billing_engine,
        user_id=user_id,
        status="pending",
        expires_at="2026-11-27T01:20:01.100000+00:00",
    )

    result = order_store.close_expired(now="2026-11-27T01:20:01+00:00", engine=billing_engine)

    assert result == {"scanned": 1, "closed": 1, "skipped": 0}
    assert row_of(billing_engine, past)[0] == "expired"
    assert row_of(billing_engine, future)[0] == "pending"


def test_close_expired_leaves_an_unparseable_deadline_for_manual_review(billing_engine):
    """expires_at 坏值不静默改状态：关单任务跳过并留给人工核对。"""
    user_id = insert_user(billing_engine, email="expiry-bad-stamp@example.com")
    broken = insert_order(billing_engine, user_id=user_id, status="pending", expires_at="")

    result = order_store.close_expired(now="2026-11-27T01:20:01+00:00", engine=billing_engine)

    assert result == {"scanned": 0, "closed": 0, "skipped": 0}
    assert row_of(billing_engine, broken)[0] == "pending"


# ── 三、过期订单的支付成功路径必须被拒 ───────────────────────

def test_mark_paid_rejects_a_closed_expired_order(billing_engine):
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine, email="expired-paid@example.com")
    trade_id = "PAY-MANUAL-EXPIRED-000001"
    order_id = insert_order(
        billing_engine,
        user_id=user_id,
        plan_id=plan_id,
        trade_id=trade_id,
        status="expired",
        expires_at=at(-60),
        paid_at=None,
    )

    with pytest.raises(InvalidPayload, match=order_store.ORDER_EXPIRED):
        order_store.mark_paid(trade_id, engine=billing_engine)

    row = row_of(billing_engine, order_id)
    assert row[0] == "expired"
    assert row[1] is None
    assert subscription_count(billing_engine, user_id) == 0


def test_mark_paid_rejects_a_pending_order_whose_deadline_already_passed(billing_engine):
    """关单任务还没跑到，但 expires_at 已过：支付回调同样不能把它置为已支付。"""
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine, email="late-paid@example.com")
    trade_id = "PAY-MANUAL-EXPIRED-000002"
    order_id = insert_order(
        billing_engine,
        user_id=user_id,
        plan_id=plan_id,
        trade_id=trade_id,
        status="pending",
        expires_at=at(-1),
        paid_at=None,
    )

    with pytest.raises(InvalidPayload, match=order_store.ORDER_EXPIRED):
        order_store.mark_paid(trade_id, engine=billing_engine)

    row = row_of(billing_engine, order_id)
    assert row[0] == "expired"  # 支付路径按同一条件把这一条落到过期，而不是留在 pending
    assert row[1] is None
    assert subscription_count(billing_engine, user_id) == 0


def test_mark_paid_returns_the_winning_payment_when_expiry_close_loses_the_race(
    billing_engine, monkeypatch
):
    """过期分支的关单没推进（并发回调已置 paid）时，按幂等返回同一结果，不误报过期。"""
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine, email="race-paid@example.com")
    trade_id = "PAY-MANUAL-EXPIRED-000003"
    order_id = insert_order(
        billing_engine,
        user_id=user_id,
        plan_id=plan_id,
        trade_id=trade_id,
        status="pending",
        expires_at=at(-1),
        paid_at=None,
    )

    def paid_first(order_id_arg, engine=None):
        """模拟另一个回调在关单之前把同一行置为已支付。"""
        with billing_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE payment_order SET status = 'paid', paid_at = :paid_at "
                    "WHERE id = :id AND status = 'pending'"
                ),
                {"paid_at": at(0), "id": order_id_arg},
            )
        return False  # 本轮关单没有推进任何行

    monkeypatch.setattr(order_store, "_close_one", paid_first)
    item = order_store.mark_paid(trade_id, engine=billing_engine)

    assert item["idempotent"] is True
    assert item["status"] == "paid"
    assert row_of(billing_engine, order_id)[0] == "paid"
