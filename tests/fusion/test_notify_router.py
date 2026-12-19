"""W5 通知通道验收：四通道收敛、默认全关、逐通道隔离、凭据不外泄。

全部用例打桩，不发任何真实网络请求。
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from fusion.adapters.notify_router import (
    CHANNELS,
    CHANNELS_SWITCH_KEY,
    DingtalkAdapter,
    EmailAdapter,
    FeishuAdapter,
    NotificationRouter,
    SmsAdapter,
    WecomAdapter,
    operator_recipients,
)
from fusion.config import FusionConfig, runtime

NOTIFY_SOURCE = Path(__file__).resolve().parents[2] / "fusion/adapters/notify_router.py"


def _smtp_ready(monkeypatch, **values) -> None:
    """把 SMTP 六项钉成配置中心给出的值：环境变量已不是来源，这里直接替换读取入口。"""

    def fake(name, default=""):
        return str(values.get(name, default))

    monkeypatch.setattr("fusion.adapters.notify_router._smtp", fake)


@pytest.fixture(autouse=True)
def empty_runtime_cache():
    """每条用例从「运行期取值缓存是空的」出发。

    SMTP 六项走配置中心那条取值链（三层回落 + 进程内 TTL 缓存），缓存是进程级的：
    上一条用例读到的空值若留着，下一条就看不到自己刚写进覆盖层的值。
    """
    runtime.invalidate_cache()
    yield
    runtime.invalidate_cache()


class _Recorder:
    """记录调用次数的假 Webhook 传输层。"""

    def __init__(self, payload=None):
        self.calls = []
        self._payload = payload if payload is not None else {"errcode": 0, "code": 0}

    def __call__(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})

        class _Resp:
            content = b"{}"

            def __init__(self, payload):
                self._payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self._payload

        return _Resp(self._payload)


# ---------------------------------------------------------------------------
# 一、通道收敛：恰好五个（四路通知 + 运营专用短信），无多余通道
# ---------------------------------------------------------------------------

def test_channels_are_exactly_five():
    assert CHANNELS == ("email", "wecom", "dingtalk", "feishu", "sms")
    assert set(NotificationRouter.adapters) == set(CHANNELS)


def test_router_rejects_unknown_channel():
    with pytest.raises(ValueError):
        NotificationRouter(FusionConfig(), adapters={"email": EmailAdapter, "inbox": EmailAdapter})


def test_source_has_no_inapp_channel_kind():
    """通道清单只由 ``CHANNELS`` 一处声明：源码里不再混入「站内通知」这一路。"""
    source = NOTIFY_SOURCE.read_text(encoding="utf-8")
    assert source.count("站内通知") == 0


# ---------------------------------------------------------------------------
# 二、默认全关：不发任何请求
# ---------------------------------------------------------------------------

def test_default_router_has_all_channels_off():
    router = NotificationRouter.default()
    assert set(router.channels) == set(CHANNELS)
    assert all(not enabled for enabled in router.channels.values())
    assert router.enabled_channels == []


def test_default_router_send_does_nothing(monkeypatch):
    def _blocked(*args, **kwargs):
        raise AssertionError("默认关闭时不允许发出网络请求")

    monkeypatch.setattr("requests.post", _blocked)
    router = NotificationRouter.default()
    assert router.send("标题", "内容") == {}
    assert router.send_notification("标题", "内容") is False


def test_adapter_without_credentials_stays_off_even_if_switch_on():
    config = FusionConfig(
        {
            "FUSION_NOTIFY_DINGTALK_ENABLED": "true",
            "FUSION_NOTIFY_FEISHU_ENABLED": "true",
            "FUSION_NOTIFY_WECOM_ENABLED": "true",
            "FUSION_NOTIFY_EMAIL_ENABLED": "true",
        }
    )
    router = NotificationRouter(config)
    assert router.enabled_channels == []
    assert router.send("标题", "内容") == {}


# ---------------------------------------------------------------------------
# 三、逐通道隔离：一个通道失败不影响其它通道
# ---------------------------------------------------------------------------

class _OkAdapter(DingtalkAdapter):
    name = "dingtalk"
    enable_key = "FUSION_NOTIFY_DINGTALK_ENABLED"

    def configured(self):
        return True

    def _deliver(self, title, content, recipient=None):
        return True


class _BoomAdapter(FeishuAdapter):
    name = "feishu"
    enable_key = "FUSION_NOTIFY_FEISHU_ENABLED"

    def configured(self):
        return True

    def _deliver(self, title, content, recipient=None):
        raise RuntimeError("upstream down")


def test_send_isolates_channel_failures():
    config = FusionConfig(
        {"FUSION_NOTIFY_DINGTALK_ENABLED": "true", "FUSION_NOTIFY_FEISHU_ENABLED": "true"}
    )
    router = NotificationRouter(
        config, adapters={"dingtalk": _OkAdapter, "feishu": _BoomAdapter}
    )
    results = router.send("标题", "内容")
    assert results == {"dingtalk": True, "feishu": False}
    assert router.send_notification("标题", "内容") is True


def test_send_unknown_channel_returns_false():
    router = NotificationRouter(FusionConfig())
    assert router.send("标题", "内容", channels=["inbox"]) == {"inbox": False}


# ---------------------------------------------------------------------------
# 四、各通道报文口径（打桩）
# ---------------------------------------------------------------------------

def test_dingtalk_sends_markdown_with_keyword(monkeypatch):
    recorder = _Recorder({"errcode": 0})
    monkeypatch.setattr("requests.post", recorder)
    config = FusionConfig(
        {
            "FUSION_NOTIFY_DINGTALK_ENABLED": "true",
            "FUSION_DINGTALK_WEBHOOK": "https://oapi.dingtalk.com/robot/send?access_token=stub",
            "FUSION_DINGTALK_KEYWORD": "投研通知",
        }
    )
    assert DingtalkAdapter(config).send("触发告警", "现价突破 12.30") is True
    payload = recorder.calls[0]["json"]
    assert payload["msgtype"] == "markdown"
    assert "投研通知" in payload["markdown"]["text"]
    assert "触发告警" in payload["markdown"]["text"]


def test_dingtalk_failure_errcode_returns_false(monkeypatch):
    monkeypatch.setattr("requests.post", _Recorder({"errcode": 310000, "errmsg": "keyword"}))
    config = FusionConfig(
        {
            "FUSION_NOTIFY_DINGTALK_ENABLED": "true",
            "FUSION_DINGTALK_WEBHOOK": "https://oapi.dingtalk.com/robot/send?access_token=stub",
        }
    )
    assert DingtalkAdapter(config).send("标题", "内容") is False


def test_feishu_sends_interactive_card(monkeypatch):
    recorder = _Recorder({"code": 0})
    monkeypatch.setattr("requests.post", recorder)
    config = FusionConfig(
        {
            "FUSION_NOTIFY_FEISHU_ENABLED": "true",
            "FUSION_FEISHU_WEBHOOK": "https://open.feishu.cn/open-apis/bot/v2/hook/stub",
        }
    )
    assert FeishuAdapter(config).send("触发告警", "现价突破 12.30") is True
    payload = recorder.calls[0]["json"]
    assert payload["msg_type"] == "interactive"
    assert payload["card"]["header"]["template"] == "blue"
    assert payload["card"]["header"]["title"]["content"] == "触发告警"


def test_feishu_non_zero_code_returns_false(monkeypatch):
    monkeypatch.setattr("requests.post", _Recorder({"code": 19001}))
    config = FusionConfig(
        {
            "FUSION_NOTIFY_FEISHU_ENABLED": "true",
            "FUSION_FEISHU_WEBHOOK": "https://open.feishu.cn/open-apis/bot/v2/hook/stub",
        }
    )
    assert FeishuAdapter(config).send("标题", "内容") is False


def test_wecom_delegates_to_base_service(monkeypatch):
    captured = {}

    def fake_send(content, webhook_url):
        captured["content"] = content
        captured["webhook"] = webhook_url
        return True

    import api.services.wecom_notification_service as wecom_service

    monkeypatch.setattr(wecom_service, "send_message", fake_send)
    config = FusionConfig(
        {
            "FUSION_NOTIFY_WECOM_ENABLED": "true",
            "FUSION_NOTIFY_WECOM_WEBHOOK": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=stub",
        }
    )
    assert WecomAdapter(config).send("标题", "内容") is True
    assert "标题" in captured["content"] and "内容" in captured["content"]


def test_email_skips_without_smtp_config(monkeypatch):
    config = FusionConfig(
        {"FUSION_NOTIFY_EMAIL_ENABLED": "true", "FUSION_NOTIFY_EMAIL_TO": "investor@example.com"}
    )
    monkeypatch.delenv("MAIL_HOST", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("MAIL_SERVER", raising=False)
    assert EmailAdapter(config).send("标题", "内容") is False


def test_email_ports_465_use_smtp_ssl(monkeypatch):
    sent = {}

    class _FakeSMTP:
        def __init__(self, host, port, timeout=None):
            sent["host"] = host
            sent["port"] = port
            sent["timeout"] = timeout

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def starttls(self):
            sent["starttls"] = True

        def login(self, user, password):
            sent["login"] = user

        def send_message(self, message):
            sent["subject"] = message["Subject"]

    _smtp_ready(
        monkeypatch, host="smtp.example.com", port="465", user="bot@example.com", password="stub-secret"
    )
    # 收件人从订阅用户现取：这里打桩一个人，本次投递才有人可发
    monkeypatch.setattr(
        "admin.billing_store.active_subscriber_emails", lambda engine=None: ["investor@example.com"]
    )
    monkeypatch.setattr("smtplib.SMTP_SSL", _FakeSMTP)

    config = FusionConfig({"FUSION_NOTIFY_EMAIL_ENABLED": "true"})
    assert EmailAdapter(config).send("标题", "内容") is True
    assert sent["port"] == 465
    assert sent["subject"] == "标题"
    assert "starttls" not in sent


# ---------------------------------------------------------------------------
# 五、状态输出脱敏
# ---------------------------------------------------------------------------

def test_status_never_leaks_webhook(monkeypatch):
    config = FusionConfig(
        {
            "FUSION_NOTIFY_DINGTALK_ENABLED": "true",
            "FUSION_DINGTALK_WEBHOOK": "https://oapi.dingtalk.com/robot/send?access_token=secret-value",
        }
    )
    status = NotificationRouter(config).status()
    assert "secret-value" not in str(status)
    assert status["channels"]["dingtalk"]["configured"] is True


# ---------------------------------------------------------------------------
# 六、收件人维度：一次投递可以指定收件人（监控告警私发给触发者本人）
# ---------------------------------------------------------------------------

class _CapturingSMTP:
    """记录 ``To`` 头的假 SMTP：只看实参，不发信。"""

    def __init__(self, host, port, timeout=None):
        self.host = host
        self.port = port

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def starttls(self):
        return None

    def login(self, user, password):
        return None

    def send_message(self, message):
        _CapturingSMTP.sent.append(message["To"])

    sent: list = []


def _email_ready(monkeypatch) -> FusionConfig:
    """把 SMTP 六项与默认收件人都备齐，只留「收件人是谁」这一个变量。

    收件人 = 订阅有效期内的全部用户，运行期从库里现取，因此这里把订阅用户来源打桩成
    一个人（真库联表那条路由 ``test_runtime_config.py`` 的集成用例覆盖）；SMTP 六项仍走
    配置中心别名组 → 运行期四层回落，所以这里用环境变量备齐它。构造出来的
    ``FusionConfig`` 只带开关。
    """
    _smtp_ready(monkeypatch, host="smtp.example.com", port="587")
    monkeypatch.setattr(
        "admin.billing_store.active_subscriber_emails", lambda engine=None: ["ops@example.com"]
    )
    monkeypatch.setattr("smtplib.SMTP", _CapturingSMTP)
    _CapturingSMTP.sent = []
    return FusionConfig({"FUSION_NOTIFY_EMAIL_ENABLED": "true"})


def test_email_recipient_override_replaces_default_list(monkeypatch):
    """收件人覆盖：``To`` 头必须是传进来的那个人，不是运营端全局收件箱。"""
    config = _email_ready(monkeypatch)
    assert EmailAdapter(config).send("标题", "内容", recipient="trader@example.com") is True
    assert _CapturingSMTP.sent == ["trader@example.com"]


def test_email_without_recipient_keeps_default_list(monkeypatch):
    """不给收件人时行为不变：仍发给配置里的默认列表（覆盖是「这一次」的）。"""
    config = _email_ready(monkeypatch)
    assert EmailAdapter(config).send("标题", "内容") is True
    assert _CapturingSMTP.sent == ["ops@example.com"]


def test_email_recipient_supports_multiple_addresses(monkeypatch):
    """覆盖值不是单值语法糖：逗号分隔照旧展开成多个收件人。"""
    config = _email_ready(monkeypatch)
    assert EmailAdapter(config).send("标题", "内容", recipient="a@x.com, b@y.com") is True
    assert _CapturingSMTP.sent == ["a@x.com, b@y.com"]


def test_email_recipient_strips_crlf_before_splitting(monkeypatch):
    """覆盖值里的回车换行先整段剥掉：夹进来的 ``Bcc`` 段不成立，实发只剩合法地址。

    未剥换行的写法会在 ``To`` 头里夹出第二个收件头（注入）；这里既断言实发收件人集合，
    也断言实发串里不含换行、不含被注入的那个地址。
    """
    config = _email_ready(monkeypatch)
    injected = "trader@example.com\r\nBcc: evil@example.com, backup@example.com"
    assert EmailAdapter(config).send("标题", "内容", recipient=injected) is True
    assert _CapturingSMTP.sent == ["backup@example.com"]
    assert "\r" not in _CapturingSMTP.sent[0] and "\n" not in _CapturingSMTP.sent[0]
    assert "evil" not in _CapturingSMTP.sent[0]


@pytest.mark.parametrize("line_break", ["\r\n", "\r", "\n"])
def test_email_recipient_strips_each_line_break_form(monkeypatch, line_break):
    """三种换行各自的剥法都验：剥完的地址串里不许再带换行，也不许回落到默认列表。

    只看「没发出去」不够判别（``EmailMessage`` 自己也会拒绝带换行的头）；
    这里直接读解析结果，剥不干净就一定读得到换行。
    """
    config = _email_ready(monkeypatch)
    adapter = EmailAdapter(config)
    merged = f"trader@example.com{line_break}backup@example.com"
    resolved = adapter._recipients_for(merged)
    assert all("\r" not in item and "\n" not in item for item in resolved)
    assert adapter.send("标题", "内容", recipient=merged) is False
    assert _CapturingSMTP.sent == []


def test_email_recipient_keeps_only_well_formed_addresses(monkeypatch):
    """每个地址过最小形态校验：只留恰好一个 ``@``、两侧非空、无空白无控制字符的那些。"""
    config = _email_ready(monkeypatch)
    recipient = (
        "trader@example.com; broken, a@, @b.com, a@@b.com, a b@c.com, x@y@z.com, backup@example.com"
    )
    assert EmailAdapter(config).send("标题", "内容", recipient=recipient) is True
    assert _CapturingSMTP.sent == ["trader@example.com, backup@example.com"]


def test_email_recipient_all_invalid_sends_nothing_and_never_falls_back(monkeypatch):
    """覆盖里一个合法地址都不剩 → 这一次不发信，且**不回落到运营端默认收件人**。"""
    config = _email_ready(monkeypatch)
    assert EmailAdapter(config).send("标题", "内容", recipient="broken, a@, @b.com") is False
    assert _CapturingSMTP.sent == []


def test_router_passes_recipient_down_to_the_channel(monkeypatch):
    """路由层把收件人传下去：走 ``send(..., recipient=...)`` 与直连适配器结果一致。"""
    config = _email_ready(monkeypatch)
    router = NotificationRouter(config)
    assert router.send("标题", "内容", channels=["email"], recipient="trader@example.com") == {
        "email": True
    }
    assert _CapturingSMTP.sent == ["trader@example.com"]


# ---------------------------------------------------------------------------
# 七、语义拆列：运营开关与凭据齐备是两个独立语义
# ---------------------------------------------------------------------------

@pytest.fixture
def clean_notify_env(monkeypatch):
    """统一通道开关与收件人一律从「未被外部设定」出发：宿主环境不许染指这几条用例的判定。

    收件人已不由配置项 / 环境变量供给（收件人 = 订阅有效期内的用户，运行期现取），
    所以这里只剩统一开关一项要清；收件人为空这一态由用例各自打桩订阅来源造出来。
    """
    monkeypatch.delenv(CHANNELS_SWITCH_KEY, raising=False)
    monkeypatch.delenv("FUSION_NOTIFY_EMAIL_TO", raising=False)
    monkeypatch.delenv("MAIL_TO", raising=False)
    yield


def test_channel_states_keeps_switched_on_and_configured_apart(clean_notify_env):
    """``switched_on=true, configured=false`` 必须真的出现：运营开了、凭据没配。"""
    switched_but_bare = FusionConfig(
        {
            "FUSION_NOTIFY_CHANNELS": "email,wecom",
            "FUSION_NOTIFY_EMAIL_ENABLED": "true",
            "FUSION_NOTIFY_WECOM_ENABLED": "true",
            "FUSION_NOTIFY_WECOM_WEBHOOK": "",
        }
    )
    states = NotificationRouter(switched_but_bare).channel_states()
    assert set(states) == set(CHANNELS)
    for name, state in states.items():
        assert set(state) == {"switched_on", "configured", "enabled"}
        assert state["enabled"] is (state["switched_on"] and state["configured"])
    assert states["email"] == {"switched_on": True, "configured": False, "enabled": False}
    assert states["wecom"] == {"switched_on": True, "configured": False, "enabled": False}
    # 没进统一列表、逐通道开关也没开的两个通道：运营层就是关
    assert states["dingtalk"]["switched_on"] is False
    assert states["feishu"]["switched_on"] is False


def test_channel_states_reports_fully_configured_channel_as_enabled(monkeypatch):
    """对照组：开关开 + 凭据齐 → 三列同时为真（拆列没有把「真能发」这条读坏）。"""
    config = _email_ready(monkeypatch)
    state = NotificationRouter(config).channel_states()["email"]
    assert state == {"switched_on": True, "configured": True, "enabled": True}


def test_status_carries_the_same_three_columns():
    """``status()`` 是 ``channel_states()`` 的包装：两份读法不许各写一套。"""
    router = NotificationRouter.default()
    status = router.status()
    assert status["channels"] == router.channel_states()
    assert status["enabled"] == router.enabled_channels


# ---------------------------------------------------------------------------
# 八、健康检查聚合（W1 数据源自检 + W5 通道状态，均不回显凭据）
# ---------------------------------------------------------------------------

def test_fusion_health_aggregates_notify_and_data_sources(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.fusion.router import router
    from tradingagents.dataflows.providers.registry import set_credential_reader

    set_credential_reader(None)
    for key in ("FUSION_TDX_ENDPOINT", "FUSION_TUSHARE_TOKEN", "FUSION_WENCAI_COOKIE"):
        monkeypatch.delenv(key, raising=False)

    app = FastAPI()
    app.include_router(router)
    body = TestClient(app).get("/v1/fusion/health").json()

    assert set(body["data_sources"]) == {"tdx", "tushare", "wencai"}
    assert all(item["healthy"] is False for item in body["data_sources"].values())
    assert all(item["configured"] is False for item in body["data_sources"].values())
    assert set(body["notify"]["channels"]) == set(CHANNELS)
    assert body["notify"]["enabled"] == []
    assert "access_token" not in str(body)


def test_fusion_health_carries_the_three_notify_columns(clean_notify_env, monkeypatch):
    """用户端读的就是这个字段：``/v1/fusion/health`` 的 ``notify.channels`` 必须逐通道给三列。

    设置页按 ``switched_on`` 决定某一路要不要渲染地址输入框、按 ``configured`` 决定要不要标
    「待配置」，所以这三列是**端到端契约**而不是内部读数：把两列压成一个布尔，
    「运营没开放」与「开放了但凭据没配」在界面上就再也分不开。

    这里换掉 ``from_env()`` 读的那份配置（运营层开关与凭据都从它来），让
    「运营开了 dingtalk、凭据没配」这一态真的出现，再看端点原样不原样转发。
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import fusion.config as fusion_config
    from api.fusion.router import router

    switched_but_bare = fusion_config.FusionConfig(
        {
            "FUSION_NOTIFY_CHANNELS": "dingtalk",
            "FUSION_NOTIFY_DINGTALK_ENABLED": "true",
            "FUSION_DINGTALK_WEBHOOK": "",
        }
    )
    monkeypatch.setattr(fusion_config, "get_config", lambda *args, **kwargs: switched_but_bare)

    app = FastAPI()
    app.include_router(router)
    body = TestClient(app).get("/v1/fusion/health").json()

    channels = body["notify"]["channels"]
    assert set(channels) == set(CHANNELS)
    for name, state in channels.items():
        assert set(state) == {"switched_on", "configured", "enabled"}, name
        assert state["enabled"] is (state["switched_on"] and state["configured"])
    # 运营开了、凭据没配：这一格既不是「没开」也不是「能发」，三列各自说话
    assert channels["dingtalk"] == {"switched_on": True, "configured": False, "enabled": False}
    # 没开放的两个通道：switched_on 就是假，哪怕凭据那一列没有意义
    assert channels["email"]["switched_on"] is False
    assert channels["feishu"]["switched_on"] is False
    assert body["notify"]["enabled"] == []


