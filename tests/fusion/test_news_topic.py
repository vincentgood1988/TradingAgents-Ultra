"""话题聚合验收：分词过滤、热度公式、Top 20 截断与快照落库。"""

from __future__ import annotations

import pytest

from fusion.news import topic


def _row(platform, title, hot=100.0, category="finance"):
    return {
        "platform": platform,
        "category": category,
        "title": title,
        "url": f"https://example.invalid/{platform}/{abs(hash(title))}",
        "hot_value": hot,
    }


def test_tokenize_drops_stopwords_short_tokens_and_digits():
    tokens = topic.tokenize("白酒板块早盘走强 2026 年 3 月，主力资金净流入")
    assert "白酒" in tokens
    assert "板块" not in tokens
    assert "早盘" not in tokens
    assert "2026" not in tokens
    assert all(len(token) >= 2 for token in tokens)


def test_heat_formula_is_share_scaled_with_cross_platform_bonus():
    # 词频占比 5% → 基础热度 50；跨平台加成按 5/3 档位
    assert topic.heat_of(5, 100, 1) == pytest.approx(50.0)
    assert topic.heat_of(5, 100, 3) == pytest.approx(60.0)
    assert topic.heat_of(5, 100, 5) == pytest.approx(70.0)
    assert topic.heat_of(5, 100, 22) == pytest.approx(70.0)


def test_heat_is_capped_at_100():
    assert topic.heat_of(40, 100, 5) == pytest.approx(100.0)
    assert topic.heat_of(200, 100, 0) == pytest.approx(100.0)


def test_heat_of_zero_frequency_is_zero():
    assert topic.heat_of(0, 100, 5) == 0.0
    assert topic.heat_of(5, 0, 5) == 0.0


def test_cross_platform_bonus_tiers():
    assert topic.cross_platform_bonus(2) == 0.0
    assert topic.cross_platform_bonus(3) == 10.0
    assert topic.cross_platform_bonus(5) == 20.0


def test_build_topics_returns_at_most_20_sorted_by_heat():
    topics = topic.build_topics(demo=True)
    assert 0 < len(topics) <= topic.TOP_N
    heats = [item["heat"] for item in topics]
    assert heats == sorted(heats, reverse=True)
    assert all(0 <= heat <= 100 for heat in heats)
    assert [item["rank"] for item in topics] == list(range(1, len(topics) + 1))
    for item in topics:
        assert {"topic", "heat", "freq", "platform_count", "weighted_heat", "sentiment"} <= set(item)


def test_build_topics_counts_platforms_across_sources():
    rows = [
        _row("weibo", "白酒动销数据转正"),
        _row("eastmoney", "白酒批价企稳回升"),
        _row("cls", "白酒渠道库存去化"),
    ]
    topics = topic.build_topics(rows)
    hit = next(item for item in topics if item["topic"] == "白酒")
    assert hit["platform_count"] == 3
    assert hit["freq"] == 3
    # 三条标题的总词数很少，词频占比远超 10%，热度直接封顶 100
    assert hit["heat"] == pytest.approx(100.0)


def test_build_topics_empty_input_returns_empty_list():
    assert topic.build_topics([]) == []


def test_store_and_load_topics_roundtrip():
    topics = topic.build_topics(demo=True)[:5]
    stored = topic.store_topics(topics, "2026-01-01T00:00:00+00:00")
    assert stored == len(topics)
    loaded = topic.load_topics()
    assert len(loaded) == len(topics)
    assert loaded[0]["topic"] == topics[0]["topic"]
    assert loaded[0]["heat"] == pytest.approx(topics[0]["heat"])
    assert loaded[0]["sentiment_label"] in ("利好", "利空", "中性")
    assert topic.latest_snapshot() == "2026-01-01T00:00:00+00:00"


def test_previous_snapshot_requires_two_stamps():
    topics = topic.build_topics(demo=True)[:3]
    topic.store_topics(topics, "2026-01-01T00:00:00+00:00")
    assert topic.previous_snapshot() == []
    topic.store_topics(topics, "2026-01-02T00:00:00+00:00")
    previous = topic.previous_snapshot()
    assert [item["topic"] for item in previous] == [item["topic"] for item in topics]
