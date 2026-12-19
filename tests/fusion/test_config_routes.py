"""融合配置端点下架回归 + 运营端配置中心「不可配置」项的读 / 写 / 导入口径。

F8 / I-9 裁定第 21 行「③分开处置」：无前端消费者的 ``/v1/fusion/config``（GET/PUT）与
``/v1/fusion/trading/gate-switches``（GET/POST）整体下架——运营配置改走 ``admin/api/config``，
闸门开关改由注册表与 ``/v1/fusion/prefs`` 读取。旧路径必须 404，不留「表面下架、实际仍可写」的暗路。
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.fusion.router import router as fusion_router
from fusion.config import registry

from admin_billing_fixture import (  # noqa: F401 - 运营端配置端点复用同一套临时库夹具
    auth_headers,
    billing_engine,
    client as admin_client,
    super_account,
)


# ── 一、旧写端点已下架：旧路径一律 404 ──────────────────────────────

@pytest.mark.parametrize(
    "path", ["/v1/fusion/config", "/v1/fusion/trading/gate-switches"]
)
@pytest.mark.parametrize("method", ["get", "put", "post"])
def test_legacy_fusion_write_endpoints_are_gone(path, method):
    """两个融合写端点的旧路径全部 404：GET/PUT/POST 都不再注册。"""
    app = FastAPI()
    app.include_router(fusion_router)
    response = getattr(TestClient(app), method)(path)
    assert response.status_code == 404


def test_no_route_carries_the_removed_paths(endpoint_pairs):
    """path 级再兜一层：整个 app 里既没有 /config 也没有 gate-switches 路由。"""
    assert endpoint_pairs("/config") == set()
    assert endpoint_pairs("gate-switches") == set()


# ── 二、档 B（T6-2）：板块数据供应商链下架标注 ──────────────────────

def test_admin_sector_group_no_longer_offers_the_chain_slot(admin_client, auth_headers, super_account):
    """链已收敛到「数据源降级链」卡：板块卡只留业务参数，链键不再上屏。"""
    from fusion.config import registry

    group = admin_client.get("/admin/api/config/sector", headers=auth_headers).json()["group"]
    items = {item["key"]: item for item in group["items"]}
    assert set(items) == {"FUSION_SECTOR_TOP_N"}
    # 旧键仍留在注册表里给存量读取点用，标记与理由不动。
    spec = registry.CONFIG_ITEMS["FUSION_SECTOR_CHAIN"]
    assert spec["unavailable"] is True
    assert "东财→同花顺→新浪" in spec["unavailable_reason"]
    assert "不可配置" in spec["unavailable_reason"]


def test_admin_put_refuses_the_removed_sector_chain_slot(admin_client, auth_headers, super_account):
    """链键已不属于该分组：写入必须 400 且一个键都不落库，不能「存了但页面看不见」。"""
    from fusion.config import registry

    response = admin_client.put(
        "/admin/api/config/sector",
        json={"values": {"FUSION_SECTOR_CHAIN": "ths,eastmoney"}},
        headers=auth_headers,
    )
    assert response.status_code == 400
    assert "不属于该分组" in response.json()["detail"]
    assert "FUSION_SECTOR_CHAIN" not in registry.load_overrides()


def test_admin_import_ignores_the_removed_sector_chain_slot(admin_client, auth_headers, super_account):
    """导入遇页面已下架的键按未知键回列：整包不因一项下架失败，也不静默写库。"""
    content = json.dumps(
        {"groups": {"sector": {"FUSION_SECTOR_CHAIN": "ths,eastmoney", "FUSION_SECTOR_TOP_N": 30}}}
    )
    response = admin_client.post("/admin/api/config/import", json={"content": content}, headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["ignored"] == ["FUSION_SECTOR_CHAIN"]
    assert body["skipped"] == []
    assert body["saved"] == 1
    overrides = registry.load_overrides()
    assert "FUSION_SECTOR_CHAIN" not in overrides
    assert overrides["FUSION_SECTOR_TOP_N"] == "30"


# ── 三、I-2（W22）：宏观指标预测只收口开关状态，运营端可见「不可配置」标记与理由 ──

def test_admin_polling_group_marks_macro_forecast_unavailable_with_its_reason(
    admin_client, auth_headers, super_account
):
    """I-2：该项标 ``unavailable`` 并写明理由（归二期），运营端据此灰显；集合已清空。

    Boss 2026-11-14 批复（§13.1 D-5①）明确反对「只从 ``PENDING_EFFECT_KEYS`` 删键」，
    故读路径必须带出标记与理由，而不是悄悄少一行。
    """
    group = admin_client.get("/admin/api/config/polling", headers=auth_headers).json()["group"]
    items = {item["key"]: item for item in group["items"]}
    forecast = items["FUSION_MACRO_FORECAST"]
    assert forecast["unavailable"] is True
    assert "二期" in forecast["unavailable_reason"]
    assert "FUSION_MACRO_FORECAST" not in registry.PENDING_EFFECT_KEYS
    # 同组另一项照旧可配：理由字段不跟着挂空串。
    assert items["FUSION_MARKET_ARBR_PERIOD"]["unavailable"] is False
    assert items["FUSION_MARKET_ARBR_PERIOD"]["unavailable_reason"] is None