# ---------------------------------------------------------------------------
# 九、收件人跟着订阅走：运营端不再维护邮箱串，收件人 = 订阅有效期内的全部用户
# ---------------------------------------------------------------------------

def test_recipients_come_from_active_subscribers(monkeypatch):
    """收件人 = 订阅有效期内的用户；实发 ``To`` 头就是这一份。

    修前这条必红：旧写法读配置项 / 环境变量里那张手填的邮箱串，与「谁在订阅」无关 ——
    手填的串既能写错、也不随订阅到期收敛，还没法追到账号。
    """
    _smtp_ready(monkeypatch, host="smtp.example.com")
    monkeypatch.setattr(
        "admin.billing_store.active_subscriber_emails", lambda engine=None: ["subscriber@example.com"]
    )
    monkeypatch.setattr("smtplib.SMTP", _CapturingSMTP)
    _CapturingSMTP.sent = []

    adapter = EmailAdapter(FusionConfig({"FUSION_NOTIFY_EMAIL_ENABLED": "true"}))
    assert adapter.recipients() == ["subscriber@example.com"]
    assert adapter.send("标题", "内容") is True
    assert _CapturingSMTP.sent == ["subscriber@example.com"]


def test_no_active_subscriber_sends_nothing_and_environment_cannot_inject_one(monkeypatch):
    """没有订阅有效期内的用户 → 收件人为空、``send`` 跳过；环境变量也塞不进收件人。

    “空列表、不发信”与修前一致；“环境变量进不来”是本次新定的口径：收件人已没有人工写入
    面，所以旧部署写在环境里的 ``FUSION_NOTIFY_EMAIL_TO`` / ``MAIL_TO`` 不再生效。
    """
    monkeypatch.setenv("FUSION_NOTIFY_EMAIL_TO", "env@example.com")
    monkeypatch.setenv("MAIL_TO", "env@example.com")
    monkeypatch.setenv("MAIL_HOST", "smtp.example.com")
    monkeypatch.setattr("admin.billing_store.active_subscriber_emails", lambda engine=None: [])
    monkeypatch.setattr("smtplib.SMTP", _CapturingSMTP)
    _CapturingSMTP.sent = []
    config = FusionConfig({"FUSION_NOTIFY_EMAIL_ENABLED": "true"})

    assert EmailAdapter(config).recipients() == []
    assert EmailAdapter(config).send("标题", "内容") is False
    assert _CapturingSMTP.sent == []


