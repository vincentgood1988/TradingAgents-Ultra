"""个人中心验收：账号信息、改密的四种拒绝、会话版本递增与登录历史隔离。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from admin import accounts, device, profile_store, store, user_store
from admin.security import password as password_tool
from api.services import auth_service

from admin_account_fixture import insert_user  # noqa: F401 - 夹具在同名模块里复用
from admin_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    SUPER_EMAIL,
    SUPER_PASSWORD,
    auth_headers,
    billing_engine,
    client,
    super_account,
)

NEW_PASSWORD = "N3w-Passw0rd!2026"
OTHER_EMAIL = "other-ops@example.com"

CHROME_LINUX = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/141.0.0.0 Safari/537.36"
)
EDGE_WINDOWS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0"
)


def with_row(engine, password=SUPER_PASSWORD, role="super_admin"):
    """给当前运营账号补一行账号表记录：改密与会话版本都落在这一行上。"""
    return user_store.create_account(
        email=SUPER_EMAIL,
        role=role,
        permissions=None,
        password_hash=password_tool.hash_password(password),
        must_change_password=False,
    )


def token_version_of(engine):
    row = user_store.find_by_email(SUPER_EMAIL)
    return int(row["token_version"])


def change(client, headers, current, new, confirm=None):
    payload = {"current_password": current, "new_password": new}
    if confirm is not None:
        payload["confirm_password"] = confirm
    return client.post("/admin/api/profile/password", json=payload, headers=headers)


# ── 一、账号信息 ────────────────────────────────────────────

def test_profile_requires_a_token(client, super_account):
    assert client.get("/admin/api/profile").status_code == 401


def test_profile_reports_the_current_account(client, auth_headers, super_account):
    body = client.get("/admin/api/profile", headers=auth_headers).json()
    account = body["account"]
    assert account["email"] == SUPER_EMAIL
    assert account["role"] == "super_admin"
    assert account["role_label"] == "超级管理员"
    assert set(account["permissions"]) == {"finance", "approve", "user_mgmt", "sys_config", "view_log", "task_admin"}
    assert [item["key"] for item in account["permission_items"]][0] == "finance"
    assert account["totp_enabled"] is False
    assert account["last_login_at"] is None


def test_profile_follows_the_login_log(client, auth_headers, super_account):
    store.write_login_log(SUPER_EMAIL, "success", "", ip="116.24.31.55", ua=CHROME_LINUX)
    account = client.get("/admin/api/profile", headers=auth_headers).json()["account"]
    assert account["last_login_ip"] == "116.24.**.*"
    assert account["last_login_at"]


# ── 二、改密的拒绝面 ────────────────────────────────────────

def test_wrong_current_password_is_rejected(client, auth_headers, super_account, billing_engine):
    response = change(client, auth_headers, "Wrong-Passw0rd!99", NEW_PASSWORD)
    assert response.status_code == 400
    assert response.json()["detail"] == profile_store.CURRENT_WRONG
    assert accounts.verify_password(SUPER_PASSWORD, email=SUPER_EMAIL) is True


def test_same_as_current_password_is_rejected(client, auth_headers, super_account, billing_engine):
    with_row(billing_engine)
    response = change(client, auth_headers, SUPER_PASSWORD, SUPER_PASSWORD, confirm=SUPER_PASSWORD)
    assert response.status_code == 400
    assert response.json()["detail"] == profile_store.SAME_AS_CURRENT


def test_short_password_is_rejected(client, auth_headers, super_account, billing_engine):
    response = change(client, auth_headers, SUPER_PASSWORD, "Sh0rt!")
    assert response.status_code == 400
    assert "长度不足" in response.json()["detail"]


def test_password_without_symbols_is_rejected(client, auth_headers, super_account, billing_engine):
    response = change(client, auth_headers, SUPER_PASSWORD, "NoSymbols2026")
    assert response.status_code == 400
    assert "符号" in response.json()["detail"]


def test_confirm_mismatch_is_rejected(client, auth_headers, super_account, billing_engine):
    response = change(client, auth_headers, SUPER_PASSWORD, NEW_PASSWORD, confirm="Another-Passw0rd!1")
    assert response.status_code == 400
    assert response.json()["detail"] == "两次输入的新密码不一致"


# ── 三、改密成功与会话版本 ──────────────────────────────────

def signed_headers(version):
    token = auth_service.create_admin_token(SUPER_EMAIL, SUPER_EMAIL, 8, token_version=version)
    return {"Authorization": f"Bearer {token}"}


def test_password_change_bumps_the_session_version(client, auth_headers, super_account, billing_engine):
    with_row(billing_engine)
    before = token_version_of(billing_engine)
    old_session = signed_headers(before)
    response = change(client, old_session, SUPER_PASSWORD, NEW_PASSWORD)
    assert response.status_code == 200
    body = response.json()
    assert body["token_version"] == before + 1
    assert body["credential_source"] == profile_store.SOURCE_USERS
    assert token_version_of(billing_engine) == before + 1
    secret = user_store.credential_row(user_store.find_by_email(SUPER_EMAIL)["id"])
    assert password_tool.verify_password(NEW_PASSWORD, secret["password_hash"]) is True
    assert password_tool.verify_password(SUPER_PASSWORD, secret["password_hash"]) is False
    assert profile_store.verify_current(SUPER_EMAIL, NEW_PASSWORD) is True
    assert profile_store.verify_current(SUPER_EMAIL, SUPER_PASSWORD) is False

    superseded = client.get("/admin/api/profile", headers=old_session)
    assert superseded.status_code == 401
    fresh = {"Authorization": f"Bearer {body['token']}"}
    assert client.get("/admin/api/profile", headers=fresh).status_code == 200


def test_password_change_works_for_the_bootstrap_account(client, auth_headers, super_account, billing_engine):
    before = accounts.session_version(email=SUPER_EMAIL)
    response = change(client, auth_headers, SUPER_PASSWORD, NEW_PASSWORD)
    assert response.status_code == 200
    assert response.json()["credential_source"] == profile_store.SOURCE_BOOTSTRAP
    assert accounts.session_version(email=SUPER_EMAIL) == before + 1
    assert accounts.verify_password(NEW_PASSWORD, email=SUPER_EMAIL) is True


def test_password_change_is_audited(client, auth_headers, super_account, billing_engine):
    change(client, auth_headers, SUPER_PASSWORD, NEW_PASSWORD)
    row = store.fetch_one(
        "SELECT action, target, before_json, after_json FROM admin_audit_log "
        "WHERE action = :action ORDER BY id DESC LIMIT 1",
        {"action": "admin.password.change"},
    )
    assert row["target"] == SUPER_EMAIL
    assert NEW_PASSWORD not in str(row["after_json"])
    assert SUPER_PASSWORD not in str(row["before_json"])


# ── 四、登录历史 ────────────────────────────────────────────

def test_login_history_only_returns_own_records(client, auth_headers, super_account, billing_engine):
    store.write_login_log(SUPER_EMAIL, "success", "", ip="116.24.31.55", ua=CHROME_LINUX)
    store.write_login_log(OTHER_EMAIL, "success", "", ip="45.132.7.9", ua=EDGE_WINDOWS)
    store.write_login_log(OTHER_EMAIL, "fail", "bad_credential", ip="45.132.7.9", ua=EDGE_WINDOWS)
    response = client.get("/admin/api/profile/logins", headers=auth_headers)
    body = response.json()
    assert body["total"] == 1
    assert len(body["items"]) == 1
    assert OTHER_EMAIL not in response.text
    assert "45.132" not in response.text


def test_login_history_is_newest_first(client, auth_headers, super_account, billing_engine):
    store.write_login_log(SUPER_EMAIL, "fail", "bad_credential", ip="116.24.31.55", ua=CHROME_LINUX)
    store.write_login_log(SUPER_EMAIL, "success", "", ip="116.24.31.55", ua=CHROME_LINUX)
    items = client.get("/admin/api/profile/logins", headers=auth_headers).json()["items"]
    assert [item["result_label"] for item in items] == ["成功", "失败"]


def test_login_history_shows_a_readable_device(client, auth_headers, super_account, billing_engine):
    store.write_login_log(SUPER_EMAIL, "success", "", ip="116.24.31.55", ua=CHROME_LINUX)
    response = client.get("/admin/api/profile/logins", headers=auth_headers)
    item = response.json()["items"][0]
    assert item["device"] == "Chrome / Linux"
    assert item["ip"] == "116.24.**.*"
    assert "Mozilla" not in response.text
    assert "AppleWebKit" not in response.text


def test_login_history_reports_beijing_time(client, auth_headers, super_account, billing_engine):
    store.write_login_log(SUPER_EMAIL, "success", "", ip="116.24.31.55", ua=CHROME_LINUX)
    item = client.get("/admin/api/profile/logins", headers=auth_headers).json()["items"][0]
    moment = datetime.fromisoformat(item["created_at"])
    assert moment.utcoffset() == timedelta(hours=8)
    assert (moment - datetime.now(timezone.utc)).total_seconds() < 60


# ── 五、设备描述 ────────────────────────────────────────────

def test_device_descriptions_cover_the_common_browsers():
    assert device.describe(CHROME_LINUX) == "Chrome / Linux"
    assert device.describe(EDGE_WINDOWS) == "Edge / Windows"
    assert device.describe(
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:131.0) Gecko/20100101 Firefox/131.0"
    ) == "Firefox / macOS"
    assert device.describe(
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    ) == "Safari / iOS"
    assert device.describe("") == device.UNKNOWN_DEVICE
    assert device.describe("pytest") == device.UNKNOWN_DEVICE
