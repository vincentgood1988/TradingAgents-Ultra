"""加权评分验收：单条权重、归一化热度、情绪聚合与市场情绪占位。"""

from __future__ import annotations

import pytest

from fusion.news import collector, score


def _rows():
    return [
        {
            "platform": "eastmoney",
            "category": "finance",
            "title": "白酒板块放量上涨，主力资金净流入",
            "url": "https://a.example.com/1",
            "hot_value": 1000.0,
        },
        {
            "platform": "eastmoney",
            "category": "finance",
            "title": "部分白酒企业下调全年指引",
            "url": "https://a.example.com/2",
            "hot_value": 500.0,
        },
        {
            "platform": "juejin",
            "category": "tech",
            "title": "开源项目发布新版本",
            "url": "https://b.example.com/1",
            "hot_value": 100.0,
        },
    ]


def test_row_weight_is_platform_times_category():
    rows = _rows()
    assert score.row_weight(rows[0]) == pytest.approx(9 * 1.5)
    assert score.row_weight(rows[2]) == pytest.approx(5 * 0.8)


def test_hot_factor_normalizes_per_platform():
    factors = score.hot_factors(_rows())
    assert factors[0] == pytest.approx(1.0)
    assert factors[1] == pytest.approx(0.5)
    assert factors[2] == pytest.approx(1.0)


def test_row_score_uses_weight_and_hot_factor():
    scored = score.scored_rows(_rows())
    assert scored[0]["score"] == pytest.approx(13.5 * 2.0)
    assert scored[1]["score"] == pytest.approx(13.5 * 1.5)
    assert score.weighted_heat(_rows()) == pytest.approx(13.5 * 2.0 + 13.5 * 1.5 + 4.0 * 2.0)


def test_category_heat_sums_four_categories():
    heats = score.category_heat(_rows())
    assert [item["category"] for item in heats] == ["social", "news", "finance", "tech"]
    finance = next(item for item in heats if item["category"] == "finance")
    tech = next(item for item in heats if item["category"] == "tech")
    assert finance["heat"] == pytest.approx(13.5 * 2.0 + 13.5 * 1.5)
    assert tech["heat"] == pytest.approx(4.0 * 2.0)
    assert finance["share"] > tech["share"]


def test_stance_classification_prefers_dual_lexicon():
    assert score.classify_stance("白酒板块放量上涨，资金净流入") > 0
    assert score.classify_stance("部分企业下调指引，毛利率承压下滑") < 0
    assert score.classify_stance("公司发布公告") == 0
    assert score.stance_label(0.5) == "利好"
    assert score.stance_label(-0.5) == "利空"
    assert score.stance_label(0.0) == "中性"


def test_sentiment_reports_counts_and_heaviest_platform():
    result = score.sentiment(_rows())
    assert result["total"] == 3
    assert result["bullish"] == 1
    assert result["bearish"] == 1
    assert result["neutral"] == 1
    assert result["top_platform"]["key"] == "eastmoney"
    assert result["top_platform"]["caption"] == "财经 9 × 1.5"
    assert -1.0 <= result["score"] <= 1.0


def test_platform_heat_lists_every_declared_platform():
    from fusion.news import platforms as news_platforms

    items = score.platform_heat(_rows())
    assert len(items) == len(news_platforms.PLATFORMS) == 23
    active = [item for item in items if item["count"]]
    assert {item["key"] for item in active} == {"eastmoney", "juejin"}
    assert all(item["online"] is False for item in items if not item["count"])


def test_market_sentiment_is_placeholder_without_quote_snapshot():
    snapshot = score.market_sentiment()
    assert snapshot["status"] == "unavailable"
    assert snapshot["ar"] is None and snapshot["fear_greed"] is None
    filled = score.market_sentiment({"ar": 120.0, "br": 110.0, "fear_greed": 62})
    assert filled["status"] == "ok"
    assert score.fear_greed_label(62) == "偏贪婪"
    assert score.fear_greed_label(None) == ""
    assert score.arbr_verdict(128.4, 96.2) == "情绪分化"
    assert score.arbr_verdict(130.0, 125.0) == "人气旺盛"
    assert score.arbr_verdict(190.0, 150.0) == "情绪过热"
    assert score.arbr_verdict(None, None) == ""


def test_demo_rows_cover_enabled_platforms():
    from fusion.news import platforms

    rows = collector.demo_rows()
    assert {row["platform"] for row in rows} == set(platforms.enabled_keys())
