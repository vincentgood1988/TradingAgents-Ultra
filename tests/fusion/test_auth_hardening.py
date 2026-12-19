"""认证层加固：验证码回显开关、失败锁定（落库）与锁定文案。

回显判定与主密钥门禁共用 ``auth_service.is_production()``；锁定计数落在 ``users``
现成的 ``failed_login_count`` / ``locked_until`` 两列，换进程仍然生效。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session
from fastapi import HTTPException

import api.main as api_main
from admin import sysconfig
from api.services import auth_service

from admin_account_fixture import insert_user


class _DummyDbCtx:
    """把端点里的 ``get_db_ctx`` 换成不连库的空会话：本用例只量响应拼装。"""

    def __enter__(self):
        return object()

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


def _request_code(monkeypatch):
    """真实调用 ``request_login_code``；只替换 DB 会话与验证码落库，SMTP 由调用方置空。"""
    monkeypatch.setattr(api_main, "get_db_ctx", lambda: _DummyDbCtx())
    monkeypatch.setattr(auth_service, "upsert_login_code", lambda db, email: "123456")
    monkeypatch.setattr(
        sysconfig,
        "smtp_value",
        lambda key, default=None: "" if key == "host" else (default or ""),
    )
    return api_main.request_login_code(api_main.AuthRequestCodeRequest(email="echo@example.com"))


@pytest.fixture(autouse=True)
def _baseline_env(monkeypatch):
    """默认就是「未配 SMTP、未设开关、非生产」这一组；用例按需覆盖单项。"""
    monkeypatch.delenv("TA_DEV_ECHO_CODE", raising=False)
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)


def test_request_code_hides_dev_code_by_default(monkeypatch):
    body = _request_code(monkeypatch)
    assert body == {"message": "验证码已发送"}


def test_request_code_echoes_only_with_explicit_switch(monkeypatch):
    monkeypatch.setenv("TA_DEV_ECHO_CODE", "1")
    body = _request_code(monkeypatch)
    assert body["dev_code"] == "123456"


@pytest.mark.parametrize(("env_name", "env_value"), [("ENV", "prod"), ("APP_ENV", "production")])
def test_request_code_never_echoes_under_any_production_semantics(
    monkeypatch, env_name, env_value
):
    monkeypatch.setenv("TA_DEV_ECHO_CODE", "1")
    monkeypatch.setenv(env_name, env_value)
    body = _request_code(monkeypatch)
    assert "dev_code" not in body


def _wrong_code(real: str) -> str:
    return "000000" if real != "000000" else "111111"


def _lock_row(engine, email: str):
    with engine.begin() as conn:
        return conn.execute(
            text("SELECT failed_login_count, locked_until FROM users WHERE email = :email"),
            {"email": email},
        ).one()


def test_verify_code_locks_after_five_failures_and_rejects_the_right_code(mysql_engine):
    """连续 5 次错码 → 第 6 次即使输对也拒绝；计数与锁定只可能来自库。"""
    email = "login-lock@example.com"
    insert_user(mysql_engine, email=email)

    with Session(mysql_engine, expire_on_commit=False) as db:
        code = auth_service.upsert_login_code(db, email)
        wrong = _wrong_code(code)
        for _ in range(5):
            assert auth_service.verify_login_code(db, email, wrong) is None

    # 新会话 = 新进程视角：进程内没有计数，只能读库里的锁定状态。
    with Session(mysql_engine, expire_on_commit=False) as db:
        with pytest.raises(auth_service.LoginCodeLocked) as excinfo:
            auth_service.verify_login_code(db, email, code)
    assert "分钟后再试" in str(excinfo.value)

    count, locked_until = _lock_row(mysql_engine, email)
    assert int(count) >= auth_service.LOGIN_CODE_MAX_FAILURES
    assert locked_until


def test_verify_endpoint_returns_explicit_lock_message(mysql_engine):
    """第 6 次拒绝走 429 + 明确文案，不是笼统的「验证码错误或已过期」。"""
    email = "login-lock-endpoint@example.com"
    insert_user(mysql_engine, email=email)
    request = SimpleNamespace(headers={}, client=None)

    with Session(mysql_engine, expire_on_commit=False) as db:
        code = auth_service.upsert_login_code(db, email)
        wrong = _wrong_code(code)
        for _ in range(5):
            assert auth_service.verify_login_code(db, email, wrong) is None
        with pytest.raises(HTTPException) as excinfo:
            api_main.verify_login_code(
                api_main.AuthVerifyCodeRequest(email=email, code=code), request, db
            )

    assert excinfo.value.status_code == 429
    assert "分钟后再试" in excinfo.value.detail


def test_lock_expiry_restores_login_and_resets_the_counter(mysql_engine):
    """锁定窗口过后正确码恢复登录，计数与截止时间一并清零。"""
    email = "login-recover@example.com"
    insert_user(mysql_engine, email=email)

    with Session(mysql_engine, expire_on_commit=False) as db:
        code = auth_service.upsert_login_code(db, email)
        wrong = _wrong_code(code)
        for _ in range(5):
            assert auth_service.verify_login_code(db, email, wrong) is None

    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    with mysql_engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET locked_until = :past WHERE email = :email"),
            {"past": past, "email": email},
        )

    with Session(mysql_engine, expire_on_commit=False) as db:
        user = auth_service.verify_login_code(db, email, code)
        assert user is not None and user.email == email

    count, locked_until = _lock_row(mysql_engine, email)
    assert int(count) == 0
    assert locked_until is None
