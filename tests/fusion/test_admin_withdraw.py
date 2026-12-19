"""提现验收：状态机、大额转复审、同一人复审、驳回解冻、卡号脱敏与打款。"""

from __future__ import annotations

import json

import pytest

from admin import wallet_store, withdraw_store
from admin.billing_store import InvalidPayload

from admin_account_fixture import insert_user
from admin_wallet_fixture import (
    SUPER_EMAIL,
    auth_headers,
    billing_engine,
    client,
    grant_permissions,
    insert_wallet,
    ledger_rows,
    super_account,
    wallet_engine,
    wallet_row,
)

FINANCE_AND_APPROVE = json.dumps(["finance", "approve"])
FINANCE_ONLY = json.dumps(["finance"])
SECOND_REVIEWER = "reviewer2@example.com"
HOLDER = "张三丰"
CARD_NO = "6228480402564890018"


def setup_wallet(engine, *, balance: int = 500000, email: str = "withdraw@example.com"):
    user_id = insert_user(engine, email=email)
    insert_wallet(engine, user_id, balance=balance)
    card = wallet_store.add_card(
        user_id=user_id, holder_name=HOLDER, card_no=CARD_NO, bank_name="招商银行", engine=engine
    )
    return user_id, card["id"]


def make_request(engine, *, amount: int = 20000, balance: int = 500000, email: str = "withdraw@example.com"):
    user_id, card_id = setup_wallet(engine, balance=balance, email=email)
    item = withdraw_store.create_request(
        user_id=user_id, amount_cents=amount, card_id=card_id, engine=engine
    )
    return user_id, item


# ── 一、状态机 ───────────────────────────────────────────────

def test_full_state_machine_runs_pending_reviewing_large_review_approved_paid(wallet_engine):
    _user_id, item = make_request(wallet_engine, amount=80000)
    request_id = item["id"]
    assert item["status"] == "pending"

    reviewing = withdraw_store.begin_review(request_id, actor=SUPER_EMAIL, engine=wallet_engine)
    assert reviewing["status"] == "reviewing"

    large = withdraw_store.approve(request_id, actor=SUPER_EMAIL, engine=wallet_engine)
    assert large["status"] == "large_review"
    assert large["reviewer_id"] == SUPER_EMAIL

    approved = withdraw_store.large_review(request_id, actor=SECOND_REVIEWER, engine=wallet_engine)
    assert approved["status"] == "approved"
    assert approved["large_reviewer_id"] == SECOND_REVIEWER

    withdraw_store.attach_voucher(request_id, "https://example.com/vouchers/wdr.png", engine=wallet_engine)
    paid = withdraw_store.mark_paid(request_id, actor=SUPER_EMAIL, engine=wallet_engine)
    assert paid["status"] == "paid"
    assert paid["paid_at"]


def test_illegal_jumps_are_rejected(wallet_engine):
    _user_id, item = make_request(wallet_engine, amount=80000)
    request_id = item["id"]
    with pytest.raises(InvalidPayload) as excinfo:
        withdraw_store.mark_paid(request_id, actor=SUPER_EMAIL, engine=wallet_engine)
    assert "不允许该操作" in str(excinfo.value) or "打款凭证" in str(excinfo.value)
    with pytest.raises(InvalidPayload):
        withdraw_store.large_review(request_id, actor=SECOND_REVIEWER, engine=wallet_engine)
    withdraw_store.approve(request_id, actor=SUPER_EMAIL, engine=wallet_engine)
    with pytest.raises(InvalidPayload):
        withdraw_store.approve(request_id, actor=SUPER_EMAIL, engine=wallet_engine)


def test_paid_request_cannot_be_advanced_again(wallet_engine):
    _user_id, item = make_request(wallet_engine, amount=10000)
    request_id = item["id"]
    withdraw_store.approve(request_id, actor=SUPER_EMAIL, engine=wallet_engine)
    withdraw_store.attach_voucher(request_id, "/vouchers/a.png", engine=wallet_engine)
    withdraw_store.mark_paid(request_id, actor=SUPER_EMAIL, engine=wallet_engine)
    with pytest.raises(InvalidPayload):
        withdraw_store.reject(request_id, "后悔了", actor=SUPER_EMAIL, engine=wallet_engine)


# ── 二、大额转复审 ───────────────────────────────────────────