# ---------------------------------------------------------------------------
# 十、短信通道与运营告警三档（收件人分层，禁止发用户）
# ---------------------------------------------------------------------------

def _sms_settings(monkeypatch, **values) -> None:
    """把短信配置读取钉成给定字典；未给的键按空串（不碰真配置中心）。"""
    def fake(name, *, secret=False, default=""):
        return str(values.get(name, default))

    monkeypatch.setattr("fusion.adapters.notify_router._sms_setting", fake)
    monkeypatch.setattr(
        "fusion.adapters.notify_router._sms_extra",
        lambda name: str(values.get(name, "")),
    )


def _operator_contacts(monkeypatch, emails=("ops@example.com",), phones=("13800000000",)) -> None:
    """把运营账号收件人钉成一组固定值（不碰真库）。"""
    monkeypatch.setattr(
        "fusion.adapters.notify_router.operator_recipients",
        lambda engine=None: {"emails": list(emails), "phones": list(phones)},
    )


def _aliyun_ready(monkeypatch, provider="阿里云", **extra) -> None:
    values = {
        "SMS_PROVIDER": provider,
        "SMS_ACCESS_KEY_ID": "stub-access-id",
        "SMS_ACCESS_KEY_SECRET": "stub-access-secret",
        "SMS_SIGN_NAME": "投研通知",
        "SMS_TEMPLATE_ALERT": "SMS_100001",
        **extra,
    }
    _sms_settings(monkeypatch, **values)


