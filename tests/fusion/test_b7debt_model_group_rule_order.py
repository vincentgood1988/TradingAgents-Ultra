"""模型接入校验里「spec 必须先由厂商那一条产出」的隐式顺序已去掉。

钉三件事：
① ``_base_url_rule`` 的形参里不再有调用方传进来的 ``spec``，预设由它自己取；
② 单独调用这一条（不先跑厂商分支）跑得通；厂商值不合法时抛的是可读的 ``InvalidPayload``，
   不是 ``KeyError`` / ``NameError``；
③ 把 ``MODEL_GROUP_RULES`` 的顺序倒过来跑，取值结果一个字都不变。
"""

from __future__ import annotations

import inspect

import pytest

from admin import sysconfig
from admin.billing_store import InvalidPayload
from admin_billing_fixture import billing_engine  # noqa: F401 - 夹具在同名模块里复用
from fusion import db as fusion_db
from fusion.config import registry

GOOD_URL = "https://gateway.example.com/v1"


@pytest.fixture
def model_engine(billing_engine):  # noqa: F811 - 依赖上面导入的同名夹具
    fusion_db.set_engine(billing_engine)
    fusion_db.ensure_schema(registry.DDL, billing_engine)
    try:
        yield billing_engine
    finally:
        fusion_db.set_engine(None)


def test_the_rule_takes_no_caller_supplied_spec():
    """形参只有 values / current / engine：调用方无法再「顺手」传一份 spec 进来。"""
    params = list(inspect.signature(sysconfig._base_url_rule).parameters)
    assert params == ["values", "current", "engine"]


def test_the_rule_runs_on_its_own_without_the_preset_branch_first(model_engine):
    """不先跑厂商分支也能跑：预设由它自己取，返回提交的那条地址。"""
    registry.save_overrides({"TA_LLM_PROVIDER": registry.PRESET_CUSTOM}, engine=model_engine)
    current = registry.model_config_values(model_engine)

    got = sysconfig._base_url_rule({"TA_BASE_URL": GOOD_URL}, current, model_engine)
    assert got == GOOD_URL


def test_a_bad_provider_raises_a_readable_rejection_not_a_key_error(model_engine):
    """厂商值不在九项预设里：抛可读的 InvalidPayload，不是 KeyError。"""
    registry.save_overrides({"TA_LLM_PROVIDER": registry.PRESET_CUSTOM}, engine=model_engine)
    current = registry.model_config_values(model_engine)

    with pytest.raises(InvalidPayload) as caught:
        sysconfig._base_url_rule({"TA_LLM_PROVIDER": "acme-llm", "TA_BASE_URL": GOOD_URL}, current, model_engine)
    assert "「模型厂商」只能是" in str(caught.value)
    assert not isinstance(caught.value, (KeyError, NameError))


def test_the_whole_group_check_is_order_independent(model_engine, monkeypatch):
    """把清单顺序倒过来跑，四项取值与正序完全一致：没有任何一条依赖另一条先跑。"""
    registry.save_overrides({"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": GOOD_URL}, engine=model_engine)
    submitted = {
        "TA_LLM_PROVIDER": registry.PRESET_CUSTOM,
        "TA_BASE_URL": GOOD_URL,
        "TA_LLM_QUICK": "gpt-4.1-mini",
        "TA_LLM_DEEP": "gpt-4.1",
    }
    forward = sysconfig.check_model_settings(submitted, model_engine)

    monkeypatch.setattr(sysconfig, "MODEL_GROUP_RULES", dict(reversed(list(sysconfig.MODEL_GROUP_RULES.items()))))
    backward = sysconfig.check_model_settings(submitted, model_engine)

    assert backward == forward
    assert forward["base_url"] == GOOD_URL
    assert forward["preset"] == registry.PRESET_CUSTOM
