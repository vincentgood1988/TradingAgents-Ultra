"""15 项条件：登记清单、阈值合并、逐条件判定与组合方式。"""

from __future__ import annotations

import math

import pytest

from fusion.monitor import condition


def _watch(**overrides):
    base = {
        "symbol": "600519",
        "entry_low": 1880.0,
        "entry_high": 1920.0,
        "take_profit": 2080.0,
        "stop_loss": 1860.0,
        "conditions": condition.default_conditions(),
    }
    base.update(overrides)
    return base


def _quote(**overrides):
    base = {"price": 1932.0, "change_pct": 1.68, "high": 1946.0, "low": 1898.0}
    base.update(overrides)
    return base


def test_condition_count_is_fifteen():
    assert len(condition.CONDITIONS) == 15
    assert condition.TRIGGER_CODES == (
        "change_pct",
        "price_cross_up",
        "price_cross_down",
        "entry_range",
        "take_profit",
        "stop_loss",
        "volume_ratio",
        "turnover_rate",
        "custom_price_1",
        "custom_price_2",
        "custom_price_3",
    )
    assert condition.POLICY_CODES == ("combine_mode", "cooldown_minutes", "auto_execute", "position_size_pct")


def test_every_condition_has_label_and_kind():
    for code, item in condition.CONDITIONS.items():
        assert item.code == code
        assert item.label and item.kind in (condition.TRIGGER_KIND, condition.POLICY_KIND)
        assert item.to_dict()["label"] == item.label


def test_change_pct_hits_upper_threshold():
    result = condition.evaluate(_watch(), _quote(price=1935.0, change_pct=3.6))
    codes = [hit.code for hit in result.hits]
    assert "change_pct" in codes
    hit = next(item for item in result.hits if item.code == "change_pct")
    assert hit.trigger_type == "change_pct"
    assert hit.extra["side"] == "up"
    assert "涨幅 +3.60%" in hit.message


def test_change_pct_hits_lower_threshold():
    result = condition.evaluate(_watch(), _quote(price=1850.0, change_pct=-2.4))
    hit = next(item for item in result.hits if item.code == "change_pct")
    assert hit.extra["side"] == "down"


def test_cross_up_needs_previous_price():
    settings = condition.default_conditions()
    settings["cross_up"] = 1910.0
    watch = _watch(conditions=settings)
    no_history = condition.evaluate(watch, _quote(price=1912.0))
    assert "price_cross_up" in no_history.skipped
    crossed = condition.evaluate(watch, _quote(price=1912.0), last_price=1905.0)
    hits = [hit for hit in crossed.hits if hit.code == "price_cross_up"]
    assert hits and hits[0].trigger_type == "cross_up"
    stayed = condition.evaluate(watch, _quote(price=1912.0), last_price=1911.0)
    assert not [hit for hit in stayed.hits if hit.code == "price_cross_up"]


def test_cross_down_is_off_by_default():
    settings = condition.default_conditions()
    settings["cross_down"] = 1900.0
    watch = _watch(conditions=settings)
    result = condition.evaluate(watch, _quote(price=1890.0), last_price=1905.0)
    assert not [hit for hit in result.hits if hit.code == "price_cross_down"]
    settings["switches"]["price_cross_down"] = True
    result = condition.evaluate(_watch(conditions=settings), _quote(price=1890.0), last_price=1905.0)
    assert [hit for hit in result.hits if hit.code == "price_cross_down"]


def test_entry_range_and_levels():
    inside = condition.evaluate(_watch(), _quote(price=1900.0))
    assert [hit.trigger_type for hit in inside.hits] == ["entry"]
    above = condition.evaluate(_watch(), _quote(price=2100.0, change_pct=0.4))
    assert {hit.trigger_type for hit in above.hits} == {"take_profit"}
    below = condition.evaluate(_watch(), _quote(price=1850.0, change_pct=-1.0))
    assert "stop_loss" in {hit.trigger_type for hit in below.hits}


def test_volume_ratio_skipped_without_field():
    result = condition.evaluate(_watch(), _quote(price=1900.0, change_pct=0.5))
    assert "volume_ratio" in result.skipped
    with_ratio = condition.evaluate(_watch(), _quote(price=1900.0, change_pct=0.5, volume_ratio=2.14))
    hit = next(item for item in with_ratio.hits if item.code == "volume_ratio")
    assert "量比 2.14倍" in hit.message


