"""用户管理与运营账号验收：扩展列的只读检查、三态语义、权限点 404、强制下线与账号处置。"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

import api.database as api_database
import api.main as api_main
from admin import accounts, rbac, store, user_store, users_schema
from admin.security import password as password_tool
from api.admin import build_router
from api.database import Base, UserDB
from api.services import auth_service

from admin_account_fixture import STAMP, columns_of, grant_admin, insert_user
from conftest import temporary_mysql_database

SUPER_EMAIL = "ops@example.com"
SUPER_PASSWORD = "Init-Passw0rd!2026"

LEGACY_USERS_DDL = """
CREATE TABLE users (
    id VARCHAR(36) NOT NULL PRIMARY KEY,
    email VARCHAR(255) NOT NULL UNIQUE,
    is_active BOOLEAN NOT NULL,
    created_at DATETIME,
    updated_at DATETIME,
    last_login_at DATETIME,
    last_login_ip VARCHAR(45),
    email_report_enabled BOOLEAN NOT NULL DEFAULT 1,
    wecom_report_enabled BOOLEAN NOT NULL DEFAULT 1
)
"""

EXTENDED_COLUMNS = (
    "phone",
    "nickname",
    "role",
    "permissions",
    "is_deleted",
    "password_hash",
    "password_updated_at",
    "must_change_password",
    "failed_login_count",
    "locked_until",
    "totp_secret_encrypted",
    "totp_enabled",
    "token_version",
    "invite_code",
    "inviter_user_id",
    "registered_at",
    "register_channel",
    "commission_ratio_bp_override",
)

@pytest.fixture
def legacy_engine():
    """只有九列的老库：缺 18 列的库，用来看「检查会不会补列」。"""
    with temporary_mysql_database("legacy-users", install_schema=False) as engine:
        with engine.begin() as conn:
            conn.execute(text(LEGACY_USERS_DDL))
            for index in range(3):
                conn.execute(
                    text("INSERT INTO users (id, email, is_active) VALUES (:id, :email, 1)"),
                    {"id": f"legacy-{index}", "email": f"legacy{index}@example.com"},
                )
        yield engine


@pytest.fixture
def admin_engine():
    """完整账号库：运营端四张表 + 底座全量表（含扩展列）。"""
    with temporary_mysql_database("admin-users", install_schema=False) as engine:
        Base.metadata.create_all(bind=engine)
        store.set_engine(engine)
        store.ensure_schema(engine)
        try:
            yield engine
        finally:
            store.set_engine(None)


@pytest.fixture
def super_account(admin_engine):
    assert accounts.create(SUPER_EMAIL, SUPER_PASSWORD, role=accounts.ROLE_SUPER) is True
    accounts.set_must_change(False)
    return accounts.load()


@pytest.fixture
def client(super_account):
    app = FastAPI()
    app.include_router(build_router("admin"))
    return TestClient(app)


@pytest.fixture
def auth_headers():
    token = auth_service.create_admin_token(SUPER_EMAIL, SUPER_EMAIL, 8)
    return {"Authorization": f"Bearer {token}"}


# ── 一、扩展列的只读检查 ──────────────────────────────────────────

def test_extended_columns_are_checked_read_only(admin_engine, legacy_engine):
    """完整库判就绪；缺列的老库逐列点名，且检查跑完一列都不补——没有运行期加列这条路径。"""
    assert users_schema.is_ready(admin_engine) is True
    assert users_schema.missing_columns(admin_engine) == []

    assert users_schema.is_ready(legacy_engine) is False
    assert users_schema.missing_columns(legacy_engine) == list(EXTENDED_COLUMNS)
    assert len(columns_of(legacy_engine)) == 9


# ── 二、三态语义 ─────────────────────────────────────────────────

def test_soft_delete_always_clears_is_active(admin_engine):
    user_id = insert_user(admin_engine, is_active=1)
    user_store.soft_delete(user_id)
    row = user_store.get_user(user_id)
    assert int(row["is_deleted"]) == 1
    assert int(row["is_active"]) == 0
    assert user_store.status_of(row) == user_store.STATUS_DELETED


def test_three_states_map_to_one_status_code_each(admin_engine):
    normal = insert_user(admin_engine)
    disabled = insert_user(admin_engine, is_active=0)
    deleted = insert_user(admin_engine, is_active=0, is_deleted=1)
    assert user_store.status_of(user_store.get_user(normal)) == "normal"
    assert user_store.status_of(user_store.get_user(disabled)) == "disabled"
    assert user_store.status_of(user_store.get_user(deleted)) == "deleted"


def test_api_delete_keeps_the_identity_and_clears_active(admin_engine, client, auth_headers):
    user_id = insert_user(admin_engine, is_active=1)
    response = client.post(f"/admin/api/users/{user_id}/delete", headers=auth_headers)
    assert response.status_code == 200
    row = user_store.get_user(user_id)
    assert int(row["is_deleted"]) == 1 and int(row["is_active"]) == 0


def test_api_enable_restores_a_deleted_account(admin_engine, client, auth_headers):
    user_id = insert_user(admin_engine, is_active=0, is_deleted=1)
    response = client.post(f"/admin/api/users/{user_id}/enable", headers=auth_headers)
    assert response.status_code == 200
    row = user_store.get_user(user_id)
    assert int(row["is_active"]) == 1 and int(row["is_deleted"]) == 0


# ── 三、权限点 404 语义 ──────────────────────────────────────────

def test_missing_user_mgmt_permission_returns_404_not_403(admin_engine, client, auth_headers):
    grant_admin(admin_engine, SUPER_EMAIL, rbac.ROLE_OPERATOR, json.dumps(["view_log"]))
    response = client.get("/admin/api/users", headers=auth_headers)
    assert response.status_code == 404
    assert response.status_code != 403


def test_user_mgmt_permission_opens_the_list(admin_engine, client, auth_headers):
    grant_admin(admin_engine, SUPER_EMAIL, rbac.ROLE_OPERATOR, json.dumps(["user_mgmt"]))
    assert client.get("/admin/api/users", headers=auth_headers).status_code == 200


def test_operators_endpoints_are_super_admin_only(admin_engine, client, auth_headers):
    grant_admin(admin_engine, SUPER_EMAIL, rbac.ROLE_OPERATOR, json.dumps(["user_mgmt"]))
    assert client.get("/admin/api/operators", headers=auth_headers).status_code == 404
    assert client.get("/admin/api/users", headers=auth_headers).status_code == 200


# ── 四、强制下线 ─────────────────────────────────────────────────

@pytest.fixture
def token_user(monkeypatch):
    """临时库 + 真实 RequireUser：鉴权读库接到临时库，守卫本身不替换。"""
    with temporary_mysql_database("auth-probe", install_schema=False) as engine:
        yield _token_user_probe(monkeypatch, engine)


def _token_user_probe(monkeypatch, engine):
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine)
    now = datetime.now(timezone.utc)
    with factory() as db:
        user = UserDB(id=str(uuid4()), email="probe@example.com", is_active=True, created_at=now, updated_at=now)
        db.add(user)
        db.commit()
        db.refresh(user)
        token = auth_service.create_access_token(user, token_version=user.token_version)
        user_id = user.id

    @contextmanager
    def _session():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(api_main, "get_db_ctx", _session)
    monkeypatch.setattr(api_database, "get_db_ctx", _session, raising=False)
    client = TestClient(api_main.app)
    return SimpleNamespace(engine=engine, client=client, token=token, user_id=user_id)


def test_token_carries_the_session_version(token_user):
    payload = auth_service.decode_access_token(token_user.token)
    assert payload["tv"] == 0


def test_token_is_rejected_after_force_logout(token_user):
    headers = {"Authorization": f"Bearer {token_user.token}"}
    assert token_user.client.get("/v1/auth/me", headers=headers).status_code == 200
    user_store.bump_token_version(token_user.user_id, engine=token_user.engine)
    response = token_user.client.get("/v1/auth/me", headers=headers)
    assert response.status_code == 401


def test_token_without_the_claim_keeps_working(token_user):
    legacy = auth_service.create_access_token(SimpleNamespace(id=token_user.user_id, email="probe@example.com"))
    assert "tv" not in auth_service.decode_access_token(legacy)
    user_store.bump_token_version(token_user.user_id, engine=token_user.engine)
    headers = {"Authorization": f"Bearer {legacy}"}
    assert token_user.client.get("/v1/auth/me", headers=headers).status_code == 200


def test_force_logout_endpoint_increments_the_stored_version(admin_engine, client, auth_headers):
    user_id = insert_user(admin_engine, token_version=4)
    response = client.post(f"/admin/api/users/{user_id}/force-logout", headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["token_version"] == 5
    assert int(user_store.get_user(user_id)["token_version"]) == 5


# ── 五、角色与权限点处置 ─────────────────────────────────────────

def test_user_management_no_longer_changes_operator_roles(admin_engine, client, auth_headers):
    """运营角色/权限只认 admin_accounts；users 侧的改角色入口已删除，任何调用都是 404。"""
    target = insert_user(admin_engine, role=rbac.ROLE_OPERATOR, permissions=json.dumps(["view_log"]))
    role = client.put(f"/admin/api/users/{target}/role", headers=auth_headers, json={"role": "super_admin"})
    permissions = client.put(
        f"/admin/api/users/{target}/permissions",
        headers=auth_headers,
        json={"permissions": ["finance", "approve"]},
    )
    assert role.status_code == 404
    assert permissions.status_code == 404
    assert rbac.normalize_role(user_store.get_user(target)["role"]) == rbac.ROLE_OPERATOR
    assert user_store.get_user(target)["permissions"] == json.dumps(["view_log"])


def test_super_admin_holds_every_permission_point():
    for key in rbac.PERMISSION_KEYS:
        assert rbac.has_permission(rbac.ROLE_SUPER, None, key) is True
    assert rbac.has_finance_zone(rbac.ROLE_SUPER, None) is True


def test_finance_zone_needs_both_points():
    assert rbac.has_finance_zone(rbac.ROLE_OPERATOR, ["finance"]) is False
    assert rbac.has_finance_zone(rbac.ROLE_OPERATOR, ["finance", "approve"]) is True


# ── 六、钱包结清后才允许删除 ─────────────────────────────────────

#: 钱包账号表的最小形态：键列写定长，MySQL 不接受 TEXT 列直接进主键（1170，缺前缀长度）。
WALLET_ACCOUNT_DDL = (
    "CREATE TABLE wallet_account (user_id VARCHAR(191) NOT NULL PRIMARY KEY, "
    "balance_cents INTEGER, frozen_cents INTEGER)"
)

def test_delete_is_refused_while_the_wallet_holds_money(admin_engine, client, auth_headers):
    user_id = insert_user(admin_engine)
    with admin_engine.begin() as conn:
        conn.execute(text(WALLET_ACCOUNT_DDL))
        conn.execute(
            text("INSERT INTO wallet_account (user_id, balance_cents, frozen_cents) VALUES (:id, 28640, 0)"),
            {"id": user_id},
        )
    response = client.post(f"/admin/api/users/{user_id}/delete", headers=auth_headers)
    assert response.status_code == 409
    assert "286.40" in response.json()["detail"]
    assert int(user_store.get_user(user_id)["is_deleted"]) == 0


def test_delete_passes_once_the_wallet_is_cleared(admin_engine, client, auth_headers):
    user_id = insert_user(admin_engine)
    with admin_engine.begin() as conn:
        conn.execute(text(WALLET_ACCOUNT_DDL))
        conn.execute(
            text("INSERT INTO wallet_account (user_id, balance_cents, frozen_cents) VALUES (:id, 0, 0)"),
            {"id": user_id},
        )
    response = client.post(f"/admin/api/users/{user_id}/delete", headers=auth_headers)
    assert response.status_code == 200
    assert int(user_store.get_user(user_id)["is_deleted"]) == 1


def test_delete_works_when_the_wallet_table_is_absent(admin_engine, client, auth_headers):
    user_id = insert_user(admin_engine)
    assert client.post(f"/admin/api/users/{user_id}/delete", headers=auth_headers).status_code == 200


# ── 七、列表、详情与导出 ─────────────────────────────────────────

def test_list_filters_and_paging(admin_engine, client, auth_headers):
    for index in range(3):
        insert_user(admin_engine, email=f"chen{index}@example.com", phone=f"1380000000{index}", nickname="回撤")
    insert_user(admin_engine, email="other@example.com", nickname="长线")
    body = client.get("/admin/api/users", headers=auth_headers, params={"keyword": "chen"}).json()
    assert body["total"] == 3
    body = client.get("/admin/api/users", headers=auth_headers, params={"phone": "13800000001"}).json()
    assert body["total"] == 1
    body = client.get("/admin/api/users", headers=auth_headers, params={"nickname": "长线"}).json()
    assert body["total"] == 1
    page = client.get("/admin/api/users", headers=auth_headers, params={"page": 2, "page_size": 2}).json()
    assert page["total"] == 4 and page["page"] == 2 and page["pages"] == 2
    assert len(page["items"]) == 2


def test_list_can_filter_by_status(admin_engine, client, auth_headers):
    insert_user(admin_engine, is_active=1)
    insert_user(admin_engine, is_active=0)
    insert_user(admin_engine, is_active=0, is_deleted=1)
    for status, expected in (("normal", 1), ("disabled", 1), ("deleted", 1)):
        body = client.get("/admin/api/users", headers=auth_headers, params={"status": status}).json()
        assert body["total"] == expected, status


def test_default_list_excludes_soft_deleted_but_status_filter_finds_them(admin_engine, client, auth_headers):
    """默认（不带 status）只列未软删账号；显式筛「已删除」仍能查到软删账号。"""
    alive = insert_user(admin_engine, email="alive@example.com")
    gone = insert_user(admin_engine, email="gone@example.com", is_active=0, is_deleted=1)
    body = client.get("/admin/api/users", headers=auth_headers).json()
    assert [item["id"] for item in body["items"]] == [alive]
    deleted = client.get("/admin/api/users", headers=auth_headers, params={"status": "deleted"}).json()
    assert [item["id"] for item in deleted["items"]] == [gone]


def test_list_and_detail_only_serve_plain_users(admin_engine, client, auth_headers):
    """运营账号归「账号管理」：用户列表不混入、详情按不存在处理，列表与详情同一口径。"""
    plain = insert_user(admin_engine, email="plain@example.com")
    operator = insert_user(admin_engine, email="operator-row@example.com", role=rbac.ROLE_OPERATOR)
    super_row = insert_user(admin_engine, email="root-row@example.com", role=rbac.ROLE_SUPER)

    body = client.get("/admin/api/users", headers=auth_headers).json()
    assert body["total"] == 1
    assert [item["email"] for item in body["items"]] == ["plain@example.com"]

    assert client.get(f"/admin/api/users/{plain}", headers=auth_headers).status_code == 200
    assert client.get(f"/admin/api/users/{operator}", headers=auth_headers).status_code == 404
    assert client.get(f"/admin/api/users/{super_row}", headers=auth_headers).status_code == 404


def test_export_only_streams_plain_users(admin_engine, client, auth_headers):
    """导出与列表同口径：运营账号的行不进 CSV。"""
    insert_user(admin_engine, email="plain@example.com")
    insert_user(admin_engine, email="operator-row@example.com", role=rbac.ROLE_OPERATOR)
    body = client.get("/admin/api/users/export", headers=auth_headers).content.decode("utf-8")
    assert "plain@example.com" in body
    assert "operator-row@example.com" not in body


def test_list_rows_carry_no_trading_columns(admin_engine, client, auth_headers):
    insert_user(admin_engine)
    item = client.get("/admin/api/users", headers=auth_headers).json()["items"][0]
    for forbidden in ("symbol", "decision", "position", "wallet_balance_cents", "password_hash"):
        assert forbidden not in item
    assert set(item) == {
        "id", "email", "phone", "nickname", "role", "role_label", "permissions", "status", "status_label",
        "is_active", "is_deleted", "registered_at", "created_at", "last_login_at", "last_login_ip",
        "invite_code", "inviter_user_id", "must_change_password", "totp_enabled", "token_version",
        "subscription_status",
    }


def test_list_reports_subscription_state_when_the_table_exists(admin_engine, client, auth_headers):
    user_id = insert_user(admin_engine)
    with admin_engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE user_subscription (id VARCHAR(191) NOT NULL PRIMARY KEY, "
                "user_id VARCHAR(191), plan_id TEXT, status TEXT, start_at TEXT, end_at TEXT, source TEXT)"
            )
        )
        conn.execute(
            text("INSERT INTO user_subscription (id, user_id, plan_id, status, start_at, end_at) "
                 "VALUES ('s1', :user_id, 'quarter', 'active', '2026-08-01', '2026-11-01')"),
            {"user_id": user_id},
        )
    body = client.get("/admin/api/users", headers=auth_headers).json()
    assert body["subscription"]["available"] is True
    assert body["items"][0]["subscription_status"] == "active"


def test_list_leaves_subscription_empty_when_the_table_is_absent(admin_engine, client, auth_headers):
    insert_user(admin_engine)
    body = client.get("/admin/api/users", headers=auth_headers).json()
    assert body["subscription"]["available"] is False
    assert body["subscription"]["reason"]
    assert body["items"][0]["subscription_status"] is None


def test_detail_reports_the_eight_sections(admin_engine, client, auth_headers):
    user_id = insert_user(admin_engine, phone="13800005678", nickname="回撤控制爱好者")
    body = client.get(f"/admin/api/users/{user_id}", headers=auth_headers).json()
    assert set(body) >= {"account", "role", "subscription", "wallet", "commission", "withdrawals", "realname", "invites"}
    assert body["account"]["email"]
    assert body["invites"]["invitee_count"] == 0
    for key in ("subscription", "wallet", "commission", "withdrawals", "realname"):
        assert body[key]["available"] is False
        assert body[key]["reason"]


def test_unknown_user_is_404(client, auth_headers):
    assert client.get("/admin/api/users/does-not-exist", headers=auth_headers).status_code == 404
    assert client.post("/admin/api/users/does-not-exist/disable", headers=auth_headers).status_code == 404


def test_export_streams_a_csv_without_trading_columns(admin_engine, client, auth_headers):
    insert_user(admin_engine, email="chen@example.com", phone="13800005678", nickname="回撤")
    response = client.get("/admin/api/users/export", headers=auth_headers)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    body = response.content.decode("utf-8")
    assert body.startswith("\ufeff")
    assert body.splitlines()[0].endswith("邮箱,手机号,昵称,角色,状态,注册时间")
    assert "chen@example.com" in body


def test_invite_relations_come_from_the_account_rows(admin_engine, client, auth_headers):
    """邀请关系随用户详情返回（原独立 invites 端点在 T8-2 清理中删除）。"""
    upper = insert_user(admin_engine, email="upper@example.com", invite_code="5F3K2A")
    lower = insert_user(admin_engine, email="lower@example.com", inviter_user_id=upper)
    body = client.get(f"/admin/api/users/{upper}", headers=auth_headers).json()["invites"]
    assert body["invite_code"] == "5F3K2A"
    assert body["invitee_count"] == 1
    child = client.get(f"/admin/api/users/{lower}", headers=auth_headers).json()["invites"]
    assert child["inviter"]["email"] == "upper@example.com"


# ── 七点五、用户级佣金比例覆盖 ─────────────────────────────────

def test_commission_ratio_is_null_until_set(admin_engine, client, auth_headers):
    user_id = insert_user(admin_engine)
    body = client.get(f"/admin/api/users/{user_id}", headers=auth_headers).json()
    assert body["commission_ratio_override"] is None


def test_commission_ratio_saves_and_reads_back(admin_engine, client, auth_headers):
    user_id = insert_user(admin_engine)
    response = client.put(
        f"/admin/api/users/{user_id}/commission-ratio", headers=auth_headers, json={"ratio_percent": 20}
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True, "commission_ratio_override": 20}
    body = client.get(f"/admin/api/users/{user_id}", headers=auth_headers).json()
    assert body["commission_ratio_override"] == 20
    with admin_engine.begin() as conn:
        stored = conn.execute(
            text("SELECT commission_ratio_bp_override FROM users WHERE id = :id"), {"id": user_id}
        ).scalar()
    assert stored == 2000


def test_commission_ratio_above_fifty_is_capped(admin_engine, client, auth_headers):
    user_id = insert_user(admin_engine)
    response = client.put(
        f"/admin/api/users/{user_id}/commission-ratio", headers=auth_headers, json={"ratio_percent": 75}
    )
    assert response.status_code == 200
    assert response.json()["commission_ratio_override"] == 50
    with admin_engine.begin() as conn:
        stored = conn.execute(
            text("SELECT commission_ratio_bp_override FROM users WHERE id = :id"), {"id": user_id}
        ).scalar()
    assert stored == 5000


def test_commission_ratio_null_restores_the_tiers(admin_engine, client, auth_headers):
    user_id = insert_user(admin_engine)
    client.put(
        f"/admin/api/users/{user_id}/commission-ratio", headers=auth_headers, json={"ratio_percent": 30}
    )
    response = client.put(
        f"/admin/api/users/{user_id}/commission-ratio", headers=auth_headers, json={"ratio_percent": None}
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True, "commission_ratio_override": None}
    with admin_engine.begin() as conn:
        stored = conn.execute(
            text("SELECT commission_ratio_bp_override FROM users WHERE id = :id"), {"id": user_id}
        ).scalar()
    assert stored is None


def test_commission_ratio_rejects_negative_and_non_numeric(admin_engine, client, auth_headers):
    user_id = insert_user(admin_engine)
    for value in (-1, "abc", True):
        response = client.put(
            f"/admin/api/users/{user_id}/commission-ratio", headers=auth_headers, json={"ratio_percent": value}
        )
        assert response.status_code == 400, value
    with admin_engine.begin() as conn:
        stored = conn.execute(
            text("SELECT commission_ratio_bp_override FROM users WHERE id = :id"), {"id": user_id}
        ).scalar()
    assert stored is None


# ── 八、运营账号 ─────────────────────────────────────────────────

def test_create_operator_returns_a_policy_compliant_temp_password(admin_engine, client, auth_headers):
    response = client.post(
        "/admin/api/operators",
        headers=auth_headers,
        json={"email": "fin@example.com", "role": "operator", "permissions": ["finance", "approve"]},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["must_change_password"] is True
    assert password_tool.password_problems(body["temp_password"]) == []
    row = user_store.get_user(body["id"])
    secret = user_store.credential_row(body["id"])
    assert rbac.normalize_role(row["role"]) == rbac.ROLE_OPERATOR
    assert int(secret["must_change_password"]) == 1
    assert secret["password_hash"].startswith("scrypt$")
    assert password_tool.verify_password(body["temp_password"], secret["password_hash"]) is True


def test_operator_list_only_shows_operator_roles(admin_engine, client, auth_headers):
    insert_user(admin_engine, email="plain@example.com", role=rbac.ROLE_USER)
    insert_user(admin_engine, email="op@example.com", role=rbac.ROLE_OPERATOR)
    insert_user(admin_engine, email="root@example.com", role=rbac.ROLE_SUPER)
    body = client.get("/admin/api/operators", headers=auth_headers).json()
    assert {item["email"] for item in body["items"]} == {"op@example.com", "root@example.com"}
    assert body["super_admin_count"] == 1


def test_operator_detail_hides_plain_users(admin_engine, client, auth_headers):
    plain = insert_user(admin_engine, role=rbac.ROLE_USER)
    assert client.get(f"/admin/api/operators/{plain}", headers=auth_headers).status_code == 404


def test_duplicate_operator_email_is_refused(admin_engine, client, auth_headers):
    insert_user(admin_engine, email="op@example.com", role=rbac.ROLE_OPERATOR)
    response = client.post("/admin/api/operators", headers=auth_headers, json={"email": "op@example.com"})
    assert response.status_code == 409


def test_plain_user_cannot_be_created_as_an_operator(admin_engine, client, auth_headers):
    response = client.post("/admin/api/operators", headers=auth_headers, json={"email": "x@example.com", "role": "user"})
    assert response.status_code == 400


def test_reset_password_rotates_the_secret_and_the_session_version(admin_engine, client, auth_headers):
    created = client.post("/admin/api/operators", headers=auth_headers, json={"email": "op@example.com"}).json()
    response = client.post(f"/admin/api/operators/{created['id']}/reset-password", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["temp_password"] != created["temp_password"]
    assert body["must_change_password"] is True
    secret = user_store.credential_row(created["id"])
    assert int(secret["token_version"]) == 1
    assert password_tool.verify_password(body["temp_password"], secret["password_hash"]) is True


def test_reset_totp_clears_the_seed(admin_engine, client, auth_headers):
    created = client.post("/admin/api/operators", headers=auth_headers, json={"email": "op@example.com"}).json()
    user_store.update_user(created["id"], {"totp_secret_encrypted": "enc", "totp_enabled": 1})
    response = client.post(f"/admin/api/operators/{created['id']}/reset-totp", headers=auth_headers)
    assert response.status_code == 200
    secret = user_store.credential_row(created["id"])
    assert secret["totp_secret_encrypted"] is None
    assert int(secret["totp_enabled"]) == 0


def test_disable_operator_blocks_the_account_and_its_tokens(admin_engine, client, auth_headers):
    created = client.post("/admin/api/operators", headers=auth_headers, json={"email": "op@example.com"}).json()
    response = client.post(f"/admin/api/operators/{created['id']}/disable", headers=auth_headers)
    assert response.status_code == 200
    row = user_store.get_user(created["id"])
    assert int(row["is_active"]) == 0
    assert int(row["token_version"]) == 1


def test_last_super_admin_cannot_be_disabled(admin_engine, client, auth_headers):
    only = insert_user(admin_engine, email="only@example.com", role=rbac.ROLE_SUPER)
    response = client.post(f"/admin/api/operators/{only}/disable", headers=auth_headers)
    assert response.status_code == 409


# ── 九、审计 ─────────────────────────────────────────────────────

def test_every_write_leaves_an_audit_row(admin_engine, client, auth_headers):
    user_id = insert_user(admin_engine)
    client.post(f"/admin/api/users/{user_id}/disable", headers=auth_headers)
    client.post(f"/admin/api/users/{user_id}/force-logout", headers=auth_headers)
    rows = store.fetch_all("SELECT action, actor FROM admin_audit_log WHERE target = :target", {"target": user_id})
    actions = {row["action"] for row in rows}
    assert {"admin.users.disable", "admin.users.force_logout"} <= actions
    assert {row["actor"] for row in rows} == {SUPER_EMAIL}