def test_operator_recipients_read_enabled_operators_and_supers(monkeypatch):
    """运营收件人只从运营账号表现取：启用状态的运营人员 + 超管，邮箱与手机号各归一。"""
    captured = {}

    def fake_fetch_all(sql, params=None, engine=None):
        captured["sql"] = sql
        captured["params"] = params
        return [
            {"email": "ops@example.com", "phone": "138-0000-0000"},
            {"email": "super@example.com", "phone": "+86 139 0000 0000"},
            {"email": "ops@example.com", "phone": "13800000000"},
            {"email": "not-an-email", "phone": "123"},
        ]

    monkeypatch.setattr("fusion.db.fetch_all", fake_fetch_all)
    monkeypatch.setattr(
        "admin.billing_store.active_subscriber_emails",
        lambda engine=None: (_ for _ in ()).throw(AssertionError("运营收件人不得读订阅用户")),
    )

    result = operator_recipients()

    assert result["emails"] == ["ops@example.com", "super@example.com"]
    assert result["phones"] == ["13800000000", "+8613900000000"]
    assert "active_subscriber_emails" not in captured["sql"]
    assert "role" in captured["sql"] and "is_active = 1" in captured["sql"]
    assert captured["params"] == {"role_operator": "operator", "role_super": "super_admin"}


