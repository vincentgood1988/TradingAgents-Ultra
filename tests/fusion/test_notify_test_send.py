"""邮件通道「发送测试消息」端点：``POST /v1/fusion/notify/test-email``。

验收要点（逐条对应用例）：

- 没配 SMTP → 400 且写明「未配置发信地址」；
- 配了 SMTP → 200，且 ``smtplib.send_message`` 恰好被调 1 次；
- 登录用户没有邮箱 → 400 且写明原因（不发给运营端的全局收件人）；
- 未登录 → 401，不是 500；
- 收件人只认登录用户自己那一行，不接受前端传地址（请求体里的地址一个字都不读）。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from admin import store
from api.fusion import notifications
from api.fusion.router import router as fusion_router
from fusion import db as fusion_db
from fusion.config import registry, runtime

from conftest import temporary_mysql_database

#: 发信主机这一项的别名组（与 ``admin.sysconfig.SMTP_ALIAS_GROUPS['host']`` 同一组）。
HOST_KEYS = ("MAIL_HOST", "MAIL_SERVER", "SMTP_HOST")
#: 端口这一项的别名组（与 ``admin.sysconfig.SMTP_ALIAS_GROUPS['port']`` 同一组）。
PORT_KEYS = ("MAIL_PORT", "SMTP_PORT")


@pytest.fixture
def smtp_db(monkeypatch):
    """SMTP 只在配置中心维护：开一个临时库，让读取链路读真表。"""
    for key in HOST_KEYS + PORT_KEYS:
        monkeypatch.delenv(key, raising=False)
    with temporary_mysql_database("notify-send", install_schema=False) as engine:
        store.set_engine(engine)
        store.ensure_schema(engine)
        fusion_db.ensure_schema(registry.DDL, engine)
        fusion_db.set_engine(engine)
        runtime.invalidate_cache()
        try:
            yield engine
        finally:
            runtime.invalidate_cache()
            store.set_engine(None)
            fusion_db.set_engine(None)


def put_smtp(engine, *rows) -> None:
    """直接写 admin_config 的 ``sysconfig.<键>`` 行（绕过保存校验，模拟库里已有的值）。"""
    for key, value in rows:
        store.config_set(runtime.SECRET_PREFIX + key, value, secret=False, engine=engine)
    runtime.invalidate_cache()


@pytest.fixture
def no_smtp(smtp_db):
    """发信地址未配置：库里没有这几行。"""
    yield smtp_db


@pytest.fixture
def smtp_host(smtp_db):
    """配上一台（假的）发信服务器：只配到取值这一步，真连接由用例替换 smtplib。"""
    put_smtp(smtp_db, ("MAIL_HOST", "smtp.test.internal"), ("MAIL_PORT", "587"))
    yield "smtp.test.internal"


def _client(email: str = "me@example.com", with_user: bool = True) -> TestClient:
    app = FastAPI()
    app.include_router(fusion_router)
    if with_user:
        app.dependency_overrides[notifications.require_web_user] = lambda: SimpleNamespace(
            id="u-mail", email=email
        )
    return TestClient(app)


def _fake_smtp(monkeypatch) -> MagicMock:
    """把 SMTP 整体换成假实现，返回那份 ``send_message`` 的替身。"""
    import api.services.email_report_service as email_service

    server = MagicMock()
    monkeypatch.setattr(email_service.smtplib, "SMTP", MagicMock(return_value=server))
    server.__enter__.return_value = server
    server.__exit__.return_value = False
    return server.send_message


def test_unauthenticated_call_is_401_not_500():
    response = _client(with_user=False).post("/v1/fusion/notify/test-email")
    assert response.status_code == 401


def test_missing_smtp_host_is_400_and_names_the_reason(no_smtp):
    response = _client().post("/v1/fusion/notify/test-email")
    assert response.status_code == 400
    assert "未配置发信地址" in response.json()["detail"]


def test_user_without_email_is_400_and_never_reaches_smtp(no_smtp, monkeypatch):
    """没填邮箱：400，且一次发信都不尝试（空地址不许回落到运营端收件人）。"""
    send_message = _fake_smtp(monkeypatch)
    response = _client(email="").post("/v1/fusion/notify/test-email")
    assert response.status_code == 400
    assert "没有填写邮箱" in response.json()["detail"]
    assert send_message.call_count == 0


def test_configured_smtp_returns_200_and_sends_exactly_once(smtp_host, monkeypatch):
    send_message = _fake_smtp(monkeypatch)
    response = _client().post("/v1/fusion/notify/test-email")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["sent"] is True
    assert body["message"] == "测试发送成功"
    # 收件人就是登录用户自己那一行
    assert body["to"] == "me@example.com"
    assert send_message.call_count == 1


def test_recipient_comes_from_the_session_not_from_the_request_body(smtp_host, monkeypatch):
    """请求体里塞一个别人的地址：收件人仍是登录用户自己的邮箱。"""
    send_message = _fake_smtp(monkeypatch)
    response = _client().post(
        "/v1/fusion/notify/test-email",
        json={"email": "someone-else@example.com", "to": ["someone-else@example.com"]},
    )
    assert response.status_code == 200
    assert response.json()["to"] == "me@example.com"
    message = send_message.call_args.args[0]
    assert message["To"] == "me@example.com"


@pytest.mark.parametrize("raw_port", ["abc", "587.5", "70000", "0", "-1", "２５"])
def test_bad_port_is_400_with_actionable_message_not_500(smtp_host, smtp_db, monkeypatch, raw_port):
    """端口填错：400 并指出去改配置，一次发信都不尝试。

    发信实现里 ``int(smtp_value("port") or "587")`` 在它自己的 ``try`` 之外，解析失败会以
    ``ValueError`` 冒出去变成 500 —— 用户看到「服务器错误」，其实只是运营端填错了一格。
    """
    put_smtp(smtp_db, ("MAIL_PORT", raw_port))
    send_message = _fake_smtp(monkeypatch)

    response = _client().post("/v1/fusion/notify/test-email")

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert "端口" in detail
    assert "运营端" in detail, "文案要指出去改配置，而不是只说一句错误"
    assert send_message.call_count == 0


def test_valid_port_still_goes_through(smtp_host, smtp_db, monkeypatch):
    """端口校验不许误伤正常配置：填一个合法端口照旧发得出去。"""
    put_smtp(smtp_db, ("MAIL_PORT", "2525"))
    send_message = _fake_smtp(monkeypatch)

    response = _client().post("/v1/fusion/notify/test-email")

    assert response.status_code == 200, response.text
    assert send_message.call_count == 1


def test_smtp_failure_is_400_and_does_not_claim_success(smtp_host, monkeypatch):
    import api.services.email_report_service as email_service

    monkeypatch.setattr(
        email_service.smtplib, "SMTP", MagicMock(side_effect=ConnectionRefusedError("no route"))
    )
    response = _client().post("/v1/fusion/notify/test-email")
    assert response.status_code == 400
    assert "测试邮件发送失败" in response.json()["detail"]


def test_test_mail_is_a_test_artifact_not_a_report():
    """固定模板：决策写「测试」、方向「中性」，价格与置信度留空。"""
    report = notifications.test_report()
    assert report.decision == notifications.TEST_MAIL_DECISION
    assert report.direction == notifications.TEST_MAIL_DIRECTION
    assert report.confidence is None
    assert report.target_price is None and report.stop_loss_price is None
