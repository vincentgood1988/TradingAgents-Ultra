"""V5 卡15/条9（上）：用户级消息统一走通知路由，定时报告改调该入口。

真库用例用 ``mysql_engine``（按 ``sql/init.sql`` 装全量表）：没有 ``MYSQL_TEST_URL``
时由 conftest 整条跳过，不假装通过。

覆盖的核心事实：

- 全通道未配置（无 webhook、企业微信未开放）→ 默认发登录邮箱；
- 邮件 ``effective=false``（运营端关 / 用户自己关）→ 整条静默丢弃，不发任何通道；
- 用户配了企业微信（邮件已关）→ 只走企业微信，不发邮件；
- 旧布尔作为附加关闭时，即使新通道开关开着也不推；
- 报告邮件的正文/标题仍走原模板（不降级成通用纯文本）。
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from api.database import ensure_user_fusion_prefs_schema
from api.fusion import notifications
from api.fusion.prefs import write_user_pref
from fusion import db as fusion_db
from fusion.config import registry, reload_config

USER_ID = "u-route"
LOGIN_EMAIL = "route-user@example.com"


class _FakeRouter:
    """假通知路由：只记账不发请求；``states`` 决定企业微信这一次算不算有地址。"""

    def __init__(self, states=None):
        self.calls = []
        self.states = states or {}
        self.user_scoped_channels = ["dingtalk", "feishu"]

    def channel_states(self):
        return self.states

    def send(self, title, content, channels=None, recipient=None, webhook=None):
        channel = (channels or ["email"])[0]
        self.calls.append(
            {
                "channel": channel,
                "title": title,
                "content": content,
                "recipient": recipient,
                "webhook": webhook,
            }
        )
        return {channel: True}


@pytest.fixture
def route_env(mysql_engine):
    """把融合层全局引擎指到真库，清空覆盖层并落一行登录用户。"""
    previous = fusion_db.get_engine()
    fusion_db.set_engine(mysql_engine)
    ensure_user_fusion_prefs_schema(mysql_engine)
    registry.clear_overrides()
    reload_config()
    with mysql_engine.begin() as conn:
        conn.execute(text("DELETE FROM user_fusion_prefs"))
        conn.execute(text("DELETE FROM users"))
    from admin_account_fixture import insert_user

    insert_user(mysql_engine, id=USER_ID, email=LOGIN_EMAIL)
    try:
        yield mysql_engine
    finally:
        registry.clear_overrides()
        reload_config()
        fusion_db.set_engine(previous)


def _enable_operator_email():
    """运营端开放邮件通道；其余通道保持出厂关闭（不配 webhook / 不开放）。"""
    registry.save_overrides({"FUSION_NOTIFY_EMAIL_ENABLED": "true"})
    reload_config()


def _send(engine, router, *, email_report=None, blocked=()):
    return asyncio.run(
        notifications.send_user_message(
            USER_ID,
            "定时分析报告",
            "正文内容",
            "scheduled_report",
            email_report=email_report,
            blocked_channels=blocked,
            engine=engine,
            router=router,
        )
    )


def test_no_configured_channel_falls_back_to_login_email(route_env, monkeypatch):
    """用户一个通道都没配置（``notify_targets`` 为空）→ 回落到登录邮箱。"""
    _enable_operator_email()
    monkeypatch.setattr("api.fusion.prefs.notify_targets", lambda user_id, engine=None: {})
    router = _FakeRouter()
    result = _send(route_env, router)
    assert result["sent"] is True
    assert result["dropped"] is False
    assert [call["channel"] for call in router.calls] == ["email"]
    assert router.calls[0]["recipient"] == LOGIN_EMAIL
    assert router.calls[0]["title"] == "定时分析报告"
    assert router.calls[0]["content"] == "正文内容"


def test_operator_closed_email_drops_the_whole_message(route_env):
    registry.save_overrides({"FUSION_NOTIFY_EMAIL_ENABLED": "false"})
    reload_config()
    router = _FakeRouter()

    result = _send(route_env, router)

    assert result["sent"] is False
    assert result["dropped"] is True
    assert result["reason"] == "email_disabled"
    assert router.calls == []


def test_user_closed_email_drops_when_no_other_channel(route_env):
    write_user_pref(USER_ID, "NOTIFY_EMAIL", False, engine=route_env)
    router = _FakeRouter()

    result = _send(route_env, router)

    assert result["dropped"] is True
    assert result["reason"] == "email_disabled"
    assert router.calls == []


def test_user_configured_wecom_sends_wecom_and_no_email(route_env):
    write_user_pref(USER_ID, "NOTIFY_EMAIL", False, engine=route_env)
    router = _FakeRouter(
        states={"wecom": {"switched_on": True, "configured": True, "enabled": True}}
    )

    result = _send(route_env, router)

    assert result["sent"] is True
    assert result["channels"] == {"wecom": True}
    assert [call["channel"] for call in router.calls] == ["wecom"]
    assert router.calls[0]["recipient"] is None


def test_legacy_boolean_blocks_email_even_when_new_switch_is_on(route_env):
    _enable_operator_email()
    router = _FakeRouter()

    result = _send(route_env, router, blocked={"email"})

    assert result["dropped"] is True
    assert result["reason"] == "no_address"
    assert router.calls == []


def test_report_email_keeps_the_existing_template(route_env, monkeypatch):
    _enable_operator_email()
    sent = {}

    async def fake_report_mail(address, report):
        sent["address"] = address
        sent["report"] = report
        return True

    monkeypatch.setattr(notifications, "_send_report_email", fake_report_mail)
    report = SimpleNamespace(id="report-1", symbol="600519")
    router = _FakeRouter()

    result = _send(route_env, router, email_report=report)

    assert result["channels"] == {"email": True}
    assert sent == {"address": LOGIN_EMAIL, "report": report}
    assert router.calls == []


def test_scheduler_routes_report_through_unified_entry(monkeypatch):
    """定时报告不再自己拼通道：调统一入口，并把旧布尔作为附加关闭传进去。"""
    import scheduler.main as scheduler_main

    recorded = {}

    async def fake_send(user_id, title, body, kind, **kwargs):
        recorded.update(
            {
                "user_id": user_id,
                "title": title,
                "body": body,
                "kind": kind,
                "email_report": kwargs.get("email_report"),
                "blocked": set(kwargs.get("blocked_channels") or ()),
            }
        )
        return {"sent": True, "channels": {"email": True}, "dropped": False, "kind": kind}

    user = SimpleNamespace(
        id=USER_ID, email_report_enabled=False, wecom_report_enabled=True
    )
    report = SimpleNamespace(
        symbol="600519",
        trade_date="2026-11-25",
        decision="买入",
        direction="看多",
        confidence=80,
        final_trade_decision="摘要",
    )

    class _Query:
        def __init__(self, row):
            self._row = row

        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return self._row

    class _Db:
        def query(self, model):
            return _Query(user if model is scheduler_main.UserDB else report)

        def expunge(self, row):
            return None

    monkeypatch.setattr(scheduler_main, "get_db_ctx", lambda: nullcontext(_Db()))
    monkeypatch.setattr("api.fusion.notifications.send_user_message", fake_send)

    async def scenario():
        await scheduler_main._send_scheduled_report_notifications(USER_ID, "report-1", "600519")
        await asyncio.sleep(0)

    asyncio.run(scenario())

    assert recorded["kind"] == "scheduled_report"
    assert recorded["blocked"] == {"email"}
    assert recorded["email_report"] is report
    assert recorded["title"] == "TradingAgents 定时分析完成"
    assert recorded["body"].startswith("标的：600519")