def test_sms_adapter_aliyun_signs_and_sends(monkeypatch):
    """阿里云：HMAC-SHA1 签名参数齐备，收件人取运营账号手机号，模板取告警模板。"""
    _aliyun_ready(monkeypatch)
    _operator_contacts(monkeypatch)
    recorder = _Recorder({"Code": "OK"})
    monkeypatch.setattr("requests.get", recorder)

    adapter = SmsAdapter(FusionConfig({"FUSION_NOTIFY_SMS_ENABLED": "true"}))
    assert adapter.send("触发告警", "现价突破 12.30") is True

    call = recorder.calls[0]
    assert call["url"].startswith("https://dysmsapi.aliyuncs.com/?")
    params = {key: value[0] for key, value in parse_qs(urlparse(call["url"]).query).items()}
    assert params["PhoneNumbers"] == "13800000000"
    assert params["TemplateCode"] == "SMS_100001"
    assert params["SignName"] == "投研通知"
    assert params["AccessKeyId"] == "stub-access-id"
    assert params["Signature"]
    assert "现价突破" in params["TemplateParam"]
    assert "stub-access-secret" not in str(params)


def test_sms_adapter_huawei_signs_and_sends(monkeypatch):
    """华为云：WSSE UsernameToken 签名，收件人与告警模板进批量表单。"""
    _aliyun_ready(monkeypatch, provider="华为云")
    _operator_contacts(monkeypatch, phones=("+8613900000000",))
    recorder = _Recorder({"code": "000000"})
    monkeypatch.setattr("requests.post", recorder)

    adapter = SmsAdapter(FusionConfig({"FUSION_NOTIFY_SMS_ENABLED": "true"}))
    assert adapter.send("触发告警", "现价突破 12.30") is True

    call = recorder.calls[0]
    assert call["url"] == "https://smsapi.cn-north-4.myhuaweicloud.com/sms/batchSendSms/v1"
    wsse = call["headers"]["X-WSSE"]
    assert 'Username="stub-access-id"' in wsse and "PasswordDigest=" in wsse
    assert call["data"]["to"] == "+8613900000000"
    assert call["data"]["template_id"] == "SMS_100001"
    assert "现价突破" in call["data"]["template_params"]