def test_turnover_rate_threshold_and_switch():
    level = _quote(price=1900.0, change_pct=0.5, turnover_rate=3.42)
    off = condition.evaluate(_watch(), level)
    assert not [hit for hit in off.hits if hit.code == "turnover_rate"]
    assert "turnover_rate" not in off.skipped
    settings = condition.default_conditions()
    settings["switches"]["turnover_rate"] = True
    on = condition.evaluate(_watch(conditions=settings), level)
    assert [hit for hit in on.hits if hit.code == "turnover_rate"]


def test_and_mode_requires_all_active_conditions():
    settings = condition.default_conditions()
    settings["combine"] = "AND"
    for code in ("change_pct", "take_profit", "stop_loss", "price_cross_up"):
        settings["switches"][code] = False
    watch = _watch(conditions=settings)
    partial = condition.evaluate(watch, _quote(price=1900.0, change_pct=0.4))
    assert partial.hits == []
    full = condition.evaluate(watch, _quote(price=1900.0, change_pct=0.4, volume_ratio=2.0))
    assert len(full.hits) == 1
    assert full.hits[0].trigger_type == "combo"
    assert set(full.hits[0].extra["conditions"]) == {"entry_range", "volume_ratio"}


def _custom_watch(settings):
    """只配自定义价格槽位，不让进场区间 / 止盈止损参与判定。"""
    return _watch(
        entry_low=None,
        entry_high=None,
        take_profit=None,
        stop_loss=None,
        conditions=settings,
    )


def _custom_codes(result):
    return [hit.code for hit in result.hits if hit.code.startswith("custom_price_")]


def test_custom_price_slots_registered():
    assert condition.CUSTOM_PRICE_CODES == ("custom_price_1", "custom_price_2", "custom_price_3")
    assert condition.TRIGGER_TYPES["custom_price_2"] == "custom_price_2"
    assert condition.CONDITIONS["custom_price_2"].label == "自定义价格2"
    assert condition.default_conditions()["custom_price_3"] is None


def test_custom_price_is_touched_in_both_directions():
    settings = condition.default_conditions()
    settings["custom_price_1"] = 10.0
    watch = _custom_watch(settings)

    up = condition.evaluate(watch, _quote(price=10.0), last_price=9.0)
    assert _custom_codes(up) == ["custom_price_1"]
    up_hit = next(hit for hit in up.hits if hit.code == "custom_price_1")
    assert up_hit.trigger_type == "custom_price_1"
    assert up_hit.extra["side"] == "up"
    assert "价格上触自定义价位 10" in up_hit.message

    down = condition.evaluate(watch, _quote(price=10.0), last_price=11.0)
    assert _custom_codes(down) == ["custom_price_1"]
    assert next(hit for hit in down.hits if hit.code == "custom_price_1").extra["side"] == "down"

    short = condition.evaluate(watch, _quote(price=9.99), last_price=9.0)
    assert _custom_codes(short) == []


def test_custom_price_needs_previous_tick():
    settings = condition.default_conditions()
    settings["custom_price_1"] = 10.0
    result = condition.evaluate(_custom_watch(settings), _quote(price=10.0))
    assert _custom_codes(result) == []
    assert "custom_price_1" in result.skipped


def test_custom_price_none_or_zero_is_off_and_not_reported_missing():
    settings = condition.default_conditions()
    watch = _custom_watch(settings)
    for value in (None, 0, "not-a-number"):
        settings["custom_price_1"] = value
        result = condition.evaluate(watch, _quote(price=10.0), last_price=9.0)
        assert result.hits == [], value
        assert not [code for code in result.skipped if code.startswith("custom_price_")], value


def test_custom_price_slots_do_not_swallow_each_other():
    settings = condition.default_conditions()
    settings["custom_price_1"] = 10.0
    settings["custom_price_2"] = 12.0
    watch = _custom_watch(settings)

    cross_first = condition.evaluate(watch, _quote(price=10.5), last_price=9.5)
    assert _custom_codes(cross_first) == ["custom_price_1"]

    cross_second = condition.evaluate(watch, _quote(price=12.5), last_price=11.5)
    assert _custom_codes(cross_second) == ["custom_price_2"]


