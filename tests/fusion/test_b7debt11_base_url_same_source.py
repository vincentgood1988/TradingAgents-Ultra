"""运营端 Base URL 读路径的四项取值同源：原因与值出自同一次库读，不各读一份快照。

钉四件事：
① ``public_item()`` 的 ``value`` / ``configured`` / ``readonly`` / ``base_url_problem``
   四项全部来自同一个快照：库快照在两次读之间变过，响应也只认其中一份（不会一半新一半旧）；
② 那个可以脱钩的「裸 values 映射」入参已去掉，入口只收快照，调用方没有第二个来源可塞；
③ 报告里的两种不一致场景（值合法 / 库不合法，及其反向）都不会拼出矛盾组合；
④ ``public_group()`` 的输出形状不变，只多一个 ``base_url_problem`` 键（且只在 Base URL 项上）。
"""

from __future__ import annotations

import inspect
from typing import Any, Dict, List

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

BAD_SNAPSHOT: Dict[str, Any] = {
    "preset": registry.PRESET_CUSTOM,
    "preset_label": "自定义 OpenAI 兼容",
    "protocol": "openai",
    "llm_provider": "openai",
    "base_url": "",
    "base_url_problem": registry.BASE_URL_STORED_INVALID.format(reason=registry.BASE_URL_BLOCKED),
    "quick_think_llm": "db-quick",
    "deep_think_llm": "db-deep",
    "editable_base_url": True,
}

GOOD_SNAPSHOT: Dict[str, Any] = dict(BAD_SNAPSHOT, base_url=GOOD_URL, base_url_problem=None)


@pytest.fixture
def model_engine(billing_engine):  # noqa: F811 - 依赖上面导入的同名夹具
    """融合配置层（fusion_config）与运营端库（admin_config）钉在同一个临时库上。"""
    fusion_db.set_engine(billing_engine)
    fusion_db.ensure_schema(registry.DDL, billing_engine)
    try:
        yield billing_engine
    finally:
        fusion_db.set_engine(None)