def test_sms_adapter_tencent_signs_when_app_id_present(monkeypatch):
    """腾讯云：TC3-HMAC-SHA256 签名；AppId 存在时按官方报文发 SendSms。"""
    _aliyun_ready(monkeypatch, provider="腾讯云", SMS_SDK_APP_ID="1400000000")
    _operator_contacts(monkeypatch, phones=("+8613900000000",))
    recorder = _Recorder({"Response": {"SendStatusSet": [{"Code": "Ok"}]}})
    monkeypatch.setattr("requests.post", recorder)

    adapter = SmsAdapter(FusionConfig({"FUSION_NOTIFY_SMS_ENABLED": "true"}))
    assert adapter.send("触发告警", "现价突破 12.30") is True

    call = recorder.calls[0]
    assert call["url"] == "https://sms.tencentcloudapi.com/"
    assert call["headers"]["Authorization"].startswith(
        "TC3-HMAC-SHA256 Credential=stub-access-id/"
    )
    assert call["headers"]["X-TC-Action"] == "SendSms"
    payload = json.loads(call["data"].decode("utf-8"))
    assert payload["PhoneNumberSet"] == ["+8613900000000"]
    assert payload["SmsSdkAppId"] == "1400000000"
    assert payload["TemplateId"] == "SMS_100001"
    assert payload["TemplateParamSet"] == ["触发告警：现价突破 12.30"]