def test_small_amount_is_approved_directly(wallet_engine, client, auth_headers):
    _user_id, item = make_request(wallet_engine, amount=49999)
    response = client.post(f"/admin/api/withdrawals/{item['id']}/approve", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()["withdrawal"]
    assert body["status"] == "approved"
    assert body["approval_level"] == "single"
    assert body["approval_label"] == "单级"


def test_amount_at_threshold_goes_to_large_review(wallet_engine, client, auth_headers):
    _user_id, item = make_request(wallet_engine, amount=50000)
    response = client.post(f"/admin/api/withdrawals/{item['id']}/approve", headers=auth_headers)
    body = response.json()["withdrawal"]
    assert body["status"] == "large_review"
    assert body["approval_level"] == "two_grade"
    assert body["approval_label"] == "两级"


def test_threshold_follows_admin_config(wallet_engine, client, auth_headers):
    from admin import store

    store.config_set(wallet_store.LARGE_THRESHOLD_KEY, "100000", engine=wallet_engine)
    _user_id, item = make_request(wallet_engine, amount=60000)
    body = client.post(f"/admin/api/withdrawals/{item['id']}/approve", headers=auth_headers).json()["withdrawal"]
    assert body["status"] == "approved"


def test_reviewer_may_not_review_his_own_approval(wallet_engine, client, auth_headers):
    _user_id, item = make_request(wallet_engine, amount=50000)
    client.post(f"/admin/api/withdrawals/{item['id']}/approve", headers=auth_headers)
    response = client.post(f"/admin/api/withdrawals/{item['id']}/large-review", headers=auth_headers)
    assert response.status_code == 400
    assert "不得与一级审批人同一人" in response.json()["detail"]
    assert client.get(f"/admin/api/withdrawals/{item['id']}", headers=auth_headers).json()["status"] == "large_review"


def test_large_review_needs_super_admin(wallet_engine, client, auth_headers):
    _user_id, item = make_request(wallet_engine, amount=50000)
    client.post(f"/admin/api/withdrawals/{item['id']}/approve", headers=auth_headers)
    grant_permissions(wallet_engine, FINANCE_AND_APPROVE)
    assert client.get("/admin/api/withdrawals", headers=auth_headers).status_code == 200
    assert client.post(f"/admin/api/withdrawals/{item['id']}/large-review", headers=auth_headers).status_code == 404
    grant_permissions(wallet_engine, FINANCE_ONLY)
    assert client.get("/admin/api/withdrawals", headers=auth_headers).status_code == 404


# ── 三、驳回解冻 ─────────────────────────────────────────────

def test_reject_returns_the_frozen_amount_to_the_balance(wallet_engine, client, auth_headers):
    user_id, item = make_request(wallet_engine, amount=20000, balance=500000)
    assert wallet_row(wallet_engine, user_id) == {"balance_cents": 480000, "frozen_cents": 20000}
    response = client.post(
        f"/admin/api/withdrawals/{item['id']}/reject", headers=auth_headers, json={"reason": "实名信息不符"}
    )
    assert response.status_code == 200
    assert response.json()["withdrawal"]["status"] == "rejected"
    after = wallet_row(wallet_engine, user_id)
    assert after == {"balance_cents": 500000, "frozen_cents": 0}
    assert after["balance_cents"] + after["frozen_cents"] == 500000
    ledger = ledger_rows(wallet_engine, user_id)
    assert [row["kind"] for row in ledger] == ["withdraw_freeze", "withdraw_refund"]
    assert [row["amount_cents"] for row in ledger] == [-20000, 20000]


def test_reject_needs_a_reason(wallet_engine, client, auth_headers):
    _user_id, item = make_request(wallet_engine, amount=20000)
    response = client.post(f"/admin/api/withdrawals/{item['id']}/reject", headers=auth_headers, json={"reason": "  "})
    assert response.status_code == 400
    assert "驳回原因" in response.json()["detail"]


def test_paid_request_clears_the_frozen_amount(wallet_engine):
    user_id, item = make_request(wallet_engine, amount=30000, balance=100000)
    withdraw_store.approve(item["id"], actor=SUPER_EMAIL, engine=wallet_engine)
    withdraw_store.attach_voucher(item["id"], "/vouchers/paid.png", engine=wallet_engine)
    withdraw_store.mark_paid(item["id"], actor=SUPER_EMAIL, engine=wallet_engine)
    assert wallet_row(wallet_engine, user_id) == {"balance_cents": 70000, "frozen_cents": 0}
    ledger = ledger_rows(wallet_engine, user_id)
    assert [row["kind"] for row in ledger] == ["withdraw_freeze", "withdraw_paid"]


def test_paid_needs_a_voucher_first(wallet_engine):
    _user_id, item = make_request(wallet_engine, amount=30000)
    withdraw_store.approve(item["id"], actor=SUPER_EMAIL, engine=wallet_engine)
    with pytest.raises(InvalidPayload) as excinfo:
        withdraw_store.mark_paid(item["id"], actor=SUPER_EMAIL, engine=wallet_engine)
    assert "打款凭证" in str(excinfo.value)


# ── 四、银行卡脱敏 ───────────────────────────────────────────

def test_detail_masks_the_card_number_and_holder_name(wallet_engine, client, auth_headers):
    _user_id, item = make_request(wallet_engine, amount=20000)
    response = client.get(f"/admin/api/withdrawals/{item['id']}", headers=auth_headers)
    assert response.status_code == 200
    raw = response.text
    assert CARD_NO not in raw
    assert HOLDER not in raw
    body = response.json()
    assert body["card_tail"] == CARD_NO[-4:]
    assert body["card_display"] == f"**** {CARD_NO[-4:]}"
    assert "card_no" not in body
    assert "holder_name" not in body
    secret = wallet_store.card_secret(body["card_id"], engine=wallet_engine)
    assert secret["card_no"] == CARD_NO
    assert secret["holder_name"] == HOLDER


def test_list_masks_every_row(wallet_engine, client, auth_headers):
    make_request(wallet_engine, amount=20000)
    make_request(wallet_engine, amount=30000, email="second-withdraw@example.com")
    raw = client.get("/admin/api/withdrawals", headers=auth_headers).text
    assert CARD_NO not in raw
    assert HOLDER not in raw
    body = json.loads(raw)
    assert body["total"] == 2
    assert body["summary"]["pending_count"] == 2
    assert {item["card_tail"] for item in body["items"]} == {CARD_NO[-4:]}


# ── 五、列表筛选与审批链 ────────────────────────────────────

def test_list_filters_by_status_and_amount_range(wallet_engine, client, auth_headers):
    make_request(wallet_engine, amount=20000)
    _user_id, big = make_request(wallet_engine, amount=60000, email="big@example.com")
    client.post(f"/admin/api/withdrawals/{big['id']}/approve", headers=auth_headers)
    assert client.get("/admin/api/withdrawals?status=large_review", headers=auth_headers).json()["total"] == 1
    assert client.get("/admin/api/withdrawals?status=pending", headers=auth_headers).json()["total"] == 1
    assert client.get("/admin/api/withdrawals?amount_min=500&amount_max=700", headers=auth_headers).json()["total"] == 1
    assert client.get("/admin/api/withdrawals?status=nope", headers=auth_headers).status_code == 400
    assert client.get("/admin/api/withdrawals/nope", headers=auth_headers).status_code == 404


def test_detail_carries_the_approval_chain(wallet_engine, client, auth_headers):
    _user_id, item = make_request(wallet_engine, amount=50000)
    client.post(f"/admin/api/withdrawals/{item['id']}/approve", headers=auth_headers)
    body = client.get(f"/admin/api/withdrawals/{item['id']}", headers=auth_headers).json()
    steps = [entry["step"] for entry in body["approval_chain"]]
    assert steps == ["提交申请", "一级审批"]
    assert body["approval_chain"][1]["actor"] == SUPER_EMAIL


def test_request_freezes_the_wallet_and_refuses_overdraft(wallet_engine):
    user_id, card_id = setup_wallet(wallet_engine, balance=10000)
    with pytest.raises(InvalidPayload):
        withdraw_store.create_request(user_id=user_id, amount_cents=20000, card_id=card_id, engine=wallet_engine)
    assert wallet_row(wallet_engine, user_id) == {"balance_cents": 10000, "frozen_cents": 0}
    with pytest.raises(InvalidPayload):
        withdraw_store.create_request(user_id=user_id, amount_cents=0, card_id=card_id, engine=wallet_engine)
