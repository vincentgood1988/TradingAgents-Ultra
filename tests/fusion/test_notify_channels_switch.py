"""通知通道统一开关：``FUSION_NOTIFY_CHANNELS`` 生效，逐通道开关保留兼容。

全部用例只读环境变量与配置对象，不发任何网络请求。
"""

from __future__ import annotations

import pytest

from fusion.adapters.notify_router import (
    CHANNELS,
    CHANNELS_SWITCH_KEY,
    DingtalkAdapter,
    EmailAdapter,
    FeishuAdapter,
    SmsAdapter,
    WecomAdapter,
)
from fusion.config import FusionConfig

PER_CHANNEL_KEYS = (
    "FUSION_NOTIFY_EMAIL_ENABLED",
    "FUSION_NOTIFY_WECOM_ENABLED",
    "FUSION_NOTIFY_DINGTALK_ENABLED",
    "FUSION_NOTIFY_FEISHU_ENABLED",
)


@pytest.fixture(autouse=True)
def clean_notify_env(monkeypatch):
    """每个用例从「统一开关与逐通道开关都未设置」出发，避免宿主环境影响判定。

    收件人项（``FUSION_NOTIFY_EMAIL_TO``）不在这里清：它已不由环境变量供给，
    收件人 = 订阅有效期内的用户，运行期从库里现取。
    """
    monkeypatch.delenv(CHANNELS_SWITCH_KEY, raising=False)
    for key in PER_CHANNEL_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key in ("MAIL_HOST", "MAIL_SERVER", "SMTP_HOST"):
        monkeypatch.delenv(key, raising=False)
    yield


def test_unified_switch_turns_only_listed_channel_on(monkeypatch):
    monkeypatch.setenv(CHANNELS_SWITCH_KEY, "email")
    assert EmailAdapter().switched_on is True
    assert WecomAdapter().switched_on is False


def test_unified_switch_ignores_case_and_spaces(monkeypatch):
    monkeypatch.setenv(CHANNELS_SWITCH_KEY, "EMAIL, WeCom")
    assert EmailAdapter().switched_on is True
    assert WecomAdapter().switched_on is True
    assert DingtalkAdapter().switched_on is False
    assert FeishuAdapter().switched_on is False


def test_empty_unified_switch_turns_every_channel_off(monkeypatch):
    monkeypatch.setenv(CHANNELS_SWITCH_KEY, "")
    adapters = (EmailAdapter, WecomAdapter, DingtalkAdapter, FeishuAdapter, SmsAdapter)
    assert [adapter().switched_on for adapter in adapters] == [False] * len(CHANNELS)


def test_blank_unified_switch_value_in_config_turns_every_channel_off():
    config = FusionConfig({CHANNELS_SWITCH_KEY: "  "})
    assert all(
        adapter(config).switched_on is False
        for adapter in (EmailAdapter, WecomAdapter, DingtalkAdapter, FeishuAdapter, SmsAdapter)
    )


def test_per_channel_switch_still_works_when_not_listed(monkeypatch):
    monkeypatch.setenv(CHANNELS_SWITCH_KEY, "email")
    config = FusionConfig({"FUSION_NOTIFY_DINGTALK_ENABLED": "true"})
    assert DingtalkAdapter(config).switched_on is True
    assert FeishuAdapter(config).switched_on is False


def test_unified_switch_from_config_object_is_honored():
    config = FusionConfig({CHANNELS_SWITCH_KEY: "wecom"})
    assert WecomAdapter(config).switched_on is True
    assert EmailAdapter(config).switched_on is False


def test_missing_recipients_keeps_email_disabled(monkeypatch):
    monkeypatch.setenv(CHANNELS_SWITCH_KEY, "email")
    adapter = EmailAdapter()
    assert adapter.switched_on is True
    assert adapter.enabled is False


def test_configured_recipients_and_switch_enable_email(monkeypatch):
    """开关开 + 发信主机配了 + 有订阅用户 → 这一格才是「真能发」。

    收件人不从环境变量取（那条路已删）：这里把订阅用户来源打桩成一个人，
    验的是「三个条件齐了就启用」这条判定本身，不是订阅查询的实现。
    """
    monkeypatch.setenv(CHANNELS_SWITCH_KEY, "email")
    # SMTP 六项只认配置中心：这里把读取入口钉成「发信主机已配」。
    monkeypatch.setattr(
        "fusion.adapters.notify_router._smtp",
        lambda name, default="": "smtp.example.com" if name == "host" else str(default),
    )
    monkeypatch.setattr(
        "admin.billing_store.active_subscriber_emails", lambda engine=None: ["investor@example.com"]
    )
    adapter = EmailAdapter(FusionConfig())
    assert adapter.switched_on is True
    assert adapter.enabled is True