def counting_model_values(monkeypatch, snapshots: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把 ``model_config_values`` 换成按次给快照的替身：第 n 次读返回第 n 份，并记下每次调用。"""
    seen: List[Dict[str, Any]] = []

    def fake(engine: Any = None) -> Dict[str, Any]:
        index = min(len(seen), len(snapshots) - 1)
        seen.append(dict(snapshots[index]))
        return dict(snapshots[index])

    monkeypatch.setattr(registry, "model_config_values", fake)
    return seen


def base_url_item(group: Dict[str, Any]) -> Dict[str, Any]:
    return next(item for item in group["items"] if item["key"] == "TA_BASE_URL")


def assert_self_consistent(item: Dict[str, Any]) -> None:
    """四者不许互相矛盾：有原因就是未配置且值为空；值是合法地址就不许带原因。"""
    if item["base_url_problem"]:
        assert item["value"] == "", "给了原因却还带值：页面会显示一个「有值但未配置」的框"
        assert item["configured"] is False, "给了原因却不是未配置：等于把非法地址放行成警告"
    else:
        assert item["configured"] is not True or bool(item["value"]), "说已配置却没有值"
        assert item["value"] != "" or item["configured"] is None, "空值不该被判成「已配置」"


def test_the_whole_group_reads_the_model_snapshot_exactly_once(model_engine, monkeypatch):
    """整组只读一次库快照：另起一次读就会有两份数据可用，四者才可能各说各话。"""
    seen = counting_model_values(monkeypatch, [BAD_SNAPSHOT])

    item = base_url_item(sysconfig.public_group(MODEL_GROUP, engine=model_engine))
    assert len(seen) == 1, f"一次请求读了 {len(seen)} 次库快照"
    assert item["base_url_problem"] == seen[0]["base_url_problem"]


def test_a_snapshot_change_between_reads_cannot_split_the_four_fields(model_engine, monkeypatch):
    """库里第二次读已经合法了：响应仍按第一次那份快照出，四项不会一半新一半旧。"""
    seen = counting_model_values(monkeypatch, [BAD_SNAPSHOT, GOOD_SNAPSHOT])

    item = base_url_item(sysconfig.public_group(MODEL_GROUP, engine=model_engine))
    assert len(seen) == 1
    assert item["value"] == ""
    assert item["configured"] is False
    assert item["base_url_problem"] and registry.BASE_URL_BLOCKED in item["base_url_problem"]
    assert_self_consistent(item)


def test_the_reverse_order_is_just_as_consistent(model_engine, monkeypatch):
    """反向：第一次读合法的地址，第二次读成了非法——响应不许突然冒出一条原因。"""
    seen = counting_model_values(monkeypatch, [GOOD_SNAPSHOT, BAD_SNAPSHOT])

    item = base_url_item(sysconfig.public_group(MODEL_GROUP, engine=model_engine))
    assert len(seen) == 1
    assert item["value"] == GOOD_URL
    assert item["base_url_problem"] is None
    assert item["configured"] is None
    assert item["readonly"] is False
    assert_self_consistent(item)


def test_the_item_entry_takes_a_snapshot_and_no_bare_values_mapping():
    """入口只收快照：那个可以和库脱钩的裸 values 映射已经不在签名里，没地方塞第二份数据。"""
    params = inspect.signature(sysconfig.public_item).parameters
    assert "snapshot" in params, "单项入口没有快照参数"
    assert "values" not in params, "裸 values 入参还在：调用方的值与库里的原因可以各说各话"


def test_the_item_entry_builds_its_own_snapshot_when_none_is_passed(model_engine, monkeypatch):
    """不给快照时自己读一次，且只读一次：单独调单项也是同一个口径。"""
    seen = counting_model_values(monkeypatch, [BAD_SNAPSHOT, GOOD_SNAPSHOT])

    item = sysconfig.public_item("TA_BASE_URL", engine=model_engine)
    assert len(seen) == 1
    assert item["value"] == ""
    assert item["configured"] is False
    assert item["base_url_problem"] == BAD_SNAPSHOT["base_url_problem"]


def test_a_passed_snapshot_is_used_as_is_without_reading_the_database(model_engine, monkeypatch):
    """递进来的快照就是唯一来源：这条路一次库都不读，四项只能从那份快照出。"""
    seen = counting_model_values(monkeypatch, [GOOD_SNAPSHOT])
    values = {
        "TA_LLM_PROVIDER": registry.PRESET_CUSTOM,
        "TA_BASE_URL": "",
        "TA_LLM_QUICK": "q",
        "TA_LLM_DEEP": "d",
        "TA_API_KEY": sysconfig.MASK,
    }
    snapshot = sysconfig._Snapshot(values, BAD_SNAPSHOT["base_url_problem"])

    item = sysconfig.public_item("TA_BASE_URL", engine=model_engine, snapshot=snapshot)
    assert seen == [], "给了快照还去读库：等于又造了第二份数据"
    assert item["value"] == ""
    assert item["configured"] is False
    assert item["base_url_problem"] == BAD_SNAPSHOT["base_url_problem"]
    assert_self_consistent(item)


def test_resolved_is_the_values_half_of_the_same_snapshot(model_engine):
    """``resolved()`` 就是快照的取值那一半：两条路没有第二份实现。"""
    registry.save_overrides({"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": BAD_URL}, engine=model_engine)

    snapshot = sysconfig.read_snapshot(model_engine)
    assert sysconfig.resolved(model_engine) == snapshot.values
    assert snapshot.values["TA_BASE_URL"] == ""
    assert snapshot.base_url_problem and registry.BASE_URL_BLOCKED in snapshot.base_url_problem


def test_a_real_illegal_row_keeps_the_four_fields_consistent(model_engine, client, auth_headers):
    """真库里的非法地址：接口那一组读数四项一致（用真库再钉一次，不只看替身）。"""
    registry.save_overrides({"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": BAD_URL}, engine=model_engine)

    group = client.get(f"/admin/api/config/{MODEL_GROUP}", headers=auth_headers).json()["group"]
    item = base_url_item(group)
    assert item["value"] == ""
    assert item["configured"] is False
    assert item["readonly"] is False
    assert item["base_url_problem"] and registry.BASE_URL_BLOCKED in item["base_url_problem"]
    assert_self_consistent(item)


def test_a_real_legal_row_carries_no_reason_and_no_false_alarm(model_engine, client, auth_headers):
    """真库里的合法地址：值原样回、原因为 None，四项同样是同一份快照里的读数。"""
    registry.save_overrides({"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": GOOD_URL}, engine=model_engine)

    item = base_url_item(client.get(f"/admin/api/config/{MODEL_GROUP}", headers=auth_headers).json()["group"])
    assert item["value"] == GOOD_URL
    assert item["base_url_problem"] is None
    assert item["readonly"] is False
    assert_self_consistent(item)


def test_the_group_shape_is_unchanged_apart_from_the_new_key(model_engine):
    """分组结构不变：分区元数据随组下发，只有 Base URL 项多出 ``base_url_problem``。"""
    registry.save_overrides({"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": BAD_URL}, engine=model_engine)

    group = sysconfig.public_group(MODEL_GROUP, engine=model_engine)
    assert list(group) == [
        "key",
        "label",
        "hint",
        "kind",
        "section",
        "section_label",
        "order",
        "items",
    ]
    # 拿一个普通项当基准：只有 Base URL 项比它多一个键，别项一个都不多
    reference = next(item for item in group["items"] if item["key"] == "TA_LLM_QUICK")
    extra = {item["key"]: sorted(set(item) - set(reference)) for item in group["items"]}
    assert extra["TA_BASE_URL"] == ["base_url_problem"]
    assert all(not keys for key, keys in extra.items() if key != "TA_BASE_URL")
