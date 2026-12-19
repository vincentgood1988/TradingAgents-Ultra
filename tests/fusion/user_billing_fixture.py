"""用户端订阅、邀请佣金、钱包与实名测试夹具：临时库 + 按用户切换的客户端。

与运营端夹具共用同一套隔离库（``wallet_engine``），因此「用户端写的钱」和
「运营端读到的钱」是同一个库里的同一行，不需要另造一份数据。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from admin_account_fixture import insert_user
from admin_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    SUPER_EMAIL,
    auth_headers,
    billing_engine,
    client,
    grant_permissions,
    insert_order,
    insert_plan,
    insert_subscription,
    stamp,
    super_account,
)
from admin_wallet_fixture import (  # noqa: F401
    bind_invite,
    days,
    insert_commission,
    insert_invite,
    insert_wallet,
    ledger_rows,
    wallet_engine,
    wallet_row,
)
from api.fusion import deps
from api.fusion.billing import router as billing_router
from api.services import auth_service

USER_A = "3f0a9b52-1111-4a11-8a11-111111111111"
USER_B = "3f0a9b52-2222-4a22-8a22-222222222222"
USER_C = "3f0a9b52-3333-4a33-8a33-333333333333"
EMAIL_A = "a@example.com"
EMAIL_B = "b@example.com"
EMAIL_C = "c@example.com"


def fake_user(user_id: str, email: Optional[str] = None) -> SimpleNamespace:
    return SimpleNamespace(id=user_id, email=email or f"{user_id}@example.com", is_active=True)


def mint_token(user_id: str, email: Optional[str] = None) -> str:
    """用户端令牌：闸门只解 ``sub`` 不查库，因此这里不需要先在库里建账号。"""
    return auth_service.create_access_token(fake_user(user_id, email))


def bearer(user_id: str, email: Optional[str] = None) -> Dict[str, str]:
    return {"Authorization": f"Bearer {mint_token(user_id, email)}"}


def build_client(user_id: str = USER_A, email: Optional[str] = None) -> TestClient:
    """只挂用户端 10 个端点的小应用：鉴权换成固定用户，其余依赖照旧。"""
    app = FastAPI()
    app.include_router(billing_router)
    app.dependency_overrides[deps.require_user] = lambda: fake_user(user_id, email)
    return TestClient(app)


@pytest.fixture
def user_client():
    """按用户取客户端：``user_client(USER_B)`` 换人即换身份。"""
    return build_client


@pytest.fixture
def live_app(wallet_engine):
    """真应用（含全局订阅闸门）：用例结束把依赖覆盖恢复原样，不污染其它用例。"""
    from api.main import app

    previous = dict(app.dependency_overrides)
    try:
        yield app
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


@pytest.fixture
def live_client(live_app):
    return TestClient(live_app)


def as_user(live_app: Any, user_id: str, email: Optional[str] = None) -> Dict[str, str]:
    """把真应用的登录依赖固定成该用户，并返回配套的令牌头（闸门按令牌里的 sub 判定）。"""
    live_app.dependency_overrides[deps.require_user] = lambda: fake_user(user_id, email)
    return bearer(user_id, email)


def insert_user_row(engine, user_id: str, email: str) -> str:
    """补一行账号，供接口里会读 ``users`` 表的分支使用。"""
    return insert_user(engine, id=user_id, email=email)


def insert_expired_subscription(engine, user_id: str, plan_id: str, *, seconds: int = -1, source: str = "paid") -> str:
    from datetime import datetime, timedelta, timezone

    expires = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()
    return insert_subscription(engine, user_id=user_id, plan_id=plan_id, expires_at=expires, source=source)


__all__ = [
    "EMAIL_A",
    "EMAIL_B",
    "EMAIL_C",
    "SUPER_EMAIL",
    "USER_A",
    "USER_B",
    "USER_C",
    "as_user",
    "auth_headers",
    "bearer",
    "billing_engine",
    "bind_invite",
    "build_client",
    "client",
    "days",
    "fake_user",
    "grant_permissions",
    "insert_commission",
    "insert_expired_subscription",
    "insert_invite",
    "insert_order",
    "insert_plan",
    "insert_subscription",
    "insert_user_row",
    "insert_wallet",
    "ledger_rows",
    "live_app",
    "live_client",
    "mint_token",
    "stamp",
    "super_account",
    "user_client",
    "wallet_engine",
    "wallet_row",
]
