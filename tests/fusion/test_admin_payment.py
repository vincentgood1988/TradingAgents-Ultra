"""支付验收：凭据掩码与加密落库、掩码不改原值、订单退款连带撤销订阅、幂等索引存在。"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import table_indexes
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from admin import channel_store
from admin import order_store
from admin import store
from admin.billing_store import InvalidPayload
from api.services import auth_service

from admin_account_fixture import insert_user
from admin_billing_fixture import (
    SUPER_EMAIL,
    add_watch,
    auth_headers,
    billing_engine,
    client,
    grant_permissions,
    insert_order,
    insert_plan,
    insert_subscription,
    stamp,
    super_account,
    watch_flags,
)

MASK = channel_store.MASK
FINANCE_ONLY = json.dumps(["finance"])
FINANCE_AND_APPROVE = json.dumps(["finance", "approve"])
SYS_CONFIG = json.dumps(["sys_config"])


def operator_login(engine, permissions: str) -> None:
    grant_permissions(engine, permissions)


# ── 一、渠道列表只给掩码 ───────────────────────────────────────

def test_channel_list_returns_masks_only(billing_engine, client, auth_headers):
    assert channel_store.update_credentials(
        "alipay",
        {
            "app_id": "2021000000000000",
            "pid": "2088000000000000",
            "merchant_private_key": "private-plain-123",
            "alipay_public_key": "public-456",
            "notify_url": "https://pay.example.com/alipay/notify",
        },
    )["configured"] is True
    response = client.get("/admin/api/channels", headers=auth_headers)
    assert response.status_code == 200
    body = response.text
    assert "private-plain-123" not in body
    data = response.json()
    alipay = next(item for item in data["items"] if item["code"] == "alipay")
    assert alipay["configured"] is True
    assert {item["masked"] for item in alipay["credentials"]} == {MASK}
    store_value = store.config_get("payment_channel.alipay.merchant_private_key")
    assert store_value and store_value != "private-plain-123"
    assert store_value not in body
    assert auth_service.decrypt_secret(store_value) == "private-plain-123"


def test_channel_credentials_cover_merchant_and_wechat_app(billing_engine, client, auth_headers):
    items = {item["code"]: item for item in client.get("/admin/api/channels", headers=auth_headers).json()["items"]}
    alipay_keys = [item["key"] for item in items["alipay"]["credentials"]]
    assert alipay_keys == ["app_id", "pid", "merchant_private_key", "alipay_public_key", "notify_url"]
    wechat_keys = [item["key"] for item in items["wechatpay"]["credentials"]]
    assert wechat_keys == ["mch_id", "app_id", "app_secret", "api_v3_key", "cert_serial", "notify_url"]
    assert "access_token" not in wechat_keys


def test_secret_value_returns_only_the_requested_field(billing_engine, client, auth_headers):
    """按字段取密：只回指定字段，未填字段回 ``None``，未声明字段直接报错。"""
    channel_store.update_credentials(
        "alipay",
        {"app_id": "app-1", "merchant_private_key": "private-plain-123"},
    )
    assert channel_store.secret_value("alipay", "merchant_private_key") == "private-plain-123"
    assert channel_store.secret_value("alipay", "app_id") == "app-1"
    assert channel_store.secret_value("alipay", "pid") is None
    with pytest.raises(InvalidPayload, match="凭据字段不存在"):
        channel_store.secret_value("alipay", "secret_key")


def test_channel_list_counts_unconfigured_channels(billing_engine, client, auth_headers):
    data = client.get("/admin/api/channels", headers=auth_headers).json()
    assert data["total"] == 3
    assert data["unconfigured"] == 2
    assert sorted(data["unconfigured_codes"]) == ["alipay", "wechatpay"]
    manual = next(item for item in data["items"] if item["code"] == "manual")
    assert manual["requires_credentials"] is False
    assert manual["configured"] is True
    assert manual["enabled"] is True


# ── 二、掩码表示不改 ──────────────────────────────────────────

def test_mask_keeps_the_stored_credential(billing_engine, client, auth_headers):
    client.put(
        "/admin/api/channels/alipay",
        headers=auth_headers,
        json={"credentials": {"app_id": "app-1", "merchant_private_key": "private-plain-123"}},
    )
    before = store.config_get("payment_channel.alipay.merchant_private_key")
    response = client.put(
        "/admin/api/channels/alipay",
        headers=auth_headers,
        json={"credentials": {"merchant_private_key": MASK, "notify_url": ""}},
    )
    assert response.status_code == 200
    assert store.config_get("payment_channel.alipay.merchant_private_key") == before
    assert auth_service.decrypt_secret(store.config_get("payment_channel.alipay.merchant_private_key")) == "private-plain-123"


def test_unknown_credential_field_is_rejected(billing_engine, client, auth_headers):
    response = client.put("/admin/api/channels/alipay", headers=auth_headers, json={"credentials": {"secret_key": "x"}})
    assert response.status_code == 400
    assert "凭据字段不存在" in response.json()["detail"]


def test_manual_channel_refuses_credentials(billing_engine, client, auth_headers):
    response = client.put("/admin/api/channels/manual", headers=auth_headers, json={"credentials": {"api_token": "x"}})
    assert response.status_code == 400


def test_unknown_channel_is_404(billing_engine, client, auth_headers):
    assert client.put("/admin/api/channels/stripe", headers=auth_headers, json={"credentials": {}}).status_code == 404
    assert client.post("/admin/api/channels/stripe/test", headers=auth_headers).status_code == 404


# ── 三、启停与连通性自检 ──────────────────────────────────────

def test_toggle_channel_writes_the_flag(billing_engine, client, auth_headers):
    response = client.post("/admin/api/channels/alipay/toggle", headers=auth_headers, json={"enabled": True})
    assert response.status_code == 200
    assert response.json()["channel"]["enabled"] is True
    assert store.config_get("payment_channel.alipay.enabled") == "1"
    flipped = client.post("/admin/api/channels/alipay/toggle", headers=auth_headers)
    assert flipped.json()["channel"]["enabled"] is False


def test_connectivity_check_reports_missing_and_ok(billing_engine, client, auth_headers):
    missing = client.post("/admin/api/channels/alipay/test", headers=auth_headers)
    assert missing.status_code == 200
    assert missing.json()["ok"] is False
    assert missing.json()["result"]["status"] == "missing"
    assert "凭据未填完整" in missing.json()["message"]

    client.put(
        "/admin/api/channels/alipay",
        headers=auth_headers,
        json={
            "credentials": {
                "app_id": "app-1",
                "pid": "2088000000000000",
                "merchant_private_key": "private-key",
                "alipay_public_key": "public-key",
                "notify_url": "https://pay.example.com/alipay/notify",
            }
        },
    )
    ok = client.post("/admin/api/channels/alipay/test", headers=auth_headers)
    assert ok.json()["ok"] is True
    assert ok.json()["result"]["status"] == "ok"


def test_manual_channel_passes_without_credentials(billing_engine, client, auth_headers):
    response = client.post("/admin/api/channels/manual/test", headers=auth_headers)
    assert response.json()["ok"] is True
    assert response.json()["result"]["status"] == "ok"


def test_channels_need_sys_config(billing_engine, client, auth_headers):
    operator_login(billing_engine, FINANCE_AND_APPROVE)
    assert client.get("/admin/api/channels", headers=auth_headers).status_code == 404
    operator_login(billing_engine, SYS_CONFIG)
    assert client.get("/admin/api/channels", headers=auth_headers).status_code == 200


def test_every_channel_write_leaves_an_audit_row(billing_engine, client, auth_headers):
    client.put("/admin/api/channels/alipay", headers=auth_headers, json={"credentials": {"app_id": "app-1"}})
    client.post("/admin/api/channels/alipay/toggle", headers=auth_headers, json={"enabled": False})
    client.post("/admin/api/channels/alipay/test", headers=auth_headers)
    with billing_engine.begin() as conn:
        actions = [row[0] for row in conn.execute(
            text("SELECT action FROM admin_audit_log WHERE action LIKE 'admin.channels.%' ORDER BY id")
        ).fetchall()]
    assert actions == ["admin.channels.update", "admin.channels.toggle", "admin.channels.test"]


# ── 四、订单列表与详情 ────────────────────────────────────────

def test_order_list_shows_yuan_source_values_in_cents(billing_engine, client, auth_headers):
    plan_id = insert_plan(billing_engine, name="季付套餐", price_cents=199900)
    user_id = insert_user(billing_engine, email="chen@example.com")
    insert_order(billing_engine, user_id=user_id, plan_id=plan_id, amount_cents=199900)
    body = client.get("/admin/api/orders", headers=auth_headers).json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["amount_cents"] == 199900
    assert item["email"] == "chen@example.com"
    assert item["channel_code"] == "alipay"
    assert item["status_label"] == "已支付"
    assert body["today_count"] == 1
    assert body["today_cents"] == 199900


def test_order_filters_by_trade_id_status_and_channel(billing_engine, client, auth_headers):
    user_id = insert_user(billing_engine, email="chen@example.com")
    paid = insert_order(billing_engine, user_id=user_id, trade_id="PAY-ALIPAY-20261026143012-8F3K2A", status="paid")
    insert_order(billing_engine, user_id=user_id, trade_id="PAY-MANUAL-20261026143012-AAAAAA", status="pending", channel_code="manual")
    assert client.get("/admin/api/orders?trade_id=8F3K2A", headers=auth_headers).json()["total"] == 1
    assert client.get("/admin/api/orders?status=pending", headers=auth_headers).json()["total"] == 1
    assert client.get("/admin/api/orders?channel=manual", headers=auth_headers).json()["total"] == 1
    detail = client.get(f"/admin/api/orders/{paid}", headers=auth_headers).json()
    assert detail["trade_id"] == "PAY-ALIPAY-20261026143012-8F3K2A"
    assert client.get("/admin/api/orders/nope", headers=auth_headers).status_code == 404


def test_unknown_order_status_filter_is_rejected(billing_engine, client, auth_headers):
    assert client.get("/admin/api/orders?status=unknown", headers=auth_headers).status_code == 400


# ── 五、退款 ─────────────────────────────────────────────────

def test_refund_closes_the_order_and_revokes_the_subscription(billing_engine, client, auth_headers):
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine, email="chen@example.com")
    subscription_id = insert_subscription(billing_engine, user_id=user_id, plan_id=plan_id)
    order_id = insert_order(billing_engine, user_id=user_id, plan_id=plan_id, amount_cents=99900)
    add_watch(billing_engine, user_id, "600519")
    response = client.post(f"/admin/api/orders/{order_id}/refund", headers=auth_headers, json={"reason": "重复支付"})
    assert response.status_code == 200
    order = response.json()["order"]
    assert order["status"] == "refunded"
    assert order["refunded_at"]
    assert order["commission_revoked"] is False
    assert order["revoked_subscriptions"] == [subscription_id]
    assert order["watches_disabled"] == 1
    assert watch_flags(billing_engine, user_id) == {"600519": 0}
    with billing_engine.begin() as conn:
        row = conn.execute(
            text("SELECT action, after_json FROM admin_audit_log WHERE action = 'admin.orders.refund'")
        ).fetchone()
    assert row is not None
    assert "commission_revoked" in row[1]


def test_refund_refuses_unpaid_orders_and_second_calls(billing_engine, client, auth_headers):
    user_id = insert_user(billing_engine)
    pending = insert_order(billing_engine, user_id=user_id, status="pending")
    refused = client.post(f"/admin/api/orders/{pending}/refund", headers=auth_headers, json={"reason": "退款"})
    assert refused.status_code == 400
    assert "已支付" in refused.json()["detail"]

    paid = insert_order(billing_engine, user_id=user_id, status="paid")
    assert client.post(f"/admin/api/orders/{paid}/refund", headers=auth_headers, json={"reason": "退款"}).status_code == 200
    again = client.post(f"/admin/api/orders/{paid}/refund", headers=auth_headers, json={"reason": "退款"})
    assert again.status_code == 400
    assert "已退款" in again.json()["detail"]

    missing_reason = client.post(f"/admin/api/orders/{paid}/refund", headers=auth_headers, json={"reason": "  "})
    assert missing_reason.status_code == 400


def test_refund_without_plan_still_closes_the_order(billing_engine, client, auth_headers):
    user_id = insert_user(billing_engine)
    order_id = insert_order(billing_engine, user_id=user_id, plan_id=None)
    response = client.post(f"/admin/api/orders/{order_id}/refund", headers=auth_headers, json={"reason": "渠道撤销"})
    assert response.status_code == 200
    assert response.json()["order"]["revoked_subscriptions"] == []


# ── 五之二、人工核销 ─────────────────────────────────────────

def test_redeem_pending_order_marks_paid_and_activates_subscription(billing_engine, client, auth_headers):
    plan_id = insert_plan(billing_engine, name="人工核销套餐")
    user_id = insert_user(billing_engine, email="redeem@example.com")
    order_id = insert_order(
        billing_engine, user_id=user_id, plan_id=plan_id, status="pending", channel_code="manual"
    )
    response = client.post(
        f"/admin/api/orders/{order_id}/redeem",
        headers=auth_headers,
        json={"note": "银行转账已到账", "channel_txn_id": "MANUAL-TXN-1"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["order"]["status"] == "paid"
    assert body["order"]["channel_txn_id"] == "MANUAL-TXN-1"
    assert body["order"]["paid_at"]
    with billing_engine.begin() as conn:
        subscriptions = conn.execute(
            text("SELECT plan_id, source, status FROM user_subscription WHERE user_id = :user_id"),
            {"user_id": user_id},
        ).fetchall()
        raw = conn.execute(
            text("SELECT raw_payload FROM payment_order WHERE id = :id"), {"id": order_id}
        ).scalar()
        audit = conn.execute(
            text("SELECT after_json FROM admin_audit_log WHERE action = 'admin.orders.redeem'")
        ).fetchone()
    assert len(subscriptions) == 1
    assert subscriptions[0][0] == plan_id
    assert subscriptions[0][1] == "paid"
    assert subscriptions[0][2] == "active"
    payload = json.loads(raw)
    assert payload == {"source": "manual", "operator": SUPER_EMAIL, "note": "银行转账已到账"}
    assert audit is not None and "银行转账已到账" in audit[0]


def test_redeem_refuses_non_pending_orders(billing_engine, client, auth_headers):
    user_id = insert_user(billing_engine)
    paid = insert_order(billing_engine, user_id=user_id, status="paid")
    response = client.post(
        f"/admin/api/orders/{paid}/redeem", headers=auth_headers, json={"note": "重复核销"}
    )
    assert response.status_code == 409
    assert "待支付" in response.json()["detail"]
    plan_id = insert_plan(billing_engine)
    pending = insert_order(billing_engine, user_id=user_id, plan_id=plan_id, status="pending")
    assert client.post(
        f"/admin/api/orders/{pending}/redeem", headers=auth_headers, json={"note": "到账"}
    ).status_code == 200


def test_redeem_requires_note_and_known_order(billing_engine, client, auth_headers):
    user_id = insert_user(billing_engine)
    pending = insert_order(billing_engine, user_id=user_id, status="pending")
    assert client.post(f"/admin/api/orders/{pending}/redeem", headers=auth_headers, json={}).status_code == 422
    blank = client.post(f"/admin/api/orders/{pending}/redeem", headers=auth_headers, json={"note": "   "})
    assert blank.status_code == 400
    assert "核销备注" in blank.json()["detail"]
    missing = client.post("/admin/api/orders/nope/redeem", headers=auth_headers, json={"note": "到账"})
    assert missing.status_code == 404


def test_mark_paid_replay_keeps_the_subscription_single(billing_engine):
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine, email="replay@example.com")
    trade_id = "PAY-MANUAL-REPLAY-000001"
    insert_order(billing_engine, user_id=user_id, plan_id=plan_id, trade_id=trade_id, status="pending")
    first = order_store.mark_paid(trade_id, channel_txn_id="TXN-1", raw_payload={"source": "manual"})
    second = order_store.mark_paid(trade_id, channel_txn_id="TXN-1", raw_payload={"source": "manual"})
    assert first["idempotent"] is False
    assert second["idempotent"] is True
    with billing_engine.begin() as conn:
        total = conn.execute(
            text("SELECT COUNT(*) FROM user_subscription WHERE user_id = :user_id"), {"user_id": user_id}
        ).scalar()
    assert total == 1


# ── 五之三、原子置 paid、事务回退与金额校验 ─────────────────

def test_mark_paid_concurrent_replays_activate_once(billing_engine):
    """同一订单 6 路并发回执：只有一路真正置 paid 并开通，其余按幂等返回。"""
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine, email="race@example.com")
    trade_id = "PAY-ALIPAY-RACE-000001"
    insert_order(
        billing_engine, user_id=user_id, plan_id=plan_id, trade_id=trade_id, amount_cents=99900, status="pending"
    )

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(
            pool.map(lambda _: order_store.mark_paid(trade_id, amount_cents=99900), range(6))
        )

    assert sum(1 for item in results if item["idempotent"] is False) == 1
    assert sum(1 for item in results if item["idempotent"] is True) == 5
    with billing_engine.begin() as conn:
        total = conn.execute(
            text("SELECT COUNT(*) FROM user_subscription WHERE user_id = :user_id"), {"user_id": user_id}
        ).scalar()
        status = conn.execute(
            text("SELECT status FROM payment_order WHERE trade_id = :trade_id"), {"trade_id": trade_id}
        ).scalar()
    assert status == "paid"
    assert total == 1


def test_activation_failure_reverts_order_and_next_callback_retries(billing_engine, monkeypatch):
    """开通抛错：订单回退 pending 并落错误；下一次回执能重新开通，不被幂等短路。"""
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine, email="revert@example.com")
    trade_id = "PAY-ALIPAY-REVERT-000001"
    order_id = insert_order(
        billing_engine, user_id=user_id, plan_id=plan_id, trade_id=trade_id, amount_cents=99900, status="pending"
    )
    original = order_store.subscription_store.activate_paid

    def boom(**kwargs):
        raise RuntimeError("模拟开通失败")

    monkeypatch.setattr(order_store.subscription_store, "activate_paid", boom)
    with pytest.raises(RuntimeError, match="模拟开通失败"):
        order_store.mark_paid(trade_id, amount_cents=99900)

    with billing_engine.begin() as conn:
        row = conn.execute(
            text("SELECT status, paid_at, raw_payload FROM payment_order WHERE id = :id"), {"id": order_id}
        ).fetchone()
        subscriptions = conn.execute(
            text("SELECT COUNT(*) FROM user_subscription WHERE user_id = :user_id"), {"user_id": user_id}
        ).scalar()
    assert row[0] == "pending"
    assert row[1] is None
    payload = json.loads(row[2])
    assert payload["error"]["reason"] == "activation_failed"
    assert "模拟开通失败" in payload["error"]["detail"]
    assert subscriptions == 0

    monkeypatch.setattr(order_store.subscription_store, "activate_paid", original)
    retried = order_store.mark_paid(trade_id, channel_txn_id="TXN-AFTER-RETRY", amount_cents=99900)
    assert retried["idempotent"] is False
    assert retried["status"] == "paid"
    with billing_engine.begin() as conn:
        subscriptions = conn.execute(
            text("SELECT COUNT(*) FROM user_subscription WHERE user_id = :user_id"), {"user_id": user_id}
        ).scalar()
    assert subscriptions == 1


def test_mark_paid_missing_email_marks_needs_review(billing_engine):
    """订单反查不到邮箱：不许静默置 paid，落 needs_review 并写明 order_id 与缺失字段。"""
    plan_id = insert_plan(billing_engine)
    trade_id = "PAY-ALIPAY-NOEMAIL-000001"
    order_id = insert_order(
        billing_engine,
        user_id="U-NOT-EXIST-0001",
        plan_id=plan_id,
        trade_id=trade_id,
        amount_cents=99900,
        status="pending",
    )

    with pytest.raises(InvalidPayload) as caught:
        order_store.mark_paid(trade_id, amount_cents=99900)

    message = str(caught.value)
    assert order_id in message
    assert "email" in message
    with billing_engine.begin() as conn:
        row = conn.execute(
            text("SELECT status, raw_payload FROM payment_order WHERE id = :id"), {"id": order_id}
        ).fetchone()
    assert row[0] == order_store.STATUS_NEEDS_REVIEW
    payload = json.loads(row[1])
    assert payload["error"]["missing_fields"] == ["email"]


def test_mark_paid_missing_plan_marks_needs_review(billing_engine):
    user_id = insert_user(billing_engine, email="noplan@example.com")
    trade_id = "PAY-ALIPAY-NOPLAN-000001"
    order_id = insert_order(
        billing_engine,
        user_id=user_id,
        plan_id=None,
        trade_id=trade_id,
        amount_cents=99900,
        status="pending",
    )

    with pytest.raises(InvalidPayload) as caught:
        order_store.mark_paid(trade_id, amount_cents=99900)

    assert order_id in str(caught.value)
    assert "plan_id" in str(caught.value)
    with billing_engine.begin() as conn:
        row = conn.execute(
            text("SELECT status, raw_payload FROM payment_order WHERE id = :id"), {"id": order_id}
        ).fetchone()
    assert row[0] == order_store.STATUS_NEEDS_REVIEW
    assert json.loads(row[1])["error"]["missing_fields"] == ["plan_id"]


def test_mark_paid_rejects_amount_and_currency_mismatch(billing_engine):
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine, email="amount@example.com")
    trade_id = "PAY-ALIPAY-AMOUNT-000001"
    order_id = insert_order(
        billing_engine, user_id=user_id, plan_id=plan_id, trade_id=trade_id, amount_cents=99900, status="pending"
    )

    with pytest.raises(InvalidPayload, match=order_store.AMOUNT_MISMATCH):
        order_store.mark_paid(trade_id, amount_cents=100)
    with pytest.raises(InvalidPayload, match=order_store.CURRENCY_MISMATCH):
        order_store.mark_paid(trade_id, amount_cents=99900, currency="USD")

    with billing_engine.begin() as conn:
        status = conn.execute(
            text("SELECT status FROM payment_order WHERE id = :id"), {"id": order_id}
        ).scalar()
        subscriptions = conn.execute(
            text("SELECT COUNT(*) FROM user_subscription WHERE user_id = :user_id"), {"user_id": user_id}
        ).scalar()
    assert status == "pending"
    assert subscriptions == 0

    paid = order_store.mark_paid(trade_id, amount_cents=99900, currency="CNY")
    assert paid["idempotent"] is False
    assert paid["status"] == "paid"


# ── 六、幂等索引 ─────────────────────────────────────────────

def test_idempotency_index_exists(billing_engine):
    indexes = table_indexes(billing_engine, "payment_order")
    assert "uk_order_idem" in indexes
    columns = list(indexes["uk_order_idem"][0])
    assert columns == ["trade_id", "user_id", "amount_cents"]
    assert "channel_txn_id" not in columns, "幂等键含可空列：唯一索引里的空值互不相等"


def test_pending_orders_with_equal_keys_and_no_receipt_collide(billing_engine):
    """渠道回执还没回来时 channel_txn_id 为空，两条这样的订单同样必须撞键。"""
    user_id = insert_user(billing_engine)
    key = {
        "user_id": user_id,
        "trade_id": "PAY-ALIPAY-PENDING",
        "amount_cents": 99900,
        "status": "pending",
        "paid_at": None,
    }
    first = insert_order(billing_engine, **key)
    with billing_engine.begin() as conn:
        receipt = conn.execute(
            text("SELECT channel_txn_id FROM payment_order WHERE id = :id"), {"id": first}
        ).fetchone()
    assert receipt[0] is None
    with pytest.raises(IntegrityError) as caught:
        insert_order(billing_engine, **key)
    assert "payment_order" in str(caught.value)


def test_distinct_trade_ids_are_not_blocked_by_the_idempotency_key(billing_engine):
    """不同订单号的三笔待支付订单（同用户、同金额）都要插得进去：收紧幂等键不许误伤正常下单。"""
    user_id = insert_user(billing_engine)
    created = [
        insert_order(
            billing_engine,
            user_id=user_id,
            trade_id=f"PAY-ALIPAY-2026110416000{index}-{index:06d}",
            amount_cents=99900,
            status="pending",
            paid_at=None,
        )
        for index in range(1, 4)
    ]
    assert len(set(created)) == 3
    with billing_engine.begin() as conn:
        total = conn.execute(
            text("SELECT COUNT(*) FROM payment_order WHERE user_id = :user_id"), {"user_id": user_id}
        ).scalar()
    assert total == 3


def test_same_channel_receipt_cannot_be_booked_twice(billing_engine):
    user_id = insert_user(billing_engine)
    first = {"user_id": user_id, "trade_id": "PAY-ALIPAY-1", "channel_txn_id": "txn-1", "amount_cents": 99900}
    insert_order(billing_engine, **first)
    with pytest.raises(IntegrityError):
        insert_order(billing_engine, **first)
