"""佣金与邀请验收：七张表、唯一约束、档位只升不降、规则边界、结算与退款撤销。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from conftest import table_columns, table_indexes
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from admin import commission_store, invite_store, store, sysconfig, user_store, wallet_schema, wallet_store
from admin.billing_store import InvalidPayload
from api.fusion import billing as fusion_billing
from api.fusion import deps as fusion_deps
from api.services import auth_service
from fusion import db as fusion_db
from fusion.config import registry

from admin_account_fixture import insert_user
from admin_wallet_fixture import (
    SUPER_EMAIL,
    billing_engine,
    auth_headers,
    client,
    commission_status,
    days,
    grant_permissions,
    insert_commission,
    insert_invite,
    insert_order,
    insert_plan,
    insert_wallet,
    ledger_rows,
    super_account,
    wallet_engine,
    wallet_row,
)

FINANCE_AND_APPROVE = json.dumps(["finance", "approve"])
FINANCE_ONLY = json.dumps(["finance"])
TASK_ADMIN = json.dumps(["task_admin"])
USER_MGMT = json.dumps(["user_mgmt"])


def fresh_engine(mysql_scratch, name: str):
    return mysql_scratch(name)


# ── 一、建表与索引 ───────────────────────────────────────────

def test_migration_creates_seven_tables_twice_without_error(mysql_scratch):
    engine = fresh_engine(mysql_scratch, "wallet-migrate.db")
    first = wallet_schema.migrate(engine)
    second = wallet_schema.migrate(engine)
    assert first["created_tables"] == list(wallet_schema.TABLES)
    assert len(first["created_tables"]) == 7
    assert second["created_tables"] == []
    assert second["backup_tables"] == []
    assert second["indexes_created"] == []
    assert second["columns"] == first["columns"]


def test_every_table_has_the_declared_columns(mysql_scratch):
    engine = fresh_engine(mysql_scratch, "wallet-columns.db")
    wallet_schema.migrate(engine)
    expected = wallet_schema.expected_columns()
    assert set(expected) == set(wallet_schema.TABLES)
    for table, needed in expected.items():
        present = table_columns(engine, table)
        assert set(needed) <= set(present), table
    assert table_columns(engine, "wallet_account") == ["user_id", "balance_cents", "frozen_cents", "updated_at"]
    assert table_columns(engine, "withdraw_request")[:5] == ["id", "user_id", "amount_cents", "card_id", "status"]


def test_unique_and_key_indexes_exist(mysql_scratch):
    engine = fresh_engine(mysql_scratch, "wallet-index.db")
    wallet_schema.migrate(engine)
    assert "uk_invitee" in table_indexes(engine, "invite_record")
    assert "idx_inviter" in table_indexes(engine, "invite_record")
    assert "uk_comm_order" in table_indexes(engine, "commission_record")
    assert "idx_comm_inviter" in table_indexes(engine, "commission_record")
    assert "idx_ledger_user" in table_indexes(engine, "wallet_ledger")
    # 钱包流水按 (kind, ref_id) 唯一：同一笔佣金解冻只可能留下一条入账流水。
    assert table_indexes(engine, "wallet_ledger")["uk_ledger_kind_ref"] == (("kind", "ref_id"), True)
    assert "uk_card_user" in table_indexes(engine, "withdraw_bank_card")
    assert "idx_card_user" not in table_indexes(engine, "withdraw_bank_card")
    assert "idx_withdraw_status" in table_indexes(engine, "withdraw_request")
    commission_indexes = table_indexes(engine, "commission_record")
    card_indexes = table_indexes(engine, "withdraw_bank_card")
    assert commission_indexes["uk_comm_order"] == (("order_id",), True)
    # 一人一卡由库约束保证：uk_card_user 必须带 unique 标记，且只落在 user_id 上
    assert card_indexes["uk_card_user"] == (("user_id",), True)


# ── 二、唯一约束 ─────────────────────────────────────────────

def test_one_invitee_cannot_bind_two_inviters(wallet_engine):
    first = insert_user(wallet_engine, email="first@example.com")
    second = insert_user(wallet_engine, email="second@example.com")
    invitee = insert_user(wallet_engine, email="invitee@example.com")
    invite_store.bind(inviter_user_id=first, invitee_user_id=invitee, engine=wallet_engine)
    with pytest.raises(InvalidPayload) as excinfo:
        invite_store.bind(inviter_user_id=second, invitee_user_id=invitee, engine=wallet_engine)
    assert "已经绑定" in str(excinfo.value)


def test_wallet_ledger_refuses_a_duplicate_kind_and_ref(wallet_engine):
    """(kind, ref_id) 唯一：重复入账在库层就被挡下，不靠调用方自觉。"""
    stamp_value = days(0)
    with wallet_engine.begin() as conn:
        wallet_store.write_ledger(
            conn, user_id="U-1", kind=wallet_store.KIND_COMMISSION, amount_cents=100,
            balance_after=100, ref_id="COM-DUP", remark="首次入账", stamp=stamp_value,
        )
    with pytest.raises(IntegrityError):
        with wallet_engine.begin() as conn:
            wallet_store.write_ledger(
                conn, user_id="U-1", kind=wallet_store.KIND_COMMISSION, amount_cents=100,
                balance_after=200, ref_id="COM-DUP", remark="重复入账", stamp=stamp_value,
            )


def test_one_order_cannot_produce_two_commissions(wallet_engine):
    inviter = insert_user(wallet_engine, email="inviter@example.com")
    invitee = insert_user(wallet_engine, email="invitee2@example.com")
    insert_commission(wallet_engine, inviter_user_id=inviter, invitee_user_id=invitee, order_id="ORD-DUP")
    with pytest.raises(IntegrityError):
        insert_commission(wallet_engine, inviter_user_id=inviter, invitee_user_id=invitee, order_id="ORD-DUP")


# ── 三、档位只升不降 ─────────────────────────────────────────

def test_locked_tier_refuses_to_go_down(wallet_engine):
    inviter = insert_user(wallet_engine, email="tier@example.com")
    commission_store.lock_tier(inviter, 2, engine=wallet_engine)
    with pytest.raises(InvalidPayload) as excinfo:
        commission_store.lock_tier(inviter, 1, engine=wallet_engine)
    assert "只升不降" in str(excinfo.value)
    assert commission_store.lock_tier(inviter, 4, engine=wallet_engine)["locked_tier"] == 4
    assert commission_store.profile(inviter, engine=wallet_engine)["locked_tier"] == 4


def test_accrual_raises_the_locked_tier_only_upwards(wallet_engine):
    inviter = insert_user(wallet_engine, email="accrue@example.com")
    plan = insert_plan(wallet_engine)
    commission_store.lock_tier(inviter, 4, engine=wallet_engine)
    for index in range(3):
        invitee = insert_user(wallet_engine, email=f"invitee-{index}@example.com")
        insert_invite(wallet_engine, inviter, invitee)
        insert_order(wallet_engine, user_id=invitee, plan_id=plan, amount_cents=10000, paid_at=days(0))
    commission_store.accrue_pending(engine=wallet_engine)
    assert commission_store.profile(inviter, engine=wallet_engine)["locked_tier"] == 4


# ── 四、规则边界必须单调递增 ─────────────────────────────────

def test_rules_default_to_five_tiers(wallet_engine, client, auth_headers):
    body = client.get("/admin/api/commission/rules", headers=auth_headers).json()
    assert [tier["ratio_percent"] for tier in body["tiers"]] == ["0", "20", "30", "40", "50"]
    assert body["tiers"][-1]["max_invitee"] is None
    assert body["unlock_days"] == 7
    assert body["settings"]["large_threshold_cents"] == 50000


def test_rules_with_non_monotonic_bounds_are_rejected(wallet_engine, client, auth_headers):
    payload = {
        "tiers": [
            {"min_invitee": 0, "max_invitee": 9, "ratio_bp": 2000},
            {"min_invitee": 5, "max_invitee": None, "ratio_bp": 3000},
        ]
    }
    response = client.put("/admin/api/commission/rules", headers=auth_headers, json=payload)
    assert response.status_code == 400
    assert "单调递增" in response.json()["detail"]
    assert client.get("/admin/api/commission/rules", headers=auth_headers).json()["tiers"][1]["min_invitee"] == 1


def test_rules_reject_overlapping_and_bad_ratio(wallet_engine, client, auth_headers):
    overlapping = {
        "tiers": [
            {"min_invitee": 0, "max_invitee": 9, "ratio_bp": 2000},
            {"min_invitee": 9, "max_invitee": None, "ratio_bp": 3000},
        ]
    }
    assert client.put("/admin/api/commission/rules", headers=auth_headers, json=overlapping).status_code == 400
    bad_ratio = {"tiers": [{"min_invitee": 0, "max_invitee": None, "ratio_bp": 20000}]}
    assert client.put("/admin/api/commission/rules", headers=auth_headers, json=bad_ratio).status_code == 400
    open_tail = {
        "tiers": [
            {"min_invitee": 0, "max_invitee": None, "ratio_bp": 1000},
            {"min_invitee": 10, "max_invitee": None, "ratio_bp": 2000},
        ]
    }
    assert client.put("/admin/api/commission/rules", headers=auth_headers, json=open_tail).status_code == 400


def test_rules_can_be_saved_and_read_back(wallet_engine, client, auth_headers):
    payload = {
        "tiers": [
            {"min_invitee": 0, "max_invitee": 4, "ratio_bp": 1500},
            {"min_invitee": 5, "max_invitee": None, "ratio_bp": 2500},
        ],
        "unlock_days": 3,
    }
    response = client.put("/admin/api/commission/rules", headers=auth_headers, json=payload)
    assert response.status_code == 200
    body = client.get("/admin/api/commission/rules", headers=auth_headers).json()
    assert [tier["ratio_bp"] for tier in body["tiers"]] == [1500, 2500]
    assert body["unlock_days"] == 3
    with wallet_engine.begin() as conn:
        actions = [row[0] for row in conn.execute(
            text("SELECT action FROM admin_audit_log WHERE action LIKE 'admin.commission.%'")
        ).fetchall()]
    assert actions == ["admin.commission.rules"]


# ── 五、结算与流水 ───────────────────────────────────────────

def settle_fixture(engine, *, amount_cents=99900, paid_days=-8):
    inviter = insert_user(engine, email="promoter@example.com")
    invitee = insert_user(engine, email="buyer@example.com")
    plan = insert_plan(engine, price_cents=amount_cents)
    insert_invite(engine, inviter, invitee)
    order_id = insert_order(engine, user_id=invitee, plan_id=plan, amount_cents=amount_cents, paid_at=days(paid_days))
    return inviter, invitee, order_id


def test_settle_accrues_then_unlocks_into_the_wallet(wallet_engine, client, auth_headers):
    inviter, _invitee, order_id = settle_fixture(wallet_engine)
    response = client.post("/admin/api/commission/settle", headers=auth_headers)
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["accrued_count"] == 1
    assert result["settled_count"] == 1
    assert result["total_cents"] == 19980
    assert commission_status(wallet_engine, order_id) == "settled"
    assert wallet_row(wallet_engine, inviter) == {"balance_cents": 19980, "frozen_cents": 0}
    ledger = ledger_rows(wallet_engine, inviter)
    assert [row["kind"] for row in ledger] == ["commission_in"]
    assert ledger[0]["amount_cents"] == 19980

    records = client.get("/admin/api/commission/records", headers=auth_headers).json()
    assert records["total"] == 1
    item = records["items"][0]
    assert item["inviter_email"] == "promoter@example.com"
    assert item["order_amount_cents"] == 99900
    assert item["ratio_bp"] == 2000
    assert item["ratio_percent"] == "20"
    assert item["amount_cents"] == 19980
    assert item["status_label"] == "已结算"


def test_commission_ratio_override_wins_over_the_tier(wallet_engine, client, auth_headers):
    inviter, _invitee, _order_id = settle_fixture(wallet_engine)
    assert user_store.set_commission_ratio(inviter, 35, engine=wallet_engine) == 35
    result = client.post("/admin/api/commission/settle", headers=auth_headers).json()["result"]
    assert result["total_cents"] == 34965
    item = client.get("/admin/api/commission/records", headers=auth_headers).json()["items"][0]
    assert item["ratio_bp"] == 3500
    assert item["ratio_percent"] == "35"
    assert item["amount_cents"] == 34965
    assert wallet_row(wallet_engine, inviter) == {"balance_cents": 34965, "frozen_cents": 0}


def test_commission_ratio_override_above_fifty_settles_at_fifty(wallet_engine, client, auth_headers):
    inviter, _invitee, _order_id = settle_fixture(wallet_engine)
    user_store.set_commission_ratio(inviter, 75, engine=wallet_engine)
    result = client.post("/admin/api/commission/settle", headers=auth_headers).json()["result"]
    assert result["total_cents"] == 49950
    item = client.get("/admin/api/commission/records", headers=auth_headers).json()["items"][0]
    assert item["ratio_bp"] == 5000


def test_commission_ratio_null_settles_by_the_tier_again(wallet_engine, client, auth_headers):
    inviter, _invitee, _order_id = settle_fixture(wallet_engine)
    user_store.set_commission_ratio(inviter, 35, engine=wallet_engine)
    assert user_store.set_commission_ratio(inviter, None, engine=wallet_engine) is None
    result = client.post("/admin/api/commission/settle", headers=auth_headers).json()["result"]
    assert result["total_cents"] == 19980
    item = client.get("/admin/api/commission/records", headers=auth_headers).json()["items"][0]
    assert item["ratio_bp"] == 2000


def test_settle_leaves_unsatisfied_unlock_time_pending(wallet_engine, client, auth_headers):
    inviter = insert_user(wallet_engine, email="later@example.com")
    invitee = insert_user(wallet_engine, email="later-buyer@example.com")
    plan = insert_plan(wallet_engine)
    insert_invite(wallet_engine, inviter, invitee)
    order_id = insert_order(wallet_engine, user_id=invitee, plan_id=plan, paid_at=days(0))
    result = client.post("/admin/api/commission/settle", headers=auth_headers).json()["result"]
    assert result["accrued_count"] == 1
    assert result["settled_count"] == 0
    assert commission_status(wallet_engine, order_id) == "pending"
    assert wallet_row(wallet_engine, inviter) is None


def test_settle_twice_credits_the_wallet_once(wallet_engine, client, auth_headers):
    """同一条 pending 记录连续结算两次：第二次不结算、钱包只入账一次。"""
    inviter, _invitee, order_id = settle_fixture(wallet_engine)
    first = client.post("/admin/api/commission/settle", headers=auth_headers).json()["result"]
    second = client.post("/admin/api/commission/settle", headers=auth_headers).json()["result"]
    assert (first["settled_count"], first["total_cents"]) == (1, 19980)
    assert (second["settled_count"], second["total_cents"]) == (0, 0)
    assert commission_status(wallet_engine, order_id) == "settled"
    assert wallet_row(wallet_engine, inviter) == {"balance_cents": 19980, "frozen_cents": 0}
    assert [row["kind"] for row in ledger_rows(wallet_engine, inviter)] == ["commission_in"]


def test_settle_one_rechecks_status_and_uses_the_update_rowcount(wallet_engine):
    """并发双点的核心判据：同一行第二次 UPDATE 拿到 rowcount=0，钱包不再入账。"""
    inviter = insert_user(wallet_engine, email="race@example.com")
    invitee = insert_user(wallet_engine, email="race-buyer@example.com")
    insert_wallet(wallet_engine, inviter)
    record_id = insert_commission(
        wallet_engine,
        inviter_user_id=inviter,
        invitee_user_id=invitee,
        order_id="ORD-RACE",
        amount_cents=1500,
        status="pending",
        unlock_at=days(-1),
    )
    with wallet_engine.begin() as conn:
        row = conn.execute(
            text("SELECT * FROM commission_record WHERE id = :id"), {"id": record_id}
        ).fetchone()._mapping
    stamp_value = days(0)
    with wallet_engine.begin() as conn:
        first = commission_store._settle_one(conn, dict(row), stamp_value)
        second = commission_store._settle_one(conn, dict(row), stamp_value)
    assert (first, second) == (True, False)
    assert wallet_row(wallet_engine, inviter) == {"balance_cents": 1500, "frozen_cents": 0}
    assert [row["kind"] for row in ledger_rows(wallet_engine, inviter)] == ["commission_in"]


def test_commission_detail_and_status_filter(wallet_engine, client, auth_headers):
    inviter, invitee, order_id = settle_fixture(wallet_engine)
    client.post("/admin/api/commission/settle", headers=auth_headers)
    records = client.get("/admin/api/commission/records?status=settled", headers=auth_headers).json()
    assert records["total"] == 1
    record_id = records["items"][0]["id"]
    detail = client.get(f"/admin/api/commission/records/{record_id}", headers=auth_headers).json()
    assert detail["order_id"] == order_id
    assert detail["profile"]["locked_tier"] == 2
    assert detail["profile"]["effective_invitee"] == 1
    assert client.get("/admin/api/commission/records/nope", headers=auth_headers).status_code == 404
    assert client.get("/admin/api/commission/records?status=nope", headers=auth_headers).status_code == 400


def test_settle_needs_finance_and_approve_like_the_list(wallet_engine, client, auth_headers):
    """结算与列表同一个权限点：只有 task_admin 也要 404，finance+approve 才能结算。"""
    grant_permissions(wallet_engine, TASK_ADMIN)
    assert client.post("/admin/api/commission/settle", headers=auth_headers).status_code == 404
    grant_permissions(wallet_engine, FINANCE_AND_APPROVE)
    assert client.post("/admin/api/commission/settle", headers=auth_headers).status_code == 200


# ── 六、退款撤销佣金 ─────────────────────────────────────────

def test_refund_revokes_a_settled_commission_and_claws_it_back(wallet_engine, client, auth_headers):
    inviter, _invitee, order_id = settle_fixture(wallet_engine)
    client.post("/admin/api/commission/settle", headers=auth_headers)
    assert wallet_row(wallet_engine, inviter)["balance_cents"] == 19980
    response = client.post(f"/admin/api/orders/{order_id}/refund", headers=auth_headers, json={"reason": "用户申请退款"})
    assert response.status_code == 200
    body = response.json()["order"]
    assert body["commission_revoked"] is True
    assert body["commission_clawback_cents"] == 19980
    assert commission_status(wallet_engine, order_id) == "revoked"
    assert wallet_row(wallet_engine, inviter)["balance_cents"] == 0
    ledger = ledger_rows(wallet_engine, inviter)
    assert [row["kind"] for row in ledger] == ["commission_in", "withdraw_refund"]
    assert ledger[-1]["amount_cents"] == -19980
    assert ledger[-1]["balance_after_cents"] == 0


def test_refund_revokes_a_pending_commission_without_clawback(wallet_engine, client, auth_headers):
    inviter = insert_user(wallet_engine, email="pending@example.com")
    invitee = insert_user(wallet_engine, email="pending-buyer@example.com")
    plan = insert_plan(wallet_engine)
    insert_invite(wallet_engine, inviter, invitee)
    order_id = insert_order(wallet_engine, user_id=invitee, plan_id=plan, paid_at=days(0))
    client.post("/admin/api/commission/settle", headers=auth_headers)
    assert commission_status(wallet_engine, order_id) == "pending"
    body = client.post(
        f"/admin/api/orders/{order_id}/refund", headers=auth_headers, json={"reason": "重复支付"}
    ).json()["order"]
    assert body["commission_revoked"] is True
    assert body["commission_clawback_cents"] == 0
    assert commission_status(wallet_engine, order_id) == "revoked"
    assert ledger_rows(wallet_engine, inviter) == []


def test_refund_without_commission_still_succeeds(wallet_engine, client, auth_headers):
    plan = insert_plan(wallet_engine)
    buyer = insert_user(wallet_engine, email="no-invite@example.com")
    order_id = insert_order(wallet_engine, user_id=buyer, plan_id=plan, paid_at=days(0))
    body = client.post(
        f"/admin/api/orders/{order_id}/refund", headers=auth_headers, json={"reason": "换套餐"}
    ).json()["order"]
    assert body["commission_revoked"] is False
    assert body["commission_clawback_cents"] == 0


# ── 七、邀请关系列表 ─────────────────────────────────────────

def test_invite_list_reports_state_summary_and_rows(wallet_engine, client, auth_headers):
    promoter = insert_user(wallet_engine, email="promoter2@example.com")
    effective = insert_user(wallet_engine, email="effective@example.com")
    trial = insert_user(wallet_engine, email="trial@example.com")
    unpaid = insert_user(wallet_engine, email="unpaid@example.com")
    insert_invite(wallet_engine, promoter, effective, first_paid_at=days(-3), is_effective=1)
    insert_invite(wallet_engine, promoter, trial)
    insert_invite(wallet_engine, promoter, unpaid)
    insert_subscription_row(wallet_engine, trial)
    body = client.get("/admin/api/invites", headers=auth_headers).json()
    assert body["total"] == 3
    assert body["summary"]["effective"] == 1
    assert body["summary"]["trial"] == 1
    assert body["summary"]["unpaid"] == 1
    labels = {item["invitee_user_id"]: item["state_label"] for item in body["items"]}
    assert labels[effective] == "有效推广"
    assert labels[trial] == "试用中"
    assert labels[unpaid] == "未付费"
    assert all(item["inviter_email"] == "promoter2@example.com" for item in body["items"])


def insert_subscription_row(engine, user_id: str):
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO user_subscription (id, user_id, plan_id, status, source, started_at, expires_at, "
                "revoked_at, created_at) VALUES (:id, :user_id, 'PLAN-TRIAL', 'active', 'grant', :started, "
                ":expires, NULL, :created)"
            ),
            {"id": f"SUB-{user_id[-6:].upper()}", "user_id": user_id, "started": days(-1),
             "expires": days(6), "created": days(-1)},
        )


def test_invite_list_filters_by_invitee_and_needs_user_mgmt(wallet_engine, client, auth_headers):
    promoter = insert_user(wallet_engine, email="promoter3@example.com")
    first = insert_user(wallet_engine, email="first-invitee@example.com")
    insert_invite(wallet_engine, promoter, first)
    body = client.get(f"/admin/api/invites?invitee_user_id={first[:8]}", headers=auth_headers).json()
    assert body["total"] == 1
    grant_permissions(wallet_engine, FINANCE_AND_APPROVE)
    assert client.get("/admin/api/invites", headers=auth_headers).status_code == 404
    grant_permissions(wallet_engine, USER_MGMT)
    assert client.get("/admin/api/invites", headers=auth_headers).status_code == 200


# ── 六、结算设置 8 项与「启用分档规则」开关 ─────────────────

def tiers_switch(client, auth_headers):
    """从运营端配置中心读开关值：与页面读的是同一个接口。"""
    body = client.get("/admin/api/config/switches", headers=auth_headers).json()["group"]
    item = next(row for row in body["items"] if row["key"] == sysconfig.COMMISSION_TIERS_KEY)
    return item["value"]


def test_settlement_settings_card_values_all_come_from_the_backend(wallet_engine, client, auth_headers):
    """结算设置 8 项里 7 项来自佣金规则接口、第 8 项来自配置中心，前端没有第二份常量。"""
    body = client.get("/admin/api/commission/rules", headers=auth_headers).json()
    assert body["settings"] == {
        "unlock_days": 7,
        "trial_counted": False,
        "refund_revokes": True,
        "settle_batch": "手动触发 · 到期自动可结",
        "min_withdraw_cents": 10000,
        "max_withdraw_cents": 500000,
        "large_threshold_cents": 50000,
    }


def test_settlement_settings_follow_the_backend_after_a_value_changes(wallet_engine, client, auth_headers):
    """改库里的最低提现金额，页面读到的就是新值（100.00 → 200.00）。"""
    before = client.get("/admin/api/commission/rules", headers=auth_headers).json()["settings"]
    assert before["min_withdraw_cents"] == 10000
    store.config_set("withdraw.min_cents", "20000")
    after = client.get("/admin/api/commission/rules", headers=auth_headers).json()["settings"]
    assert after["min_withdraw_cents"] == 20000


def trial_switch(client, auth_headers):
    body = client.get("/admin/api/config/switches", headers=auth_headers).json()["group"]
    item = next(row for row in body["items"] if row["key"] == sysconfig.COMMISSION_TRIAL_COUNTED_KEY)
    return item["value"]


def test_trial_counted_is_a_function_switch_defaulting_to_off(wallet_engine, client, auth_headers):
    """新键归功能开关组、布尔、出厂关闭；页面与接口读的是同一项。"""
    spec = sysconfig.item_spec(sysconfig.COMMISSION_TRIAL_COUNTED_KEY)
    assert spec is not None
    assert spec["type"] == "boolean"
    assert spec["default"] == "false"
    assert trial_switch(client, auth_headers) is False


def test_trial_counted_switch_saves_true_and_reads_back(wallet_engine, client, auth_headers):
    """存 true 后佣金规则接口读回 true；改回 false 后读回 false。"""
    assert client.get("/admin/api/commission/rules", headers=auth_headers).json()["settings"]["trial_counted"] is False
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_TRIAL_COUNTED_KEY: "true"})
    assert trial_switch(client, auth_headers) is True
    assert client.get("/admin/api/commission/rules", headers=auth_headers).json()["settings"]["trial_counted"] is True
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_TRIAL_COUNTED_KEY: "false"})
    assert trial_switch(client, auth_headers) is False
    assert client.get("/admin/api/commission/rules", headers=auth_headers).json()["settings"]["trial_counted"] is False


def test_tiers_switch_saves_and_reads_back_the_same_value(wallet_engine, client, auth_headers):
    """保存值 = 生效值：写 false 后同一个接口必须回 false，再写回 true 也一致。"""
    assert tiers_switch(client, auth_headers) is True
    saved = client.put(
        "/admin/api/config/switches",
        headers=auth_headers,
        json={"values": {sysconfig.COMMISSION_TIERS_KEY: "false"}},
    )
    assert saved.status_code == 200
    assert saved.json()["saved"] == 1
    assert tiers_switch(client, auth_headers) is False
    client.put(
        "/admin/api/config/switches",
        headers=auth_headers,
        json={"values": {sysconfig.COMMISSION_TIERS_KEY: "true"}},
    )
    assert tiers_switch(client, auth_headers) is True


def test_tiers_switch_lands_in_the_overlay_with_the_operator_on_record(wallet_engine, client, auth_headers):
    """非密项落 fusion_config 覆盖层，admin_config 里不出现明文行。"""
    client.put(
        "/admin/api/config/switches",
        headers=auth_headers,
        json={"values": {sysconfig.COMMISSION_TIERS_KEY: "false"}},
    )
    rows = fusion_db.fetch_all(
        "SELECT `key`, value FROM fusion_config WHERE `key` = :key", {"key": sysconfig.COMMISSION_TIERS_KEY}
    )
    assert [(row["key"], row["value"]) for row in rows] == [(sysconfig.COMMISSION_TIERS_KEY, "false")]
    assert store.config_get(sysconfig.COMMISSION_TIERS_KEY) is None
    with wallet_engine.begin() as conn:
        actions = [
            row[0]
            for row in conn.execute(
                text("SELECT action FROM admin_audit_log WHERE action = 'admin.sysconfig.update'")
            ).fetchall()
        ]
    assert actions == ["admin.sysconfig.update"]


# ── 八、分档开关真正决定取档结果 ─────────────────────────────

def save_switches(client, auth_headers, **values):
    """按配置中心的功能开关组写值：页面与用例走同一条写入路径。"""
    response = client.put("/admin/api/config/switches", headers=auth_headers, json={"values": values})
    assert response.status_code == 200, response.text
    return response


def test_switch_on_and_off_pick_different_ratios_for_the_same_count(wallet_engine, client, auth_headers):
    """同一个人数在开关两侧必须取到不同比例：开走第 3 档 3000，关走默认比例。"""
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_TIERS_KEY: "true"})
    on = commission_store.tier_for(10)
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_TIERS_KEY: "false"})
    off = commission_store.tier_for(10)
    assert on["ratio_bp"] == 3000
    assert on["tier"] == 3
    assert sysconfig.COMMISSION_DEFAULT_RATIO_BP == 2000
    assert off["ratio_bp"] == sysconfig.COMMISSION_DEFAULT_RATIO_BP
    assert off["ratio_bp"] != on["ratio_bp"]


def test_switch_off_gives_the_lowest_band_the_default_ratio(wallet_engine, client, auth_headers):
    """第 1 档（0 人）本来按 0% 取档；关闭分档后统一按默认比例，这就是「统一比例」的业务含义。"""
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_TIERS_KEY: "true"})
    assert commission_store.tier_for(0)["ratio_bp"] == 0
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_TIERS_KEY: "false"})
    assert commission_store.tier_for(0)["ratio_bp"] == sysconfig.COMMISSION_DEFAULT_RATIO_BP


def test_default_ratio_follows_the_operator_value(wallet_engine, client, auth_headers):
    """默认比例是配置项而非代码常量：改成 1500 后按 1500 取档，百分比文本同步变 15。"""
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_TIERS_KEY: "false"})
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_DEFAULT_RATIO_KEY: "1500"})
    tier = commission_store.tier_for(10)
    assert tier["ratio_bp"] == 1500
    assert commission_store.ratio_percent(tier["ratio_bp"]) == "15"


def test_default_ratio_rejects_values_outside_the_percent_range(client, auth_headers):
    """万分比只认 0–10000：越界写入被拒，取值仍是声明的出厂默认。"""
    for out_of_range in ("10001", "-1"):
        response = client.put(
            "/admin/api/config/switches",
            headers=auth_headers,
            json={"values": {sysconfig.COMMISSION_DEFAULT_RATIO_KEY: out_of_range}},
        )
        assert response.status_code == 400, out_of_range
    assert sysconfig.nonsecret_value(sysconfig.COMMISSION_DEFAULT_RATIO_KEY) == 2000


def test_switch_off_settles_the_default_ratio_into_the_record(wallet_engine, client, auth_headers):
    """落库验证：关掉分档、默认比例改成 1500 后结算一单，佣金记录里的比例与金额都按 1500 算。"""
    inviter, _invitee, order_id = settle_fixture(wallet_engine)
    save_switches(
        client,
        auth_headers,
        **{
            sysconfig.COMMISSION_TIERS_KEY: "false",
            sysconfig.COMMISSION_DEFAULT_RATIO_KEY: "1500",
        },
    )
    result = client.post("/admin/api/commission/settle", headers=auth_headers).json()["result"]
    assert result["accrued_count"] == 1
    rows = fusion_db.fetch_all(
        "SELECT ratio_bp, amount_cents FROM commission_record WHERE order_id = :order_id",
        {"order_id": order_id},
        engine=wallet_engine,
    )
    assert [(int(row["ratio_bp"]), int(row["amount_cents"])) for row in rows] == [(1500, 14985)]
    assert wallet_row(wallet_engine, inviter) == {"balance_cents": 14985, "frozen_cents": 0}


def test_switch_off_keeps_the_four_field_contract_of_the_tier(wallet_engine, client, auth_headers):
    """返回结构不变：关闭分档时仍给 ratio_bp / tier / min_invitee / max_invitee 四个键。"""
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_TIERS_KEY: "false"})
    tier = commission_store.tier_for(10)
    assert set(tier) == {"min_invitee", "max_invitee", "ratio_bp", "tier"}
    assert tier == {
        "min_invitee": None,
        "max_invitee": None,
        "ratio_bp": sysconfig.COMMISSION_DEFAULT_RATIO_BP,
        "tier": 0,
    }


def test_switch_off_does_not_clear_the_locked_tier(wallet_engine, client, auth_headers):
    """关闭分档期间结算不写锁定档位；开回来仍按人数分档，历史锁定值保持不变。"""
    inviter, _invitee, _order_id = settle_fixture(wallet_engine)
    commission_store.lock_tier(inviter, 3, engine=wallet_engine)
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_TIERS_KEY: "false"})
    assert client.post("/admin/api/commission/settle", headers=auth_headers).status_code == 200
    assert commission_store.profile(inviter, engine=wallet_engine)["locked_tier"] == 3
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_TIERS_KEY: "true"})
    assert commission_store.tier_for(3, engine=wallet_engine)["tier"] == 2


def test_switch_off_keeps_the_ratio_already_written_into_records(wallet_engine, client, auth_headers):
    """开关只影响新结算：已落库的佣金记录比例与金额不随开关变化。"""
    inviter, _invitee, order_id = settle_fixture(wallet_engine)
    rules = {
        "tiers": [
            {"min_invitee": 0, "max_invitee": 9, "ratio_bp": 1500},
            {"min_invitee": 10, "max_invitee": None, "ratio_bp": 4000},
        ]
    }
    assert client.put("/admin/api/commission/rules", headers=auth_headers, json=rules).status_code == 200
    client.post("/admin/api/commission/settle", headers=auth_headers)
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_TIERS_KEY: "false"})
    items = client.get("/admin/api/commission/records", headers=auth_headers).json()["items"]
    assert [(item["ratio_bp"], item["ratio_percent"], item["amount_cents"]) for item in items] == [
        (1500, "15", 14985)
    ]
    assert wallet_row(wallet_engine, inviter) == {"balance_cents": 14985, "frozen_cents": 0}


def test_one_to_nine_tier_still_wins_over_the_operator_ratio(wallet_engine, client, auth_headers):
    """1-9 档在的时候以档为准：把该档改成 1800，取档结果就是 1800，不是兜底配置项的 2000。"""
    rules = {
        "tiers": [
            {"min_invitee": 0, "max_invitee": 0, "ratio_bp": 0},
            {"min_invitee": 1, "max_invitee": 9, "ratio_bp": 1800},
            {"min_invitee": 10, "max_invitee": None, "ratio_bp": 3000},
        ]
    }
    assert client.put("/admin/api/commission/rules", headers=auth_headers, json=rules).status_code == 200
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_TIERS_KEY: "true"})
    tier = commission_store.tier_for(5)
    assert tier["ratio_bp"] == 1800
    assert tier["tier"] == 2


def test_missing_one_to_nine_tier_falls_back_to_the_operator_ratio(wallet_engine, client, auth_headers):
    """把 1-9 档删掉后不再转手去拿最后一档：该段改走「兜底佣金比例」配置项，且跟着配置值变。"""
    rules = {
        "tiers": [
            {"min_invitee": 0, "max_invitee": 0, "ratio_bp": 0},
            {"min_invitee": 10, "max_invitee": 29, "ratio_bp": 3000},
            {"min_invitee": 30, "max_invitee": None, "ratio_bp": 5000},
        ]
    }
    assert client.put("/admin/api/commission/rules", headers=auth_headers, json=rules).status_code == 200
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_TIERS_KEY: "true"})
    fallback = commission_store.tier_for(5)
    assert fallback["ratio_bp"] == sysconfig.COMMISSION_DEFAULT_RATIO_BP
    assert fallback["tier"] == 0
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_DEFAULT_RATIO_KEY: "2500"})
    assert commission_store.tier_for(5)["ratio_bp"] == 2500
    # 该段之外的人数仍按档取：10 人落 10-29 档，不受兜底配置影响。
    assert commission_store.tier_for(10)["ratio_bp"] == 3000


def test_user_commission_summary_reads_the_same_ratio(wallet_engine, client, auth_headers):
    """消费点一致：用户端佣金汇总的档位与比例取自同一个取档函数。"""
    from api.fusion import billing as fusion_billing

    inviter, _invitee, _order_id = settle_fixture(wallet_engine)
    save_switches(client, auth_headers, **{sysconfig.COMMISSION_TIERS_KEY: "false"})
    summary = fusion_billing.commission_summary(inviter)
    assert summary["tier"] == 0
    assert summary["ratio_bp"] == sysconfig.COMMISSION_DEFAULT_RATIO_BP
    assert summary["ratio_percent"] == "20"


# ── 九、条6 邀请码生成与邀请接口 ─────────────────────────────

def test_site_url_is_a_declared_config_item_with_empty_default():
    """站点地址是注册表里的普通项：默认空串，归运营端分组，不猜域名。"""
    spec = registry.item("FUSION_SITE_URL")
    assert spec is not None
    assert spec["type"] == "text"
    assert spec["default"] == ""
    assert spec["group"] == "admin"


@pytest.fixture
def fusion_engine(wallet_engine):
    """邀请接口按运行期引擎读配置：把融合层引擎指到同一个临时库，退出时还原。"""
    fusion_db.set_engine(wallet_engine)
    registry.clear_overrides(engine=wallet_engine)
    try:
        yield wallet_engine
    finally:
        fusion_db.set_engine(None)


def user_client(user_id: str) -> TestClient:
    app = FastAPI()
    app.include_router(fusion_billing.router)
    app.dependency_overrides[fusion_deps.require_user] = lambda: SimpleNamespace(id=user_id, email="")
    return TestClient(app)


def stored_code(engine, user_id: str):
    rows = fusion_db.fetch_all(
        "SELECT invite_code FROM users WHERE id = :user_id", {"user_id": user_id}, engine=engine
    )
    return rows[0]["invite_code"]


def test_ensure_code_generates_random_eight_chars_and_persists(fusion_engine):
    """首次调用：8 位大写字母/数字随机码，且真的写进 ``users.invite_code``。"""
    user_id = insert_user(fusion_engine, email="code-new@example.com")
    code = invite_store.ensure_code(user_id, engine=fusion_engine)
    assert len(code) == 8
    assert set(code) <= set(invite_store.INVITE_CODE_ALPHABET)
    assert stored_code(fusion_engine, user_id) == code


def test_ensure_code_is_idempotent_and_does_not_write_twice(fusion_engine, monkeypatch):
    """再次调用返回同一个码，并且一条 UPDATE 都不发。"""
    user_id = insert_user(fusion_engine, email="code-idem@example.com")
    first = invite_store.ensure_code(user_id, engine=fusion_engine)
    calls = []
    original = wallet_store.execute

    def spy(sql, params=None, engine=None):
        calls.append((sql, params))
        return original(sql, params, engine=engine)

    monkeypatch.setattr(wallet_store, "execute", spy)
    assert invite_store.ensure_code(user_id, engine=fusion_engine) == first
    assert calls == []
    assert stored_code(fusion_engine, user_id) == first


def test_ensure_code_fills_a_code_for_an_existing_user_once(fusion_engine):
    """老用户尚无码时同样补一次随机码，第二次原样返回同一个码。"""
    user_id = insert_user(fusion_engine, email="code-old@example.com")
    first = invite_store.ensure_code(user_id, engine=fusion_engine)
    assert len(first) == 8
    assert invite_store.ensure_code(user_id, engine=fusion_engine) == first


def test_ensure_code_returns_none_for_a_missing_user(fusion_engine):
    """没有用户行就没有可写的位置：返回 None，不伪造一个未落库的码。"""
    assert invite_store.ensure_code("no-such-user", engine=fusion_engine) is None


def test_two_users_get_different_invite_codes(fusion_engine):
    first = insert_user(fusion_engine, email="code-a@example.com")
    second = insert_user(fusion_engine, email="code-b@example.com")
    assert invite_store.ensure_code(first, engine=fusion_engine) != invite_store.ensure_code(
        second, engine=fusion_engine
    )


def test_unique_conflict_regenerates_a_different_code(fusion_engine, monkeypatch):
    """随机码被别人占用时换一个：落库的是第二次生成的码，不是冲突的那个。"""
    user_id = insert_user(fusion_engine, email="code-retry@example.com")
    occupied = "AAAA1111"
    insert_user(fusion_engine, email="code-occupied@example.com", invite_code=occupied)
    codes = iter([occupied, "BBBB2222"])
    monkeypatch.setattr(invite_store, "generate_invite_code", lambda: next(codes))
    assert invite_store.ensure_code(user_id, engine=fusion_engine) == "BBBB2222"
    assert stored_code(fusion_engine, user_id) == "BBBB2222"


def test_exhausted_conflicts_raise_a_business_error_instead_of_an_empty_code(fusion_engine, monkeypatch):
    """首次 + 3 次重试全部撞车：报业务错误，库里仍是空码，不静默返回空串。"""
    user_id = insert_user(fusion_engine, email="code-conflict@example.com")
    occupied = "CCCC3333"
    insert_user(fusion_engine, email="code-taken@example.com", invite_code=occupied)
    monkeypatch.setattr(invite_store, "generate_invite_code", lambda: occupied)
    with pytest.raises(InvalidPayload) as excinfo:
        invite_store.ensure_code(user_id, engine=fusion_engine)
    assert "唯一冲突" in str(excinfo.value)
    assert stored_code(fusion_engine, user_id) is None


def _login_once(db, email: str, invite=None):
    """走一次「申请验证码 → 验证」：注册即首次验证成功建号。"""
    code = auth_service.upsert_login_code(db, email)
    return auth_service.verify_login_code(db, email, code, client_ip="127.0.0.1", invite=invite)


def _invite_rows(engine, invitee_user_id: str):
    return fusion_db.fetch_all(
        "SELECT * FROM invite_record WHERE invitee_user_id = :user_id",
        {"user_id": invitee_user_id},
        engine=engine,
    )


def test_first_login_with_valid_invite_binds_and_issues_own_code(wallet_engine):
    """① 新邮箱 + 有效 invite：建号即绑定，并拿到一个 8 位且不与他人重复的码。"""
    inviter = insert_user(wallet_engine, email="bind-inviter@example.com", invite_code="PROMO001")
    with Session(wallet_engine, expire_on_commit=False) as db:
        user = _login_once(db, "bind-new@example.com", invite="  PROMO001  ")
    assert user is not None
    rows = _invite_rows(wallet_engine, user.id)
    assert len(rows) == 1
    assert rows[0]["inviter_user_id"] == inviter
    code = stored_code(wallet_engine, user.id)
    assert len(code) == 8
    assert set(code) <= set(invite_store.INVITE_CODE_ALPHABET)
    holders = fusion_db.fetch_all(
        "SELECT COUNT(*) AS total FROM users WHERE invite_code = :code", {"code": code}, engine=wallet_engine
    )
    assert int(holders[0]["total"]) == 1
    upper = fusion_db.fetch_one(
        "SELECT inviter_user_id FROM users WHERE id = :user_id", {"user_id": user.id}, engine=wallet_engine
    )
    assert upper["inviter_user_id"] == inviter


def test_first_login_without_invite_binds_nothing(wallet_engine):
    """缺省 / 空白 invite：与旧客户端一致，只建号发码，不产生任何绑定。"""
    with Session(wallet_engine, expire_on_commit=False) as db:
        missing = _login_once(db, "bind-none@example.com")
        blank = _login_once(db, "bind-blank@example.com", invite="   ")
    assert missing is not None and blank is not None
    assert _invite_rows(wallet_engine, missing.id) == []
    assert _invite_rows(wallet_engine, blank.id) == []
    assert len(stored_code(wallet_engine, missing.id)) == 8
    assert len(stored_code(wallet_engine, blank.id)) == 8


def test_first_login_with_invalid_invite_still_registers_without_binding(wallet_engine):
    """② 新邮箱 + 无效 invite：正常建号、无绑定、不报错，自带码照发。"""
    with Session(wallet_engine, expire_on_commit=False) as db:
        user = _login_once(db, "bind-invalid@example.com", invite="NO-SUCH")
    assert user is not None
    assert _invite_rows(wallet_engine, user.id) == []
    assert len(stored_code(wallet_engine, user.id)) == 8
    assert fusion_db.fetch_one(
        "SELECT inviter_user_id FROM users WHERE id = :user_id", {"user_id": user.id}, engine=wallet_engine
    )["inviter_user_id"] is None


def test_existing_user_login_with_invite_never_binds(wallet_engine):
    """③ 老用户带 invite 登录：不新增绑定，也不改写已有关系。"""
    inviter = insert_user(wallet_engine, email="old-inviter@example.com", invite_code="PROMO002")
    existing = insert_user(wallet_engine, email="bind-old@example.com")
    with Session(wallet_engine, expire_on_commit=False) as db:
        user = _login_once(db, "bind-old@example.com", invite="PROMO002")
    assert user is not None and user.id == existing
    assert _invite_rows(wallet_engine, existing) == []
    assert inviter not in {
        row["inviter_user_id"] for row in fusion_db.fetch_all("SELECT inviter_user_id FROM invite_record", engine=wallet_engine)
    }


def test_repeat_verification_keeps_a_single_binding(wallet_engine):
    """④ 同一被邀请人重复验证：绑定仍为 1 条，第二次按已存在处理。"""
    insert_user(wallet_engine, email="repeat-inviter@example.com", invite_code="PROMO003")
    with Session(wallet_engine, expire_on_commit=False) as db:
        first = _login_once(db, "bind-repeat@example.com", invite="PROMO003")
        second = _login_once(db, "bind-repeat@example.com", invite="PROMO003")
    assert second is not None and second.id == first.id
    assert len(_invite_rows(wallet_engine, first.id)) == 1


def test_concurrent_first_login_loser_returns_existing_user(wallet_engine, monkeypatch):
    """并发双请求只建一个号：输掉插入的一方按老用户返回，不 500、不重复绑定。"""
    email = "bind-race@example.com"
    insert_user(wallet_engine, email="race-inviter@example.com", invite_code="PROMO006")
    with Session(wallet_engine, expire_on_commit=False) as db:
        code = auth_service.upsert_login_code(db, email)
        real_lookup = auth_service.get_user_by_email
        raced = {"done": False}

        def racing_lookup(session, target):
            found = real_lookup(session, target)
            if found is None and not raced["done"]:
                # 模拟另一个请求在本请求查完之后、提交之前先建好了同邮箱用户。
                raced["done"] = True
                insert_user(wallet_engine, email=target)
            return found

        monkeypatch.setattr(auth_service, "get_user_by_email", racing_lookup)
        user = auth_service.verify_login_code(
            db, email, code, client_ip="127.0.0.1", invite="PROMO006"
        )
    assert user is not None and user.email == email
    rows = fusion_db.fetch_all(
        "SELECT id FROM users WHERE email = :email", {"email": email}, engine=wallet_engine
    )
    assert len(rows) == 1
    assert _invite_rows(wallet_engine, user.id) == []


def test_inviter_inactive_or_deleted_is_treated_as_invalid(wallet_engine):
    """⑤ 邀请码归属用户停用 / 删除：视为无效，登录照常但不绑定。"""
    insert_user(wallet_engine, email="stopped@example.com", invite_code="PROMO004", is_active=0)
    insert_user(wallet_engine, email="deleted@example.com", invite_code="PROMO005", is_deleted=1)
    with Session(wallet_engine, expire_on_commit=False) as db:
        stopped_user = _login_once(db, "bind-stopped@example.com", invite="PROMO004")
        deleted_user = _login_once(db, "bind-deleted@example.com", invite="PROMO005")
    assert stopped_user is not None and deleted_user is not None
    assert _invite_rows(wallet_engine, stopped_user.id) == []
    assert _invite_rows(wallet_engine, deleted_user.id) == []


def test_invite_endpoint_returns_code_and_null_url_without_site(fusion_engine):
    """响应含 ``invite_code``；站点地址未配置时 ``invite_url`` 是 null。"""
    user_id = insert_user(fusion_engine, email="invite-api@example.com")
    body = user_client(user_id).get("/v1/billing/invite").json()
    assert body["invite_code"] == invite_store.ensure_code(user_id, engine=fusion_engine)
    assert body["invite_url"] is None
    assert set(body) == {
        "items", "total", "page", "page_size", "pages", "summary", "commission", "invite_code", "invite_url",
    }


def test_invite_url_joins_the_configured_site_and_code(fusion_engine):
    """配了站点地址：``invite_url`` 落在 /login 上，形如 ``<site>/login?invite=<code>``。"""
    registry.save_overrides({"FUSION_SITE_URL": "https://app.example.com"}, engine=fusion_engine)
    user_id = insert_user(fusion_engine, email="invite-site@example.com")
    body = user_client(user_id).get("/v1/billing/invite").json()
    assert body["invite_url"] == f"https://app.example.com/login?invite={body['invite_code']}"


def test_invite_url_tolerates_a_trailing_slash_on_the_site_url(fusion_engine):
    """站点地址带尾斜杠时不拼出 ``//login``。"""
    registry.save_overrides({"FUSION_SITE_URL": "https://app.example.com/"}, engine=fusion_engine)
    user_id = insert_user(fusion_engine, email="invite-site-slash@example.com")
    body = user_client(user_id).get("/v1/billing/invite").json()
    assert body["invite_url"] == f"https://app.example.com/login?invite={body['invite_code']}"


