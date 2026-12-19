"""美林投资时钟：四象限、分数公式、边界与政策取向。"""

from __future__ import annotations

import pytest

from fusion.macro import clock, indicators


def test_four_phases_are_fixed():
    assert set(clock.PHASES) == {"复苏", "过热", "滞胀", "衰退"}
    assert list(clock.PHASE_ORDER) == ["复苏", "过热", "滞胀", "衰退"]


@pytest.mark.parametrize(
    "growth,inflation,expected",
    [
        (0.70, 0.30, "复苏"),
        (0.70, 0.60, "过热"),
        (0.30, 0.60, "滞胀"),
        (0.30, 0.30, "衰退"),
        (0.50, 0.50, "过热"),
        (0.50, 0.49, "复苏"),
    ],
)
def test_classify_quadrants(growth, inflation, expected):
    assert clock.classify(growth, inflation) == expected


def test_scores_are_bounded_and_deterministic():
    values = indicators.default_values()
    growth = clock.growth_score(values)
    inflation = clock.inflation_score(values)
    assert 0.0 <= growth <= 1.0 and 0.0 <= inflation <= 1.0
    assert growth == clock.growth_score(values)
    assert clock.growth_score({"pmi": 90.0, "m2": 20.0, "social_financing": 9.0}) == 1.0
    assert clock.growth_score({"pmi": 10.0, "m2": 1.0, "social_financing": 0.1}) == 0.0


def test_default_readings_land_in_recovery():
    result = clock.evaluate(indicators.default_values())
    assert result["quadrant"] == "复苏"
    assert result["subtitle"] == "增长上行 + 通胀温和"
    assert result["asset"] == "股票、可选消费占优"
    assert [item["phase"] for item in result["phases"]] == ["复苏", "过热", "滞胀", "衰退"]
    assert [item["active"] for item in result["phases"]] == [True, False, False, False]
    assert [item["label"] for item in result["conclusion"]] == [
        "股票偏多",
        "债券中性",
        "大宗商品谨慎",
        "建议仓位 60%～70%",
    ]
    assert "复苏" in result["signals"]["reason"]


def test_hot_readings_land_in_overheat():
    hot = {"pmi": 55.0, "m2": 9.5, "social_financing": 5.0, "cpi": 3.0, "ppi": 4.0, "crb": 150.0}
    result = clock.evaluate(hot)
    assert result["quadrant"] == "过热"
    assert result["conclusion"][2]["label"] == "大宗商品偏多"


def test_policy_stance_follows_phase_and_credit():
    recovery = clock.policy_stance(indicators.default_values(), "复苏")
    assert recovery == {"monetary": "稳健略宽", "fiscal": "积极加力", "tone": "稳增长优先，兼顾汇率"}
    weak_credit = clock.policy_stance({"social_financing": 1.0}, "复苏")
    assert weak_credit["fiscal"] == "加力提效"
    assert clock.policy_stance({}, "衰退")["monetary"] == "宽松"
