"""平台定义验收：23 个平台、四类目权重四档、权重表口径。"""

from __future__ import annotations

import pytest

from fusion.news import platforms


def test_platform_count_is_exactly_23_with_unique_names():
    assert len(platforms.PLATFORMS) == platforms.PLATFORM_COUNT == 23
    assert len({item["name"] for item in platforms.PLATFORMS}) == 23
    assert len({item["key"] for item in platforms.PLATFORMS}) == 23


def test_category_weights_are_four_tiers():
    assert sorted(platforms.CATEGORY_WEIGHT.values()) == [0.8, 1.0, 1.2, 1.5]
    assert platforms.CATEGORY_WEIGHT["finance"] == 1.5
    assert platforms.CATEGORY_WEIGHT["social"] == 1.2
    assert platforms.CATEGORY_WEIGHT["news"] == 1.0
    assert platforms.CATEGORY_WEIGHT["tech"] == 0.8


def test_category_platform_counts_match_definition():
    counts = {category: len(platforms.platforms_in(category)) for category in platforms.CATEGORY_ORDER}
    assert counts == {"social": 8, "news": 7, "finance": 5, "tech": 3}
    assert sum(counts.values()) == 23


def test_base_weight_multiplies_platform_and_category_weight():
    assert platforms.base_weight("eastmoney") == pytest.approx(9 * 1.5)
    assert platforms.base_weight("weibo") == pytest.approx(10 * 1.2)
    assert platforms.base_weight("baidu") == pytest.approx(8 * 1.0)
    assert platforms.base_weight("cctv") == pytest.approx(7 * 1.0)
    assert platforms.base_weight("cls") == pytest.approx(8 * 1.5)
    assert platforms.base_weight("juejin") == pytest.approx(5 * 0.8)
    assert platforms.base_weight("not_exist") == 0.0


def test_weight_table_lists_enabled_platforms_in_page_order():
    rows = platforms.weight_table()
    assert len(rows) == 5
    assert [row["index"] for row in rows] == [1, 2, 3, 4, 5]
    assert [row["name"] for row in rows] == ["今日头条", "新闻联播", "财联社", "华尔街见闻", "掘金"]
    groups = platforms.grouped_platforms()
    assert [group["label"] for group in groups] == ["社交", "新闻", "财经", "科技"]
    assert [group["count"] for group in groups] == [0, 2, 2, 1]


def test_full_weight_table_keeps_all_23_rows_behind_the_flag():
    rows = platforms.weight_table(include_disabled=True)
    assert len(rows) == 23
    assert [row["index"] for row in rows] == list(range(1, 24))
    assert rows[0]["name"] == "微博"
    assert rows[-1]["name"] == "掘金"
    groups = platforms.grouped_platforms(include_disabled=True)
    assert [group["count"] for group in groups] == [8, 7, 5, 3]


def test_browser_channel_platforms_have_no_endpoint():
    for item in platforms.PLATFORMS:
        if item["channel"] == "browser":
            assert item["endpoint"] == ""
        else:
            assert item["endpoint"].startswith("https://")


def test_validate_rejects_broken_definition(monkeypatch):
    broken = platforms.PLATFORMS[:22]
    monkeypatch.setattr(platforms, "PLATFORMS", broken)
    with pytest.raises(ValueError):
        platforms.validate()


def test_every_platform_carries_a_boolean_enabled_switch():
    assert len(platforms.PLATFORMS) == 23
    flags = {item["key"]: item["enabled"] for item in platforms.PLATFORMS}
    assert all(isinstance(value, bool) for value in flags.values())
    assert {key for key, value in flags.items() if value} == {
        "wallstreetcn",
        "jinritoutiao",
        "juejin",
        "cls",
        "cctv",
    }
    assert sum(1 for value in flags.values() if value) == 5
    assert sum(1 for value in flags.values() if not value) == 18


def test_disabled_platforms_keep_every_field_they_had():
    for item in platforms.PLATFORMS:
        assert set(item) == {"key", "name", "category", "weight", "channel", "endpoint", "enabled"}
    assert platforms.enabled_keys() == ["jinritoutiao", "cctv", "cls", "wallstreetcn", "juejin"]
    assert platforms.is_enabled("juejin") is True
    assert platforms.is_enabled("cls") is True
    assert platforms.is_enabled("cctv") is True
    assert platforms.is_enabled("eastmoney") is False
    assert platforms.is_enabled("weibo") is False
    assert platforms.is_enabled("not_exist") is False


def test_news_platforms_carry_no_primary_or_fallback_role():
    """新闻只认 enabled 开关：平台定义里不许出现主源/降级概念。"""
    for item in platforms.PLATFORMS:
        assert "role" not in item
        assert "primary" not in item
        assert "fallbacks" not in item