def test_invite_commission_carries_the_tier_table_from_the_admin_rules(fusion_engine):
    """条2：``commission.tiers`` 与运营端规则页同源，且只带用户该看的四个字段。"""
    user_id = insert_user(fusion_engine, email="invite-tiers@example.com")
    tiers = user_client(user_id).get("/v1/billing/invite").json()["commission"]["tiers"]
    admin_rows = commission_store.describe_rules(engine=fusion_engine)["tiers"]
    assert [row["tier"] for row in tiers] == [1, 2, 3, 4, 5]
    assert [(row["min_invitee"], row["max_invitee"], row["ratio_percent"]) for row in tiers] == [
        (row["min_invitee"], row["max_invitee"], row["ratio_percent"]) for row in admin_rows
    ]
    for row in tiers:
        assert set(row) == {"tier", "min_invitee", "max_invitee", "ratio_percent"}
    for internal in ("updated_by", "settings", "min_withdraw_cents", "large_threshold_cents"):
        assert internal not in json.dumps(tiers, ensure_ascii=False), internal


def test_invite_tiers_follow_the_saved_admin_rules(fusion_engine, client, auth_headers):
    """改运营端档位后用户端立刻跟着变：没有第二份档位常量。"""
    payload = {
        "tiers": [
            {"min_invitee": 0, "max_invitee": 4, "ratio_bp": 1500},
            {"min_invitee": 5, "max_invitee": None, "ratio_bp": 2500},
        ]
    }
    assert client.put("/admin/api/commission/rules", headers=auth_headers, json=payload).status_code == 200
    user_id = insert_user(fusion_engine, email="invite-tiers-saved@example.com")
    tiers = user_client(user_id).get("/v1/billing/invite").json()["commission"]["tiers"]
    assert [(row["min_invitee"], row["max_invitee"], row["ratio_percent"]) for row in tiers] == [
        (0, 4, "15"),
        (5, None, "25"),
    ]


def test_invite_badge_tier_is_a_row_of_the_served_table(fusion_engine):
    """徽标里的档位与比例必须能在下发的档位表里找到，且该档人数区间确实覆盖当前有效人数。"""
    user_id = insert_user(fusion_engine, email="invite-tier3@example.com")
    wallet_store.execute(
        f"INSERT INTO {wallet_store.TABLE_PROFILE} (user_id, locked_tier, effective_invitee, updated_at) "
        "VALUES (:user_id, :tier, :count, :stamp)",
        {"user_id": user_id, "tier": 3, "count": 12, "stamp": days(0)},
        engine=fusion_engine,
    )
    commission = user_client(user_id).get("/v1/billing/invite").json()["commission"]
    assert commission["tier"] == 3
    assert commission["effective_invitee"] == 12
    row = next(item for item in commission["tiers"] if item["tier"] == commission["tier"])
    assert row["ratio_percent"] == commission["ratio_percent"] == "30"
    assert row["min_invitee"] <= commission["effective_invitee"] <= row["max_invitee"]
