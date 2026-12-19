"""开关双层模型端点：``GET/POST /v1/fusion/prefs`` 的白名单、403、upsert 与 effective 语义。

判别力要点：``effective`` 必须是「运营层 AND 用户层」。
若改成只判用户层（忽略运营层），``test_effective_ignores_user_layer_when_operator_off``
与 ``test_operator_off_keeps_user_switch_ineffective`` 会变红。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from conftest import table_columns
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.database import USER_FUSION_PREFS_DDL, ensure_user_fusion_prefs_schema
from api.fusion import deps
from api.fusion.prefs import DOUBLE_LAYER_KEYS, NOTIFY_CHANNEL, NOTIFY_KEYS, PREF_KEYS
from api.fusion.router import router as fusion_router
from fusion.adapters.notify_router import (
    CHANNELS_SWITCH_KEY,
    DingtalkAdapter,
    FeishuAdapter,
    NotificationRouter,
)
from fusion import db as fusion_db
from fusion.config import FusionConfig, registry, reload_config

#: 出厂关闭的高危项（§13.2）：自动执行 —— 运营层零配置即为关，用户层的「开」压不过它。
#: 实盘交易按 Boss 2026-11-22 裁定改为出厂开启，不再列入高危关闭键。
HIGH_RISK_KEYS = ("FUSION_AUTO_EXECUTE",)

#: 运营层开 / 关分别对应的覆盖层写入（运营层落 ``fusion_config``）。
OPERATOR_ON = {key: "true" for key in DOUBLE_LAYER_KEYS}
OPERATOR_OFF = {key: "false" for key in DOUBLE_LAYER_KEYS}


@pytest.fixture(autouse=True)
def clean_overrides_and_cache():
    """每个用例前后清空运营层覆盖层并重载配置缓存，避免开关状态串联。"""
    registry.clear_overrides()
    reload_config()
    yield
    registry.clear_overrides()
    reload_config()


@pytest.fixture(autouse=True)
def prepared_prefs_table():
    """在隔离引擎上先建好用户层表，便于直接断言「有没有落库」。"""
    ensure_user_fusion_prefs_schema(fusion_db.get_engine())
    yield


def _set_operator(keys, enabled: bool) -> None:
    """把给定键的运营层置为开 / 关（走 ``fusion_config`` 覆盖层，与运营端同一条通道）。"""
    registry.save_overrides({key: ("true" if enabled else "false") for key in keys})
    reload_config()


def _client(user_id: str = "u1", with_user: bool = True, email: str = "") -> TestClient:
    app = FastAPI()
    app.include_router(fusion_router)
    if with_user:
        app.dependency_overrides[deps.require_user] = lambda: SimpleNamespace(id=user_id, email=email)
    return TestClient(app)


def _rows(client: TestClient):
    response = client.get("/v1/fusion/prefs")
    assert response.status_code == 200
    return response.json()


def test_only_two_pref_endpoints():
    app = FastAPI()
    app.include_router(fusion_router)
    pairs = {
        (path, method.upper())
        for path, item in app.openapi()["paths"].items()
        if path.endswith("/fusion/prefs")
        for method in item
    }
    assert pairs == {("/v1/fusion/prefs", "GET"), ("/v1/fusion/prefs", "POST")}


def test_nine_double_layer_keys_are_the_documented_set():
    assert DOUBLE_LAYER_KEYS == (
        "FUSION_ENABLE_PICKER",
        "FUSION_ENABLE_LONGHUBANG",
        "FUSION_ENABLE_SECTOR",
        "FUSION_ENABLE_MACRO",
        "FUSION_ENABLE_NEWSFLOW",
        "FUSION_ENABLE_MONITOR",
        "FUSION_ENABLE_BATCH",
        "FUSION_ENABLE_TRADING",
        "FUSION_AUTO_EXECUTE",
    )
    # 9 个键都必须仍在注册表里（运营层要读它们），且都不标凭据
    for key in DOUBLE_LAYER_KEYS:
        assert registry.item(key) is not None
        assert registry.item(key)["secret"] is False


def test_unauthenticated_get_is_401():
    assert _client(with_user=False).get("/v1/fusion/prefs").status_code == 401


def test_get_returns_nine_feature_keys_then_four_notify_keys_with_three_columns():
    """13 条 = 9 个功能键 + 4 个通知键；顺序固定，四列逐条是布尔。

    通知键与功能键同表不同组：条数由 9 变 13 是因为真的多下发了 4 个通知开关，
    不是把某组数漏算；判别力没降——键名与顺序仍然逐条写死。
    """
    rows = _rows(_client())
    assert len(rows) == 13
    assert [row["key"] for row in rows] == list(PREF_KEYS)
    assert [row["key"] for row in rows[:9]] == list(DOUBLE_LAYER_KEYS)
    assert [row["key"] for row in rows[9:]] == list(NOTIFY_KEYS)
    for row in rows:
        assert set(row) == {"key", "operator_enabled", "user_enabled", "effective"}
        assert isinstance(row["operator_enabled"], bool)
        assert isinstance(row["user_enabled"], bool)
        assert isinstance(row["effective"], bool)


def test_defaults_keep_all_feature_keys_on_except_auto_execute():
    """运营层未配置 + 用户层空表 → 8 条功能键 effective 为 True；仅自动执行零配置即为关。

    强度没有下降：仍然逐条断言 13 个键、三列各自的布尔真值，并固定键顺序。
    4 个通知键的运营层不是「未配置即开」，而是该通道「运营是否开放」——与通知路由同一份
    判定，故这里拿 ``channel_states()`` 的 ``switched_on`` 逐条对照（两处读法必须一致）。
    """
    rows = _rows(_client())
    assert len(rows) == 13
    assert [row["key"] for row in rows] == list(PREF_KEYS)
    states = NotificationRouter.from_env().channel_states()
    for row in rows:
        if row["key"] in NOTIFY_KEYS:
            assert row["operator_enabled"] is states[NOTIFY_CHANNEL[row["key"]]]["switched_on"], row["key"]
            assert row["user_enabled"] is True, row["key"]
            assert row["effective"] is row["operator_enabled"], row["key"]
            continue
        expected = row["key"] not in HIGH_RISK_KEYS
        assert row["operator_enabled"] is expected, row["key"]
        assert row["user_enabled"] is True, row["key"]
        assert row["effective"] is expected, row["key"]


@pytest.mark.parametrize(
    "bogus",
    ["NOT_A_REAL_KEY", "", "FUSION_ENABLE_PICKER ", "fusion_enable_picker", 1, None,
     "FUSION_NOTIFY_EMAIL_ENABLED", "FUSION_ALERT_COOLDOWN_MIN"],
)
def test_post_rejects_key_outside_whitelist_with_400(bogus):
    _set_operator(DOUBLE_LAYER_KEYS, True)
    response = _client().post("/v1/fusion/prefs", json={"key": bogus, "enabled": True})
    assert response.status_code == 400
    assert response.json()["detail"]
    # 非法键不产生任何用户层写入
    assert fusion_db.fetch_all("SELECT * FROM user_fusion_prefs") == []


@pytest.mark.parametrize("payload", [{}, {"key": "FUSION_ENABLE_PICKER"}, {"key": "FUSION_ENABLE_PICKER", "enabled": "true"}])
def test_post_requires_boolean_enabled(payload):
    _set_operator(DOUBLE_LAYER_KEYS, True)
    assert _client().post("/v1/fusion/prefs", json=payload).status_code == 400
    assert fusion_db.fetch_all("SELECT * FROM user_fusion_prefs") == []


def test_post_rejected_with_403_when_operator_off():
    """红线：运营层为关时必须真返回 403（不许靠前端隐藏），且不落库。"""
    _set_operator(DOUBLE_LAYER_KEYS, False)
    response = _client().post(
        "/v1/fusion/prefs", json={"key": "FUSION_ENABLE_PICKER", "enabled": True}
    )
    assert response.status_code == 403
    assert "运营端未开启" in response.json()["detail"]
    assert fusion_db.fetch_all("SELECT * FROM user_fusion_prefs") == []


def test_post_writes_then_reads_back_when_operator_on():
    _set_operator(DOUBLE_LAYER_KEYS, True)
    client = _client()
    saved = client.post("/v1/fusion/prefs", json={"key": "FUSION_ENABLE_PICKER", "enabled": True})
    assert saved.status_code == 200
    assert saved.json() == {
        "key": "FUSION_ENABLE_PICKER",
        "operator_enabled": True,
        "user_enabled": True,
        "effective": True,
    }
    rows = {row["key"]: row for row in _rows(client)}
    assert rows["FUSION_ENABLE_PICKER"]["user_enabled"] is True


def test_post_is_upsert_and_repeat_write_does_not_error():
    _set_operator(DOUBLE_LAYER_KEYS, True)
    client = _client()
    for enabled in (True, True, False, True):
        response = client.post(
            "/v1/fusion/prefs", json={"key": "FUSION_ENABLE_SECTOR", "enabled": enabled}
        )
        assert response.status_code == 200
        assert response.json()["user_enabled"] is enabled
    stored = fusion_db.fetch_all(
        "SELECT user_id, `key`, enabled FROM user_fusion_prefs WHERE `key` = :key",
        {"key": "FUSION_ENABLE_SECTOR"},
    )
    assert len(stored) == 1
    assert int(stored[0]["enabled"]) == 1


def test_user_layer_is_per_user_and_never_global():
    _set_operator(DOUBLE_LAYER_KEYS, True)
    first = _client("user-a")
    second = _client("user-b")
    # 默认态已经是开，这里显式关掉才能看出用户层差异（写「开」在默认开下没有判别力）
    assert first.post(
        "/v1/fusion/prefs", json={"key": "FUSION_ENABLE_MONITOR", "enabled": False}
    ).status_code == 200
    assert {row["key"]: row for row in _rows(first)}["FUSION_ENABLE_MONITOR"]["user_enabled"] is False
    # 另一个用户不受影响（未设置即开）
    assert {row["key"]: row for row in _rows(second)}["FUSION_ENABLE_MONITOR"]["user_enabled"] is True
    # 运营层没有被用户层写入污染
    assert registry.load_overrides().get("FUSION_ENABLE_MONITOR") in (None, "true")
    assert "user_fusion_prefs" not in str(registry.load_overrides())


def test_effective_requires_both_layers():
    """三种组合逐一验算：运营层 True + 用户层 False / 双 True / 运营层 False + 用户层 True。"""
    _set_operator(DOUBLE_LAYER_KEYS, True)
    client = _client()
    client.post("/v1/fusion/prefs", json={"key": "FUSION_ENABLE_MACRO", "enabled": True})
    rows = {row["key"]: row for row in _rows(client)}

    # 运营层开 + 用户层开 → 生效
    assert rows["FUSION_ENABLE_MACRO"]["effective"] is True
    # 运营层开 + 用户层关 → 不生效（用户层必须显式关闭；默认已开，写「关」才有判别力）
    client.post("/v1/fusion/prefs", json={"key": "FUSION_ENABLE_PICKER", "enabled": False})
    rows = {row["key"]: row for row in _rows(client)}
    assert rows["FUSION_ENABLE_PICKER"] == {
        "key": "FUSION_ENABLE_PICKER",
        "operator_enabled": True,
        "user_enabled": False,
        "effective": False,
    }
    assert rows["FUSION_ENABLE_PICKER"]["effective"] is False

    # 运营层关 + 用户层开 → 不生效（运营层优先）
    registry.save_overrides({"FUSION_ENABLE_MACRO": "false"})
    reload_config()
    row = {item["key"]: item for item in _rows(client)}["FUSION_ENABLE_MACRO"]
    assert row["operator_enabled"] is False
    assert row["user_enabled"] is True
    assert row["effective"] is False


def test_effective_ignores_user_layer_when_operator_off():
    """判别力用例：把 effective 写成只判用户层，这条会立刻变红。"""
    _set_operator(DOUBLE_LAYER_KEYS, True)
    client = _client()
    client.post("/v1/fusion/prefs", json={"key": "FUSION_ENABLE_TRADING", "enabled": True})
    assert {row["key"]: row for row in _rows(client)}["FUSION_ENABLE_TRADING"]["effective"] is True

    # 运营端把该功能下线：用户层仍是「开」，但 effective 必须转 False
    registry.save_overrides({"FUSION_ENABLE_TRADING": "false"})
    reload_config()
    row = {item["key"]: item for item in _rows(client)}["FUSION_ENABLE_TRADING"]
    assert row["user_enabled"] is True
    assert row["operator_enabled"] is False
    assert row["effective"] is False


def test_operator_off_keeps_user_switch_ineffective():
    """运营层为关时，用户层即使曾勾选「开」，生效值也必须为关。"""
    _set_operator(DOUBLE_LAYER_KEYS, True)
    client = _client()
    client.post("/v1/fusion/prefs", json={"key": "FUSION_AUTO_EXECUTE", "enabled": True})
    registry.save_overrides({"FUSION_AUTO_EXECUTE": "false"})
    reload_config()
    row = {item["key"]: item for item in _rows(client)}["FUSION_AUTO_EXECUTE"]
    assert row["effective"] is False


def test_operator_explicit_off_wins():
    """显式把运营层置关 → 该键 effective 转 False，POST 回 403（开关没被默认开架空）。"""
    client = _client()
    # 零配置：先证明默认是开
    assert {row["key"]: row for row in _rows(client)}["FUSION_ENABLE_SECTOR"]["effective"] is True

    registry.save_overrides({"FUSION_ENABLE_SECTOR": "false"})
    reload_config()
    rows = {row["key"]: row for row in _rows(client)}
    assert rows["FUSION_ENABLE_SECTOR"]["operator_enabled"] is False
    assert rows["FUSION_ENABLE_SECTOR"]["user_enabled"] is True
    assert rows["FUSION_ENABLE_SECTOR"]["effective"] is False
    # 单键收口不牵连其它 8 条功能键（自动执行本就零配置为关，不在「被牵连」之列）。
    # 4 个通知键的运营层是「该通道是否上线」，与功能开关不是同一套判定，故另按路由读数核对。
    assert all(
        row["effective"] is (key not in HIGH_RISK_KEYS)
        for key, row in rows.items()
        if key != "FUSION_ENABLE_SECTOR" and key not in NOTIFY_KEYS
    )
    states = NotificationRouter.from_env().channel_states()
    for key in NOTIFY_KEYS:
        assert rows[key]["operator_enabled"] is states[NOTIFY_CHANNEL[key]]["switched_on"], key

    response = client.post(
        "/v1/fusion/prefs", json={"key": "FUSION_ENABLE_SECTOR", "enabled": True}
    )
    assert response.status_code == 403
    assert "运营端未开启" in response.json()["detail"]
    assert fusion_db.fetch_all("SELECT * FROM user_fusion_prefs") == []


def test_user_explicit_off_only_affects_self():
    """用户 A 显式关掉某键：A 不生效，用户 B 仍为默认开（用户层按 user_id 隔离）。"""
    first = _client("user-a")
    second = _client("user-b")
    saved = first.post(
        "/v1/fusion/prefs", json={"key": "FUSION_ENABLE_MACRO", "enabled": False}
    )
    assert saved.status_code == 200
    assert saved.json() == {
        "key": "FUSION_ENABLE_MACRO",
        "operator_enabled": True,
        "user_enabled": False,
        "effective": False,
    }

    other = {row["key"]: row for row in _rows(second)}["FUSION_ENABLE_MACRO"]
    assert other["operator_enabled"] is True
    assert other["user_enabled"] is True
    assert other["effective"] is True
    # 运营层没有被用户层写入污染
    assert registry.load_overrides().get("FUSION_ENABLE_MACRO") in (None, "true")
    assert "user_fusion_prefs" not in str(registry.load_overrides())


def test_prefs_table_ddl_is_declared_once_and_matches_contract():
    assert "user_fusion_prefs" in USER_FUSION_PREFS_DDL
    # 键列一律加反引号：``key`` 是 MySQL 保留字，裸写在 MySQL 8 上就是 1064（生产 CrashLoop
    # 那一类）；形状契约没变——主键仍是 (user_id, key) 两列，``enabled`` 默认仍是 0。
    assert "PRIMARY KEY (user_id, `key`)" in USER_FUSION_PREFS_DDL
    assert "enabled    INTEGER NOT NULL DEFAULT 0" in USER_FUSION_PREFS_DDL
    columns = set(table_columns(fusion_db.get_engine(), "user_fusion_prefs"))
    assert columns == {"user_id", "key", "enabled", "updated_at"}


# 原「闸门开关读写端点」（``/v1/fusion/trading/gate-switches``）与其「通用配置接口不外泄」
# 用例随 F8 / I-9 一并下架：两个端点无前端消费者，闸门开关改由 ``/v1/fusion/prefs`` 的
# ``operator_enabled`` / ``user_enabled`` / ``effective`` 三列读取，双层开关的读写与隔离
# 已由本文件上面的 prefs 用例覆盖。


# ── 用户通知配置：按通道分别开、关掉只影响推送 ──────────────────────

#: 盯盘命中的最小样本：现价 1932 上穿了进场区间上沿（1920），至少产出两条命中。
WATCH = {
    "id": 11,
    "user_id": "u1",
    "symbol": "600519",
    "entry_low": 1880.0,
    "entry_high": 1920.0,
    "take_profit": 2080.0,
    "stop_loss": 1860.0,
    "auto_execute": 0,
    "conditions": None,
    "last_notified_at": None,
}

QUOTE = {"price": 1932.0, "change_pct": 3.6, "volume_ratio": 2.1, "high": 1946.0, "low": 1898.0}


class _RecordingRouter:
    """假通知路由：记录每次投递的通道与收件人，不发任何请求。"""

    def __init__(self, channels=("email",)):
        self._channels = list(channels)
        self.calls = []

    @property
    def enabled_channels(self):
        return list(self._channels)

    def send(self, title, content, channels=None, recipient=None):
        names = list(channels or self._channels)
        self.calls.append({"channels": names, "recipient": recipient})
        return {name: True for name in names}


def _hits():
    from fusion.monitor import condition

    return condition.evaluate(dict(WATCH), dict(QUOTE)).hits


def _users_table(rows):
    """在隔离库里最小化建一张 users 表：邮件告警的收件人取自它。"""
    from sqlalchemy import text

    with fusion_db.get_engine().begin() as conn:
        conn.execute(text("CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, email VARCHAR(255))"))
        for user_id, email in rows:
            conn.execute(
                text("INSERT INTO users (id, email) VALUES (:id, :email)"),
                {"id": user_id, "email": email},
            )


def _llm_configs_table(rows):
    """在隔离库里最小化建 `user_llm_configs`：钉钉 / 飞书地址按用户落在这两列。"""
    from sqlalchemy import text

    from api.services.auth_service import encrypt_secret

    with fusion_db.get_engine().begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS user_llm_configs ("
                "user_id VARCHAR(36) PRIMARY KEY, "
                "dingtalk_webhook_encrypted TEXT, "
                "feishu_webhook_encrypted TEXT)"
            )
        )
        conn.execute(text("DELETE FROM user_llm_configs"))
        for user_id, dingtalk, feishu in rows:
            conn.execute(
                text(
                    "INSERT INTO user_llm_configs "
                    "(user_id, dingtalk_webhook_encrypted, feishu_webhook_encrypted) "
                    "VALUES (:user_id, :dingtalk, :feishu)"
                ),
                {
                    "user_id": user_id,
                    "dingtalk": encrypt_secret(dingtalk) if dingtalk else None,
                    "feishu": encrypt_secret(feishu) if feishu else None,
                },
            )


class _WebhookRecorder:
    """假 requests.post：只记 URL 与 JSON，不真出网。"""

    def __init__(self, body=None):
        self.calls = []
        self._body = {"errcode": 0} if body is None else body

    def __call__(self, url, json=None, timeout=None):
        self.calls.append({"url": url, "json": json})

        class _Response:
            status_code = 200
            content = b"{}"

            def __init__(self, body):
                self._body = body

            def raise_for_status(self):
                return None

            def json(self):
                return self._body

        return _Response(self._body)


_WEBHOOK_CONFIG_KEYS = {
    "dingtalk": ("FUSION_NOTIFY_DINGTALK_ENABLED", "FUSION_DINGTALK_WEBHOOK"),
    "feishu": ("FUSION_NOTIFY_FEISHU_ENABLED", "FUSION_FEISHU_WEBHOOK"),
}


def _webhook_config(channel: str, operator_webhook: str, enabled: bool = True) -> FusionConfig:
    """只开一路 webhook 配置：名单与逐通道开关都给，运营地址是否为空由用例决定。"""
    enable_key, webhook_key = _WEBHOOK_CONFIG_KEYS[channel]
    return FusionConfig(
        {
            CHANNELS_SWITCH_KEY: channel,
            enable_key: "true" if enabled else "false",
            webhook_key: operator_webhook,
        }
    )


def _turn_off_all_notifications(client):
    for key in NOTIFY_KEYS:
        response = client.post("/v1/fusion/prefs", json={"key": key, "enabled": False})
        assert response.status_code == 200, response.text


def test_notify_targets_follow_the_four_switches_separately():
    """按通道分别开：关掉邮件不影响企业微信，四个开关各自独立。"""
    from api.fusion.prefs import notify_targets

    client = _client("user-a")
    _users_table([("user-a", "a@example.com")])
    assert set(notify_targets("user-a")) == set(NOTIFY_CHANNEL.values())
    assert notify_targets("user-a")["email"] == "a@example.com"

    client.post("/v1/fusion/prefs", json={"key": "NOTIFY_EMAIL", "enabled": False})
    targets = notify_targets("user-a")
    assert "email" not in targets
    assert {"wecom", "dingtalk", "feishu"} == set(targets)
    assert all(targets[name] is None for name in targets)


def test_notify_targets_drop_email_channel_when_the_user_has_no_address():
    """开了邮件通知但没填邮箱：邮件不进可发集合（空值不许落成「发给运营全局收件箱」）。"""
    from api.fusion.prefs import notify_targets

    _users_table([("user-a", "")])
    targets = notify_targets("user-a")
    assert "email" not in targets
    assert set(targets) == {"wecom", "dingtalk", "feishu"}
    assert all(targets[name] is None for name in targets)


def test_notify_targets_drop_email_channel_when_the_user_row_is_missing():
    """用户行不存在（读不到邮箱）：同一口径 —— 邮件通道不进可发集合。"""
    from api.fusion.prefs import notify_targets

    _users_table([])
    assert "email" not in notify_targets("user-a")


def test_monitor_tick_makes_no_send_call_when_the_user_has_no_email():
    """验收 1 的端到端读法：只开邮件 + 没填邮箱 → 一轮 tick 对该用户 0 次发信调用。"""
    from fusion.monitor import alert

    _users_table([("user-a", "")])
    router = _RecordingRouter(channels=("email",))
    outcome = alert.record_events("user-a", dict(WATCH), _hits(), dict(QUOTE), router=router)
    assert router.calls == []
    assert outcome["notified"] is False
    assert outcome["events"]


def test_notifications_off_keeps_the_event_row_and_writes_no_channel():
    """关通知 = ``notified=0`` 且 ``channels`` 为空串，**事件行必须仍在**（裁定第 10 行）。"""
    from fusion import db as fusion_db_module
    from fusion.monitor import alert

    _users_table([("user-a", "a@example.com"), ("user-b", "b@example.com")])
    _turn_off_all_notifications(_client("user-a"))
    router = _RecordingRouter()
    off = alert.record_events("user-a", dict(WATCH), _hits(), dict(QUOTE), router=router)
    on = alert.record_events("user-b", dict(WATCH), _hits(), dict(QUOTE), router=router)

    # 用户 A 关掉通知：一个通道都不投递，事件行照旧落库
    assert off["channels"] == {}
    assert off["notified"] is False
    assert off["event_ids"], "关掉通知不等于不落事件"
    stored = fusion_db_module.fetch_all(
        "SELECT user_id, notified, channels FROM fusion_monitor_event ORDER BY id"
    )
    by_user = {}
    for row in stored:
        by_user.setdefault(row["user_id"], []).append(row)
    assert by_user["user-a"]
    assert all(int(row["notified"]) == 0 for row in by_user["user-a"])
    assert all((row["channels"] or "") == "" for row in by_user["user-a"])
    # 用户 B 没关：同一轮里按通道照发，事件同样是 NOTIFIED
    assert on["channels"] == {"email": True}
    assert on["notified"] is True
    assert all(int(row["notified"]) == 1 for row in by_user["user-b"])


def test_monitor_alert_is_sent_to_the_triggering_user_not_the_global_inbox():
    """监控告警私发触发者本人：收件人取该用户自己的邮箱，不是运营端全局收件箱。"""
    from fusion.monitor import alert

    _users_table([("user-a", "a@example.com"), ("user-b", "b@example.com")])
    router = _RecordingRouter()
    alert.record_events("user-a", dict(WATCH), _hits(), dict(QUOTE), router=router)
    alert.record_events("user-b", dict(WATCH), _hits(), dict(QUOTE), router=router)
    recipients = [call["recipient"] for call in router.calls]
    assert recipients == ["a@example.com", "b@example.com"]
    assert all(call["channels"] == ["email"] for call in router.calls)


def test_no_channel_configured_means_no_external_request():
    """四个通道全关时：一次外部请求都不发，事件只落站内。"""
    from fusion.monitor import alert

    _users_table([("user-a", "a@example.com")])
    _turn_off_all_notifications(_client("user-a"))
    router = _RecordingRouter(channels=NOTIFY_CHANNEL.values())
    outcome = alert.record_events("user-a", dict(WATCH), _hits(), dict(QUOTE), router=router)
    assert router.calls == []
    assert outcome["channels"] == {}
    assert outcome["notified"] is False


# ── 通知键写入口：运营未开放时「关」放行、「开」403 ─────────────────


def _set_operator_channels(channels) -> None:
    """把运营端的通道列表设成给定通道（走 ``fusion_config`` 覆盖层，与运营端同一条通道）。"""
    registry.save_overrides({CHANNELS_SWITCH_KEY: ",".join(channels)})
    reload_config()


def _close_operator_channel(channel: str) -> None:
    """把某通知通道的运营层置为「未开放」：统一通道列表里去掉它，逐通道开关也不打开。"""
    _set_operator_channels([name for name in NOTIFY_CHANNEL.values() if name != channel])


def test_notify_switch_off_is_allowed_while_the_operator_keeps_the_channel_closed():
    """运营未开放钉钉时，用户仍要能把钉钉通知关掉：关是无害且更安全的动作，不许 403。"""
    _close_operator_channel("dingtalk")
    assert {row["key"]: row for row in _rows(_client())}["NOTIFY_DINGTALK"]["operator_enabled"] is False

    response = _client().post("/v1/fusion/prefs", json={"key": "NOTIFY_DINGTALK", "enabled": False})

    assert response.status_code == 200, response.text
    assert response.json() == {
        "key": "NOTIFY_DINGTALK",
        "operator_enabled": False,
        "user_enabled": False,
        "effective": False,
    }
    stored = fusion_db.fetch_all(
        "SELECT user_id, `key`, enabled FROM user_fusion_prefs WHERE `key` = :key",
        {"key": "NOTIFY_DINGTALK"},
    )
    assert len(stored) == 1
    assert int(stored[0]["enabled"]) == 0
    # 「写入生效」要落到投递面：这一关之后，钉钉不再出现在该用户的可发通道里
    from api.fusion.prefs import notify_targets

    assert "dingtalk" not in notify_targets("u1")


def test_notify_switch_on_is_403_with_a_channel_message_when_the_operator_keeps_it_closed():
    """开才看运营层：未开放通道的「开」仍然 403，文案说的是「未开放该通道」而不是「功能」。"""
    _close_operator_channel("dingtalk")

    response = _client().post("/v1/fusion/prefs", json={"key": "NOTIFY_DINGTALK", "enabled": True})

    assert response.status_code == 403
    detail = response.json()["detail"]
    assert "未开放该通道" in detail
    assert "功能" not in detail
    assert fusion_db.fetch_all("SELECT * FROM user_fusion_prefs") == []


def test_notify_switch_both_directions_work_when_the_operator_opens_the_channel():
    """运营已开放：开关两个方向都 200（放宽只针对「关」，没有连「开」一起放开）。"""
    _set_operator_channels(["dingtalk"])
    client = _client()
    for enabled in (True, False, True):
        response = client.post("/v1/fusion/prefs", json={"key": "NOTIFY_DINGTALK", "enabled": enabled})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["operator_enabled"] is True
        assert body["user_enabled"] is enabled


def test_feature_key_still_returns_403_even_when_the_user_tries_to_close_it():
    """功能键的既有判定不动：运营层为关时连「关」也 403 —— 这一轮的放宽只针对通知键。"""
    _set_operator(DOUBLE_LAYER_KEYS, False)

    response = _client().post("/v1/fusion/prefs", json={"key": "FUSION_ENABLE_PICKER", "enabled": False})

    assert response.status_code == 403
    assert "运营端未开启" in response.json()["detail"]
    assert fusion_db.fetch_all("SELECT * FROM user_fusion_prefs") == []


# ── 条3：用户级推送地址进链路 + 运营层开关只决定上线 ──────────────────

USER_DINGTALK = "https://oapi.dingtalk.com/robot/send?access_token=user-own"
OPERATOR_DINGTALK = "https://oapi.dingtalk.com/robot/send?access_token=operator-global"


def test_notify_targets_returns_the_users_own_decrypted_webhooks():
    """钉钉 / 飞书返回本账号自己的解密地址，不是运营端全局那一条。"""
    from api.fusion.prefs import notify_targets

    _users_table([("user-a", "a@example.com")])
    _llm_configs_table([("user-a", USER_DINGTALK, "https://open.feishu.cn/open-apis/bot/v2/hook/user")])

    targets = notify_targets("user-a")
    assert targets["dingtalk"] == USER_DINGTALK
    assert targets["feishu"].endswith("/user")
    # 企业微信仍是运营层地址（不在这两列里）
    assert targets["wecom"] is None


def test_notify_targets_keep_webhooks_empty_when_the_user_never_filled_them():
    from api.fusion.prefs import notify_targets

    _users_table([("user-a", "a@example.com")])
    _llm_configs_table([("user-a", "", "")])

    targets = notify_targets("user-a")
    assert targets["dingtalk"] is None
    assert targets["feishu"] is None


def test_dingtalk_delivery_prefers_the_per_call_webhook_over_the_operator_address(monkeypatch):
    """① 本账号填了地址：本次投递打的是它，不是运营层全局地址。"""
    recorder = _WebhookRecorder()
    monkeypatch.setattr("requests.post", recorder)

    adapter = DingtalkAdapter(_webhook_config("dingtalk", OPERATOR_DINGTALK))
    assert adapter.send("标题", "内容", webhook=USER_DINGTALK) is True
    assert recorder.calls[0]["url"] == USER_DINGTALK


def test_dingtalk_falls_back_to_the_operator_webhook_when_the_user_has_no_address(monkeypatch):
    """② 本账号没填 + 运营层有地址：明确取「回落运营层」这一条，并测到实际 URL。"""
    recorder = _WebhookRecorder()
    monkeypatch.setattr("requests.post", recorder)

    adapter = DingtalkAdapter(_webhook_config("dingtalk", OPERATOR_DINGTALK))
    assert adapter.send("标题", "内容") is True
    assert recorder.calls[0]["url"] == OPERATOR_DINGTALK


def test_feishu_delivery_also_honors_the_per_call_webhook(monkeypatch):
    recorder = _WebhookRecorder({"code": 0})
    monkeypatch.setattr("requests.post", recorder)
    adapter = FeishuAdapter(
        _webhook_config("feishu", "https://open.feishu.cn/open-apis/bot/v2/hook/operator")
    )
    assert adapter.send("标题", "内容", webhook="https://open.feishu.cn/open-apis/bot/v2/hook/user") is True
    assert recorder.calls[0]["url"].endswith("/user")


def test_notify_operator_explicit_off_wins_even_when_the_unified_list_contains_the_channel():
    """运营层显式 false = 该通道不上线：名单里还有这个名字也不许把它顶回开启。"""
    config = FusionConfig(
        {
            CHANNELS_SWITCH_KEY: "dingtalk",
            "FUSION_NOTIFY_DINGTALK_ENABLED": "false",
            "FUSION_DINGTALK_WEBHOOK": OPERATOR_DINGTALK,
        }
    )
    router = NotificationRouter(config)
    assert router.channel_states()["dingtalk"]["switched_on"] is False
    assert "dingtalk" not in router.enabled_channels


def test_user_scoped_channels_are_marked_and_keep_the_three_column_shape():
    """钉钉 / 飞书标记为用户级；每通道仍是既有三列（新增标记放在顶层名单）。"""
    router = NotificationRouter(_webhook_config("dingtalk", OPERATOR_DINGTALK))
    assert router.user_scoped_channels == ["dingtalk", "feishu"]
    status = router.status()
    assert set(status["channels"]["dingtalk"]) == {"switched_on", "configured", "enabled"}
    assert status["user_scoped"] == ["dingtalk", "feishu"]


def test_monitor_alert_delivers_to_the_users_webhook_not_the_operator_one(monkeypatch):
    """集成读法：本账号有地址时，record_events 的实发 URL 是本账号那一条。"""
    from fusion.monitor import alert

    _users_table([("user-a", "a@example.com")])
    _llm_configs_table([("user-a", USER_DINGTALK, "")])
    recorder = _WebhookRecorder()
    monkeypatch.setattr("requests.post", recorder)
    router = NotificationRouter(_webhook_config("dingtalk", OPERATOR_DINGTALK))

    alert.record_events("user-a", dict(WATCH), _hits(), dict(QUOTE), router=router)

    assert [call["url"] for call in recorder.calls] == [USER_DINGTALK]


def test_monitor_alert_falls_back_to_the_operator_webhook_without_a_user_address(monkeypatch):
    """集成读法：本账号没填时回落运营层地址（选定的降级口径）。"""
    from fusion.monitor import alert

    _users_table([("user-a", "a@example.com")])
    _llm_configs_table([("user-a", "", "")])
    recorder = _WebhookRecorder()
    monkeypatch.setattr("requests.post", recorder)
    router = NotificationRouter(_webhook_config("dingtalk", OPERATOR_DINGTALK))

    alert.record_events("user-a", dict(WATCH), _hits(), dict(QUOTE), router=router)

    assert [call["url"] for call in recorder.calls] == [OPERATOR_DINGTALK]


def test_monitor_alert_sends_nothing_when_the_operator_keeps_the_channel_offline(monkeypatch):
    """运营层关闭 = 整路不投递；用户填了地址也不能越过「未上线」。"""
    from fusion.monitor import alert

    _users_table([("user-a", "a@example.com")])
    _llm_configs_table([("user-a", USER_DINGTALK, "")])
    recorder = _WebhookRecorder()
    monkeypatch.setattr("requests.post", recorder)
    router = NotificationRouter(_webhook_config("dingtalk", OPERATOR_DINGTALK, enabled=False))

    alert.record_events("user-a", dict(WATCH), _hits(), dict(QUOTE), router=router)

    assert recorder.calls == []


def test_operator_saved_empty_list_beats_a_legacy_environment_value(monkeypatch):
    """运营端显式清空名单后，宿主环境里一条遗留的 FUSION_NOTIFY_CHANNELS 不许把它顶回来。"""
    monkeypatch.setenv(CHANNELS_SWITCH_KEY, "dingtalk")
    config = FusionConfig({CHANNELS_SWITCH_KEY: "", "FUSION_DINGTALK_WEBHOOK": OPERATOR_DINGTALK})
    assert DingtalkAdapter(config).switched_on is False


def test_user_webhook_decrypts_values_written_before_the_key_switch(monkeypatch):
    """TA_APP_SECRET_KEY 上线前写入的地址：回退默认密钥解出来，不许无声回落运营层。"""
    from sqlalchemy import text

    from api.services.auth_service import encrypt_secret

    monkeypatch.delenv("TA_APP_SECRET_KEY", raising=False)
    legacy = encrypt_secret(USER_DINGTALK)
    monkeypatch.setenv("TA_APP_SECRET_KEY", "new-secret-after-migration")

    with fusion_db.get_engine().begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS user_llm_configs"))
        conn.execute(
            text(
                "CREATE TABLE user_llm_configs ("
                "user_id VARCHAR(36) PRIMARY KEY, "
                "dingtalk_webhook_encrypted TEXT, "
                "feishu_webhook_encrypted TEXT)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO user_llm_configs "
                "(user_id, dingtalk_webhook_encrypted, feishu_webhook_encrypted) "
                "VALUES (:user_id, :dingtalk, NULL)"
            ),
            {"user_id": "user-a", "dingtalk": legacy},
        )

    from api.fusion.prefs import notify_targets

    assert notify_targets("user-a")["dingtalk"] == USER_DINGTALK
