"""E 条实测：接口那份 Base URL 锁定态描述的是「读数那一刻」，不是「将要保存的厂商」。

本文件不新增实现，只把这条缺陷的触发路径钉成可复跑的读数：
① 库里是 deepseek 时，接口回的 TA_BASE_URL 是 readonly=True（按库里的预设判）；
② 运营那一刻切到「自定义 OpenAI 兼容」并填了自己的地址，若前端照这份 readonly 把这一项
   从提交体里丢掉，库里的 deepseek 地址会被当成他的自定义网关存下来；
③ 带上地址一起提交才是运营填的那条。
"""

from __future__ import annotations

import pytest

from admin import sysconfig
from admin_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    SUPER_EMAIL,
    auth_headers,
    billing_engine,
    client,
    super_account,
)
from fusion import db as fusion_db
from fusion.config import registry

DEEPSEEK_URL = "https://api.deepseek.com/v1"
TYPED_URL = "https://my-own-gateway.example.com/v1"


@pytest.fixture
def model_engine(billing_engine):  # noqa: F811 - 依赖上面导入的同名夹具
    fusion_db.set_engine(billing_engine)
    fusion_db.ensure_schema(registry.DDL, billing_engine)
    try:
        yield billing_engine
    finally:
        fusion_db.set_engine(None)


def model_items(client, auth_headers) -> dict:
    group = client.get("/admin/api/config/model", headers=auth_headers).json()["group"]
    return {item["key"]: item for item in group["items"]}


def save_model(client, auth_headers, values):
    return client.put("/admin/api/config/model", json={"values": values}, headers=auth_headers)


def test_the_api_lock_follows_the_stored_preset(model_engine, client, auth_headers):
    """库里是 deepseek：这一项 readonly=True，描述的是读数那一刻的库值。"""
    assert save_model(client, auth_headers, {"TA_LLM_PROVIDER": "deepseek"}).status_code == 200

    item = model_items(client, auth_headers)["TA_BASE_URL"]
    assert item["readonly"] is True
    assert item["value"] == DEEPSEEK_URL


def test_dropping_the_field_stores_the_previous_preset_address_as_the_custom_gateway(model_engine, client, auth_headers):
    """错误锁定态的后果（型一）：只提交厂商时，库里存下的自定义地址其实是 deepseek 的地址。"""
    # 上一次保存把预设地址也落了库（页面切到预设时会一并提交该预设的地址）
    assert save_model(
        client, auth_headers, {"TA_LLM_PROVIDER": "deepseek", "TA_BASE_URL": DEEPSEEK_URL}
    ).status_code == 200
    assert registry.load_overrides(model_engine)["TA_BASE_URL"] == DEEPSEEK_URL

    # 旧前端：照接口那份 readonly 跳过这一项，提交体里只有厂商 —— 400 / 错地址都不该由运营买单
    assert save_model(client, auth_headers, {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM}).status_code == 200
    overrides = registry.load_overrides(model_engine)
    assert overrides["TA_LLM_PROVIDER"] == registry.PRESET_CUSTOM
    assert overrides["TA_BASE_URL"] == DEEPSEEK_URL, "正是「运营以为填了自己的网关」的那条路径"


def test_dropping_the_field_is_a_confusing_rejection_when_no_address_was_ever_stored(model_engine, client, auth_headers):
    """错误锁定态的后果（型二）：库里没有地址时，同一个提交体被判成「地址非法」，与运营的操作无关。"""
    assert save_model(client, auth_headers, {"TA_LLM_PROVIDER": "deepseek"}).status_code == 200

    response = save_model(client, auth_headers, {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM})
    assert response.status_code == 400
    assert registry.BASE_URL_INVALID in response.text


def test_submitting_the_address_along_saves_what_the_operator_typed(model_engine, client, auth_headers):
    """按「将要保存的厂商」判定后，提交体带上这一项：库里存的就是运营填的那条。"""
    assert save_model(client, auth_headers, {"TA_LLM_PROVIDER": "deepseek"}).status_code == 200

    response = save_model(
        client, auth_headers, {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": TYPED_URL}
    )
    assert response.status_code == 200, response.text
    overrides = registry.load_overrides(model_engine)
    assert overrides["TA_BASE_URL"] == TYPED_URL
    # 保存后接口再回读：这一项换成可写（自定义预设可手填），值就是刚存的那条
    item = model_items(client, auth_headers)["TA_BASE_URL"]
    assert item["readonly"] is False
    assert item["value"] == TYPED_URL
    assert item["base_url_problem"] is None


def test_the_lock_judgement_reads_the_resolved_preset(model_engine):
    """单点：``_base_url_locked`` 读的就是 ``resolved()`` 里的 TA_LLM_PROVIDER（库里的预设）。"""
    registry.save_overrides({"TA_LLM_PROVIDER": "deepseek"}, engine=model_engine)

    assert sysconfig._base_url_locked(sysconfig.resolved(model_engine)) is True
    registry.save_overrides({"TA_LLM_PROVIDER": registry.PRESET_CUSTOM}, engine=model_engine)
    assert sysconfig._base_url_locked(sysconfig.resolved(model_engine)) is False
