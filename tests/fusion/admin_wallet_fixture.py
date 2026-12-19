"""邀请、佣金、钱包与提现测试共用夹具：在订阅支付临时库上补七张表与落库小工具。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import text

from admin import invite_store, wallet_schema, wallet_store

from admin_account_fixture import insert_defaults, insert_row
from admin_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    SUPER_EMAIL,
    SUPER_PASSWORD,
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


@pytest.fixture
def wallet_engine(billing_engine):
    """订阅支付临时库 + 邀请佣金钱包提现七张表。"""
    wallet_store.reset_ready()
    wallet_schema.migrate(billing_engine)
    try:
        yield billing_engine
    finally:
        wallet_store.reset_ready()


def days(count: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=count)).isoformat()


def insert_wallet(engine, user_id: str, balance: int = 0, frozen: int = 0) -> str:
    with engine.begin() as conn:
        conn.execute(
            text(
                # 有则改、无则插按 MySQL 口径写：``ON CONFLICT ... DO UPDATE`` 是旧方言的拼法，
                # 真库上直接语法错（1064）。
                "INSERT INTO wallet_account (user_id, balance_cents, frozen_cents, updated_at) "
                "VALUES (:user_id, :balance, :frozen, :updated_at) "
                "ON DUPLICATE KEY UPDATE balance_cents = VALUES(balance_cents), "
                "frozen_cents = VALUES(frozen_cents), updated_at = VALUES(updated_at)"
            ),
            {"user_id": str(user_id), "balance": balance, "frozen": frozen, "updated_at": stamp()},
        )
    return str(user_id)


def insert_invite(engine, inviter_user_id: str, invitee_user_id: str, *, first_paid_at=None,
                  is_effective: int = 0, bound_at=None):
    record_id = f"INV-{uuid4().hex[:10].upper()}"
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO invite_record (id, inviter_user_id, invitee_user_id, bound_at, first_paid_at, "
                "is_effective, created_at) VALUES (:id, :inviter, :invitee, :bound_at, :first_paid_at, "
                ":is_effective, :created_at)"
            ),
            {
                "id": record_id,
                "inviter": str(inviter_user_id),
                "invitee": str(invitee_user_id),
                "bound_at": bound_at or stamp(),
                "first_paid_at": first_paid_at,
                "is_effective": is_effective,
                "created_at": stamp(),
            },
        )
    return record_id


def insert_commission(engine, **values):
    defaults = {
        "id": f"COM-{uuid4().hex[:10].upper()}",
        "order_amount_cents": 99900,
        "ratio_bp": 3000,
        "amount_cents": 29970,
        "status": "pending",
        "unlock_at": days(7),
        "settled_at": None,
        "created_at": stamp(),
    }
    return insert_defaults(engine, "commission_record", defaults, values)


def wallet_row(engine, user_id: str):
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT balance_cents, frozen_cents FROM wallet_account WHERE user_id = :user_id"),
            {"user_id": str(user_id)},
        ).fetchone()
    return None if row is None else {"balance_cents": int(row[0]), "frozen_cents": int(row[1])}


def ledger_rows(engine, user_id: str):
    """流水按写入先后取。

    MySQL 没有隐式 ``rowid``；流水表的时间列存 ISO 串，按它排即为写入顺序。
    """
    with engine.begin() as conn:
        return [
            dict(row._mapping)
            for row in conn.execute(
                text("SELECT * FROM wallet_ledger WHERE user_id = :user_id ORDER BY created_at"),
                {"user_id": str(user_id)},
            ).fetchall()
        ]


def commission_status(engine, order_id: str):
    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT status FROM commission_record WHERE order_id = :order_id"), {"order_id": order_id}
        ).fetchone()
    return None if row is None else str(row[0])


def bind_invite(engine, inviter_user_id: str, invitee_user_id: str):
    return invite_store.bind(inviter_user_id=inviter_user_id, invitee_user_id=invitee_user_id, engine=engine)


__all__ = [
    "SUPER_EMAIL",
    "SUPER_PASSWORD",
    "auth_headers",
    "bind_invite",
    "billing_engine",
    "client",
    "commission_status",
    "days",
    "grant_permissions",
    "insert_commission",
    "insert_invite",
    "insert_order",
    "insert_plan",
    "insert_subscription",
    "insert_wallet",
    "ledger_rows",
    "stamp",
    "super_account",
    "wallet_engine",
    "wallet_row",
    "watch_flags",
]
