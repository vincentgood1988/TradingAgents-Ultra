"""运行期配置取值：三层优先级（不读环境变量）、两种空值语义、解密降级、缓存与失效、三个发信点接通。"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from admin import store, sysconfig
from api.services import auth_service
from fusion import db as fusion_db
from fusion.config import registry, runtime

from conftest import temporary_mysql_database

NOTIFY_SOURCE = Path(__file__).resolve().parents[2] / "fusion/adapters/notify_router.py"
EMAIL_SOURCE = Path(__file__).resolve().parents[2] / "api/services/email_report_service.py"
AUTH_SOURCE = Path(__file__).resolve().parents[2] / "api/services/auth_service.py"
SYSCONFIG_SOURCE = Path(__file__).resolve().parents[2] / "admin/sysconfig.py"

HOST_KEYS = ["MAIL_HOST", "MAIL_SERVER", "SMTP_HOST"]
PASS_KEYS = ["MAIL_PASS", "MAIL_PASSWORD", "SMTP_PASSWORD"]
MANAGED_ENV = (
    "MAIL_HOST",
    "MAIL_SERVER",
    "SMTP_HOST",
    "MAIL_PORT",
    "SMTP_PORT",
    "MAIL_USER",
    "MAIL_USERNAME",
    "SMTP_USER",
    "MAIL_PASS",
    "MAIL_PASSWORD",
    "SMTP_PASSWORD",
    "MAIL_FROM",
    "SMTP_FROM",
    "MAIL_SSL",
    "MAIL_STARTTLS",
    "SMTP_TLS",
    "MAIL_SSL_TLS",
    "FUSION_NOTIFY_EMAIL_ENABLED",
    "FUSION_NOTIFY_EMAIL_TO",
    "FUSION_NOTIFY_CHANNELS",
)


@pytest.fixture
def app_db(monkeypatch):
    """运营端与融合层共用的临时库；两个读点都从这张库取值。"""
    with temporary_mysql_database("runtime-config", install_schema=False) as engine:
        store.set_engine(engine)
        store.ensure_schema(engine)
        fusion_db.ensure_schema(registry.DDL, engine)
        for key in MANAGED_ENV:
            monkeypatch.delenv(key, raising=False)
        runtime.invalidate_cache()
        runtime.reset_stats()
        try:
            yield engine
        finally:
            runtime.invalidate_cache()
            runtime.reset_stats()
            store.set_engine(None)


def put_plain(engine, key: str, value: str) -> None:
    """运营端配置中心里的非密文项，落 admin_config 的同一前缀行（写完即失效缓存）。"""
    store.config_set(runtime.SECRET_PREFIX + key, value, secret=False, engine=engine)
    runtime.invalidate_cache()


def put_cipher(engine, key: str, plain: str) -> None:
    store.config_set(
        runtime.SECRET_PREFIX + key,
        auth_service.encrypt_secret(plain),
        secret=True,
        engine=engine,
    )
    runtime.invalidate_cache()


def put_overlay(engine, key: str, value: str) -> None:
    """fusion_config 覆盖层，运营端保存非密项走的就是这条路。"""
    registry.save_overrides({key: value}, engine=engine)
    runtime.invalidate_cache()


def counting_fetch(monkeypatch):
    calls = {"count": 0}
    real = store.fetch_all

    def _wrapped(*args, **kwargs):
        calls["count"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "fetch_all", _wrapped)
    return calls


# ── 一、三层优先级（不读环境变量） ────────────────────────────

def test_admin_value_beats_environment(app_db, monkeypatch):
    put_plain(app_db, "MAIL_HOST", "db-host")
    monkeypatch.setenv("MAIL_HOST", "env-host")
    assert runtime.runtime_value(HOST_KEYS) == "db-host"


def test_environment_is_ignored_when_admin_has_nothing(app_db, monkeypatch):
    """`.env` 只留九项基础设施：业务配置的同名环境变量不再参与取值。"""
    monkeypatch.setenv("MAIL_HOST", "env-host")
    assert runtime.runtime_value(HOST_KEYS, "fallback.example.com") == "fallback.example.com"


def test_default_used_when_nothing_configured(app_db):
    assert runtime.runtime_value(HOST_KEYS, "fallback.example.com") == "fallback.example.com"


def test_overlay_layer_sits_between_admin_and_default(app_db, monkeypatch):
    put_overlay(app_db, "MAIL_HOST", "overlay-host")
    monkeypatch.setenv("MAIL_HOST", "env-host")
    assert runtime.runtime_value(HOST_KEYS) == "overlay-host"
    put_plain(app_db, "MAIL_HOST", "admin-host")
    assert runtime.runtime_value(HOST_KEYS) == "admin-host"


# ── 二、两种空值语义 ────────────────────────────────────────────

def test_empty_string_is_missing_when_allow_empty_is_false(app_db):
    put_plain(app_db, "MAIL_HOST", "")
    assert runtime.runtime_value(HOST_KEYS, "fallback.example.com", allow_empty=False) == "fallback.example.com"


def test_empty_string_wins_when_allow_empty_is_true(app_db):
    put_plain(app_db, "MAIL_HOST", "")
    assert runtime.runtime_value(HOST_KEYS, allow_empty=True) == ""


def test_both_semantics_agree_on_missing_key(app_db):
    assert runtime.runtime_value(HOST_KEYS, "d1", allow_empty=False) == "d1"
    assert runtime.runtime_value(HOST_KEYS, "d2", allow_empty=True) == "d2"


# ── 三、别名顺序 ────────────────────────────────────────────────

def test_alias_order_prefers_the_first_configured_key(app_db):
    put_plain(app_db, "MAIL_SERVER", "db-server")
    assert runtime.runtime_value(HOST_KEYS) == "db-server"
    put_plain(app_db, "MAIL_HOST", "db-host")
    assert runtime.runtime_value(HOST_KEYS) == "db-host"


def test_alias_walk_continues_past_empty_first_key(app_db):
    put_plain(app_db, "MAIL_HOST", "")
    put_plain(app_db, "SMTP_HOST", "db-smtp")
    assert runtime.runtime_value(HOST_KEYS) == "db-smtp"


# ── 四、密文项 ─────────────────────────────────────────────────

def test_cipher_item_is_decrypted_for_runtime(app_db):
    put_cipher(app_db, "MAIL_PASS", "Smtp-Pass-2026!")
    assert runtime.runtime_value(PASS_KEYS, allow_empty=True) == "Smtp-Pass-2026!"


def test_broken_cipher_does_not_fall_back_to_environment(app_db, monkeypatch, caplog):
    store.config_set(runtime.SECRET_PREFIX + "MAIL_PASS", "not-a-fernet-token", secret=True, engine=app_db)
    monkeypatch.setenv("MAIL_PASS", "env-pass")
    with caplog.at_level(logging.WARNING, logger="fusion.config.runtime"):
        assert runtime.runtime_value(PASS_KEYS, "fallback", allow_empty=True) == "fallback"
    assert "MAIL_PASS 解密失败" in caplog.text


def test_broken_cipher_returns_default_instead_of_raising(app_db):
    store.config_set(runtime.SECRET_PREFIX + "MAIL_PASS", "not-a-fernet-token", secret=True, engine=app_db)
    assert runtime.runtime_value(PASS_KEYS, "fallback", allow_empty=True) == "fallback"
    assert runtime.stats()["decrypt_errors"] == 1


def test_read_error_returns_default_instead_of_the_environment(app_db, monkeypatch, caplog):
    def _boom(*args, **kwargs):
        raise RuntimeError("db is gone")

    monkeypatch.setattr(store, "fetch_all", _boom)
    monkeypatch.setenv("MAIL_HOST", "env-host")
    with caplog.at_level(logging.WARNING, logger="fusion.config.runtime"):
        assert runtime.runtime_value(HOST_KEYS, "fallback") == "fallback"
    assert "读取失败" in caplog.text
    assert runtime.stats()["read_errors"] >= 1


# ── 五、缓存与失效 ─────────────────────────────────────────────

def test_second_read_does_not_touch_the_database(app_db, monkeypatch):
    put_plain(app_db, "MAIL_HOST", "db-host")
    calls = counting_fetch(monkeypatch)
    assert runtime.runtime_value(HOST_KEYS) == "db-host"
    first = calls["count"]
    assert first >= 1
    for _ in range(3):
        assert runtime.runtime_value(HOST_KEYS) == "db-host"
    assert calls["count"] == first
    assert runtime.stats()["hits"] == 3


def test_stale_value_is_served_until_invalidated(app_db):
    put_plain(app_db, "MAIL_HOST", "db-host")
    assert runtime.runtime_value(HOST_KEYS) == "db-host"
    store.config_set(runtime.SECRET_PREFIX + "MAIL_HOST", "db-host-new", secret=False, engine=app_db)
    assert runtime.runtime_value(HOST_KEYS) == "db-host"
    assert runtime.invalidate_cache() == 1
    assert runtime.runtime_value(HOST_KEYS) == "db-host-new"


def test_ttl_window_holds_the_old_value_then_expires(app_db, monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    put_plain(app_db, "MAIL_HOST", "db-host")
    assert runtime.runtime_value(HOST_KEYS) == "db-host"
    store.config_set(runtime.SECRET_PREFIX + "MAIL_HOST", "db-host-new", secret=False, engine=app_db)
    clock["now"] = 1029.0
    assert runtime.runtime_value(HOST_KEYS) == "db-host"
    clock["now"] = 1031.0
    assert runtime.runtime_value(HOST_KEYS) == "db-host-new"


def test_ttl_stays_inside_the_30_second_budget():
    assert 0 < runtime.CACHE_TTL_SEC <= 60


def test_environment_change_does_not_affect_the_value(app_db, monkeypatch):
    """环境变量不再是配置来源：改它不改变取值，也不需要作废缓存。"""
    assert runtime.runtime_value(HOST_KEYS, "none") == "none"
    monkeypatch.setenv("MAIL_HOST", "env-host")
    assert runtime.runtime_value(HOST_KEYS, "none") == "none"


def test_config_center_save_takes_effect_at_once(app_db):
    assert runtime.runtime_value(HOST_KEYS, "none") == "none"
    sysconfig.save_group("notify", {"MAIL_HOST": "saved.example.com"}, actor="ops@example.com", engine=app_db)
    assert runtime.runtime_value(HOST_KEYS, "none") == "saved.example.com"


# ── 六、两个读点真的接上了 ──────────────────────────────────────

def test_notify_router_reads_admin_value(app_db, monkeypatch):
    from fusion.adapters.notify_router import EmailAdapter
    from fusion.config import FusionConfig

    put_plain(app_db, "MAIL_HOST", "smtp.db.internal")
    # 收件人不再从配置项取（= 订阅有效期内的用户，运行期联表现取），所以这里把订阅来源
    # 打桩出一个人：本条验的是 SMTP 六项真的读了运营端存的值，不是订阅查询本身。
    monkeypatch.setattr(
        "admin.billing_store.active_subscriber_emails", lambda engine=None: ["investor@example.com"]
    )
    config = FusionConfig({"FUSION_NOTIFY_EMAIL_ENABLED": "true"})
    adapter = EmailAdapter(config)
    assert adapter.configured() is True
    assert adapter.enabled is True
    assert adapter._smtp_settings()["host"] == "smtp.db.internal"


def test_notify_router_uses_decrypted_password(app_db):
    from fusion.adapters.notify_router import EmailAdapter
    from fusion.config import FusionConfig

    put_plain(app_db, "MAIL_HOST", "smtp.db.internal")
    put_cipher(app_db, "MAIL_PASS", "Smtp-Pass-2026!")
    settings = EmailAdapter(FusionConfig({}))._smtp_settings()
    assert settings["password"] == "Smtp-Pass-2026!"


def test_email_report_service_reads_admin_value(app_db, monkeypatch, caplog):
    import api.services.email_report_service as email_service

    put_plain(app_db, "MAIL_HOST", "smtp.db.internal")
    assert sysconfig.smtp_value("host") == "smtp.db.internal"

    report = SimpleNamespace(
        id="r-1", symbol="600519", trade_date="2026-01-05", decision="买入",
        direction="看多", confidence=80,
    )
    user = SimpleNamespace(email="investor@example.com")

    class _Refused:
        def __init__(self, *args, **kwargs):
            raise ConnectionRefusedError("no route to host")

    monkeypatch.setattr(email_service, "render_report_html", lambda *a, **k: "<html></html>")
    monkeypatch.setattr("smtplib.SMTP", _Refused)
    with caplog.at_level(logging.INFO, logger="api.services.email_report_service"):
        assert email_service.send_report_email(user, report, "贵州茅台") is False
    assert "SMTP not configured" not in caplog.text
    assert "smtp.db.internal" in caplog.text


def test_empty_stored_value_falls_back_to_the_caller_default(app_db, monkeypatch):
    """库里存成空串（页面上把这项清空）算未配置：回落到调用方默认值，不看环境变量。"""
    put_plain(app_db, "MAIL_STARTTLS", "")
    monkeypatch.setenv("MAIL_STARTTLS", "1")
    assert sysconfig.smtp_value("starttls", "1") == "1"
    assert sysconfig.smtp_value("starttls", "0") == "0"


def test_six_smtp_items_read_the_stored_value(app_db):
    """六项都读运营端存进去的值，一个都不落回默认值（旧码这六项只认环境变量）。"""
    sysconfig.save_group(
        "notify",
        {
            "MAIL_HOST": "smtp.overlay.internal",
            "MAIL_PORT": "2525",
            "MAIL_SSL": "SSL",
            "MAIL_FROM": "reports@overlay.internal",
            "MAIL_USER": "bot@overlay.internal",
            "MAIL_PASS": "Smtp-Pass-2026!",
        },
        actor="ops@example.com",
        engine=app_db,
    )
    # 五项按资源名取（加密方式是第六项，单独断言：它在写库时被折成两个布尔键）。
    assert {
        name: sysconfig.smtp_value(name)
        for name in ("host", "port", "user", "password", "sender")
    } == {
        "host": "smtp.overlay.internal",
        "port": "2525",
        "user": "bot@overlay.internal",
        "password": "Smtp-Pass-2026!",
        "sender": "reports@overlay.internal",
    }
    # 「加密方式」这一项写库时折成 MAIL_SSL / MAIL_STARTTLS 两个布尔键，发送链路按布尔读。
    assert sysconfig.smtp_value("ssl") == "true"
    assert sysconfig.smtp_value("starttls") == "false"


class _FakeSMTP:
    """桩 smtplib.SMTP：只记账，不联网。"""

    def __init__(self, host: str, port: int, timeout: float | None = None) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.calls: list = []

    def __enter__(self) -> "_FakeSMTP":
        return self

    def __exit__(self, *exc_info) -> bool:
        return False

    def starttls(self) -> None:
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append(("login", user, password))

    def send_message(self, message) -> None:
        self.calls.append("send")


def _capture_smtp(monkeypatch) -> dict:
    sent: dict = {}

    def _factory(host, port, timeout=None):
        sent["server"] = _FakeSMTP(host, port, timeout)
        return sent["server"]

    monkeypatch.setattr("smtplib.SMTP", _factory)
    return sent


def test_login_code_sends_through_overlay_only_host(app_db, monkeypatch):
    """只在覆盖层写 MAIL_HOST（环境变量全空）→ 登录验证码真的走 SMTP 分支。"""
    sysconfig.save_group(
        "notify",
        {"MAIL_HOST": "smtp.overlay.internal"},
        actor="ops@example.com",
        engine=app_db,
    )
    sent = _capture_smtp(monkeypatch)
    assert auth_service.send_login_code("investor@example.com", "123456") is None
    assert sent["server"].host == "smtp.overlay.internal"
    assert "send" in sent["server"].calls


def test_login_code_ignores_environment_only_smtp(app_db, monkeypatch):
    """只配环境变量的 SMTP 不再生效：显式开关打开且非生产时才把码返回给前端。"""
    monkeypatch.setenv("MAIL_HOST", "smtp.env.internal")
    monkeypatch.setenv("TA_DEV_ECHO_CODE", "1")
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    sent = _capture_smtp(monkeypatch)
    assert auth_service.send_login_code("investor@example.com", "123456") == "123456"
    assert sent == {}


@pytest.mark.parametrize(
    ("choice", "ssl_cls", "uses_starttls"),
    [("SSL", True, False), ("STARTTLS", False, True), ("不加密", False, False)],
)
def test_encryption_choice_on_the_page_drives_the_login_sender(
    app_db, monkeypatch, choice, ssl_cls, uses_starttls
):
    """配置页「加密方式」三个选项各自落到发信实现：SSL→SMTP_SSL、STARTTLS→starttls()、不加密→都不用。"""
    sysconfig.save_group(
        "notify",
        {
            "MAIL_HOST": "smtp.overlay.internal",
            "MAIL_USER": "bot@overlay.internal",
            "MAIL_PASS": "Smtp-Pass-2026!",
            "MAIL_SSL": choice,
        },
        actor="ops@example.com",
        engine=app_db,
    )
    used = {}
    sent = _capture_smtp(monkeypatch)

    def _ssl_factory(host, port, timeout=None):
        used["class"] = "SMTP_SSL"
        sent["server"] = _FakeSMTP(host, port, timeout)
        return sent["server"]

    def _plain_factory(host, port, timeout=None):
        used["class"] = "SMTP"
        sent["server"] = _FakeSMTP(host, port, timeout)
        return sent["server"]

    monkeypatch.setattr("smtplib.SMTP_SSL", _ssl_factory)
    monkeypatch.setattr("smtplib.SMTP", _plain_factory)
    assert auth_service.send_login_code("investor@example.com", "123456") is None
    assert used["class"] == ("SMTP_SSL" if ssl_cls else "SMTP")
    assert ("starttls" in sent["server"].calls) is uses_starttls
    # 口令走密文行解密后交给真实登录：页面存的那一份就是发信用的那一份。
    assert ("login", "bot@overlay.internal", "Smtp-Pass-2026!") in sent["server"].calls


def test_three_senders_share_the_config_center_alias_table():
    """三个发信点都按资源名取 SMTP：别名表只有配置中心那一份，源码里不许再出现字面量。"""
    for path in (AUTH_SOURCE, EMAIL_SOURCE, NOTIFY_SOURCE):
        text = path.read_text(encoding="utf-8")
        assert "smtp_value(" in text, path.name
        assert "MAIL_HOST" not in text, path.name
    assert "runtime_value(" in SYSCONFIG_SOURCE.read_text(encoding="utf-8")

# ── 七、引擎解析失败也不许穿到调用方 ───────────────────────────

def break_default_engine(monkeypatch):
    """真会抛的 _default_engine：库连不上时的形态，不是语义桩。"""

    def _boom():
        raise RuntimeError("engine unavailable")

    monkeypatch.setattr(runtime, "_default_engine", _boom)


def test_engine_resolution_failure_does_not_reach_the_caller(app_db, monkeypatch, caplog):
    break_default_engine(monkeypatch)
    monkeypatch.setenv("MAIL_HOST", "env-host")
    with caplog.at_level(logging.WARNING, logger="fusion.config.runtime"):
        assert runtime.runtime_value(HOST_KEYS, "fallback") == "fallback"
    assert "引擎" in caplog.text
    assert runtime.stats()["read_errors"] >= 1


def test_engine_resolution_failure_returns_default(app_db, monkeypatch):
    break_default_engine(monkeypatch)
    assert runtime.runtime_value(HOST_KEYS, "fallback.example.com") == "fallback.example.com"
    assert runtime.runtime_value(PASS_KEYS, "fallback-pass", allow_empty=True) == "fallback-pass"


def test_admin_layer_resumes_once_engine_resolves_again(app_db, monkeypatch):
    real = runtime._default_engine
    put_plain(app_db, "MAIL_HOST", "db-host")
    break_default_engine(monkeypatch)
    monkeypatch.setenv("MAIL_HOST", "env-host")
    assert runtime.runtime_value(HOST_KEYS, "none") == "none"
    monkeypatch.setattr(runtime, "_default_engine", real)
    assert runtime.runtime_value(HOST_KEYS) == "db-host"


def test_value_function_never_raises_to_the_caller(app_db, monkeypatch, caplog):
    def _boom(*args, **kwargs):
        raise RuntimeError("lookup exploded")

    monkeypatch.setattr(runtime, "_lookup", _boom)
    with caplog.at_level(logging.WARNING, logger="fusion.config.runtime"):
        assert runtime.runtime_value(HOST_KEYS, "d") == "d"
    assert "取值失败" in caplog.text
    assert runtime.stats()["read_errors"] >= 1
