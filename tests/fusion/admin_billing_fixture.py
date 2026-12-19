"""订阅与支付测试共用夹具：临时库、运营账号、令牌与三张表的落库小工具。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from admin import accounts, accounts_schema, billing_schema, billing_store, store
from admin_account_fixture import insert_defaults, insert_row, insert_user
from api.admin import build_router
from api.database import Base
from api.services import auth_service
from conftest import temporary_mysql_database

SUPER_EMAIL = "ops@example.com"
SUPER_PASSWORD = "Init-Passw0rd!2026"


@pytest.fixture
def billing_engine():
    """运营端完整临时库：``sql/init.sql`` 的全量表（含盯盘表）+ 运营端四张表。"""
    with temporary_mysql_database("billing") as engine:
        Base.metadata.create_all(bind=engine)
        store.set_engine(engine)
        store.ensure_schema(engine)
        billing_store.reset_ready()
        billing_schema.migrate(engine)
        try:
            yield engine
        finally:
            billing_store.reset_ready()
            store.set_engine(None)


@pytest.fixture
def super_account(billing_engine):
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


def stamp(days: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


def insert_plan(engine, **values):
    defaults = {
        "id": f"PLAN-{uuid4().hex[:8].upper()}",
        "name": "月付套餐",
        "period_unit": "month",
        "period_count": 1,
        "price_cents": 99900,
        "sort_order": 1,
        "enabled": 1,
        "description": None,
        "created_at": stamp(),
        "updated_at": stamp(),
    }
    return insert_defaults(engine, "subscription_plan", defaults, values)


def insert_subscription(engine, **values):
    row = {
        "id": values.pop("id", f"SUB-{uuid4().hex[:8].upper()}"),
        "user_id": values.pop("user_id"),
        "plan_id": values.pop("plan_id"),
        "status": values.pop("status", "active"),
        "source": values.pop("source", "paid"),
        "started_at": values.pop("started_at", stamp(-1)),
        "expires_at": values.pop("expires_at", stamp(29)),
        "revoked_at": values.pop("revoked_at", None),
        "created_at": values.pop("created_at", stamp()),
        **values,
    }
    insert_row(engine, "user_subscription", row)
    return row["id"]


def insert_order(engine, **values):
    row = {
        "id": values.pop("id", f"ORD-{uuid4().hex[:8].upper()}"),
        "trade_id": values.pop("trade_id", f"PAY-ALIPAY-{uuid4().hex[:12].upper()}"),
        "user_id": values.pop("user_id"),
        "plan_id": values.pop("plan_id", None),
        "channel_code": values.pop("channel_code", "alipay"),
        "channel_txn_id": values.pop("channel_txn_id", None),
        "amount_cents": values.pop("amount_cents", 99900),
        "currency": values.pop("currency", "CNY"),
        "status": values.pop("status", "paid"),
        "paid_at": values.pop("paid_at", stamp()),
        "refunded_at": values.pop("refunded_at", None),
        "raw_payload": values.pop("raw_payload", None),
        "expires_at": values.pop(
            "expires_at",
            (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec="microseconds"),
        ),
        "created_at": values.pop("created_at", stamp()),
        **values,
    }
    insert_row(engine, "payment_order", row)
    return row["id"]


def grant_permissions(engine, permissions: str) -> None:
    """把当前运营账号改成指定权限点的运营角色；行不存在时补一行。

    运营端身份只认 ``admin_accounts``：用户表里的同邮箱行改了也不生效，
    这里必须落身份表那一行。
    """
    accounts_schema.ensure_tables(engine)
    if accounts_schema.get(SUPER_EMAIL, engine=engine) is not None:
        accounts_schema.update(
            SUPER_EMAIL, {"role": "operator", "permissions": permissions}, engine=engine
        )
        return
    accounts_schema.insert(
        accounts_schema.new_row(SUPER_EMAIL, role="operator", permissions=permissions),
        engine=engine,
    )


def add_watch(engine, user_id: str, symbol: str, enabled: int = 1) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO fusion_monitor_watch (user_id, symbol, enabled, created_at, updated_at) "
                "VALUES (:user_id, :symbol, :enabled, :now, :now)"
            ),
            {"user_id": user_id, "symbol": symbol, "enabled": enabled, "now": stamp()},
        )


def watch_flags(engine, user_id: str):
    with engine.begin() as conn:
        rows = conn.execute(
            text("SELECT symbol, enabled FROM fusion_monitor_watch WHERE user_id = :user_id ORDER BY symbol"),
            {"user_id": user_id},
        ).fetchall()
    return {row[0]: int(row[1]) for row in rows}


__all__ = [
    "SUPER_EMAIL",
    "SUPER_PASSWORD",
    "add_watch",
    "grant_permissions",
    "insert_order",
    "insert_plan",
    "insert_subscription",
    "stamp",
    "watch_flags",
]
