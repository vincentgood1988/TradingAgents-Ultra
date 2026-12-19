"""D6-SYSCFG：运营端系统配置页的「免费期配额」分组。

读数口径：
- 分组声明带 ``section="business_params"`` 与分区内 ``order=40``；组内六项顺序固定：
  免费期天数 → 每小时两项 → 每日两项（小时桶排在日桶之前，与判定顺序一致）→ 订阅到期禁用清单；
- 订阅到期禁用清单不再单独成卡，排在配额五项之后，类型与默认值沿用原声明；
- 对外取值照抄注册表：默认 7 / 1 / 1 / 5 / 5，上下限 0~365、0~100、0~1000，标签与说明都取注册表原文；
- 配置中心首页（``payload()``）下发同一顺序——页面的导航与卡片都按那份渲染；
- 越界值按既有校验拒绝，不放宽 min/max 让它变绿。
"""

from __future__ import annotations

import pytest
from conftest import temporary_mysql_database

from admin import sysconfig
from admin.billing_store import InvalidPayload
from fusion.config import registry, reload_config

QUOTA_KEYS = (
    "FUSION_FREE_TRIAL_DAYS",
    "FUSION_FREE_ANALYSIS_HOURLY",
    "FUSION_FREE_PICKER_HOURLY",
    "FUSION_FREE_ANALYSIS_DAILY",
    "FUSION_FREE_PICKER_DAILY",
)
READONLY_KEY = "READONLY_DISABLED_CAPABILITIES"
GROUP_KEYS = QUOTA_KEYS + (READONLY_KEY,)
QUOTA_LABEL = "免费期配额"
QUOTA_HINT = "注册后 N 天内按日限额 · 配自有 Key 不受限"


@pytest.fixture(autouse=True)
def clean_overrides():
    """配置覆盖层是全局单例：每条用例前后都清掉，默认值读数不被上一条污染。"""
    registry.clear_overrides()
    reload_config()
    yield
    registry.clear_overrides()
    reload_config()


@pytest.fixture
def config_engine():
    """配置中心的临时库：分组取值要读覆盖层与密文表，落这里，不碰开发库。"""
    with temporary_mysql_database("sysconfig-quota", install_schema=False) as engine:
        yield engine


def test_quota_group_is_a_card_inside_the_business_section():
    """导航已按分区合并：顺序改由 section/order 表达，保存单元仍是 quota 这个组。"""
    group = sysconfig.group_spec("quota")
    assert group["section"] == "business_params"
    assert group["order"] == 40
    business_cards = sorted(
        (row for row in sysconfig.GROUPS if row["section"] == "business_params"),
        key=lambda row: row["order"],
    )
    assert [row["key"] for row in business_cards] == [
        "site",
        "notify",
        "quota",
        "polling",
        "trading",
        "monitor",
    ]


def test_quota_group_declares_the_five_keys_then_the_readonly_list():
    group = sysconfig.group_spec("quota")
    assert group["label"] == QUOTA_LABEL
    assert group["hint"] == QUOTA_HINT
    assert group["kind"] == "quota"
    assert group["keys"] == GROUP_KEYS


def test_public_group_reads_defaults_and_bounds_from_the_registry(config_engine):
    group = sysconfig.public_group("quota", engine=config_engine)
    assert group["label"] == QUOTA_LABEL
    assert group["hint"] == QUOTA_HINT
    items = group["items"]
    assert [item["key"] for item in items] == list(GROUP_KEYS)
    assert [item["type"] for item in items] == ["integer"] * 5 + ["text"]
    assert [item["default"] for item in items[:5]] == ["7", "1", "1", "5", "5"]
    assert [item["value"] for item in items[:5]] == [7, 1, 1, 5, 5]
    assert items[5]["label"] == "订阅到期禁用清单"
    assert items[5]["default"] == ",".join(sysconfig.DEFAULT_READONLY_DISABLED)
    assert [(item["min"], item["max"]) for item in items] == [
        (0, 365),
        (0, 100),
        (0, 100),
        (0, 1000),
        (0, 1000),
        (None, None),
    ]
    for item in items[:5]:
        spec = registry.item(item["key"])
        assert item["label"] == spec["label"]
        assert item["description"] == spec["description"]


def test_config_center_payload_carries_the_quota_group_with_its_section(config_engine):
    """页面按 ``payload()["groups"]`` 渲染：组 key 与保存单元不变，分区元数据随组下发。"""
    groups = {group["key"]: group for group in sysconfig.payload(engine=config_engine)["groups"]}
    assert list(groups) == [group["key"] for group in sysconfig.GROUPS]
    assert groups["quota"]["section"] == "business_params"
    assert groups["quota"]["section_label"] == "业务参数"
    assert groups["quota"]["order"] == 40


@pytest.mark.parametrize(
    "key, value, message",
    [
        ("FUSION_FREE_TRIAL_DAYS", -1, "「免费期天数」不得小于 0"),
        ("FUSION_FREE_TRIAL_DAYS", 366, "「免费期天数」不得大于 365"),
        ("FUSION_FREE_ANALYSIS_HOURLY", 101, "「智能分析每小时次数」不得大于 100"),
        ("FUSION_FREE_PICKER_HOURLY", -1, "「智能选股每小时次数」不得小于 0"),
        ("FUSION_FREE_ANALYSIS_DAILY", 1001, "「智能分析每日次数」不得大于 1000"),
        ("FUSION_FREE_PICKER_DAILY", 1001, "「智能选股每日次数」不得大于 1000"),
    ],
)
def test_out_of_bounds_values_are_refused(key, value, message):
    with pytest.raises(InvalidPayload) as raised:
        sysconfig.save_group("quota", {key: value})
    assert str(raised.value) == message
