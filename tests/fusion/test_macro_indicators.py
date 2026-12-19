"""九维宏观指标：条数、口径、展示格式、徽章阈值与行业映射。"""

from __future__ import annotations

import pytest

from fusion.macro import indicators


def test_nine_dimensions_are_fixed():
    assert len(indicators.INDICATORS) == 9
    assert indicators.INDICATOR_KEYS == (
        "pmi",
        "cpi",
        "ppi",
        "social_financing",
        "m2",
        "rate",
        "index_300",
        "crb",
        "sales_area",
    )
    assert len(set(indicators.INDICATOR_KEYS)) == 9


def test_indicator_display_matches_design_card():
    displays = [item["display"] for item in indicators.build_indicators()]
    assert displays == [
        "50.80",
        "0.70%",
        "-1.80%",
        "4.62 万亿",
        "8.30%",
        "1.82%",
        "3,842.16",
        "128.4",
        "-6.20%",
    ]


def test_indicator_labels_cover_four_macro_blocks():
    labels = {item["dimension"] for item in indicators.build_indicators()}
    assert labels == {"增长", "通胀", "信用", "流动性", "市场", "地产"}


def test_overrides_change_both_value_and_badge():
    rows = {item["key"]: item for item in indicators.build_indicators({"pmi": 48.6, "cpi": -0.4})}
    assert rows["pmi"]["value"] == 48.6
    assert rows["pmi"]["badge"] == "回落"
    assert rows["cpi"]["badge"] == "持平"
    assert indicators.badge_by_threshold("pmi", 49.2) == "持平"
    assert indicators.badge_by_threshold("pmi", 48.0) == "回落"
    assert indicators.badge_by_threshold("m2", 9.1) == "改善"
    assert indicators.badge_by_threshold("sales_area", -1.0) == "待观察"
    assert indicators.badge_by_threshold("sales_area", -6.2) == "回落"


def test_unknown_indicator_key_is_rejected():
    with pytest.raises(ValueError):
        indicators.build_indicators({"gdp": 5.0})


def test_indicator_values_roundtrip():
    rows = indicators.build_indicators({"pmi": 51.2})
    values = indicators.indicator_values(rows)
    assert values["pmi"] == 51.2
    assert set(values) == set(indicators.INDICATOR_KEYS)


def test_format_value_kinds():
    assert indicators.format_value(3842.16, indicators.DISPLAY_INDEX) == "3,842.16"
    assert indicators.format_value(128.44, indicators.DISPLAY_PLAIN1) == "128.4"
    assert indicators.format_value(4.62, indicators.DISPLAY_WAN_YI) == "4.62 万亿"
    assert indicators.format_value(0.7, indicators.DISPLAY_PERCENT) == "0.70%"


def test_industry_map_follows_readings():
    rows = indicators.build_industry_map()
    assert [(item["industry"], item["outlook"]) for item in rows] == [
        ("电力设备", "改善"),
        ("半导体", "改善"),
        ("有色金属", "中性"),
        ("食品饮料", "改善"),
        ("房地产", "待观察"),
        ("银行", "回落"),
    ]
    weak = {item["industry"]: item for item in indicators.build_industry_map({"pmi": 47.0, "cpi": -0.6})}
    assert weak["电力设备"]["outlook"] == "待观察"
    assert weak["食品饮料"]["outlook"] == "待观察"
    assert all(len(item["tickers"]) == 2 for item in rows)