def test_sms_adapter_unconfigured_provider_sends_nothing(monkeypatch):
    """``SMS_PROVIDER=不启用``：未配置，不发任何请求，也不抛异常。"""
    _sms_settings(monkeypatch, SMS_PROVIDER="不启用")
    monkeypatch.setattr(
        "requests.get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("未配置不许发请求"))
    )
    adapter = SmsAdapter(FusionConfig({"FUSION_NOTIFY_SMS_ENABLED": "true"}))
    assert adapter.configured() is False
    assert adapter.send("标题", "内容") is False


def test_sms_adapter_missing_secret_stays_off(monkeypatch):
    """服务商选了但密钥没配：``configured`` 为假，不发请求。"""
    _sms_settings(
        monkeypatch,
        SMS_PROVIDER="阿里云",
        SMS_SIGN_NAME="投研通知",
        SMS_TEMPLATE_ALERT="SMS_100001",
    )
    monkeypatch.setattr(
        "requests.get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("缺凭据不许发请求"))
    )
    adapter = SmsAdapter(FusionConfig({"FUSION_NOTIFY_SMS_ENABLED": "true"}))
    assert adapter.configured() is False
    assert adapter.send("标题", "内容") is False


def test_sms_adapter_failure_returns_false_without_raising(monkeypatch):
    """服务商调用抛异常时由基类归一成 ``False``，不打断调用方。"""
    _aliyun_ready(monkeypatch)
    _operator_contacts(monkeypatch)
    monkeypatch.setattr(
        "requests.get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("upstream down"))
    )
    adapter = SmsAdapter(FusionConfig({"FUSION_NOTIFY_SMS_ENABLED": "true"}))
    assert adapter.send("标题", "内容") is False


def test_operator_alert_uses_sms_when_no_immediate_channel_enabled(monkeypatch):
    """① 没有已启用的即时通道 → ② 走短信；返回结构写清最终通道与每一路读数。"""
    _aliyun_ready(monkeypatch)
    _operator_contacts(monkeypatch)
    monkeypatch.setattr("requests.get", _Recorder({"Code": "OK"}))
    config = FusionConfig({"FUSION_NOTIFY_SMS_ENABLED": "true"})

    result = NotificationRouter(config).send_operator_alert("运营告警", "连接池已满")

    assert result["ok"] is True
    assert result["channel"] == "sms"
    assert [item["tier"] for item in result["attempts"]] == [2]
    assert result["attempts"][0]["reason"] == ""


