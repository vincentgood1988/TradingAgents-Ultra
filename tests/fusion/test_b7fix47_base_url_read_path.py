"""读路径的 Base URL 校验：库里的非法值按未配置处理，并说明原因。

钉三件事：
① 读路径（``model_config_values``）与写路径共用同一份 ``base_url_problem()``，没有第二份判据；
② 存量非法值（旧数据 / 直接改库）读出来是「未配置」+ 原因，绝不静默当合法地址用到运行期；
③ 合法值一字不改，预设厂商那一支不参与这条判定（anthropic / google 的 Base URL 本来就是空串）。
"""

from __future__ import annotations

import inspect

import pytest

from admin_billing_fixture import billing_engine  # noqa: F401 - 夹具在同名模块里复用
from fusion import db as fusion_db
from fusion.config import registry


@pytest.fixture
def model_engine(billing_engine):  # noqa: F811 - 依赖上面导入的同名夹具
    """把融合配置层（fusion_config）与运营端库（admin_config）钉在同一个临时库上。"""
    fusion_db.set_engine(billing_engine)
    fusion_db.ensure_schema(registry.DDL, billing_engine)
    try:
        yield billing_engine
    finally:
        fusion_db.set_engine(None)


def test_stored_private_url_is_read_as_unconfigured_with_the_reason(model_engine):
    """库里被直接写进一个内网写法：读出来就是「未配置」+ 原因，不带进运行期。"""
    registry.save_overrides(
        {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": "http://2130706433/v1"},
        engine=model_engine,
    )

    values = registry.model_config_values(model_engine)
    assert values["base_url"] == ""
    assert values["base_url_problem"], "非法值不许静默当成合法地址用"
    assert registry.BASE_URL_BLOCKED in values["base_url_problem"]
    # 运行期拿到的是 None：客户端用自己的默认端点，而不是照那个内网地址发请求
    assert registry.model_runtime_layer(model_engine, skip_key=True)["backend_url"] is None


def test_stored_garbage_url_is_read_as_unconfigured_too(model_engine):
    """写成非 http(s) 的存量值同一个口径：未配置 + 原因，不是「合法地址」。"""
    registry.save_overrides(
        {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": "ftp://gateway.example.com/v1"},
        engine=model_engine,
    )

    values = registry.model_config_values(model_engine)
    assert values["base_url"] == ""
    assert registry.BASE_URL_INVALID in values["base_url_problem"]


def test_a_valid_custom_url_is_returned_unchanged(model_engine):
    """合法值一字不改：读路径只拦不合法的那些，不顺手改写运营填的地址。"""
    registry.save_overrides(
        {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": "https://gateway.example.com/v1"},
        engine=model_engine,
    )

    values = registry.model_config_values(model_engine)
    assert values["base_url"] == "https://gateway.example.com/v1"
    assert values["base_url_problem"] is None


def test_a_preset_provider_is_not_judged_by_that_rule(model_engine):
    """预设厂商的 Base URL 由预设给（anthropic / google 本来就是空串），不参与那条判定。"""
    registry.save_overrides({"TA_LLM_PROVIDER": "anthropic"}, engine=model_engine)

    values = registry.model_config_values(model_engine)
    assert values["base_url"] == ""
    assert values["base_url_problem"] is None


def test_read_path_calls_the_write_path_validator(model_engine):
    """单点：读路径调的就是 ``base_url_problem()``，没有第二份判据。"""
    body = inspect.getsource(registry._read_base_url)
    assert "base_url_problem(stored)" in body
    assert registry.stored_base_url(model_engine) is not None
