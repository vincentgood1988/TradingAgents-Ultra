"""运营端单项响应里的 Base URL 读路径原因：非法值按未配置 + 原因，合法值不挂空原因。

钉三件事：
① ``public_item()`` 把 ``model_config_values()`` 的 ``base_url_problem`` 透到对外结构，
   键名固定为 ``base_url_problem``，只有 Base URL 那一项带；
② 非法存量地址仍然是「未配置」（``value`` 空串 + ``configured`` False）+ 原因，不是「放行 + 警告」；
③ 合法地址（含预设厂商那种不参与判定的地址）不恒挂一条空原因：没有问题时该键是 ``None``。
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

MODEL_GROUP = "model"
BAD_URL = "http://2130706433/v1"
GOOD_URL = "https://gateway.example.com/v1"


@pytest.fixture
def model_engine(billing_engine):  # noqa: F811 - 依赖上面导入的同名夹具
    """融合配置层（fusion_config）与运营端库（admin_config）钉在同一个临时库上。"""
    fusion_db.set_engine(billing_engine)
    fusion_db.ensure_schema(registry.DDL, billing_engine)
    try:
        yield billing_engine
    finally:
        fusion_db.set_engine(None)


def model_items(client, auth_headers) -> dict:
    group = client.get("/admin/api/config/model", headers=auth_headers).json()["group"]
    return {item["key"]: item for item in group["items"]}


def test_an_illegal_stored_url_is_reported_as_unconfigured_with_the_reason(model_engine, client, auth_headers):
    """库里被直接写进一个内网写法：接口给「未配置」+ 原因，原因与运行期那份同一句。"""
    registry.save_overrides({"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": BAD_URL}, engine=model_engine)

    item = model_items(client, auth_headers)["TA_BASE_URL"]
    assert item["value"] == ""
    assert item["configured"] is False
    assert item["base_url_problem"], "非法地址的拒绝原因必须上屏，运营才知道为什么被判成未配置"
    assert registry.BASE_URL_BLOCKED in item["base_url_problem"]
    # 与运行期读到的原因是同一句：读路径只有一份判据
    assert item["base_url_problem"] == registry.model_config_values(model_engine)["base_url_problem"]


def test_a_legal_custom_url_carries_no_reason_at_all(model_engine, client, auth_headers):
    """合法地址：值原样回，原因给 None（不许恒挂一条空串当「没问题」）。"""
    registry.save_overrides({"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": GOOD_URL}, engine=model_engine)

    item = model_items(client, auth_headers)["TA_BASE_URL"]
    assert item["value"] == GOOD_URL
    assert item["base_url_problem"] is None
    assert item["base_url_problem"] != ""


def test_a_preset_provider_is_not_judged_so_it_carries_no_reason(model_engine, client, auth_headers):
    """预设厂商的地址由预设给：不参与那条判定，原因同样是 None 而不是一句话。"""
    registry.save_overrides({"TA_LLM_PROVIDER": "anthropic"}, engine=model_engine)

    item = model_items(client, auth_headers)["TA_BASE_URL"]
    assert item["base_url_problem"] is None


def test_only_the_base_url_item_carries_that_key(model_engine, client, auth_headers):
    """原因只挂在 Base URL 那一项上：别的项不背这个字段，结构不被无谓地摊大。"""
    registry.save_overrides({"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": BAD_URL}, engine=model_engine)

    items = model_items(client, auth_headers)
    assert "base_url_problem" in items["TA_BASE_URL"]
    for key in ("TA_LLM_PROVIDER", "TA_LLM_QUICK", "TA_LLM_DEEP", "TA_API_KEY"):
        assert "base_url_problem" not in items[key], key


def test_the_reason_does_not_turn_into_a_pass_for_the_write_path(model_engine, client, auth_headers):
    """透原因不是放松校验：这条非法地址从写入口提交仍然被拒，绝不落成「放行 + 警告」。"""
    response = client.put(
        "/admin/api/config/model",
        json={"values": {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": BAD_URL}},
        headers=auth_headers,
    )
    assert response.status_code == 400, response.text
    assert registry.BASE_URL_BLOCKED in response.text
    # 库里没有因此多出一条地址
    assert registry.load_overrides(model_engine).get("TA_BASE_URL") is None


def test_public_item_maps_the_field_without_a_second_validator(model_engine):
    """单点：原因取自 ``model_config_values()``，运营端不另造一份校验。"""
    registry.save_overrides({"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": BAD_URL}, engine=model_engine)

    item = sysconfig.public_item("TA_BASE_URL", engine=model_engine)
    values = registry.model_config_values(model_engine)
    assert item["base_url_problem"] == values["base_url_problem"]
    assert item["value"] == values["base_url"]
    assert item["configured"] is False
