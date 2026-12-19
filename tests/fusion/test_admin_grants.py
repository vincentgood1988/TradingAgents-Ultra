"""运营端权限点验收：判定只读 ``admin_accounts``，同邮箱的用户行改不动运营端。

反向场景是这一批的核心：用户表里存在同邮箱普通用户时，运营端鉴权与看板照常；
把用户行写成超管也不可能给运营端提权。
"""

from __future__ import annotations

import json

import pytest

from admin import accounts, accounts_schema, rbac, store, wallet_schema
from admin.security import totp as totp_tool
from api.admin import deps
from api.services import auth_service
from scripts import migrate_admin_super

from admin_account_fixture import grant_admin, insert_user
from admin_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    SUPER_EMAIL,
    auth_headers,
    billing_engine,
    client,
    grant_permissions,
    super_account,
)

LOCKED_UNTIL = "2026-11-03T10:00:00+00:00"


@pytest.fixture
def admin_engine(billing_engine):
    """运营端完整临时库：身份表与用户表都在同一只库上，才谈得上「同邮箱两行」。"""
    wallet_schema.migrate(billing_engine)
    return billing_engine


# ── 一、同邮箱的用户行不影响运营端 ──────────────────────────────

def test_same_email_user_row_does_not_block_the_dashboard(client, auth_headers, super_account, admin_engine):
    """用户表里存在同邮箱普通用户：运营端鉴权不受影响，看板照常返回 200。"""
    insert_user(admin_engine, email=SUPER_EMAIL, role=rbac.ROLE_USER, permissions=None)

    response = client.get("/admin/api/dashboard", headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["metrics"]["users"]["total"] == 1


def test_same_email_user_row_cannot_grant_operator_rights(client, auth_headers, super_account, admin_engine):
    """用户行写成超管也只是用户端的事：运营端的权限点仍按身份表判定。"""
    grant_permissions(admin_engine, '["task_admin"]')
    insert_user(
        admin_engine,
        email=SUPER_EMAIL,
        role=rbac.ROLE_SUPER,
        permissions=json.dumps(list(rbac.PERMISSION_KEYS)),
    )

    assert client.get("/admin/api/dashboard", headers=auth_headers).status_code == 404


def test_permission_grants_reads_only_the_identity_row(admin_engine, super_account):
    grant_admin(admin_engine, SUPER_EMAIL, rbac.ROLE_OPERATOR, json.dumps(["view_log"]))
    insert_user(
        admin_engine,
        email=SUPER_EMAIL,
        role=rbac.ROLE_SUPER,
        permissions=json.dumps(list(rbac.PERMISSION_KEYS)),
    )

    role, granted = deps.permission_grants(accounts.load(engine=admin_engine))

    assert role == rbac.ROLE_OPERATOR
    assert granted == ("view_log",)


def test_identity_row_grants_the_dashboard_after_a_role_change(client, auth_headers, super_account, admin_engine):
    grant_admin(admin_engine, SUPER_EMAIL, rbac.ROLE_OPERATOR, json.dumps(["view_log"]))

    assert client.get("/admin/api/dashboard", headers=auth_headers).status_code == 200


def test_unknown_role_falls_back_to_a_user_without_rights(client, auth_headers, super_account, admin_engine):
    grant_admin(admin_engine, SUPER_EMAIL, "root", None)

    assert client.get("/admin/api/dashboard", headers=auth_headers).status_code == 404


def test_account_row_drives_the_session_version_and_the_lock(admin_engine, super_account):
    accounts_schema.update(SUPER_EMAIL, {"locked_until": LOCKED_UNTIL}, engine=admin_engine)
    before = accounts.session_version(engine=admin_engine, email=SUPER_EMAIL)

    assert accounts.lock_seconds_left(engine=admin_engine) == 0
    assert accounts.bump_session_version(engine=admin_engine) == before + 1
    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["token_version"] == before + 1


# ── 二、首次取账号就把遗留键搬过来 ──────────────────────────────

def test_first_account_read_runs_the_migration_once(admin_engine):
    """参数表里只剩遗留键时，第一次取账号就把它搬进身份表，之后不再重复搬。"""
    secret = totp_tool.generate_secret()
    store.config_set(migrate_admin_super.KEY_EMAIL, SUPER_EMAIL, engine=admin_engine)
    store.config_set(
        migrate_admin_super.KEY_TOTP_SECRET, auth_service.encrypt_secret(secret), engine=admin_engine
    )

    account = accounts.load(email=SUPER_EMAIL, engine=admin_engine)
    again = accounts.load(email=SUPER_EMAIL, engine=admin_engine)

    assert account is not None and again is not None
    assert account.email == again.email == SUPER_EMAIL
    assert accounts.totp_secret(engine=admin_engine, email=SUPER_EMAIL) == secret
    assert migrate_admin_super.legacy_keys(admin_engine) == {}
    assert accounts_schema.count(engine=admin_engine) == 1
