"""资金级并发：钱包原子增量（Q-01）与提现条件更新（Q-03）。

三条用例都用栅栏把两个线程按在「都读完旧值、还没写」的位置上——那正是旧实现的
读-改-写窗口。旧实现下两笔只落一笔 / 同一张单被推进两次；改成一条原子 UPDATE 之后
两笔都落，状态流转也只有一个线程能改到行。

前两条是资金级并发（钱包加钱、提现打款）；第三条单独盯「同一单只能一个审批人」：
两个人的批准同时到达，只有一个能写进审批人。
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

from admin import wallet_store, withdraw_store
from admin.billing_store import InvalidPayload

from admin_account_fixture import insert_user
from admin_wallet_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    billing_engine,
    insert_wallet,
    ledger_rows,
    wallet_engine,
    wallet_row,
)

HOLDER = "张三丰"
CARD_NO = "6228480402564890018"
AMOUNT = 20000
SUPER_EMAIL = "race-approver@example.com"
SECOND_APPROVER = "race-approver-2@example.com"


def parallel(work):
    """两条线程一起起跑；线程里的异常带回主线程，由断言分拣。"""
    start = threading.Barrier(2)

    def run(_index):
        start.wait(timeout=10)
        try:
            return work()
        except Exception as exc:  # noqa: BLE001 - 用例要分拣成功结果与拒绝
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(run, range(2)))


# ── 一、钱包并发加钱：两笔都要落 ─────────────────────────────

@pytest.fixture
def read_before_write_gate(monkeypatch):
    """把旧实现「先读余额」压到栅栏上：两条线程都读完旧值再一起放行去写。

    账户行由用例先建好，这里只用一条普通 SELECT 读余额，不再走 ``INSERT IGNORE``——
    否则两条线程会先把同一行锁住，看到的就不是丢失更新而是锁等待。
    """
    barrier = threading.Barrier(2)
    seen = threading.local()

    def gated(conn, user_id, stamp):
        row = conn.execute(
            text(
                f"SELECT user_id, balance_cents, frozen_cents FROM {wallet_store.TABLE_ACCOUNTS} "
                "WHERE user_id = :user_id"
            ),
            {"user_id": str(user_id)},
        ).fetchone()
        held = dict(row._mapping)
        if not getattr(seen, "hit", False):
            seen.hit = True
            barrier.wait(timeout=10)
        return held

    monkeypatch.setattr(wallet_store, "account_row", gated)
    return barrier


def test_two_threads_crediting_the_same_wallet_keep_both_credits(wallet_engine, read_before_write_gate):
    """两线程各 +100：最终必须是 +200，两条流水记的也是两个不同的余额。"""
    user_id = insert_user(wallet_engine, email="race-credit@example.com")
    insert_wallet(wallet_engine, user_id, balance=1000)

    def work():
        with wallet_engine.begin() as conn:
            wallet_store.credit(
                conn, user_id=user_id, amount_cents=100, kind=wallet_store.KIND_ADJUST,
                remark="并发加钱",
            )
        return True

    outcomes = parallel(work)

    assert outcomes == [True, True]
    assert wallet_row(wallet_engine, user_id)["balance_cents"] == 1200
    assert sorted(row["balance_after_cents"] for row in ledger_rows(wallet_engine, user_id)) == [1100, 1200]


# ── 二、提现打款：同一张单只入账一次 ───────────────────────

def setup_approved_request(engine, *, email="race-withdraw@example.com"):
    user_id = insert_user(engine, email=email)
    insert_wallet(engine, user_id, balance=100000)
    card = wallet_store.add_card(
        user_id=user_id, holder_name=HOLDER, card_no=CARD_NO, bank_name="招商银行", engine=engine
    )
    item = withdraw_store.create_request(user_id=user_id, amount_cents=AMOUNT, card_id=card["id"], engine=engine)
    withdraw_store.approve(item["id"], actor=SUPER_EMAIL, engine=engine)
    withdraw_store.attach_voucher(item["id"], "/vouchers/race.png", engine=engine)
    return user_id, item["id"]


def gate_on_paid_edge(monkeypatch):
    """两条线程都把单子读成「已通过」、校验完这条边之后再一起往下走。"""
    barrier = threading.Barrier(2)
    original = withdraw_store._assert_edge

    def gated(current, target):
        if target == wallet_store.STATUS_PAID:
            barrier.wait(timeout=10)
        return original(current, target)

    monkeypatch.setattr(withdraw_store, "_assert_edge", gated)
    return barrier


def test_two_threads_paying_the_same_withdrawal_only_one_succeeds(wallet_engine, monkeypatch):
    """两线程同时打同一笔：只允许一条改到状态，钱包只清一次冻结、只记一条打款流水。"""
    user_id, request_id = setup_approved_request(wallet_engine)
    gate_on_paid_edge(monkeypatch)

    def work():
        return withdraw_store.mark_paid(request_id, actor=SUPER_EMAIL, engine=wallet_engine)

    outcomes = parallel(work)

    succeeded = [item for item in outcomes if isinstance(item, dict)]
    refused = [item for item in outcomes if isinstance(item, InvalidPayload)]
    assert len(succeeded) == 1
    assert len(refused) == 1
    # 修复前这里是钱包冻结额被扣穿（「提现单当前状态不允许该操作」）；
    # 现在应在状态流转那一步就被条件更新拒绝，不会走到钱包。
    assert "已被其他操作推进" in str(refused[0])
    assert succeeded[0]["status"] == "paid"
    assert wallet_row(wallet_engine, user_id) == {"balance_cents": 80000, "frozen_cents": 0}
    paid = [row for row in ledger_rows(wallet_engine, user_id) if row["kind"] == wallet_store.KIND_PAID]
    assert len(paid) == 1
    assert withdraw_store.get_request(request_id, engine=wallet_engine)["status"] == "paid"


# ── 三、同一单只能一个审批人（写进 WHERE，不只靠应用层判） ──────

def test_two_threads_approving_the_same_withdrawal_keep_only_one_approver(wallet_engine, monkeypatch):
    """两线程同时批准：只有一个写进审批人，另一个拿到明确的并发拒绝。"""
    user_id = insert_user(wallet_engine, email="race-approve@example.com")
    insert_wallet(wallet_engine, user_id, balance=100000)
    card = wallet_store.add_card(
        user_id=user_id, holder_name=HOLDER, card_no=CARD_NO, bank_name="招商银行", engine=wallet_engine
    )
    item = withdraw_store.create_request(
        user_id=user_id, amount_cents=AMOUNT, card_id=card["id"], engine=wallet_engine
    )
    barrier = threading.Barrier(2)
    original = withdraw_store._assert_edge

    def gated(current, target):
        barrier.wait(timeout=10)
        return original(current, target)

    monkeypatch.setattr(withdraw_store, "_assert_edge", gated)

    def work(actor):
        return withdraw_store.approve(item["id"], actor=actor, engine=wallet_engine)

    start = threading.Barrier(2)
    actors = [SUPER_EMAIL, SECOND_APPROVER]

    def run(actor):
        start.wait(timeout=10)
        try:
            return work(actor)
        except Exception as exc:  # noqa: BLE001 - 用例要分拣成功结果与拒绝
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(run, actors))

    succeeded = [entry for entry in outcomes if isinstance(entry, dict)]
    refused = [entry for entry in outcomes if isinstance(entry, InvalidPayload)]
    assert len(succeeded) == 1
    assert len(refused) == 1
    assert "已被其他操作推进" in str(refused[0])
    landed = withdraw_store.get_request(item["id"], engine=wallet_engine)
    assert landed["status"] == "approved"
    assert landed["reviewer_id"] in actors
