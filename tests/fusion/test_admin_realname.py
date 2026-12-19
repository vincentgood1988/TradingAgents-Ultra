"""实名审核验收：建表幂等、三索引、身份证去重、列表脱敏、解密审计与审核状态机。"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from admin import realname_schema, realname_store
from admin.billing_store import InvalidPayload

from conftest import table_indexes

from admin_account_fixture import columns_of, indexes_of
from admin_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    SUPER_EMAIL,
    auth_headers,
    billing_engine,
    client,
    grant_permissions,
    super_account,
)

NAME = "张三丰"
CARD = "110101199001010037"
OTHER_CARD = "310101198804154321"
EXPECTED_COLUMNS = [
    "id",
    "user_id",
    "real_name_enc",
    "id_card_no_enc",
    "id_card_no_hmac",
    "id_card_tail",
    "status",
    "reject_reason",
    "reviewer_id",
    "reviewed_at",
    "created_at",
]
EXPECTED_INDEXES = ["uk_realname_user", "uk_realname_hmac", "idx_realname_status"]

APPROVE_ONLY = json.dumps(["approve"])
USER_MGMT_ONLY = json.dumps(["user_mgmt"])


@pytest.fixture
def realname_engine(billing_engine):
    """订阅支付临时库 + 实名认证表。"""
    realname_schema.migrate(billing_engine)
    return billing_engine


def rows_of(engine, sql: str, params=None):
    with engine.begin() as conn:
        return [dict(row._mapping) for row in conn.execute(text(sql), params or {}).fetchall()]


def audit_rows(engine):
    return rows_of(engine, "SELECT * FROM admin_audit_log ORDER BY id")


def submit(engine, *, user_id="U-20260312-0042", name=NAME, card=CARD):
    return realname_store.create(user_id, name, card, engine=engine)


# ── 一、表与索引 ─────────────────────────────────────────────

def test_migration_creates_the_table_and_three_indexes_twice(mysql_scratch):
    realname_engine = mysql_scratch("realname-migrate")
    first = realname_schema.migrate(realname_engine)
    second = realname_schema.migrate(realname_engine)
    assert first["created_tables"] == ["realname_verification"]
    assert sorted(first["indexes_created"]) == sorted(EXPECTED_INDEXES)
    assert second["created_tables"] == []
    assert second["indexes_created"] == []
    assert second["backup_tables"] == []
    assert realname_schema.is_ready(realname_engine) is True


def test_table_has_the_declared_columns_and_index_flags(realname_engine):
    assert columns_of(realname_engine, "realname_verification") == EXPECTED_COLUMNS
    assert set(EXPECTED_INDEXES).issubset(set(indexes_of(realname_engine, "realname_verification")))
    flags = {
        name: int(unique) for name, (_columns, unique) in table_indexes(realname_engine, "realname_verification").items()
    }
    assert flags["uk_realname_user"] == 1
    assert flags["uk_realname_hmac"] == 1
    assert flags["idx_realname_status"] == 0


# ── 二、加密与去重 ───────────────────────────────────────────

def test_name_and_card_are_encrypted_and_only_the_tail_stays_plain(realname_engine):
    item = submit(realname_engine)
    row = rows_of(realname_engine, "SELECT * FROM realname_verification")[0]
    assert NAME not in row["real_name_enc"]
    assert CARD not in row["id_card_no_enc"]
    assert row["id_card_tail"] == CARD[-4:]
    assert row["id_card_no_hmac"] == realname_store.id_card_hmac(CARD)
    assert len(row["id_card_no_hmac"]) == 64
    assert CARD not in row["id_card_no_hmac"]
    assert item["status"] == "pending"
    assert item["name_masked"] == "张**"
    assert item["id_card_masked"] == "**** **** **** 0037"
    assert "real_name" not in item
    assert "id_card_no" not in item


def test_same_id_card_cannot_verify_two_accounts(realname_engine):
    submit(realname_engine, user_id="U-1")
    with pytest.raises(realname_store.DuplicateIdCard):
        submit(realname_engine, user_id="U-2", card=CARD)
    assert len(rows_of(realname_engine, "SELECT id FROM realname_verification")) == 1


def test_same_account_cannot_submit_twice(realname_engine):
    submit(realname_engine, user_id="U-1")
    with pytest.raises(realname_store.DuplicateUser):
        submit(realname_engine, user_id="U-1", card=OTHER_CARD)
    assert len(rows_of(realname_engine, "SELECT id FROM realname_verification")) == 1


def test_masked_name_keeps_the_first_char_only():
    assert realname_store.mask_name("张三丰") == "张**"
    assert realname_store.mask_name("李四") == "李*"
    assert realname_store.mask_name("王") == "王*"
    assert realname_store.mask_name("") == ""


# ── 三、接口：列表脱敏 ───────────────────────────────────────

def test_list_masks_every_row_and_never_leaks_ciphertext(realname_engine, client, auth_headers):
    grant_permissions(realname_engine, APPROVE_ONLY)
    submit(realname_engine, user_id="U-1")
    response = client.get("/admin/api/realname", headers=auth_headers)
    assert response.status_code == 200
    raw = response.text
    row = rows_of(realname_engine, "SELECT * FROM realname_verification")[0]
    for forbidden in (NAME, CARD, row["id_card_no_hmac"], row["real_name_enc"], row["id_card_no_enc"]):
        assert forbidden not in raw
    assert "id_card_no_enc" not in raw
    assert "id_card_no_hmac" not in raw
    body = response.json()
    assert body["items"][0]["name_masked"] == "张**"
    assert body["items"][0]["id_card_tail"] == "0037"
    assert body["summary"]["pending"] == 1
    assert body["total"] == 1


def test_list_supports_status_filter_and_rejects_unknown_status(realname_engine, client, auth_headers):
    grant_permissions(realname_engine, APPROVE_ONLY)
    submit(realname_engine, user_id="U-1")
    item = submit(realname_engine, user_id="U-2", card=OTHER_CARD)
    realname_store.approve(item["id"], SUPER_EMAIL, engine=realname_engine)
    pending = client.get("/admin/api/realname", params={"status": "pending"}, headers=auth_headers).json()
    assert [row["user_id"] for row in pending["items"]] == ["U-1"]
    assert client.get("/admin/api/realname", params={"status": "bad"}, headers=auth_headers).status_code == 400


# ── 四、接口：解密详情写审计 ─────────────────────────────────

def test_detail_decrypts_and_writes_a_reveal_audit_without_plaintext(realname_engine, client, auth_headers):
    grant_permissions(realname_engine, APPROVE_ONLY)
    item = submit(realname_engine, user_id="U-1")
    before = len(audit_rows(realname_engine))
    response = client.get(f"/admin/api/realname/{item['id']}", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["real_name"] == NAME
    assert body["id_card_no"] == CARD
    assert body["audited"] is True
    rows = audit_rows(realname_engine)
    assert len(rows) == before + 1
    added = rows[-1]
    assert added["action"] == "admin.realname.reveal"
    assert added["target"] == item["id"]
    assert added["actor"] == SUPER_EMAIL
    blob = json.dumps(added, ensure_ascii=False)
    assert CARD not in blob
    assert NAME not in blob
    assert "id_card_tail" in blob


def test_detail_of_unknown_id_is_404(realname_engine, client, auth_headers):
    grant_permissions(realname_engine, APPROVE_ONLY)
    assert client.get("/admin/api/realname/RN-NONE", headers=auth_headers).status_code == 404


# ── 五、接口：通过与驳回 ─────────────────────────────────────

def test_approve_then_refuses_a_second_review(realname_engine, client, auth_headers):
    grant_permissions(realname_engine, APPROVE_ONLY)
    item = submit(realname_engine, user_id="U-1")
    response = client.post(f"/admin/api/realname/{item['id']}/approve", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["item"]["status"] == "approved"
    assert body["item"]["status_label"] == "已通过"
    assert body["item"]["reviewer_id"] == SUPER_EMAIL
    assert body["item"]["reviewed_at"]
    again = client.post(f"/admin/api/realname/{item['id']}/approve", headers=auth_headers)
    assert again.status_code == 400
    assert "不能重复审核" in again.json()["detail"]


def test_reject_needs_a_reason_and_stores_it(realname_engine, client, auth_headers):
    grant_permissions(realname_engine, APPROVE_ONLY)
    item = submit(realname_engine, user_id="U-1")
    empty = client.post(f"/admin/api/realname/{item['id']}/reject", json={"reason": "  "}, headers=auth_headers)
    assert empty.status_code == 400
    rejected = client.post(
        f"/admin/api/realname/{item['id']}/reject", json={"reason": "证件照片边框不完整"}, headers=auth_headers
    )
    assert rejected.status_code == 200
    assert rejected.json()["item"]["status"] == "rejected"
    assert rejected.json()["item"]["reject_reason"] == "证件照片边框不完整"
    listed = client.get("/admin/api/realname", params={"status": "rejected"}, headers=auth_headers).json()
    assert listed["items"][0]["reject_reason"] == "证件照片边框不完整"


# ── 六、权限与入参 ───────────────────────────────────────────

def test_endpoints_need_the_approve_permission(realname_engine, client, auth_headers):
    grant_permissions(realname_engine, USER_MGMT_ONLY)
    item = submit(realname_engine, user_id="U-1")
    assert client.get("/admin/api/realname", headers=auth_headers).status_code == 404
    assert client.get(f"/admin/api/realname/{item['id']}", headers=auth_headers).status_code == 404
    assert client.post(f"/admin/api/realname/{item['id']}/approve", headers=auth_headers).status_code == 404
    assert client.get("/admin/api/realname").status_code == 401


def test_bad_name_and_card_are_rejected_with_a_reason(realname_engine):
    with pytest.raises(InvalidPayload):
        realname_store.create("U-1", "张", CARD, engine=realname_engine)
    with pytest.raises(InvalidPayload):
        realname_store.create("U-1", NAME, "12345", engine=realname_engine)
    with pytest.raises(InvalidPayload):
        realname_store.create("", NAME, CARD, engine=realname_engine)