def test_merge_conditions_keeps_custom_prices():
    merged = condition.merge_conditions(
        {"custom_price_1": "12.5", "custom_price_2": 0, "custom_price_3": "not-a-number"}
    )
    assert merged["custom_price_1"] == 12.5
    assert merged["custom_price_2"] == 0.0
    assert merged["custom_price_3"] is None


def test_merge_conditions_drops_negative_custom_price():
    merged = condition.merge_conditions({"custom_price_1": -5, "custom_price_2": "-0.01"})
    assert merged["custom_price_1"] is None
    assert merged["custom_price_2"] is None


def test_merge_conditions_drops_non_finite_custom_price():
    merged = condition.merge_conditions(
        {
            "custom_price_1": float("nan"),
            "custom_price_2": float("inf"),
            "custom_price_3": -math.inf,
        }
    )
    assert merged["custom_price_1"] is None
    assert merged["custom_price_2"] is None
    assert merged["custom_price_3"] is None


def test_custom_price_treats_non_finite_ticks_as_missing():
    settings = condition.default_conditions()
    settings["custom_price_1"] = 10.0
    watch = _custom_watch(settings)
    for quote, last in ((({"price": float("nan")}), 9.0), ({"price": 10.0}, float("nan"))):
        result = condition.evaluate(watch, quote, last_price=last)
        assert _custom_codes(result) == []
        assert "custom_price_1" in result.skipped


def _and_settings(**custom):
    settings = condition.default_conditions()
    settings["combine"] = "AND"
    for code in condition.DEFAULT_SWITCHES:
        settings["switches"][code] = False
    settings["switches"]["volume_ratio"] = True
    settings["volume_ratio"] = 1.0
    settings.update(custom)
    return settings


def test_and_mode_ignores_custom_slot_zero():
    """0 是「关闭」，不能因为 _has_threshold 认 0 而把整组永久压死。"""
    watch = _custom_watch(_and_settings(custom_price_1=0))
    result = condition.evaluate(watch, _quote(price=10.0, change_pct=0.5, volume_ratio=2.0), last_price=9.0)
    assert [hit.trigger_type for hit in result.hits] == ["combo"]
    assert result.hits[0].extra["conditions"] == ["volume_ratio"]


def test_and_mode_ignores_missing_history_for_custom_slot():
    """缺上一 tick 的槽位不进组合：一条历史缺失不该压住其它已满足的条件。"""
    watch = _custom_watch(_and_settings(custom_price_1=10.0))
    result = condition.evaluate(watch, _quote(price=10.0, change_pct=0.5, volume_ratio=2.0))
    assert "custom_price_1" in result.skipped
    assert [hit.trigger_type for hit in result.hits] == ["combo"]
    assert result.hits[0].extra["conditions"] == ["volume_ratio"]


def test_and_mode_requires_configured_custom_slot_when_data_is_available():
    watch = _custom_watch(_and_settings(custom_price_1=10.0))
    result = condition.evaluate(watch, _quote(price=10.0, change_pct=0.5, volume_ratio=2.0), last_price=9.0)
    assert [hit.trigger_type for hit in result.hits] == ["combo"]
    assert set(result.hits[0].extra["conditions"]) == {"custom_price_1", "volume_ratio"}


def test_merge_conditions_ignores_junk():
    merged = condition.merge_conditions(
        {
            "change_up": "4.5",
            "change_down": "not-a-number",
            "combine": "and",
            "cooldown_minutes": "15",
            "switches": {"turnover_rate": 1, "unknown": True},
        }
    )
    assert merged["change_up"] == 4.5
    assert merged["change_down"] == -2.0
    assert merged["combine"] == "AND"
    assert merged["cooldown_minutes"] == 15
    assert merged["switches"]["turnover_rate"] is True
    assert "unknown" not in merged["switches"]


@pytest.mark.parametrize("combine", ["OR", "AND"])
def test_describe_matches_combine_mode(combine):
    settings = condition.default_conditions()
    settings["combine"] = combine
    text = condition.describe(_watch(conditions=settings))
    joiner = " 且 " if combine == "AND" else "；"
    assert joiner in text
    assert "进场区间" in text and "止盈" in text and "止损" in text


def test_describe_empty_when_all_switches_off():
    settings = condition.default_conditions()
    for code in condition.DEFAULT_SWITCHES:
        settings["switches"][code] = False
    assert condition.describe(_watch(conditions=settings)) == "未配置触发条件"
