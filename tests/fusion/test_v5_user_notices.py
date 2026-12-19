"""V5 卡16/条9（下）：四类业务事件的用户级通知触发点。

覆盖的核心事实：

- 佣金结算：只对本次真正从 pending 变成 settled 的笔发，重复结算不发第二条；
- 提现到账：``mark_paid()`` 成功才发；``approve()`` 不发；
- 套餐到期：到期前 3 天内一条、到期当天一条，同一订阅同一档位当天只发一次；
- 自配 token 失效：同一用户同一 Key 指纹 24 小时内只发一次，非 401/402 不发。

真库用例走 ``wallet_engine`` / ``billing_engine``：没有 ``MYSQL_TEST_URL`` 时整条跳过，
不假装通过。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from admin import commission_store, wallet_store, withdraw_store
from admin.billing_store import InvalidPayload
from api.fusion import operator_alerts
from api.services import auth_service
from scheduler import main as scheduler_main

from admin_account_fixture import insert_user
from admin_wallet_fixture import (  # noqa: F401 - 夹具按需注入
    SUPER_EMAIL,
    billing_engine,
    client,
    days,
    insert_commission,
    insert_plan,
    insert_subscription,
    insert_wallet,
    wallet_engine,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")


# ── 一、佣金结算 ─────────────────────────────────────────────

def test_commission_settle_notifies_each_settled_record_once(wallet_engine, monkeypatch):
    inviter = insert_user(wallet_engine, email="commission-notice@example.com")
    invitee = insert_user(wallet_engine, email="commission-invitee@example.com")
    record_id = insert_commission(
        wallet_engine,
        inviter_user_id=inviter,
        invitee_user_id=invitee,
        order_id="ORD-NOTICE-COMMISSION",
        amount_cents=12345,
        unlock_at=days(-1),
        status="pending",
    )
    batches = []
    monkeypatch.setattr(commission_store, "_notify_settled", lambda notices: batches.append(list(notices)))

    first = commission_store.settle_due(engine=wallet_engine)
    second = commission_store.settle_due(engine=wallet_engine)

    assert first["settled"] == [record_id]
    assert second["settled"] == []
    assert len(batches) == 1
    assert batches[0] == [
        {"user_id": inviter, "amount_cents": 12345, "ref_id": record_id}
    ]


def test_commission_settle_with_nothing_due_sends_nothing(wallet_engine, monkeypatch):
    batches = []
    monkeypatch.setattr(commission_store, "_notify_settled", lambda notices: batches.append(list(notices)))
    assert commission_store.settle_due(engine=wallet_engine)["count"] == 0
    assert batches == []


# ── 二、提现到账 ─────────────────────────────────────────────

def _withdraw_request(engine, *, email="withdraw-notice@example.com"):
    user_id = insert_user(engine, email=email)
    insert_wallet(engine, user_id, balance=50000)
    card = wallet_store.add_card(
        user_id=user_id, holder_name="张三丰", card_no="6228480402564890018", engine=engine
    )
    item = withdraw_store.create_request(
        user_id=user_id, amount_cents=20000, card_id=card["id"], engine=engine
    )
    return user_id, item


def test_withdraw_mark_paid_notifies_once_and_approve_is_silent(wallet_engine, monkeypatch):
    user_id, item = _withdraw_request(wallet_engine)
    notices = []
    monkeypatch.setattr(withdraw_store, "_notify_paid", lambda paid: notices.append(paid))

    withdraw_store.approve(item["id"], actor=SUPER_EMAIL, engine=wallet_engine)
    assert notices == []  # 审批通过不到账，不发

    withdraw_store.attach_voucher(item["id"], "/vouchers/notice.png", engine=wallet_engine)
    paid = withdraw_store.mark_paid(item["id"], actor=SUPER_EMAIL, engine=wallet_engine)

    assert paid["status"] == "paid"
    assert len(notices) == 1
    assert notices[0]["user_id"] == user_id
    assert notices[0]["amount_cents"] == 20000
    assert notices[0]["id"] == item["id"]

    with pytest.raises(InvalidPayload):
        withdraw_store.mark_paid(item["id"], actor=SUPER_EMAIL, engine=wallet_engine)
    assert len(notices) == 1  # 已打款的单不能再打，也不会再发一条


# ── 三、套餐到期 ─────────────────────────────────────────────

def test_subscription_expiry_tier_boundaries():
    now = datetime(2026, 11, 25, 10, 0, tzinfo=SHANGHAI)
    cases = [
        ("2026-11-25T00:01:00+08:00", "expiry_today"),   # 已过期但同一自然日
        ("2026-11-25T23:59:00+08:00", "expiry_today"),   # 今天晚些时候到期
        ("2026-11-26T00:00:00+08:00", "expiry_3d"),      # 明天
        ("2026-11-28T23:59:00+08:00", "expiry_3d"),      # 第 3 天（含）
        ("2026-11-29T00:00:00+08:00", None),             # 第 4 天起不发
        ("2026-11-24T23:59:00+08:00", None),             # 更早自然日已过期
        ("", None),
        ("not-a-date", None),
    ]
    for expires_at, expected in cases:
        assert scheduler_main.subscription_expiry_tier(expires_at, now=now) == expected, expires_at


async def _run_expiry_check(moment):
    """跑一轮检查，并等它排到后台的发送任务结束（用例要断言发送清单）。"""
    before = set(scheduler_main._background_tasks)
    await scheduler_main._run_subscription_expiry_checks(now=moment)
    pending = [task for task in scheduler_main._background_tasks if task not in before]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def test_expiry_check_sends_two_tiers_and_dedupes_per_day(monkeypatch):
    scheduler_main.reset_expiry_notice_state()
    moment = datetime(2026, 11, 25, 9, 0, tzinfo=SHANGHAI)
    rows = [
        {"id": "SUB-3D", "user_id": "u-3d", "expires_at": "2026-11-28T10:00:00+08:00"},
        {"id": "SUB-TODAY", "user_id": "u-today", "expires_at": "2026-11-25T08:00:00+08:00"},
        {"id": "SUB-FAR", "user_id": "u-far", "expires_at": "2026-12-01T10:00:00+08:00"},
        {"id": "SUB-PAST", "user_id": "u-past", "expires_at": "2026-11-24T23:00:00+08:00"},
    ]
    monkeypatch.setattr(
        scheduler_main, "_due_subscriptions", lambda now=None, engine=None: list(rows)
    )
    sent = []

    async def fake_send(user_id, title, body, kind, **kwargs):
        sent.append({"user_id": user_id, "title": title, "body": body, "kind": kind})
        return {"sent": True, "kind": kind}

    monkeypatch.setattr("api.fusion.notifications.send_user_message", fake_send)

    asyncio.run(_run_expiry_check(moment))
    assert [item["user_id"] for item in sent] == ["u-3d", "u-today"]
    assert sent[0]["kind"] == "subscription_expiry_3d"
    assert "2026-11-28" in sent[0]["body"] and "还有 3 天" in sent[0]["body"]
    assert sent[1]["kind"] == "subscription_expiry_today"
    assert "今天（2026-11-25）" in sent[1]["body"]

    # 同一天再跑一轮：两条都已发过，不重复
    asyncio.run(_run_expiry_check(moment))
    assert len(sent) == 2

    # 第二天：SUB-3D 仍在 3 天窗口内可再发一次；SUB-TODAY 已过自然日，不发
    asyncio.run(_run_expiry_check(moment + timedelta(days=1)))
    assert [item["user_id"] for item in sent] == ["u-3d", "u-today", "u-3d"]


def test_due_subscriptions_window_hits_real_db(billing_engine):
    """真库取数窗口：今天（含已过期时段）、第 2/3 天在内；第 4 天、更早、非 active 在外。"""
    user = insert_user(billing_engine, email="expiry-window@example.com")
    plan = insert_plan(billing_engine)
    now = datetime(2026, 11, 25, 9, 0, tzinfo=SHANGHAI)

    def at(delta):
        return (now + delta).astimezone(timezone.utc).isoformat()

    wanted = {
        "SUB-TODAY-PAST": at(timedelta(hours=-2)),
        "SUB-TODAY-FUTURE": at(timedelta(hours=2)),
        "SUB-D2": at(timedelta(days=2)),
        "SUB-D3": at(timedelta(days=3)),
    }
    unwanted = {
        "SUB-D4": at(timedelta(days=4)),
        "SUB-YESTERDAY": at(timedelta(days=-1)),
    }
    for sub_id, expires in {**wanted, **unwanted}.items():
        insert_subscription(
            billing_engine, id=sub_id, user_id=user, plan_id=plan,
            status="active", expires_at=expires,
        )
    insert_subscription(
        billing_engine, id="SUB-D3-REVOKED", user_id=user, plan_id=plan,
        status="revoked", expires_at=at(timedelta(days=3)),
    )

    got = {row["id"] for row in scheduler_main._due_subscriptions(now=now, engine=billing_engine)}
    assert got == set(wanted), got


# ── 四、自配 token 失效 ─────────────────────────────────────

def test_llm_key_failure_notifies_user_once_per_24h(monkeypatch):
    auth_service.reset_llm_key_notice_state()
    monkeypatch.setattr(operator_alerts, "trigger_llm_key_invalid", lambda *args, **kwargs: None)
    notices = []
    monkeypatch.setattr(
        auth_service, "_notify_llm_key_invalid", lambda *args: notices.append(args)
    )
    detail = "Error code: 401 - Invalid Authentication"

    auth_service.note_llm_key_failure("u-key", "sk-abc", detail)
    auth_service.note_llm_key_failure("u-key", "sk-abc", detail)  # 同一用户同一 Key：在途，跳过
    assert len(notices) == 1
    assert notices[0][1] == "u-key"
    assert "Key 无效或余额不足" in notices[0][3]

    auth_service.note_llm_key_failure("u-key", "sk-other", detail)  # 换 Key：另一条
    auth_service.note_llm_key_failure("u-other", "sk-abc", detail)  # 换用户：另一条
    assert len(notices) == 3

    auth_service.note_llm_key_failure("u-key", "sk-abc", "Request timed out")  # 非 401/402：不发
    auth_service.note_llm_key_failure("u-key", "", detail)  # 缺 Key：不发
    assert len(notices) == 3
    auth_service.reset_llm_key_notice_state()


def test_llm_key_notice_prunes_expired_entries():
    """长跑进程里旧条目要被清掉：不能每把非法 Key 都留一条永不删除的记录。"""
    auth_service.reset_llm_key_notice_state()
    start = datetime(2026, 11, 25, tzinfo=timezone.utc)
    old_fp = auth_service.llm_key_fingerprint("sk-old")
    new_fp = auth_service.llm_key_fingerprint("sk-new")

    old_key = auth_service._claim_llm_key_notice("u-old", old_fp, start)
    assert old_key is not None
    auth_service._finish_llm_key_notice(old_key, True, start)
    assert old_key in auth_service._llm_key_notice_sent

    new_key = auth_service._claim_llm_key_notice("u-new", new_fp, start + timedelta(hours=25))
    assert new_key is not None

    assert old_key not in auth_service._llm_key_notice_sent
    assert new_key in auth_service._llm_key_notice_inflight
    auth_service.reset_llm_key_notice_state()


def test_llm_key_notice_window_expires_after_24h():
    auth_service.reset_llm_key_notice_state()
    fingerprint = auth_service.llm_key_fingerprint("sk-window")
    start = datetime(2026, 11, 25, tzinfo=timezone.utc)

    key = auth_service._claim_llm_key_notice("u-window", fingerprint, start)
    assert key is not None
    assert auth_service._claim_llm_key_notice(
        "u-window", fingerprint, start + timedelta(hours=1)
    ) is None  # 还在途，不再起第二个线程

    auth_service._finish_llm_key_notice(key, True, start)
    assert auth_service._claim_llm_key_notice(
        "u-window", fingerprint, start + timedelta(hours=23)
    ) is None  # 成功发送后 24h 内不重发
    assert auth_service._claim_llm_key_notice(
        "u-window", fingerprint, start + timedelta(hours=24)
    ) is not None  # 满 24h 放行
    auth_service.reset_llm_key_notice_state()


def test_llm_key_notice_retries_after_a_failed_send():
    """真实投递失败（不是按设计不发）不算已发：下一次失败还能重试。"""
    auth_service.reset_llm_key_notice_state()
    fingerprint = auth_service.llm_key_fingerprint("sk-drop")
    start = datetime(2026, 11, 25, tzinfo=timezone.utc)

    key = auth_service._claim_llm_key_notice("u-drop", fingerprint, start)
    assert key is not None
    auth_service._finish_llm_key_notice(key, False, start)

    assert auth_service._claim_llm_key_notice(
        "u-drop", fingerprint, start + timedelta(minutes=1)
    ) is None  # 真实失败后 15 分钟退避，避免每几秒起一个线程
    retry = auth_service._claim_llm_key_notice(
        "u-drop", fingerprint, start + timedelta(minutes=16)
    )
    assert retry is not None
    assert retry not in auth_service._llm_key_notice_sent
    auth_service.reset_llm_key_notice_state()


def test_llm_notice_rest_window_classification():
    """成功与「按设计不发」压 24h；真实投递失败/部分通道失败要放行重试。"""
    assert auth_service._llm_notice_rests_window({"sent": True}) is True
    assert auth_service._llm_notice_rests_window(
        {"sent": False, "dropped": True, "reason": "email_disabled"}
    ) is True
    assert auth_service._llm_notice_rests_window(
        {"sent": False, "dropped": True, "reason": "no_address"}
    ) is True
    assert auth_service._llm_notice_rests_window(
        {"sent": False, "dropped": True, "reason": "TimeoutError"}
    ) is False
    assert auth_service._llm_notice_rests_window(
        {"sent": False, "dropped": False, "channels": {"email": False}}
    ) is False
