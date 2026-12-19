"""康波长波：阶段分段、位置标注、窗口文案与置信度。"""

from __future__ import annotations

from fusion.macro import indicators, kondratieff


def test_four_stages_are_fixed():
    assert list(kondratieff.STAGE_ORDER) == ["回升", "繁荣", "衰退", "萧条"]
    assert set(kondratieff.STAGE_FEATURES) == set(kondratieff.STAGE_ORDER)


def test_stage_of_anchor_years():
    assert kondratieff.stage_of(1983) == ("回升", "初期")
    assert kondratieff.stage_of(1985) == ("回升", "中期")
    assert kondratieff.stage_of(2000)[0] == "繁荣"
    assert kondratieff.stage_of(2012)[0] == "衰退"
    assert kondratieff.stage_of(2026) == ("萧条", "末期")
    assert kondratieff.stage_of(1900) == ("回升", "初期")


def test_judge_matches_design_window():
    result = kondratieff.judge(indicators.default_values(), year=2026)
    assert result["phase"] == "萧条末期"
    assert result["wave"] == "第五轮康波"
    assert result["window"] == "2020 起进入回升起点，2024-2027 为回升确认窗口"
    assert result["start_year"] == 2020
    assert 0.40 <= result["confidence"] <= 0.90
    assert [item["stage"] for item in result["stages"]] == ["回升", "繁荣", "衰退", "萧条"]
    assert [item["active"] for item in result["stages"]] == [False, False, False, True]


def test_confidence_moves_with_credit_readings():
    strong = kondratieff.confidence({"pmi": 51.0, "m2": 9.0, "social_financing": 5.0}, "回升", "初期")
    weak = kondratieff.confidence({"pmi": 47.0, "m2": 6.0, "social_financing": 2.0}, "回升", "初期")
    assert strong > weak
    assert kondratieff.confidence({}, "萧条", "末期") <= 0.90
