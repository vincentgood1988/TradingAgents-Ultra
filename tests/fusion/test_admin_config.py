"""配置中心验收：分组结构、密文掩码、掩码不改值、导出排除密文、回显双门禁与 SMTP 键回退。"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text

from admin import store, sysconfig

from admin_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    SUPER_EMAIL,
    auth_headers,
    billing_engine,
    client,
    grant_permissions,
    super_account,
)

SYS_CONFIG_ONLY = json.dumps(["sys_config"])
USER_MGMT_ONLY = json.dumps(["user_mgmt"])
SMTP_PASS = "Smtp-Pass-2026!"
GROUP_LABELS = [
    ("datasource", "数据源凭据与参数"),
    ("model", "平台兜底模型接入"),
    ("proxy", "代理IP配置"),
    ("broker", "券商通道"),
    ("switches", "功能开关"),
    ("quota", "免费期配额"),
    ("notify", "通知通道与告警策略"),
    ("polling", "采集与轮询参数"),
    ("trading", "交易与风控"),
    ("data_chain", "数据源降级链"),
    ("longhubang", "龙虎榜"),
    ("sector", "板块轮动"),
    ("macro", "宏观周期"),
    ("monitor", "盯盘与择时"),
    ("site", "站点与链接"),
]
SMTP_LABELS = ["SMTP 服务器", "端口", "加密方式", "发件邮箱", "登录账号", "登录口令"]
SMS_LABELS = [
    "服务商",
    "AccessKey ID",
    "AccessKey Secret",
    "短信签名",
    "验证码模板 ID",
    "告警模板 ID",
    "SdkAppId（腾讯云）",
]
BROKER_KEYS = ("BROKER_NAME", "BROKER_BASE_URL")
SMTP_KEYS = ("MAIL_HOST", "MAIL_PORT", "MAIL_SSL", "MAIL_FROM", "MAIL_USER", "MAIL_PASS")
SMS_KEYS = (
    "SMS_PROVIDER",
    "SMS_ACCESS_KEY_ID",
    "SMS_ACCESS_KEY_SECRET",
    "SMS_SIGN_NAME",
    "SMS_TEMPLATE_CODE",
    "SMS_TEMPLATE_ALERT",
    "SMS_SDK_APP_ID",
)


def fusion_rows(key: str, engine=None):
    from fusion import db as fusion_db

    # 列名 ``key`` / ``value`` 都是 MySQL 保留字，取值一律反引号（宽松的库上不写也能跑，真库不行）。
    return fusion_db.fetch_all(
        "SELECT `key`, `value`, updated_at FROM fusion_config WHERE `key` = :key",
        {"key": key},
        engine=engine,
    )


def set_echo(engine, enabled: bool) -> None:
    # 凭据回显已从「日志与审计」分组并进「功能开关」：写入仍走同一个可读写开关。
    sysconfig.save_group("switches", {"FUSION_CREDENTIAL_ECHO": "true" if enabled else "false"}, actor=SUPER_EMAIL)


def secret_row(key: str):
    return store.config_get(sysconfig.SECRET_PREFIX + key)


def items_of(group: dict) -> dict:
    return {item["key"]: item for item in group["items"]}


# ── 一、结构 ─────────────────────────────────────────────────

def test_groups_carry_the_reference_labels(client, auth_headers, super_account):
    response = client.get("/admin/api/config", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert [(group["key"], group["label"]) for group in body["groups"]] == GROUP_LABELS
    assert body["masked"] == sysconfig.MASK
    assert body["secret_count"] == len(sysconfig.secret_keys())
    assert body["viewer"]["email"] == SUPER_EMAIL


#: 运行期在读的业务参数键：必须出现在运营端配置页，且默认值与读取层一致。
RUNTIME_KEYS_BY_GROUP = {
    "trading": (
        "FUSION_TRADE_MODE",
        "FUSION_TRADE_MAX_ORDER",
        "FUSION_TRADE_MAX_DAILY",
        "FUSION_AUTO_POSITION_SIZE_PCT_MAX",
        "FUSION_AUTO_DAILY_ORDER_LIMIT",
    ),
    # 三张旧卡只留业务参数；链统一在「数据源降级链」卡片
    "data_chain": ("FUSION_DATA_CHAIN",),
    "longhubang": ("FUSION_LONGHUBANG_TOP_N",),
    "sector": ("FUSION_SECTOR_TOP_N",),
    "macro": ("FUSION_MACRO_STALE_DAYS",),
    "monitor": ("FUSION_MONITOR_SESSION",),
}


def test_operator_center_lists_the_runtime_keys_with_their_defaults(client, auth_headers, super_account):
    from fusion.config import loader

    body = client.get("/admin/api/config", headers=auth_headers).json()
    groups = {group["key"]: group for group in body["groups"]}
    for group_key, keys in RUNTIME_KEYS_BY_GROUP.items():
        items = items_of(groups[group_key])
        for key in keys:
            assert key in items, key
            assert items[key]["default"] == loader.DEFAULT_ENV[key], key
            assert items[key]["secret"] is False, key
            assert items[key]["readonly"] is False, key


# ── 一之二、功能开关组：20 行（T2-6、T5-2）与高危项出厂关闭（§13.2） ──────

#: 功能开关组的 20 个键：11 行旧清单（含佣金分档与试用计入佣金）+ 默认佣金比例 + 运营端二次验证
#: + 凭据回显（V4-11 从「日志与审计」分组并进来）+ 6 个实采开关。
SWITCH_GROUP_KEYS = {
    sysconfig.COMMISSION_TIERS_KEY,
    sysconfig.COMMISSION_TRIAL_COUNTED_KEY,
    sysconfig.COMMISSION_DEFAULT_RATIO_KEY,
    "FUSION_ENABLE_PICKER",
    "FUSION_ENABLE_LONGHUBANG",
    "FUSION_ENABLE_SECTOR",
    "FUSION_ENABLE_MACRO",
    "FUSION_ENABLE_NEWSFLOW",
    "FUSION_ENABLE_MONITOR",
    "FUSION_ENABLE_BATCH",
    "FUSION_ENABLE_TRADING",
    "FUSION_AUTO_EXECUTE",
    "FUSION_ADMIN_TOTP_REQUIRED",
    "FUSION_CREDENTIAL_ECHO",
    "FUSION_NEWS_LIVE",
    "FUSION_SECTOR_LIVE",
    "FUSION_MARKET_LIVE",
    "FUSION_MACRO_LIVE",
    "FUSION_MONITOR_LIVE",
    "FUSION_ACTIVITY_LIVE",
}
#: 出厂值维持开启的 8 个功能开关（含实盘交易；§13.2 只留自动执行为高危关闭项）。
ON_BY_DEFAULT_SWITCHES = (
    "FUSION_ENABLE_PICKER",
    "FUSION_ENABLE_LONGHUBANG",
    "FUSION_ENABLE_SECTOR",
    "FUSION_ENABLE_MACRO",
    "FUSION_ENABLE_NEWSFLOW",
    "FUSION_ENABLE_MONITOR",
    "FUSION_ENABLE_BATCH",
    "FUSION_ENABLE_TRADING",
)
LIVE_SWITCH_KEYS = (
    "FUSION_NEWS_LIVE",
    "FUSION_SECTOR_LIVE",
    "FUSION_MARKET_LIVE",
    "FUSION_MACRO_LIVE",
    "FUSION_MONITOR_LIVE",
    "FUSION_ACTIVITY_LIVE",
)


def test_switch_group_carries_twenty_rows_including_the_live_switches(client, auth_headers, super_account):
    group = client.get("/admin/api/config/switches", headers=auth_headers).json()["group"]
    items = items_of(group)
    assert len(items) == 20
    assert set(items) == SWITCH_GROUP_KEYS
    assert all(items[key]["readonly"] is False for key in items)


def test_default_ratio_row_is_an_integer_with_the_factory_value(client, auth_headers, super_account):
    """默认佣金比例是数值项：万分比、0–10000、出厂 2000（20%），未落库时回显的也是它。"""
    group = client.get("/admin/api/config/switches", headers=auth_headers).json()["group"]
    item = items_of(group)[sysconfig.COMMISSION_DEFAULT_RATIO_KEY]
    assert item["type"] == "integer"
    assert item["secret"] is False
    assert (item["min"], item["max"]) == (0, 10000)
    assert item["default"] == "2000"
    assert item["value"] == 2000


def test_live_switch_rows_copy_the_registry_label_and_description():
    """6 个实采键的文案只有一份：运营端声明与注册表逐字相等，不另编一套。"""
    from fusion.config import registry

    specs = sysconfig.item_specs()
    for key in LIVE_SWITCH_KEYS:
        spec = registry.CONFIG_ITEMS[key]
        assert specs[key]["label"] == spec["label"], key
        assert specs[key]["description"] == spec["description"], key
        assert specs[key]["type"] == "boolean", key
        assert specs[key]["readonly"] is False, key


def test_high_risk_switch_stays_writable_and_default_off(client, auth_headers, super_account):
    """§13.2：自动执行出厂关闭，但运营端入口保留、可改（不置只读、不删行）。"""
    from fusion.config import registry, reload_config

    registry.clear_overrides()
    reload_config()
    group = client.get("/admin/api/config/switches", headers=auth_headers).json()["group"]
    items = items_of(group)
    key = "FUSION_AUTO_EXECUTE"
    assert key in items, key
    assert items[key]["readonly"] is False, key
    assert items[key]["default"] == "false", key
    assert items[key]["value"] is False, key
    # 其余 8 个功能开关（含实盘交易）的出厂值维持开启
    for key in ON_BY_DEFAULT_SWITCHES:
        assert items[key]["value"] is True, key


def test_live_switch_can_be_turned_off_from_the_console(client, auth_headers, super_account):
    from fusion.config import registry, reload_config

    registry.clear_overrides()
    response = client.put(
        "/admin/api/config/switches",
        json={"values": {"FUSION_NEWS_LIVE": False}},
        headers=auth_headers,
    )
    assert response.status_code == 200
    assert fusion_rows("FUSION_NEWS_LIVE")[0]["value"] == "false"
    assert registry.load_overrides()["FUSION_NEWS_LIVE"] == "false"
    assert items_of(response.json()["group"])["FUSION_NEWS_LIVE"]["value"] is False
    registry.clear_overrides()
    reload_config()


def test_broker_group_owns_the_two_channel_items(client, auth_headers, super_account):
    group = client.get("/admin/api/config/broker", headers=auth_headers).json()["group"]
    items = items_of(group)
    # 券商两项：固定枚举 + 客户端数据目录；旧的两个接口凭据键已删，故 BROKER_ 前缀只剩这两项。
    assert list(items) == list(BROKER_KEYS)
    assert items["BROKER_NAME"]["type"] == "select"
    assert [option["value"] for option in items["BROKER_NAME"]["options"]] == list(sysconfig.BROKERS)
    assert items["BROKER_NAME"]["value"] == sysconfig.DEFAULT_BROKER
    assert items["BROKER_BASE_URL"]["type"] == "text"
    assert items["BROKER_BASE_URL"]["value"] == sysconfig.BROKERS[sysconfig.DEFAULT_BROKER]["base_url"]

    # 拆分后「订阅到期禁用清单」并进 quota 组；邮箱六项与短信七项都归通知分组。
    quota = items_of(client.get("/admin/api/config/quota", headers=auth_headers).json()["group"])
    assert "READONLY_DISABLED_CAPABILITIES" in quota
    assert set(items).isdisjoint(SMTP_KEYS)
    assert set(items).isdisjoint(SMS_KEYS)

    notify_items = items_of(client.get("/admin/api/config/notify", headers=auth_headers).json()["group"])
    assert set(SMTP_KEYS) <= set(notify_items)
    assert [notify_items[key]["label"] for key in SMTP_KEYS] == SMTP_LABELS
    # 短信七项已整块迁到通知组：键集合与标签逐项对齐。
    assert set(SMS_KEYS) <= set(notify_items)
    assert [notify_items[key]["label"] for key in SMS_KEYS] == SMS_LABELS
    # 七项与 SMTP 六项均已全部可写：不再带「不可配置」标记，也不再带「不可配置理由」。
    assert all(notify_items[key].get("unavailable") in (None, False) for key in ("SMS_PROVIDER", "SMS_ACCESS_KEY_SECRET"))
    assert all(notify_items[key].get("unavailable_reason") in (None, "") for key in SMS_KEYS + SMTP_KEYS)


def test_proxy_group_is_the_third_system_card_with_four_items(client, auth_headers, super_account):
    group = client.get("/admin/api/config/proxy", headers=auth_headers).json()["group"]
    assert (group["label"], group["section"], group["section_label"], group["order"]) == (
        "代理IP配置",
        "system",
        "系统参数",
        30,
    )
    items = items_of(group)
    assert list(items) == ["PROXY_ENABLED", "PROXY_API_URL", "PROXY_API_KEY", "PROXY_FETCH_INTERVAL"]
    assert (items["PROXY_ENABLED"]["type"], items["PROXY_ENABLED"]["default"]) == ("boolean", "false")
    assert (items["PROXY_API_URL"]["default"], items["PROXY_FETCH_INTERVAL"]["default"]) == ("", "300")
    assert items["PROXY_API_KEY"]["secret"] is True
    assert items["PROXY_API_KEY"]["value"] == sysconfig.MASK


def test_proxy_items_save_to_the_right_tables(client, auth_headers, super_account):
    response = client.put(
        "/admin/api/config/proxy",
        json={
            "values": {
                "PROXY_ENABLED": True,
                "PROXY_API_URL": "https://proxy.example/api",
                "PROXY_API_KEY": "proxy-key-2026",
                "PROXY_FETCH_INTERVAL": "600",
            }
        },
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text
    assert fusion_rows("PROXY_ENABLED")[0]["value"] == "true"
    assert fusion_rows("PROXY_API_URL")[0]["value"] == "https://proxy.example/api"
    assert fusion_rows("PROXY_FETCH_INTERVAL")[0]["value"] == "600"
    cipher = secret_row("PROXY_API_KEY")
    assert cipher and "proxy-key-2026" not in cipher
    from api.services import auth_service

    assert auth_service.decrypt_secret(cipher) == "proxy-key-2026"



def test_smtp_fields_use_the_backend_keys( client, auth_headers, super_account):
    group = client.get("/admin/api/config/notify", headers=auth_headers).json()["group"]
    items = items_of(group)
    assert items["MAIL_HOST"]["aliases"] == ["MAIL_HOST", "MAIL_SERVER", "SMTP_HOST"]
    assert items["MAIL_PORT"]["aliases"] == ["MAIL_PORT", "SMTP_PORT"]
    assert items["MAIL_FROM"]["aliases"] == ["MAIL_FROM", "SMTP_FROM"]
    assert items["MAIL_USER"]["aliases"] == ["MAIL_USER", "MAIL_USERNAME", "SMTP_USER"]
    assert items["MAIL_PASS"]["aliases"] == ["MAIL_PASS", "MAIL_PASSWORD", "SMTP_PASSWORD"]
    assert items["MAIL_SSL"]["aliases"] == ["MAIL_SSL", "MAIL_STARTTLS"]
    assert [option["value"] for option in items["MAIL_SSL"]["options"]] == list(sysconfig.SSL_OPTIONS)


# ── 二、掩码与掩码不改值 ────────────────────────────────────

def test_every_secret_item_is_masked_and_plaintext_never_leaks(client, auth_headers, super_account):
    sysconfig.save_group("notify", {"MAIL_PASS": SMTP_PASS}, actor=SUPER_EMAIL)
    raw = client.get("/admin/api/config", headers=auth_headers).text
    assert SMTP_PASS not in raw
    assert secret_row("MAIL_PASS") not in raw
    body = client.get("/admin/api/config", headers=auth_headers).json()
    for group in body["groups"]:
        for item in group["items"]:
            if item["secret"]:
                assert item["value"] == sysconfig.MASK
                assert isinstance(item["configured"], bool)
            else:
                assert item["value"] != sysconfig.MASK


def test_mask_placeholder_keeps_the_stored_value(client, auth_headers, billing_engine, super_account):
    sysconfig.save_group("notify", {"MAIL_PASS": SMTP_PASS}, actor=SUPER_EMAIL)
    cipher_before = secret_row("MAIL_PASS")
    response = client.put(
        "/admin/api/config/notify",
        json={"values": {"MAIL_PASS": sysconfig.MASK, "MAIL_HOST": "smtp.qq.com"}},
        headers=auth_headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["skipped"] == ["MAIL_PASS"]
    assert body["saved"] == 1
    assert secret_row("MAIL_PASS") == cipher_before
    from api.services import auth_service

    assert auth_service.decrypt_secret(cipher_before) == SMTP_PASS
    assert fusion_rows("MAIL_HOST")[0]["value"] == "smtp.qq.com"


def test_nonsecret_items_land_in_the_fusion_overlay(client, auth_headers, super_account):
    response = client.put(
        "/admin/api/config/datasource",
        json={"values": {"FUSION_FETCH_TIMEOUT_SEC": "25"}},
        headers=auth_headers,
    )
    assert response.status_code == 200
    assert fusion_rows("FUSION_FETCH_TIMEOUT_SEC")[0]["value"] == "25"
    from fusion.config import registry

    assert registry.load_overrides()["FUSION_FETCH_TIMEOUT_SEC"] == "25"


def test_secret_items_are_encrypted_in_the_secret_table(client, auth_headers, super_account):
    sysconfig.save_group("notify", {"MAIL_PASS": SMTP_PASS}, actor=SUPER_EMAIL)
    cipher = secret_row("MAIL_PASS")
    assert cipher and SMTP_PASS not in cipher
    assert store.config_get_many(sysconfig.SECRET_PREFIX).get("sysconfig.MAIL_PASS") == cipher


# ── 凭据拒收：非密通道不接受凭据键 ──────────────────────────
#
# 正常请求由 ``save_group`` / ``import_payload`` 把凭据分流进 ``secrets``，这里直接调写库函数，
# 模拟「上游把凭据键塞进 plain」：注册表判定的键（TA_API_KEY）与只登记在运营端的凭据键（MAIL_PASS）
# 各测一条，两条来源都必须被拦住。
@pytest.mark.parametrize("key", ["TA_API_KEY", "MAIL_PASS"])
def test_credential_item_in_plain_is_refused_before_any_row_is_written(billing_engine, key):
    from fastapi import HTTPException

    from fusion.config import registry

    # 显式指定引擎：全局引擎被同目录的 autouse 夹具换来换去，这里要读的就是这次写入的那台库。
    with pytest.raises(HTTPException) as caught:
        sysconfig._write_values(
            {key: "leak-me", "MAIL_HOST": "smtp.qq.com"},
            {"MAIL_PASS": SMTP_PASS},
            engine=billing_engine,
        )
    assert caught.value.status_code == 400
    assert caught.value.detail.startswith("凭据项必须走密文通道，不得写入覆盖层")
    assert key in caught.value.detail
    # 整批拒收：覆盖层与密文表都不留半写状态。
    assert fusion_rows(key, billing_engine) == []
    assert fusion_rows("MAIL_HOST", billing_engine) == []
    assert registry.load_overrides(billing_engine).get(key) is None
    assert secret_row("MAIL_PASS") is None


def test_nonsecret_plain_write_still_lands_after_the_guard(billing_engine):
    sysconfig._write_values({"MAIL_HOST": "smtp.qq.com"}, {}, engine=billing_engine)
    assert fusion_rows("MAIL_HOST", billing_engine)[0]["value"] == "smtp.qq.com"


# ── 三、导出排除密文 ────────────────────────────────────────

def test_export_excludes_every_secret_item(client, auth_headers, super_account):
    sysconfig.save_group("notify", {"MAIL_PASS": SMTP_PASS}, actor=SUPER_EMAIL)
    response = client.post("/admin/api/config/export", json={}, headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    content = body["content"]
    for key in sysconfig.secret_keys():
        assert key not in content
    assert body["excluded_secrets"] == len(sysconfig.secret_keys())
    payload = json.loads(content)
    assert payload["keys"] == len(sysconfig.item_specs()) - len(sysconfig.secret_keys())
    assert SMTP_PASS not in content
    assert "groups" in payload


# ── 四、回显双门禁 ──────────────────────────────────────────

def test_reveal_needs_super_admin_not_just_sys_config(billing_engine, client, auth_headers):
    grant_permissions(billing_engine, SYS_CONFIG_ONLY)
    sysconfig.save_group("notify", {"MAIL_PASS": SMTP_PASS}, actor=SUPER_EMAIL)
    set_echo(billing_engine, True)
    assert client.post("/admin/api/config/MAIL_PASS/reveal", headers=auth_headers).status_code == 404


def test_reveal_is_refused_while_the_echo_switch_is_off(client, auth_headers, super_account):
    sysconfig.save_group("notify", {"MAIL_PASS": SMTP_PASS}, actor=SUPER_EMAIL)
    set_echo(None, False)
    response = client.post("/admin/api/config/MAIL_PASS/reveal", headers=auth_headers)
    assert response.status_code == 403
    assert "FUSION_CREDENTIAL_ECHO" in response.json()["detail"]
    assert SMTP_PASS not in response.text


def test_reveal_returns_plaintext_when_both_gates_pass(client, auth_headers, billing_engine, super_account):
    sysconfig.save_group("notify", {"MAIL_PASS": SMTP_PASS}, actor=SUPER_EMAIL)
    set_echo(None, True)
    before = len(
        [row for row in store.fetch_all("SELECT * FROM admin_audit_log ORDER BY id") if row["action"] == "admin.sysconfig.reveal"]
    )
    response = client.post("/admin/api/config/MAIL_PASS/reveal", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["value"] == SMTP_PASS
    assert body["key"] == "MAIL_PASS"
    rows = [row for row in store.fetch_all("SELECT * FROM admin_audit_log ORDER BY id") if row["action"] == "admin.sysconfig.reveal"]
    assert len(rows) == before + 1
    blob = json.dumps(rows[-1], ensure_ascii=False)
    assert SMTP_PASS not in blob
    assert secret_row("MAIL_PASS") not in blob


def test_reveal_on_a_non_secret_item_is_rejected(client, auth_headers, super_account):
    set_echo(None, True)
    assert client.post("/admin/api/config/MAIL_HOST/reveal", headers=auth_headers).status_code == 400


# ── 五、SMTP 键回退与加密方式判定 ───────────────────────────

def test_smtp_host_falls_back_over_the_three_keys(client, auth_headers, super_account):
    from fusion.config import registry

    registry.save_overrides({"MAIL_SERVER": "smtp-legacy.example.com"})
    group = client.get("/admin/api/config/notify", headers=auth_headers).json()["group"]
    assert items_of(group)["MAIL_HOST"]["value"] == "smtp-legacy.example.com"
    registry.save_overrides({"MAIL_HOST": "smtp.qq.com"})
    group = client.get("/admin/api/config/notify", headers=auth_headers).json()["group"]
    assert items_of(group)["MAIL_HOST"]["value"] == "smtp.qq.com"


def test_smtp_port_defaults_to_587_and_465_means_ssl(client, auth_headers, super_account):
    assert sysconfig.resolved()["MAIL_PORT"] == 587
    assert sysconfig.resolved()["MAIL_SSL"] == "STARTTLS"
    from fusion.config import registry

    registry.save_overrides({"MAIL_PORT": "465"})
    assert sysconfig.resolved()["MAIL_SSL"] == "SSL"


def test_encryption_choice_writes_both_switch_keys(client, auth_headers, super_account):
    response = client.put(
        "/admin/api/config/notify", json={"values": {"MAIL_SSL": "不加密"}}, headers=auth_headers
    )
    assert response.status_code == 200
    from fusion.config import registry

    overrides = registry.load_overrides()
    assert overrides["MAIL_SSL"] == "false"
    assert overrides["MAIL_STARTTLS"] == "false"
    assert sysconfig.resolved()["MAIL_SSL"] == "不加密"
    client.put("/admin/api/config/notify", json={"values": {"MAIL_SSL": "SSL"}}, headers=auth_headers)
    overrides = registry.load_overrides()
    assert overrides["MAIL_SSL"] == "true"
    assert overrides["MAIL_STARTTLS"] == "false"


# ── 六、导入、校验与权限 ────────────────────────────────────

def test_import_writes_known_keys_and_reports_ignored_ones(client, auth_headers, super_account):
    content = json.dumps(
        {
            "groups": {
                "datasource": {"FUSION_FETCH_TIMEOUT_SEC": 20, "NOT_A_REAL_KEY": "x"},
                "notify": {"MAIL_PASS": SMTP_PASS},
            }
        }
    )
    response = client.post("/admin/api/config/import", json={"content": content}, headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["saved"] == 2
    assert body["ignored"] == ["NOT_A_REAL_KEY"]
    assert fusion_rows("FUSION_FETCH_TIMEOUT_SEC")[0]["value"] == "20"
    assert secret_row("MAIL_PASS")


def test_import_rejects_broken_json(client, auth_headers, super_account):
    response = client.post("/admin/api/config/import", json={"content": "{not json"}, headers=auth_headers)
    assert response.status_code == 400


def test_wrong_group_key_and_unknown_group_are_rejected(client, auth_headers, super_account):
    wrong = client.put("/admin/api/config/switches", json={"values": {"MAIL_PASS": "x"}}, headers=auth_headers)
    assert wrong.status_code == 400
    assert client.get("/admin/api/config/nope", headers=auth_headers).status_code == 404


def test_config_endpoints_need_sys_config(billing_engine, client, auth_headers):
    grant_permissions(billing_engine, USER_MGMT_ONLY)
    assert client.get("/admin/api/config", headers=auth_headers).status_code == 404
    assert client.put("/admin/api/config/switches", json={"values": {"FUSION_LOG_OUTPUT": "masked"}}, headers=auth_headers).status_code == 404
    assert client.post("/admin/api/config/export", json={}, headers=auth_headers).status_code == 404


# ── 七、从用户端迁来的两组：全键可改、写入即落覆盖层 ────────────────

MIGRATED_DATA = {
    "FUSION_TDX_ENDPOINT",
    "FUSION_TUSHARE_TOKEN",
    "FUSION_WENCAI_COOKIE",
    "FUSION_FETCH_TIMEOUT_SEC",
    "FUSION_SPOT_CACHE_TTL_SEC",
    "FUSION_MACRO_RETRIES",
    "FUSION_MACRO_RETRY_DELAY_SEC",
    "FUSION_NEWS_INTERVAL_SEC",
    "FUSION_NEWS_ITEMS_PER_PLATFORM",
    "FUSION_MONITOR_INTERVAL_SEC",
    "FUSION_MARKET_ARBR_SYMBOL",
    "FUSION_MARKET_ARBR_PERIOD",
    "FUSION_MARKET_INDEX_SYMBOL",
    "FUSION_SENTIMENT_FLOW_WEIGHT",
    "FUSION_SENTIMENT_PLATFORM_WEIGHT",
    "FUSION_SENTIMENT_KEYWORD_WEIGHT",
    "FUSION_AUTO_FAILOVER",
    "FUSION_MACRO_FORECAST",
    "FUSION_CREDENTIAL_ECHO",
}
MIGRATED_NOTIFY = {
    "FUSION_NOTIFY_CHANNELS",
    "FUSION_NOTIFY_EMAIL_ENABLED",
    "FUSION_NOTIFY_WECOM_ENABLED",
    "FUSION_NOTIFY_WECOM_WEBHOOK",
    "FUSION_NOTIFY_DINGTALK_ENABLED",
    "FUSION_DINGTALK_WEBHOOK",
    "FUSION_DINGTALK_KEYWORD",
    "FUSION_NOTIFY_FEISHU_ENABLED",
    "FUSION_FEISHU_WEBHOOK",
    "FUSION_NOTIFY_SMS_ENABLED",
    *SMS_KEYS,
    "FUSION_NOTIFY_TIMEOUT_SEC",
}


def test_operator_center_edits_every_key_of_the_two_migrated_groups(client, auth_headers, super_account):
    from fusion.config import registry

    covered = set(sysconfig.item_specs())
    for keys in (MIGRATED_DATA, MIGRATED_NOTIFY):
        assert keys - covered == set()
    for key in MIGRATED_DATA | MIGRATED_NOTIFY:
        spec = sysconfig.item_spec(key)
        assert spec is not None, key
        # 组内额外项（短信开关与 SMS 七项）不写 ``readonly`` 键，缺省即「非只读」，
        # 与 ``public_item`` 的 ``bool(spec.get("readonly", False))`` 同一口径。
        assert not spec.get("readonly", False), key

    # 可写性的实证（不只断言键存在）：短信开关与同组字段保存后，接口回显与覆盖层读回一致。
    writable = {
        "FUSION_NOTIFY_SMS_ENABLED": "true",
        "FUSION_NOTIFY_WECOM_ENABLED": "false",
        "FUSION_NOTIFY_TIMEOUT_SEC": "12",
    }
    response = client.put("/admin/api/config/notify", json={"values": writable}, headers=auth_headers)
    assert response.status_code == 200
    saved = items_of(response.json()["group"])
    assert saved["FUSION_NOTIFY_SMS_ENABLED"]["value"] is True
    assert saved["FUSION_NOTIFY_WECOM_ENABLED"]["value"] is False
    assert saved["FUSION_NOTIFY_TIMEOUT_SEC"]["value"] == 12
    assert fusion_rows("FUSION_NOTIFY_SMS_ENABLED")[0]["value"] == "true"
    assert registry.resolve()["FUSION_NOTIFY_WECOM_ENABLED"] is False

    # 短信七项已可写：声明在通知组里、界面不再灰显，item_spec 里也不该再有 unavailable 标记。
    for key in SMS_KEYS:
        assert sysconfig.item_spec(key).get("unavailable") in (None, False), key


def test_notify_group_has_no_recipient_item_and_refuses_writes(client, auth_headers, super_account):
    """收件人项已从通知组删除：键不在配置模型里，写它一律 400 且不落覆盖层。

    运营告警的收件人由运行期从运营账号表现取（启用状态的运营人员 + 超管），
    不是可手填 / 可展示的配置项。这里用「键不存在 + 写入被拒 + 覆盖层零变化」
    把「禁止手填收件人」这条安全语义钉住。
    """
    items = items_of(client.get("/admin/api/config/notify", headers=auth_headers).json()["group"])
    assert "FUSION_NOTIFY_EMAIL_TO" not in items
    assert sysconfig.item_spec("FUSION_NOTIFY_EMAIL_TO") is None

    before = overlay()
    response = client.put(
        "/admin/api/config/notify",
        json={"values": {"FUSION_NOTIFY_EMAIL_TO": "ops@example.com"}},
        headers=auth_headers,
    )
    assert response.status_code == 400
    assert "不属于该分组的配置项" in response.json()["detail"]
    assert "FUSION_NOTIFY_EMAIL_TO" not in overlay()
    assert overlay() == before


def test_notify_channels_is_a_multiselect_limited_to_the_four_names(
    client, auth_headers, super_account
):
    """启用通道：多选枚举，候选只有四个通道名；写未知名 400，写合法名照存逗号串。"""
    item = items_of(client.get("/admin/api/config/notify", headers=auth_headers).json()["group"])[
        "FUSION_NOTIFY_CHANNELS"
    ]
    assert item["type"] == "multiselect"
    assert [option["value"] for option in item["options"]] == ["email", "wecom", "dingtalk", "feishu"]

    for raw in ("email,inbox", "sms", "email,邮件"):
        response = client.put(
            "/admin/api/config/notify",
            json={"values": {"FUSION_NOTIFY_CHANNELS": raw}},
            headers=auth_headers,
        )
        assert response.status_code == 400, raw
        assert "FUSION_NOTIFY_CHANNELS" not in overlay(), raw

    accepted = client.put(
        "/admin/api/config/notify",
        json={"values": {"FUSION_NOTIFY_CHANNELS": "email, wecom,email"}},
        headers=auth_headers,
    )
    assert accepted.status_code == 200
    # 去重保序：重复写两遍只存一次
    assert fusion_rows("FUSION_NOTIFY_CHANNELS")[0]["value"] == "email,wecom"


def test_operator_center_saves_values_of_the_two_migrated_groups(client, auth_headers, super_account):
    from fusion.config import registry

    data_values = {
        "FUSION_MARKET_ARBR_SYMBOL": "510500",
        "FUSION_MARKET_INDEX_SYMBOL": "399001",
        "FUSION_SENTIMENT_FLOW_WEIGHT": "45",
        "FUSION_SENTIMENT_PLATFORM_WEIGHT": "25",
        "FUSION_SENTIMENT_KEYWORD_WEIGHT": "30",
    }
    saved = client.put("/admin/api/config/datasource", json={"values": data_values}, headers=auth_headers)
    assert saved.status_code == 200
    body = saved.json()
    assert body["saved"] == len(data_values)
    items = items_of(body["group"])
    assert items["FUSION_MARKET_ARBR_SYMBOL"]["value"] == "510500"
    assert items["FUSION_SENTIMENT_FLOW_WEIGHT"]["value"] == 45
    assert fusion_rows("FUSION_MARKET_INDEX_SYMBOL")[0]["value"] == "399001"
    assert registry.resolve()["FUSION_SENTIMENT_FLOW_WEIGHT"] == 45

    notify_saved = client.put(
        "/admin/api/config/notify",
        json={"values": {"FUSION_NOTIFY_TIMEOUT_SEC": "12", "FUSION_NOTIFY_WECOM_ENABLED": "true"}},
        headers=auth_headers,
    )
    assert notify_saved.status_code == 200
    assert notify_saved.json()["saved"] == 2
    assert fusion_rows("FUSION_NOTIFY_TIMEOUT_SEC")[0]["value"] == "12"
    assert registry.resolve()["FUSION_NOTIFY_WECOM_ENABLED"] is True

# ── 八、跨键一致性：三因子权重之和 ──────────────────────────

WEIGHT_KEYS = (
    "FUSION_SENTIMENT_FLOW_WEIGHT",
    "FUSION_SENTIMENT_PLATFORM_WEIGHT",
    "FUSION_SENTIMENT_KEYWORD_WEIGHT",
)


def stored_weights():
    """覆盖层里已经落下的三因子权重；没落过就是 None，用来判断「一项都没写」。"""
    from fusion.config import registry

    overrides = registry.load_overrides()
    return {key: overrides.get(key) for key in WEIGHT_KEYS}


def weight_payload(flow, platform, keyword):
    return {
        "FUSION_SENTIMENT_FLOW_WEIGHT": str(flow),
        "FUSION_SENTIMENT_PLATFORM_WEIGHT": str(platform),
        "FUSION_SENTIMENT_KEYWORD_WEIGHT": str(keyword),
    }


def test_weights_summing_over_hundred_are_refused_without_writing_a_single_key(client, auth_headers, super_account):
    seeded = client.put(
        "/admin/api/config/datasource", json={"values": weight_payload(45, 25, 30)}, headers=auth_headers
    )
    assert seeded.status_code == 200
    before = stored_weights()
    response = client.put(
        "/admin/api/config/datasource",
        json={
            "values": {
                **weight_payload(45, 30, 30),
                "FUSION_MARKET_ARBR_SYMBOL": "510500",
            }
        },
        headers=auth_headers,
    )
    assert response.status_code == 400
    assert "之和必须为 100" in response.json()["detail"]
    assert stored_weights() == before
    assert before["FUSION_SENTIMENT_FLOW_WEIGHT"] == "45"
    assert fusion_rows("FUSION_MARKET_ARBR_SYMBOL") == []


def test_weights_summing_to_hundred_are_saved(client, auth_headers, super_account):
    from fusion.config import registry

    response = client.put(
        "/admin/api/config/datasource", json={"values": weight_payload(50, 25, 25)}, headers=auth_headers
    )
    assert response.status_code == 200
    body = response.json()
    assert body["saved"] == 3
    assert stored_weights() == weight_payload(50, 25, 25)
    assert registry.resolve()["FUSION_SENTIMENT_FLOW_WEIGHT"] == 50


def test_changing_one_weight_alone_is_refused_by_the_sum_rule(client, auth_headers, super_account):
    before = stored_weights()
    response = client.put(
        "/admin/api/config/datasource",
        json={"values": {"FUSION_SENTIMENT_FLOW_WEIGHT": "45"}},
        headers=auth_headers,
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    # 45 落在单键 0~100 之内，单键范围判定放它过去；拒收只能来自求和判定。
    assert "之和必须为 100" in detail
    assert "当前 105" in detail
    assert stored_weights() == before


def test_single_key_bounds_are_still_enforced(client, auth_headers, super_account):
    before = stored_weights()
    response = client.put(
        "/admin/api/config/datasource",
        json={"values": {"FUSION_SENTIMENT_FLOW_WEIGHT": "120"}},
        headers=auth_headers,
    )
    assert response.status_code == 400
    assert "不得大于 100" in response.json()["detail"]
    assert stored_weights() == before


def test_import_of_weights_over_hundred_is_refused_without_writing_a_single_key(client, auth_headers, super_account):
    content = json.dumps(
        {
            "groups": {
                "datasource": {
                    **weight_payload(45, 30, 30),
                    "FUSION_FETCH_TIMEOUT_SEC": 20,
                }
            }
        }
    )
    response = client.post("/admin/api/config/import", json={"content": content}, headers=auth_headers)
    assert response.status_code == 400
    assert "之和必须为 100" in response.json()["detail"]
    assert stored_weights() == {key: None for key in WEIGHT_KEYS}
    assert fusion_rows("FUSION_FETCH_TIMEOUT_SEC") == []


def test_save_group_calls_the_shared_cross_key_judgment(monkeypatch):
    from admin.billing_store import InvalidPayload
    from fusion.config import registry, validate

    seen = {}

    def fake_cross_keys(values):
        seen.update(dict(values))
        return [{"key": "PROBE", "message": "注入的跨键判定"}]

    monkeypatch.setattr(validate, "check_cross_keys", fake_cross_keys)
    with pytest.raises(InvalidPayload) as info:
        sysconfig.save_group("datasource", {"FUSION_MARKET_ARBR_SYMBOL": "510500"})
    assert "注入的跨键判定" in str(info.value)
    assert set(WEIGHT_KEYS) <= set(seen)
    assert seen["FUSION_MARKET_ARBR_SYMBOL"] == "510500"
    assert registry.load_overrides() == {}


# ── 七、保存值必须等于运行期生效值 ──────────────────────────

#: 运行时用 ``_positive()`` / ``_state_int()`` 兜底的四道上限：0 会被静默换成出厂值。
AMOUNT_LIMIT_KEYS = (
    "FUSION_TRADE_MAX_ORDER",
    "FUSION_TRADE_MAX_DAILY",
    "FUSION_AUTO_POSITION_SIZE_PCT_MAX",
    "FUSION_AUTO_DAILY_ORDER_LIMIT",
)

#: 合法的盯盘窗口：出厂值本身也要能过同一条规则。
SESSION_OK = "0915-1130,1300-1500"
SESSION_BAD = ("930~1130", "abc", "0930-1130-1500", "2500-1130", "1130-0915")


def overlay() -> dict:
    from fusion.config import registry

    return registry.load_overrides()


def trading_items(client, auth_headers) -> dict:
    return items_of(client.get("/admin/api/config/trading", headers=auth_headers).json()["group"])


def test_amount_limit_fields_start_at_one(client, auth_headers, super_account):
    items = trading_items(client, auth_headers)
    for key in AMOUNT_LIMIT_KEYS:
        assert items[key]["min"] == 1, key


def test_zero_into_an_amount_limit_is_refused_instead_of_stored(client, auth_headers, super_account):
    for key in AMOUNT_LIMIT_KEYS:
        response = client.put(
            "/admin/api/config/trading", json={"values": {key: "0"}}, headers=auth_headers
        )
        assert response.status_code == 400, key
        assert "不得小于 1" in response.json()["detail"], key
        assert key not in overlay(), key


def test_amount_limits_still_accept_their_legal_values(client, auth_headers, super_account):
    for key, value in (
        ("FUSION_TRADE_MAX_ORDER", "1"),
        ("FUSION_TRADE_MAX_ORDER", "10000"),
        ("FUSION_TRADE_MAX_DAILY", "1"),
        ("FUSION_AUTO_POSITION_SIZE_PCT_MAX", "1"),
    ):
        response = client.put(
            "/admin/api/config/trading", json={"values": {key: value}}, headers=auth_headers
        )
        assert response.status_code == 200, (key, value)
        assert float(fusion_rows(key)[0]["value"]) == float(value)


def test_trade_mode_is_a_two_option_select(client, auth_headers, super_account):
    item = trading_items(client, auth_headers)["FUSION_TRADE_MODE"]
    assert item["type"] == "select"
    assert [option["value"] for option in item["options"]] == ["sim", "live"]
    assert item["value"] == "sim"


def test_trade_mode_refuses_values_the_runtime_would_read_as_sim(client, auth_headers, super_account):
    for raw in ("实盘", "lvie", "true"):
        response = client.put(
            "/admin/api/config/trading", json={"values": {"FUSION_TRADE_MODE": raw}}, headers=auth_headers
        )
        assert response.status_code == 400, raw
        assert "sim" in response.json()["detail"] and "live" in response.json()["detail"], raw
        assert "FUSION_TRADE_MODE" not in overlay(), raw


def test_trade_mode_accepts_both_declared_options(client, auth_headers, super_account):
    for raw in ("live", "sim"):
        response = client.put(
            "/admin/api/config/trading", json={"values": {"FUSION_TRADE_MODE": raw}}, headers=auth_headers
        )
        assert response.status_code == 200, raw
        assert fusion_rows("FUSION_TRADE_MODE")[0]["value"] == raw


def test_deleted_confirm_key_is_no_longer_a_config_item(client, auth_headers, super_account):
    """④ 号闸的配置项已删：写它按「不属于该分组」拒收，不再是「只读项」文案。

    删的是配置项，不是这道闸：④ 仍由 ``gates.FORCED_DEFAULTS`` 强制开启（见 test_gates.py）。
    """
    response = client.put(
        "/admin/api/config/trading",
        json={"values": {"FUSION_TRADE_REQUIRE_CONFIRM": "false"}},
        headers=auth_headers,
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "不属于该分组" in detail
    assert "只读" not in detail
    assert "FUSION_TRADE_REQUIRE_CONFIRM" not in overlay()


def test_monitor_window_accepts_the_factory_value(client, auth_headers, super_account):
    response = client.put(
        "/admin/api/config/monitor", json={"values": {"FUSION_MONITOR_SESSION": SESSION_OK}}, headers=auth_headers
    )
    assert response.status_code == 200
    assert fusion_rows("FUSION_MONITOR_SESSION")[0]["value"] == SESSION_OK


def test_monitor_window_refuses_values_the_runtime_silently_ignores(client, auth_headers, super_account):
    for raw in SESSION_BAD:
        response = client.put(
            "/admin/api/config/monitor",
            json={"values": {"FUSION_MONITOR_SESSION": raw}},
            headers=auth_headers,
        )
        assert response.status_code == 400, raw
        assert "交易时段" in response.json()["detail"], raw
        assert "FUSION_MONITOR_SESSION" not in overlay(), raw


# ─── 数据源降级链：全项目唯一链入口 · 有序 · 空即出厂链 ─────────────────────

#: 链键在注册表里只有一份声明，测试跟着它走，不再抄一个字面量。
DATA_CHAIN_GROUP = "data_chain"


def _data_chain_put(client, auth_headers, value):
    return client.put(
        f"/admin/api/config/{DATA_CHAIN_GROUP}",
        json={"values": {sysconfig.DATA_CHAIN_KEY: value}},
        headers=auth_headers,
    )


@pytest.fixture
def clean_chain_overrides():
    """链取值是进程级配置单例：每条用例前后都清掉，读数不被上一条污染。"""
    from fusion.config import registry, reload_config

    registry.clear_overrides()
    reload_config()
    yield
    registry.clear_overrides()
    reload_config()


def test_data_chain_card_is_the_only_chain_entry(client, auth_headers, super_account):
    """suppliers 分区只留一张链卡：候选逐项等于 chain.py 的出厂链，默认空串。"""
    from fusion.config.registry import DATA_CHAIN_KEY, DATA_CHAIN_OPTIONS

    group = client.get(f"/admin/api/config/{DATA_CHAIN_GROUP}", headers=auth_headers).json()["group"]
    assert [item["key"] for item in group["items"]] == [DATA_CHAIN_KEY]
    item = items_of(group)[DATA_CHAIN_KEY]
    assert item["type"] == "multiselect"
    assert item["default"] == ""
    assert item["value"] == ""
    assert [option["value"] for option in item["options"]] == list(DATA_CHAIN_OPTIONS)


def test_legacy_supplier_cards_keep_only_their_business_parameters(client, auth_headers, super_account):
    """三张旧卡不再下发各自的链键：链只能在新卡里改，业务参数原位保留。"""
    from fusion.config import registry

    longhubang = client.get("/admin/api/config/longhubang", headers=auth_headers).json()["group"]
    longhubang_keys = [item["key"] for item in longhubang["items"]]
    assert longhubang_keys == ["FUSION_LONGHUBANG_TOP_N"]
    for legacy in (
        registry.LONGHUBANG_CHAIN_KEY,
        registry.LONGHUBANG_PRIMARY_KEY,
        registry.LONGHUBANG_FALLBACKS_KEY,
    ):
        assert legacy not in longhubang_keys, legacy

    sector = client.get("/admin/api/config/sector", headers=auth_headers).json()["group"]
    assert [item["key"] for item in sector["items"]] == ["FUSION_SECTOR_TOP_N"]

    macro = client.get("/admin/api/config/macro", headers=auth_headers).json()["group"]
    macro_keys = [item["key"] for item in macro["items"]]
    assert macro_keys == ["FUSION_MACRO_STALE_DAYS"]
    for legacy in (registry.MACRO_CHAIN_KEY, registry.MACRO_PRIMARY_KEY, registry.MACRO_FALLBACKS_KEY):
        assert legacy not in macro_keys, legacy


def test_legacy_chain_keys_are_no_longer_independently_editable(client, auth_headers, super_account):
    """旧链键已退出展示：直接 PUT 它们属于「不属于该分组」，一个键都不落库。"""
    from fusion.config import registry

    for key, value in (
        ("FUSION_LONGHUBANG_CHAIN", "lhb_tushare"),
        ("FUSION_LONGHUBANG_PRIMARY", "lhb_tushare"),
        ("FUSION_LONGHUBANG_FALLBACKS", "lhb_akshare"),
    ):
        response = client.put(
            "/admin/api/config/longhubang",
            json={"values": {key: value}},
            headers=auth_headers,
        )
        assert response.status_code == 400, key
        assert "不属于该分组" in response.json()["detail"], key
        assert key not in registry.load_overrides(), key


def test_data_chain_saves_the_selected_order_and_global_chain_reads_it(
    client, auth_headers, super_account, clean_chain_overrides
):
    """有序存：存什么顺序 ``global_chain()`` 就按什么顺序取。"""
    from fusion.adapters.chain import global_chain
    from fusion.config import reload_config

    response = _data_chain_put(client, auth_headers, "sina,eastmoney")
    assert response.status_code == 200
    assert response.json()["saved"] == 1
    assert fusion_rows(sysconfig.DATA_CHAIN_KEY)[0]["value"] == "sina,eastmoney"
    reload_config()
    assert global_chain() == ("sina", "eastmoney")


def test_data_chain_drops_a_repeated_source_instead_of_storing_it_twice(
    client, auth_headers, super_account, clean_chain_overrides
):
    """同名只留一次：页面按库值铺两行就是谎报生效链。"""
    response = _data_chain_put(client, auth_headers, "sina,sina,eastmoney")
    assert response.status_code == 200
    assert fusion_rows(sysconfig.DATA_CHAIN_KEY)[0]["value"] == "sina,eastmoney"


def test_data_chain_refuses_source_names_the_factory_chain_does_not_have(
    client, auth_headers, super_account, clean_chain_overrides
):
    """写错名字一律 400 且库值不变：不做「悄悄丢掉再报成功」。"""
    from fusion.config import registry

    first = _data_chain_put(client, auth_headers, "sina,eastmoney")
    assert first.status_code == 200
    before = fusion_rows(sysconfig.DATA_CHAIN_KEY)[0]["value"]

    refused = _data_chain_put(client, auth_headers, "sina,no_such_source")
    assert refused.status_code == 400
    assert "no_such_source" in refused.json()["detail"]
    assert fusion_rows(sysconfig.DATA_CHAIN_KEY)[0]["value"] == before
    assert registry.load_overrides()[sysconfig.DATA_CHAIN_KEY] == before


def test_clearing_the_data_chain_returns_to_the_factory_chain(
    client, auth_headers, super_account, clean_chain_overrides
):
    """空串 = 沿用出厂优先序，不是空链、不报错。"""
    from fusion.adapters.chain import FACTORY_CHAIN, global_chain
    from fusion.config import reload_config

    assert _data_chain_put(client, auth_headers, "sina").status_code == 200
    response = _data_chain_put(client, auth_headers, "")
    assert response.status_code == 200
    assert fusion_rows(sysconfig.DATA_CHAIN_KEY)[0]["value"] == ""
    reload_config()
    assert global_chain() == FACTORY_CHAIN


def test_chain_candidates_degrade_to_empty_when_the_registry_cannot_be_built(monkeypatch):
    """注册表建不出来时返回空候选，不让整页配置跟着一个注册表故障 500。"""
    from fusion.longhubang import fetch as lhb_fetch

    def boom(*_args, **_kwargs):
        raise RuntimeError("注册表建不出来")

    monkeypatch.setattr(lhb_fetch, "build_registry", boom)
    assert sysconfig.provider_chain_options() == []


# ─── 令牌落库口径与券商空名降级 ─────────────────────────────────────────────


def test_a_missing_token_is_normalized_to_null_not_an_empty_string():
    """下单入口把「没令牌」落成 ``NULL``：唯一索引不约束 NULL，却约束空串。

    空串那条会让第二条没有令牌的委托（自动单、前端未传 token 的拒单行）撞 1062，
    而 ``_reject`` 把审计写失败吞成一行 warning —— 审计表只是「少了一条」，看不出报错。
    """
    from fusion.trading import order

    assert order._draft_order({"symbol": "600519", "side": "buy", "qty": 100})["confirm_token"] is None
    assert order._draft_order({"symbol": "600519", "confirm_token": ""})["confirm_token"] is None
    assert order._draft_order({"symbol": "600519", "confirm_token": "   "})["confirm_token"] is None
    assert order._draft_order({"symbol": "600519", "confirm_token": " tok-0001 "})["confirm_token"] == "tok-0001"


def test_the_token_column_migration_declaration_matches_the_ddl():
    """令牌列的声明与建表语句不许各说一套：两边都写 ``VARCHAR(191)``。

    唯一索引要靠这一列做键，声明在 ``DDL`` 之外另写一份，改了一边忘了另一边时建出来的表
    与声明不符，索引随后撞 1170。
    """
    from fusion.trading import audit

    table_ddl = next(item for item in audit.DDL if "CREATE TABLE" in item.upper())
    written = " ".join(table_ddl.split())
    assert f"{audit.TOKEN_COLUMN} {audit.TOKEN_COLUMN_TYPE}" in written, written


def test_two_orders_without_a_token_coexist_and_a_replayed_token_is_refused():
    """反向断言的落地形态：两条无令牌的委托都插得进去，相同非空令牌插两条第二条被拒。

    走的是生产路径（``audit.record`` → ``ensure_schema`` → 唯一索引），与
    ``tests/fusion/test_sql_dialect_gate.py`` 里那条真 MySQL 用例各钉一面：那边钉索引本身，
    这边钉「下单入口交出来的值」。
    """
    from sqlalchemy.exc import IntegrityError

    from fusion.trading import audit

    row = {"user_id": "u-1", "symbol": "600519", "side": "buy", "qty": 100, "status": "rejected"}
    assert audit.record({**row, "confirm_token": None})
    assert audit.record({**row, "confirm_token": None})
    stored = fusion_rows_count(audit.TABLE, "confirm_token IS NULL")
    assert stored == 2, stored
    assert audit.token_used("replay-token-0001") is False
    assert audit.record({**row, "confirm_token": "replay-token-0001"})
    with pytest.raises(IntegrityError) as caught:
        audit.record({**row, "confirm_token": "replay-token-0001"})
    assert "UNIQUE" in str(caught.value).upper() or "1062" in str(caught.value), caught.value


def fusion_rows_count(table: str, where: str) -> int:
    """按条件数行：只查刚写进去的那张表，列名由调用方给。"""
    from fusion import db as fusion_db

    row = fusion_db.fetch_one(f"SELECT COUNT(*) AS total FROM {table} WHERE {where}")
    return int((row or {}).get("total") or 0)


def test_an_empty_broker_name_degrades_instead_of_falling_back_to_the_factory_broker(monkeypatch):
    """券商名留空 = 未选择：即使 xtquant 可用也降级模拟盘，不顶成出厂券商去连实盘。"""
    from fusion.trading import broker as broker_module

    monkeypatch.setattr(
        broker_module.MiniQMTBroker,
        "probe",
        staticmethod(lambda: {"available": True, "reason": "xtquant 可用"}),
    )
    assert broker_module.broker_spec("") is None
    built = broker_module.build_broker(mode="live", broker_name="")
    try:
        assert built["mode"] == "sim"
        assert built["is_sim"] is True
        assert built["notice"]["code"] == "broker_unknown"
        assert "未选择券商" in built["notice"]["message"], built["notice"]
        assert "实盘通道已接通" not in built["notice"]["message"], built["notice"]
    finally:
        broker_module.reset_sim_channels()


def test_an_unknown_broker_name_keeps_its_own_reason_and_the_factory_name_still_resolves():
    """反向断言：真填了一家没对接的券商，说明里点名是那一家；出厂券商自己仍在枚举里。"""
    from fusion.trading import broker as broker_module

    assert broker_module.broker_spec(broker_module.DEFAULT_BROKER) is not None
    built = broker_module.build_broker(mode="live", broker_name="not-a-broker")
    try:
        assert built["is_sim"] is True
        assert built["notice"]["code"] == "broker_unknown"
        assert "not-a-broker" in built["notice"]["message"], built["notice"]
        assert "未选择券商" not in built["notice"]["message"], built["notice"]
    finally:
        broker_module.reset_sim_channels()


# ------------------------------------------------ 4A-8：运营端配的券商要真的进下单链路


#: 一笔满足④ 的人工限价买单：只用来把三条调用点各走一遍。
BROKER_BUY_ORDER = {
    "symbol": "600519.SH",
    "side": "buy",
    "qty": 100,
    "price": 10.0,
    "confirm_token": "broker-token-0001",
}


@pytest.fixture
def operator_config():
    """把运营端的券商两项（必要时连同实盘开关）写进本用例的临时库，前后作废取值缓存。

    写入走运营端保存后的真实落点（``fusion_config`` 覆盖层），失效走运营端保存后的真实调用
    （``runtime.invalidate_cache()``）：不 monkeypatch 取值函数，读的就是生产那条路。
    """
    from fusion.config import registry, reload_config, runtime

    runtime.invalidate_cache()

    def write(values):
        registry.save_overrides(values)
        reload_config()
        runtime.invalidate_cache()

    try:
        yield write
    finally:
        registry.clear_overrides()
        reload_config()
        runtime.invalidate_cache()


@pytest.fixture
def recorded_builds(monkeypatch):
    """记下每次 ``build_broker`` 的实参，同时照常返回真通道：钉住的是「调用点传了什么」。"""
    from fusion.trading import order as order_module

    real = order_module.build_broker
    calls = []

    def spy(*args, **kwargs):
        calls.append({"args": args, "kwargs": dict(kwargs)})
        return real(*args, **kwargs)

    monkeypatch.setattr(order_module, "build_broker", spy)
    return calls


def test_saving_the_console_untouched_keeps_the_client_dir_empty(
    client, auth_headers, super_account, billing_engine, monkeypatch
):
    """出厂值这一格是空的：页面回显空 → 这一格不动直接保存 → 落库空串 → 通道收到的也是空串。

    判别点在这一格的回显值上：出厂值若是个目录名（``userdata_mini`` 这种相对路径），
    运营「什么都不改」的那次保存就会把它原样写进 ``fusion_config``，再被当成客户端目录
    传给 xtquant——描述里的「留空按客户端默认目录查找」在正常操作下根本走不到。
    """
    from fusion import db as fusion_db
    from fusion.trading import broker as broker_module
    from fusion.trading import order as order_module

    # 生产里运营库与融合库是同一个库，测试台分成了两个临时库：这里合回一个，
    # 免得「运营端写进这个、下单路径读的是那个」把这条断言判成空值。
    fusion_db.set_engine(billing_engine)

    group = client.get("/admin/api/config/broker", headers=auth_headers).json()["group"]
    shown = items_of(group)
    base_url = shown["BROKER_BASE_URL"]
    assert base_url["value"] == "", f"出厂回显必须是空串，现在是 {base_url['value']!r}"
    assert base_url["default"] == "", base_url
    assert base_url["description"] == broker_module.BROKERS[broker_module.DEFAULT_BROKER]["description"], (
        "典型目录那句提示留在 description 里做占位符，不回到配置值"
    )

    # 页面提交的是草稿里的值：这一格没动，发出去的就是回显的那个空串
    response = client.put(
        "/admin/api/config/broker",
        json={
            "values": {
                "BROKER_NAME": shown["BROKER_NAME"]["value"],
                "BROKER_BASE_URL": base_url["value"],
            }
        },
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text
    assert [row["value"] for row in fusion_rows("BROKER_BASE_URL")] == [""], "落库必须就是空串"
    assert order_module.broker_choice() == {
        "broker_name": broker_module.DEFAULT_BROKER,
        "base_url": "",
    }, "下单路径读到的也是空串，不被任何一处顶成出厂目录"

    monkeypatch.setattr(
        broker_module.MiniQMTBroker,
        "probe",
        staticmethod(lambda: {"available": True, "reason": "xtquant 可用"}),
    )
    try:
        built = broker_module.build_broker(mode="live", **order_module.broker_choice())
        assert built["mode"] == "live", built
        assert built["broker"].client_dir == "", "空串原样交给通道，由 MiniQMT 自己找默认目录"
        assert built["broker"]._client_hint() == "客户端默认目录"
    finally:
        broker_module.reset_sim_channels()


def test_an_explicit_client_dir_from_the_console_reaches_the_channel(
    client, auth_headers, super_account, billing_engine, monkeypatch
):
    """运营显式填一个目录：落库就是它，通道收到的也是它——空与「填了」在配置层就已经分开。"""
    from fusion import db as fusion_db
    from fusion.trading import broker as broker_module
    from fusion.trading import order as order_module

    # 同一条理由：运营端写库与下单路径取值必须是同一个库。
    fusion_db.set_engine(billing_engine)

    response = client.put(
        "/admin/api/config/broker",
        json={"values": {"BROKER_NAME": "miniqmt", "BROKER_BASE_URL": "/tmp/xtq-probe"}},
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text
    assert [row["value"] for row in fusion_rows("BROKER_BASE_URL")] == ["/tmp/xtq-probe"]

    monkeypatch.setattr(
        broker_module.MiniQMTBroker,
        "probe",
        staticmethod(lambda: {"available": True, "reason": "xtquant 可用"}),
    )
    try:
        chosen = order_module.broker_choice()
        assert chosen == {"broker_name": "miniqmt", "base_url": "/tmp/xtq-probe"}, chosen
        built = broker_module.build_broker(mode="live", **chosen)
        assert built["mode"] == "live", built
        assert built["broker"].client_dir == "/tmp/xtq-probe"
    finally:
        broker_module.reset_sim_channels()


def test_broker_choice_tells_unconfigured_and_cleared_apart(operator_config):
    """三态各归各位：没配过 → 出厂券商；运营清空 → 空串；配了别家 → 那一家。"""
    from fusion.trading import broker as broker_module
    from fusion.trading import order as order_module

    factory = broker_module.DEFAULT_BROKER
    assert order_module.broker_choice() == {
        "broker_name": factory,
        "base_url": broker_module.BROKERS[factory]["base_url"],
    }, "从没配过时按出厂券商与它声明的目录，与配置页回显的那一项一致"

    operator_config({"BROKER_NAME": "", "BROKER_BASE_URL": ""})
    assert order_module.broker_choice() == {"broker_name": "", "base_url": ""}, (
        "运营把券商清空就是空串，不能被 or DEFAULT_BROKER 顶回出厂券商"
    )

    operator_config({"BROKER_NAME": "miniqmt", "BROKER_BASE_URL": "/tmp/xtq-probe"})
    assert order_module.broker_choice() == {"broker_name": "miniqmt", "base_url": "/tmp/xtq-probe"}


def test_broker_choice_reuses_the_runtime_cache_instead_of_rereading_the_db(operator_config):
    """下单路径不每次打库：第一笔读一次库，第二笔只命中缓存，读数还是同一份。"""
    from fusion.config import runtime
    from fusion.trading import order as order_module

    operator_config({"BROKER_NAME": "miniqmt", "BROKER_BASE_URL": "/tmp/xtq-probe"})
    runtime.reset_stats()
    first = order_module.broker_choice()
    after_first = runtime.stats()["db_reads"]
    second = order_module.broker_choice()
    after_second = runtime.stats()["db_reads"]

    assert first == second == {"broker_name": "miniqmt", "base_url": "/tmp/xtq-probe"}
    assert after_first > 0, "冷启动那一次必须真的读过库"
    assert after_second == after_first, f"第二笔委托又读了库：{after_first} → {after_second}"
    assert runtime.stats()["hits"] >= 2, runtime.stats()


def test_account_submit_and_cancel_all_pass_the_operator_broker(
    operator_config, recorded_builds, trading_engine
):
    """三条调用点（账户快照 / 下单 / 撤单）都把运营端那两项传进去，一处不落。"""
    from fusion.trading.order import TradingService

    operator_config(
        {"BROKER_NAME": "miniqmt", "BROKER_BASE_URL": "/tmp/xtq-probe", "FUSION_ENABLE_TRADING": "true"}
    )
    service = TradingService(engine=trading_engine)
    service.account("u-broker")
    service.submit("u-broker", dict(BROKER_BUY_ORDER))
    # 本机通道下单即成交，已成交的委托不再进撤单通道；撤单调用点用一张直接落库的挂单
    # 来触发（模拟盘内存里没有它，按审计表撤回），量到的仍是「撤单也用运营端券商」。
    from fusion.trading import audit

    audit.record(
        {
            "user_id": "u-broker",
            "symbol": "600519",
            "side": "buy",
            "qty": 100,
            "price": 10.0,
            "status": "submitted",
            "order_id": "SIM-ADMIN-CANCEL",
            "is_sim": True,
        },
        engine=trading_engine,
    )
    service.cancel("u-broker", {"order_id": "SIM-ADMIN-CANCEL"})

    assert len(recorded_builds) == 3, recorded_builds
    for call in recorded_builds:
        assert call["kwargs"]["broker_name"] == "miniqmt", call
        assert call["kwargs"]["base_url"] == "/tmp/xtq-probe", call


def test_a_cleared_broker_name_degrades_the_order_path_instead_of_using_the_factory_one(
    operator_config, trading_engine, monkeypatch
):
    """运营清空券商后，账户快照那条路点名的就是 ``broker_unknown``，不是出厂券商照常接通。"""
    from fusion.trading import broker as broker_module
    from fusion.trading.order import TradingService

    operator_config(
        {"BROKER_NAME": "", "FUSION_ENABLE_TRADING": "true", "FUSION_TRADE_MODE": "live"}
    )
    monkeypatch.setattr(
        broker_module.MiniQMTBroker,
        "probe",
        staticmethod(lambda: {"available": True, "reason": "xtquant 可用"}),
    )
    try:
        snapshot = TradingService(engine=trading_engine).account("u-broker")
    finally:
        broker_module.reset_sim_channels()

    assert snapshot["is_sim"] is True, snapshot
    assert snapshot["notice"]["code"] == "broker_unknown", snapshot["notice"]
    assert "未选择券商" in snapshot["notice"]["message"], snapshot["notice"]


def test_base_url_three_states_reach_the_channel_directory(monkeypatch):
    """目录三态：没传 → 券商声明的目录（出厂声明就是空）；显式空串 → 客户端默认目录；给了 → 给的那个。"""
    from fusion.trading import broker as broker_module

    monkeypatch.setattr(
        broker_module.MiniQMTBroker,
        "probe",
        staticmethod(lambda: {"available": True, "reason": "xtquant 可用"}),
    )
    declared = broker_module.BROKERS[broker_module.DEFAULT_BROKER]["base_url"]
    assert declared == "", (
        "出厂声明必须是空串：声明是个目录名（尤其相对路径 userdata_mini）时，没表态就等于"
        "把一个随机器变化的相对路径当成客户端目录传下去"
    )

    def client_dir(**kwargs):
        built = broker_module.build_broker(mode="live", **kwargs)
        try:
            assert built["mode"] == "live", built
            return built["broker"].client_dir, built["broker"]._client_hint()
        finally:
            broker_module.reset_sim_channels()

    assert client_dir(broker_name="miniqmt") == (declared, "客户端默认目录"), (
        "没表态就用声明的目录；声明是空串，落到的就是客户端默认目录"
    )
    assert client_dir(broker_name="miniqmt", base_url="") == ("", "客户端默认目录"), (
        "显式留空必须原样透传，不能被声明的目录顶掉"
    )
    assert client_dir(broker_name="miniqmt", base_url="/tmp/xtq-probe") == (
        "/tmp/xtq-probe",
        "/tmp/xtq-probe",
    )


# ─── 分区元数据：导航变了、标题变了、保存单元没变 ─────────────────────────────

def test_groups_carry_the_section_metadata_without_changing_group_keys(client, auth_headers, super_account):
    """组 key 仍是保存单元；section / order 只决定左侧导航与页内顺序。"""
    body = client.get("/admin/api/config", headers=auth_headers).json()
    groups = {group["key"]: group for group in body["groups"]}
    assert set(groups) == set(sysconfig.GROUP_ORDER)
    assert groups["broker"]["label"] == "券商通道"
    assert (groups["broker"]["section"], groups["broker"]["section_label"]) == (
        "system",
        "系统参数",
    )
    assert "business" not in groups
    expected = {
        "model": ("system", 10),
        "datasource": ("system", 20),
        "proxy": ("system", 30),
        "broker": ("system", 40),
        "site": ("business_params", 20),
        "notify": ("business_params", 30),
        "quota": ("business_params", 40),
        "polling": ("business_params", 50),
        "trading": ("business_params", 60),
        "monitor": ("business_params", 70),
        "data_chain": ("suppliers", 5),
        "longhubang": ("suppliers", 10),
        "sector": ("suppliers", 20),
        "macro": ("suppliers", 30),
        "switches": ("switches", 10),
    }
    for key, pair in expected.items():
        assert (groups[key]["section"], groups[key]["order"]) == pair, key
    # V4-11：「日志与审计」配置分组已删，凭据回显并进「功能开关」；主导航的日志页另有其路由，不在这里。
    assert "logs" not in groups
    assert "FUSION_CREDENTIAL_ECHO" in [item["key"] for item in groups["switches"]["items"]]


# ─── 宏观周期：只留业务参数，链已收敛到「数据源降级链」卡 ────────────────────

def test_macro_group_no_longer_exposes_a_chain_slot(client, auth_headers, super_account):
    """宏观卡只留新鲜度天数；旧的链键与主备两键都不再上屏。"""
    from fusion.config import registry

    group = client.get("/admin/api/config/macro", headers=auth_headers).json()["group"]
    keys = [item["key"] for item in group["items"]]
    assert keys == ["FUSION_MACRO_STALE_DAYS"]
    for legacy in (
        registry.MACRO_CHAIN_KEY,
        registry.MACRO_PRIMARY_KEY,
        registry.MACRO_FALLBACKS_KEY,
    ):
        assert legacy not in keys, legacy


def test_macro_group_refuses_the_removed_chain_slot(client, auth_headers, super_account):
    """链键已不属于该分组：PUT 必须 400 且不落库。"""
    from fusion.config import registry

    response = client.put(
        "/admin/api/config/macro",
        json={"values": {registry.MACRO_CHAIN_KEY: "nbs,akshare"}},
        headers=auth_headers,
    )
    assert response.status_code == 400
    assert "不属于该分组" in response.json()["detail"]
    assert registry.MACRO_CHAIN_KEY not in registry.load_overrides()
