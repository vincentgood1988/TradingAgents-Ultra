"""维护模式拦截验收：用户端 503、白名单放行、运营端永不受影响。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from admin import maintenance_guard, maintenance_store
from api.admin import build_router
from api.services import auth_service
from fusion import db as fusion_db

from admin_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    SUPER_EMAIL,
    auth_headers,
    billing_engine,
    super_account,
)

USER_ID = "U-20260312-0042"

OTHER_USER_ID = "U-20260402-0119"

NOTICE = "系统正在升级数据源，分析与盯盘暂停，登录与订阅页不受影响。"


def user_token(user_id: str = USER_ID) -> str:
    return auth_service.create_access_token(SimpleNamespace(id=user_id, email="user@example.com"))


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def guard_client(billing_engine):
    """带维护中间件的最小应用：用户端两条业务路由 + 一条放行路由 + 运营端整套路由。"""
    fusion_db.set_engine(billing_engine)
    app = FastAPI()
    app.middleware("http")(maintenance_guard.maintenance_guard)
    app.include_router(build_router("admin"))

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/v1/watchlist")
    def watchlist():
        return {"items": [], "ok": True}

    @app.get("/v1/analyze")
    def analyze():
        return {"ok": True}

    @app.get("/v1/auth/me")
    def me():
        return {"ok": True}

    try:
        yield TestClient(app)
    finally:
        fusion_db.set_engine(None)


def enable(engine, **values) -> None:
    payload = {"enabled": True, "notice": NOTICE}
    payload.update(values)
    maintenance_store.save_state(payload, actor=SUPER_EMAIL, engine=engine)


def test_everything_passes_while_maintenance_is_off(guard_client, billing_engine):
    assert guard_client.get("/v1/watchlist").status_code == 200


def test_user_side_request_gets_503_with_the_notice(guard_client, billing_engine):
    enable(billing_engine)
    response = guard_client.get("/v1/watchlist", headers=bearer(user_token()))
    assert response.status_code == 503
    body = response.json()
    assert body["code"] == maintenance_guard.MAINTENANCE_CODE
    assert body["detail"] == NOTICE
    assert body["maintenance"]["enabled"] is True


def test_anonymous_user_side_request_is_blocked_too(guard_client, billing_engine):
    enable(billing_engine)
    assert guard_client.get("/v1/watchlist").status_code == 503


def test_whitelisted_user_passes_during_maintenance(guard_client, billing_engine):
    enable(billing_engine, allow_list=[USER_ID])
    assert guard_client.get("/v1/watchlist", headers=bearer(user_token(USER_ID))).status_code == 200
    assert guard_client.get("/v1/watchlist", headers=bearer(user_token(OTHER_USER_ID))).status_code == 503


def test_admin_endpoints_are_never_blocked(guard_client, billing_engine, auth_headers, super_account):
    enable(billing_engine)
    tasks = guard_client.get("/admin/api/tasks", headers=auth_headers)
    assert tasks.status_code == 200
    maintenance = guard_client.get("/admin/api/maintenance", headers=auth_headers)
    assert maintenance.status_code == 200
    assert maintenance.json()["enabled"] is True


def test_admin_can_switch_maintenance_off_while_it_is_on(guard_client, billing_engine, auth_headers, super_account):
    enable(billing_engine)
    turn_off = guard_client.put("/admin/api/maintenance", json={"enabled": False}, headers=auth_headers)
    assert turn_off.status_code == 200
    assert guard_client.get("/v1/watchlist").status_code == 200


def test_login_and_health_stay_open(guard_client, billing_engine):
    enable(billing_engine)
    assert guard_client.get("/healthz").status_code == 200
    assert guard_client.get("/v1/auth/me").status_code == 200


def test_analysis_scope_only_blocks_analysis_routes(guard_client, billing_engine):
    enable(billing_engine, scope="analysis")
    assert guard_client.get("/v1/analyze").status_code == 503
    assert guard_client.get("/v1/watchlist").status_code == 200


def test_trading_scope_leaves_analysis_alone(guard_client, billing_engine):
    enable(billing_engine, scope="trading")
    assert guard_client.get("/v1/analyze").status_code == 200
    assert guard_client.get("/v1/watchlist").status_code == 200


def test_503_body_never_carries_the_allow_list(guard_client, billing_engine):
    enable(billing_engine, allow_list=[USER_ID])
    raw = guard_client.get("/v1/watchlist", headers=bearer(user_token(OTHER_USER_ID))).text
    assert USER_ID not in raw
    assert "allow_list" not in raw


def test_read_failure_falls_open(guard_client, billing_engine, monkeypatch):
    enable(billing_engine)

    def boom(*args, **kwargs):
        raise RuntimeError("db locked")

    monkeypatch.setattr(maintenance_store, "read_state", boom)
    assert guard_client.get("/v1/watchlist").status_code == 200


def test_guard_is_wired_into_the_real_app():
    import api.main as api_main

    wired = [
        getattr(middleware, "kwargs", {}).get("dispatch")
        for middleware in api_main.app.user_middleware
    ]
    assert maintenance_guard.maintenance_guard in wired