def test_operator_alert_prefers_enabled_wecom_over_sms(monkeypatch):
    """① 已启用的企业微信先发；成功即收口，不再碰短信。"""
    _aliyun_ready(monkeypatch)
    _operator_contacts(monkeypatch)
    blocked = lambda *a, **k: (_ for _ in ()).throw(AssertionError("第一档成功后不许再发短信"))
    monkeypatch.setattr("requests.get", blocked)
    monkeypatch.setattr("requests.post", _Recorder({"errcode": 0}))
    config = FusionConfig(
        {
            "FUSION_NOTIFY_WECOM_ENABLED": "true",
            "FUSION_NOTIFY_WECOM_WEBHOOK": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=stub",
            "FUSION_NOTIFY_SMS_ENABLED": "true",
        }
    )

    result = NotificationRouter(config).send_operator_alert("运营告警", "服务存活异常")

    assert result["ok"] is True
    assert result["channel"] == "wecom"
    assert [(item["tier"], item["channel"]) for item in result["attempts"]] == [(1, "wecom")]


def test_operator_alert_falls_back_to_email_after_sms_failure(monkeypatch):
    """② 短信失败 → ③ 邮件兜底；收件人只取运营账号邮箱，绝不回落到订阅用户。"""
    _aliyun_ready(monkeypatch)
    _operator_contacts(monkeypatch, emails=("ops@example.com",), phones=("13800000000",))
    monkeypatch.setattr(
        "requests.get", _Recorder({"Code": "isv.BUSINESS_LIMIT_CONTROL", "Message": "limit"})
    )
    _smtp_ready(monkeypatch, host="smtp.example.com")
    monkeypatch.setattr("smtplib.SMTP", _CapturingSMTP)
    _CapturingSMTP.sent = []
    monkeypatch.setattr(
        "admin.billing_store.active_subscriber_emails",
        lambda engine=None: (_ for _ in ()).throw(AssertionError("运营告警不得读订阅用户")),
    )
    config = FusionConfig(
        {"FUSION_NOTIFY_SMS_ENABLED": "true", "FUSION_NOTIFY_EMAIL_ENABLED": "true"}
    )

    result = NotificationRouter(config).send_operator_alert("运营告警", "提现待审批")

    assert result["ok"] is True
    assert result["channel"] == "email"
    assert [(item["tier"], item["channel"], item["ok"]) for item in result["attempts"]] == [
        (2, "sms", False),
        (3, "email", True),
    ]
    assert _CapturingSMTP.sent == ["ops@example.com"]


def test_operator_alert_reports_every_failed_tier(monkeypatch):
    """三档全不可用：``ok=False``，每一路的失败原因都留在 ``attempts`` 里。"""
    _aliyun_ready(monkeypatch)
    _operator_contacts(monkeypatch)
    monkeypatch.setattr(
        "requests.get", _Recorder({"Code": "isv.BUSINESS_LIMIT_CONTROL", "Message": "limit"})
    )
    config = FusionConfig({"FUSION_NOTIFY_SMS_ENABLED": "true"})

    result = NotificationRouter(config).send_operator_alert("运营告警", "系统异常")

    assert result["ok"] is False
    assert result["channel"] is None
    assert [(item["tier"], item["channel"], item["ok"]) for item in result["attempts"]] == [
        (2, "sms", False),
        (3, "email", False),
    ]
    assert all(item["reason"] for item in result["attempts"])


def test_user_audience_never_selects_sms(monkeypatch):
    """默认收件口径是用户级：短信是运营专用，显式点名也不发。"""
    _aliyun_ready(monkeypatch)
    _operator_contacts(monkeypatch)
    monkeypatch.setattr(
        "requests.get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("用户级不许发短信"))
    )
    router = NotificationRouter(FusionConfig({"FUSION_NOTIFY_SMS_ENABLED": "true"}))

    assert router.send("标题", "内容") == {}
    assert router.send("标题", "内容", channels=["sms"]) == {}


def test_operator_audience_uses_operator_contacts(monkeypatch):
    """显式运营口径才选短信，且收件人是运营账号手机号。"""
    _aliyun_ready(monkeypatch)
    _operator_contacts(monkeypatch, phones=("13900000000",))
    recorder = _Recorder({"Code": "OK"})
    monkeypatch.setattr("requests.get", recorder)
    router = NotificationRouter(FusionConfig({"FUSION_NOTIFY_SMS_ENABLED": "true"}))

    assert router.send("标题", "内容", audience="operator") == {"sms": True}
    params = {
        key: value[0]
        for key, value in parse_qs(urlparse(recorder.calls[0]["url"]).query).items()
    }
    assert params["PhoneNumbers"] == "13900000000"


def test_router_rejects_unknown_audience():
    with pytest.raises(ValueError):
        NotificationRouter(FusionConfig()).send("标题", "内容", audience="everyone")
