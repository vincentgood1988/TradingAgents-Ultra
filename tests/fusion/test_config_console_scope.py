"""运营专属分组的可见范围：用户端配置视图不下发 data / notify 等运营组，运营视图（含 admin）才带出。

F8 / I-9 下架 ``/v1/fusion/config``（无前端消费者）后，用户视图与运营视图直接取自注册表的
同一数据源 ``registry.describe(include_admin=...)``，不再经由 HTTP 端点；运营端的实际入口是
``admin/api/config``，其鉴权与写入在 ``test_admin_config.py`` 里测。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.fusion import deps
from api.fusion.router import router as fusion_router
from fusion.config import registry, reload_config

BOSS = "boss@example.com"
OTHER = "someone@example.com"

#: 迁到运营端的两组配置键：按迁移前的分组逐项写死，不从 registry 反推，
#: 否则谁把分组改回可见，「用户端看不到」这一侧也会跟着松掉。
MIGRATED_DATA = {
    "FUSION_TDX_ENDPOINT",
    "FUSION_TUSHARE_TOKEN",
    "FUSION_WENCAI_COOKIE",
    "FUSION_FETCH_TIMEOUT_SEC",
    "FUSION_EASTMONEY_MIN_INTERVAL_SEC",
    "FUSION_EASTMONEY_JITTER_SEC",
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
    "FUSION_NOTIFY_EMAIL_TO",
    "FUSION_NOTIFY_WECOM_ENABLED",
    "FUSION_NOTIFY_WECOM_WEBHOOK",
    "FUSION_NOTIFY_DINGTALK_ENABLED",
    "FUSION_DINGTALK_WEBHOOK",
    "FUSION_DINGTALK_KEYWORD",
    "FUSION_NOTIFY_FEISHU_ENABLED",
    "FUSION_FEISHU_WEBHOOK",
    "FUSION_NOTIFY_TIMEOUT_SEC",
}
#: 交易/龙虎榜/板块/宏观/盯盘五组：同样只归运营控制台，用户端不下发，逐项写死。
MIGRATED_BUSINESS = {
    "FUSION_TRADE_MODE",
    "FUSION_TRADE_MAX_ORDER",
    "FUSION_TRADE_MAX_DAILY",
    "FUSION_AUTO_POSITION_SIZE_PCT_MAX",
    "FUSION_AUTO_DAILY_ORDER_LIMIT",
    "FUSION_DATA_CHAIN",
    "FUSION_LONGHUBANG_CHAIN",
    "FUSION_LONGHUBANG_TOP_N",
    "FUSION_LONGHUBANG_PRIMARY",
    "FUSION_LONGHUBANG_FALLBACKS",
    "FUSION_SECTOR_CHAIN",
    "FUSION_SECTOR_TOP_N",
    "FUSION_MACRO_PRIMARY",
    "FUSION_MACRO_FALLBACKS",
    "FUSION_MACRO_STALE_DAYS",
    "FUSION_MONITOR_PRIMARY",
    "FUSION_MONITOR_FALLBACKS",
    "FUSION_MONITOR_SESSION",
}
#: 免费期配额五项（D6 需求 7 + T2-9 小时桶）：只归运营控制台，用户端设置页不下发、也不接受写入。
MIGRATED_QUOTA = {
    "FUSION_FREE_TRIAL_DAYS",
    "FUSION_FREE_ANALYSIS_HOURLY",
    "FUSION_FREE_PICKER_HOURLY",
    "FUSION_FREE_ANALYSIS_DAILY",
    "FUSION_FREE_PICKER_DAILY",
}
MIGRATED = MIGRATED_DATA | MIGRATED_NOTIFY | MIGRATED_BUSINESS | MIGRATED_QUOTA

USER_GROUPS = ["model", "switches"]
OPERATOR_GROUPS = [
    "model",
    "data",
    "notify",
    "trading",
    "suppliers",
    "longhubang",
    "sector",
    "macro",
    "monitor",
    "admin",
    "quota",
    "switches",
]

WECOM_HOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abcdef"


def _client(email: str) -> TestClient:
    app = FastAPI()
    app.include_router(fusion_router)
    app.dependency_overrides[deps.require_user] = lambda: SimpleNamespace(id="u1", email=email)
    return TestClient(app)


@pytest.fixture(autouse=True)
def clean_overrides():
    """每个用例都从空覆盖层起步，避免开关状态与凭据串联。"""
    registry.clear_overrides()
    reload_config()
    yield
    registry.clear_overrides()
    reload_config()


def _user_keys() -> set:
    """用户端配置视图（``registry.describe()``）里出现的键。"""
    return {item["key"] for group in registry.describe() for item in group["items"]}


def _operator_keys() -> set:
    """运营视图（含 admin 组）里出现的键。"""
    return {item["key"] for group in registry.describe(include_admin=True) for item in group["items"]}


#: 6 个实采开关：运维总闸，只归运营端。
LIVE_SWITCHES = (
    "FUSION_NEWS_LIVE",
    "FUSION_SECTOR_LIVE",
    "FUSION_MARKET_LIVE",
    "FUSION_MACRO_LIVE",
    "FUSION_MONITOR_LIVE",
    "FUSION_ACTIVITY_LIVE",
)


def test_live_switches_stay_out_of_the_double_layer_keys():
    """6 个实采开关是运维总闸：不进 ``DOUBLE_LAYER_KEYS``，用户端不能自己关实采。

    两个高危项（实盘交易 / 自动执行）不在此列：它们本来就是 9 个双层键里的闸门两项。
    """
    from api.fusion import prefs

    assert set(LIVE_SWITCHES) <= set(registry.CONFIG_ITEMS)
    assert not (set(LIVE_SWITCHES) & set(prefs.DOUBLE_LAYER_KEYS))


def test_the_operator_groups_are_declared_operator_only():
    console_groups = {group["key"] for group in registry.GROUPS if group.get("console") == "admin"}
    assert console_groups == {
        "data",
        "notify",
        "trading",
        "suppliers",
        "longhubang",
        "sector",
        "macro",
        "monitor",
        "admin",
        "quota",
    }
    assert MIGRATED <= set(registry.CONFIG_ITEMS)


def test_user_view_drops_the_migrated_groups():
    groups = registry.describe()
    assert [group["key"] for group in groups] == USER_GROUPS
    keys = _user_keys()
    assert not (MIGRATED & keys)


def test_notify_switches_reach_users_through_the_prefs_endpoint_not_the_console():
    """用户端「能看到通知项」走的是 ``/v1/fusion/prefs`` 的四个通知键，不是配置控制台。

    两张表别混：控制台的 ``notify`` 组是**运营端凭据与通道开关**（webhook、SMTP、统一开关），
    配置视图一个都没往用户端放，``MIGRATED_NOTIFY`` 因此逐项维持原状；用户自己的四个通知开关
    落在 ``user_fusion_prefs``（``NOTIFY_EMAIL`` / ``NOTIFY_WECOM`` / ``NOTIFY_DINGTALK`` /
    ``NOTIFY_FEISHU``），由 prefs 端点下发。两句话都必须成立：运营凭据不下发，用户开关下发。
    """
    from api.fusion.prefs import NOTIFY_KEYS

    assert not (MIGRATED_NOTIFY & _user_keys())

    prefs = _client(OTHER).get("/v1/fusion/prefs").json()
    assert {row["key"] for row in prefs} & set(NOTIFY_KEYS) == set(NOTIFY_KEYS)
    assert all(row["user_enabled"] is True for row in prefs if row["key"] in NOTIFY_KEYS)


def test_user_view_keeps_every_key_that_did_not_move():
    """``describe()``（用户视图）恰好是注册表减去运营专属各组：集合相等，不是子集。"""
    expected = set(registry.CONFIG_ITEMS) - MIGRATED - set(registry.ADMIN_ONLY_KEYS)
    assert _user_keys() == expected


def test_operator_view_carries_the_three_console_groups():
    """运营视图（``describe(include_admin=True)``）把运营专属各组加回原位，凭据照旧掩码。"""
    registry.save_overrides({"FUSION_TUSHARE_TOKEN": "t" * 24, "FUSION_NOTIFY_WECOM_WEBHOOK": WECOM_HOOK})
    groups = registry.describe(include_admin=True)
    assert [group["key"] for group in groups] == OPERATOR_GROUPS
    assert MIGRATED <= _operator_keys()
    flat = {item["key"]: item for group in groups for item in group["items"]}
    assert flat["FUSION_TUSHARE_TOKEN"]["value"] == registry.MASK
    assert flat["FUSION_NOTIFY_WECOM_WEBHOOK"]["value"] == registry.MASK
    # 明文与 webhook 原值都不出现在结构里
    blob = str(groups)
    assert "t" * 24 not in blob
    assert "qyapi.weixin.qq.com" not in blob
