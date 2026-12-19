"""运营端地基验收：四张表的列定义、建表幂等、令牌隔离、验证码与失败锁定、入口路径走库。"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from admin import accounts, accounts_schema, store
from admin.security import captcha as captcha_tool
from admin.security import password as password_tool
from admin.security import totp as totp_tool
from api.admin import auth as admin_auth
from api.admin import build_router, router_prefix
from api.services import auth_service
from fusion.config import registry

from conftest import temporary_mysql_database

SUPER_EMAIL = "ops@example.com"
SUPER_PASSWORD = "Init-Passw0rd!2026"


@pytest.fixture
def admin_engine():
    with temporary_mysql_database("admin-base", install_schema=False) as engine:
        store.set_engine(engine)
        store.ensure_schema(engine)
        try:
            yield engine
        finally:
            store.set_engine(None)


@pytest.fixture
def super_account(admin_engine):
    assert accounts.create(SUPER_EMAIL, SUPER_PASSWORD, role=accounts.ROLE_SUPER) is True
    return accounts.load()


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(build_router("admin"))
    captcha_tool.reset_throttle()
    return TestClient(app)


@pytest.fixture(autouse=True)
def clean_overrides():
    registry.clear_overrides()
    yield
    registry.clear_overrides()


def _columns(engine, table):
    """按声明顺序取列名：MySQL 没有 ``PRAGMA table_info``，列序看 ``ORDINAL_POSITION``。"""
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :table ORDER BY ordinal_position"
            ),
            {"table": table},
        ).fetchall()
    return [row[0] for row in rows]


def _fetch_captcha(client, answer="ABCD"):
    """出图并把答案固定下来，登录态用例才不必去猜图片里的字符。"""
    response = client.get("/admin/api/login/captcha")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content[:8] == b"\x89PNG\r\n\x1a\n"
    return response


@pytest.fixture
def fixed_captcha(monkeypatch):
    monkeypatch.setattr(captcha_tool, "new_answer", lambda rng=None: "ABCD")
    return "ABCD"


def _login(client, password, code="ABCD", totp_code=None):
    _fetch_captcha(client)
    return client.post(
        "/admin/api/login",
        json={"email": SUPER_EMAIL, "password": password, "captcha": code, "totp": totp_code},
    )


# ── 一、四张表的列定义与建表幂等 ──────────────────────────────────

def test_four_admin_tables_declare_expected_columns(admin_engine):
    assert _columns(admin_engine, "admin_config") == ["key", "value", "is_secret", "updated_at", "updated_by"]
    assert _columns(admin_engine, "admin_audit_log") == [
        "id", "actor", "action", "target", "before_json", "after_json", "ip", "created_at",
    ]
    assert _columns(admin_engine, "admin_login_log") == ["id", "email", "ip", "ua", "result", "reason", "created_at"]
    assert _columns(admin_engine, "admin_captcha") == ["id", "answer", "expires_at", "used", "created_at"]


def test_ensure_schema_is_idempotent(admin_engine):
    store.ensure_schema(admin_engine)
    store.ensure_schema(admin_engine)
    store.set_engine(None)
    store.set_engine(admin_engine)
    store.ensure_schema()
    assert _columns(admin_engine, "admin_config")[0] == "key"


def test_table_prefix_is_admin_only(admin_engine):
    with admin_engine.begin() as conn:
        names = [
            row[0]
            for row in conn.execute(
                text("SELECT table_name FROM information_schema.tables WHERE table_schema = DATABASE()")
            ).fetchall()
        ]
    assert set(names) == {"admin_config", "admin_audit_log", "admin_login_log", "admin_captcha"}


def test_timestamps_are_utc_iso_strings(admin_engine):
    store.config_set("probe.key", "1")
    # 列名 ``key`` 是 MySQL 保留字，取值一律反引号（宽松的库上不写也能跑，真库不行）。
    row = store.fetch_one("SELECT updated_at FROM admin_config WHERE `key` = :key", {"key": "probe.key"})
    stamp = datetime.fromisoformat(row["updated_at"])
    assert stamp.tzinfo is not None
    assert stamp.utcoffset() == timedelta(0)


# ── 二、令牌隔离 ────────────────────────────────────────────────

def test_user_token_is_rejected_by_admin_endpoints(client, super_account):
    from types import SimpleNamespace

    user_token = auth_service.create_access_token(SimpleNamespace(id="u-1", email="user@example.com"))
    response = client.get("/admin/api/me", headers={"Authorization": f"Bearer {user_token}"})
    assert response.status_code == 401
    assert "aud" not in auth_service.decode_access_token(user_token)


def test_admin_token_is_rejected_by_user_side_dependency(super_account):
    from fastapi import HTTPException
    from fastapi.security import HTTPAuthorizationCredentials

    from api import main as api_main

    token = auth_service.create_admin_token(SUPER_EMAIL, SUPER_EMAIL, 8)
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    with pytest.raises(HTTPException) as excinfo:
        api_main.RequireUser(allow_api_token=False)(credentials)
    assert excinfo.value.status_code == 401


def test_admin_token_is_rejected_by_user_http_endpoint(super_account):
    from fastapi.testclient import TestClient

    from api import main as api_main

    token = auth_service.create_admin_token(SUPER_EMAIL, SUPER_EMAIL, 8)
    response = TestClient(api_main.app).get("/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401


def test_admin_token_requires_admin_audience(super_account):
    token = auth_service.create_admin_token(SUPER_EMAIL, SUPER_EMAIL, 8)
    payload = auth_service.decode_admin_token(token)
    assert payload["aud"] == "admin"
    user_token = auth_service.create_access_token(type("U", (), {"id": "u-1", "email": "user@example.com"})())
    with pytest.raises(Exception):
        auth_service.decode_admin_token(user_token)


# ── 三、图形验证码：一次性与 120 秒过期 ──────────────────────────

def test_captcha_answer_is_never_stored_in_plaintext(admin_engine):
    response = _fetch_captcha(TestClient(_app()))
    row = store.fetch_one("SELECT * FROM admin_captcha")
    assert response.content[:4] == b"\x89PNG"
    assert row["used"] == 0
    assert len(row["answer"].split("$")) == 2
    assert "ABCD" not in row["answer"]


def test_same_captcha_fails_on_second_use(client, super_account, fixed_captcha):
    first = _login(client, SUPER_PASSWORD)
    assert first.status_code == 200
    second = client.post(
        "/admin/api/login",
        json={"email": SUPER_EMAIL, "password": SUPER_PASSWORD, "captcha": "ABCD"},
    )
    assert second.status_code == 400
    assert second.json()["detail"] == admin_auth.CAPTCHA_REUSED_MESSAGE


def test_captcha_expires_after_ttl(admin_engine, fixed_captcha):
    captcha_id = captcha_tool.new_id()
    expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    store.create_captcha(captcha_id, captcha_tool.hash_answer(captcha_id, "ABCD"), expired)
    assert admin_auth.consume_captcha(captcha_id, "ABCD") == admin_auth.CAPTCHA_STALE_MESSAGE
    assert captcha_tool.TTL_SEC == 120


def test_captcha_consumed_once_at_storage_layer(admin_engine):
    captcha_id = captcha_tool.new_id()
    expires = (datetime.now(timezone.utc) + timedelta(seconds=120)).isoformat()
    store.create_captcha(captcha_id, captcha_tool.hash_answer(captcha_id, "W7XP"), expires)
    assert admin_auth.consume_captcha(captcha_id, "W7XP") is None
    assert store.mark_captcha_used(captcha_id) == 0
    assert admin_auth.consume_captcha(captcha_id, "W7XP") == admin_auth.CAPTCHA_REUSED_MESSAGE


# ── 四、失败锁定 ────────────────────────────────────────────────

def test_five_failures_lock_the_account_and_leak_no_password_hint(client, super_account, fixed_captcha):
    for attempt in range(5):
        response = _login(client, "Wrong-Passw0rd!x", code="ABCD")
        assert response.status_code == 401, attempt
        assert "锁定" not in response.json()["detail"]

    sixth = _login(client, SUPER_PASSWORD, code="ABCD")
    assert sixth.status_code == 423
    detail = sixth.json()["detail"]
    assert "锁定" in detail
    assert "用户名或密码错误" not in detail
    assert accounts.load().failed_count == 5


def test_locked_account_writes_login_log_with_locked_reason(client, super_account, fixed_captcha):
    for _ in range(5):
        _login(client, "Wrong-Passw0rd!x")
    _login(client, SUPER_PASSWORD)
    rows = store.fetch_all("SELECT result, reason FROM admin_login_log WHERE reason = :reason", {"reason": "locked"})
    assert len(rows) >= 2
    assert all(row["result"] == "fail" for row in rows)


def test_lock_expires_after_window(client, super_account, fixed_captcha):
    for _ in range(5):
        _login(client, "Wrong-Passw0rd!x")
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    accounts_schema.update(SUPER_EMAIL, {"locked_until": past})
    response = _login(client, SUPER_PASSWORD)
    assert response.status_code == 200


def test_successful_login_resets_failure_counter(client, super_account, fixed_captcha):
    _login(client, "Wrong-Passw0rd!x")
    assert accounts.load().failed_count == 1
    assert _login(client, SUPER_PASSWORD).status_code == 200
    assert accounts.load().failed_count == 0


# ── 五、首登改密与 TOTP 绑定 ─────────────────────────────────────

def _bearer(client, password=SUPER_PASSWORD, totp_code=None):
    response = _login(client, password, totp_code=totp_code)
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['token']}"}


def test_me_reports_first_login_flags(client, super_account, fixed_captcha):
    body = client.get("/admin/api/me", headers=_bearer(client)).json()
    assert body["email"] == SUPER_EMAIL
    assert body["must_change_password"] is True
    assert body["totp_enabled"] is False
    assert body["admin_path"] == "admin"


def test_first_login_gate_lets_only_self_service_paths_through(client, super_account, fixed_captcha):
    from types import SimpleNamespace

    from fastapi import HTTPException
    from fastapi.security import HTTPAuthorizationCredentials

    from api.admin import deps

    token = _login(client, SUPER_PASSWORD).json()["token"]
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)

    blocked = SimpleNamespace(url=SimpleNamespace(path="/admin/api/users"))
    with pytest.raises(HTTPException) as excinfo:
        deps.require_admin(blocked, credentials)
    assert excinfo.value.status_code == 403
    assert excinfo.value.detail == deps.PASSWORD_CHANGE_REQUIRED

    for allowed in deps.FIRST_LOGIN_ALLOWED:
        request_like = SimpleNamespace(url=SimpleNamespace(path=f"/admin/api{allowed}"))
        assert deps.require_admin(request_like, credentials).email == SUPER_EMAIL


def test_password_change_clears_must_change_flag(client, super_account, fixed_captcha):
    headers = _bearer(client)
    weak = client.post(
        "/admin/api/password",
        json={"current_password": SUPER_PASSWORD, "new_password": "short"},
        headers=headers,
    )
    assert weak.status_code == 400
    assert "12" in weak.json()["detail"]

    changed = client.post(
        "/admin/api/password",
        json={"current_password": SUPER_PASSWORD, "new_password": "N3w-Passw0rd!2026"},
        headers=headers,
    )
    assert changed.status_code == 200
    assert accounts.load().must_change_password is False
    assert accounts.verify_password("N3w-Passw0rd!2026", email=SUPER_EMAIL) is True
    assert _login(client, "N3w-Passw0rd!2026").status_code == 200


def test_totp_bind_then_login_requires_dynamic_code(client, super_account, fixed_captcha):
    headers = _bearer(client)
    issued = client.post("/admin/api/totp/bind", json={}, headers=headers).json()
    secret = issued["secret"]
    assert totp_tool.is_valid_secret(secret)
    assert issued["otpauth_uri"].startswith("otpauth://totp/")
    assert accounts.load().totp_enabled is False

    wrong = client.post("/admin/api/totp/bind", json={"secret": secret, "code": "000000"}, headers=headers)
    assert wrong.status_code == 400

    good_code = totp_tool.code_at(secret)
    bound = client.post("/admin/api/totp/bind", json={"secret": secret, "code": good_code}, headers=headers)
    assert bound.status_code == 200
    assert accounts.load().totp_enabled is True

    no_code = _login(client, SUPER_PASSWORD)
    assert no_code.status_code == 401
    assert no_code.json()["detail"] == admin_auth.TOTP_REQUIRED_MESSAGE
    with_code = _login(client, SUPER_PASSWORD, totp_code=totp_tool.code_at(secret))
    assert with_code.status_code == 200


def test_password_hash_roundtrip_uses_salted_scrypt():
    stored = password_tool.hash_password(SUPER_PASSWORD)
    assert stored.startswith("scrypt$")
    assert stored != password_tool.hash_password(SUPER_PASSWORD)
    assert password_tool.verify_password(SUPER_PASSWORD, stored) is True
    assert password_tool.verify_password(SUPER_PASSWORD + "x", stored) is False


# ── 六、入口路径走运营参数，不写死 ───────────────────────────────

def _app(path_override=None):
    app = FastAPI()
    app.include_router(build_router(path_override))
    return app


def test_admin_path_comes_from_config_table(super_account):
    registry.save_overrides({"TA_ADMIN_PATH": "ops999"})
    app = _app()
    client = TestClient(app)
    assert router_prefix() == "/ops999/api"
    assert "/ops999/api/me" in app.openapi()["paths"]
    assert client.get("/ops999/api/me").status_code == 401
    assert client.get("/admin/api/me").status_code == 404


def test_admin_path_falls_back_to_registry_default(super_account):
    assert router_prefix() == "/admin/api"


def test_invalid_admin_path_falls_back_without_breaking_routes(super_account):
    registry.save_overrides({"TA_ADMIN_PATH": "../etc"})
    assert router_prefix() == "/admin/api"


def test_session_hours_come_from_config_table(super_account, fixed_captcha, client):
    registry.save_overrides({"TA_ADMIN_SESSION_HOURS": "2"})
    body = client.get("/admin/api/me", headers=_bearer(client)).json()
    assert body["session_hours"] == 2
    token = _login(client, SUPER_PASSWORD).json()["token"]
    assert auth_service.decode_admin_token(token)["exp"] - time.time() <= 2 * 3600 + 5
