"""五项指标：口径、空值处理与分桶边界。"""

from __future__ import annotations

import pytest

from fusion.review import metrics

ROWS = [
    {"profit_loss": 200.0, "return_pct": 20.0, "holding_days": 5},
    {"profit_loss": -200.0, "return_pct": -10.0, "holding_days": 2},
    {"profit_loss": 100.0, "return_pct": 10.0, "holding_days": 7},
    {"profit_loss": -300.0, "return_pct": -10.0, "holding_days": 4},
    {"profit_loss": 400.0, "return_pct": 10.0, "holding_days": 3},
]


def test_five_metrics_are_declared():
    assert len(metrics.METRICS) == 5
    assert list(metrics.METRICS) == [
        "win_rate",
        "profit_loss_ratio",
        "avg_return_pct",
        "max_single_pnl",
        "avg_holding_days",
    ]
    assert [item["label"] for item in metrics.METRICS.values()] == [
        "胜率",
        "盈亏比",
        "平均收益率",
        "最大单笔盈亏",
        "平均持仓天数",
    ]


def test_profit_stats_matches_hand_computed_readings():
    stats = metrics.profit_stats(ROWS)
    assert stats["trade_count"] == 5
    assert stats["win_count"] == 3
    assert stats["loss_count"] == 2
    assert stats["win_rate"] == 60.0
    assert stats["avg_return_pct"] == 4.0
    assert stats["profit_loss_ratio"] == 0.9333
    assert stats["max_win"] == 400.0
    assert stats["max_loss"] == -300.0
    assert stats["avg_holding_days"] == 4.2
    assert stats["total_profit_loss"] == 200.0


def test_profit_loss_ratio_is_none_without_losses():
    winners = [{"profit_loss": 100.0, "return_pct": 10.0, "holding_days": 2}]
    assert metrics.profit_stats(winners)["profit_loss_ratio"] is None


def test_rows_without_return_are_kept_out_of_the_denominator():
    stats = metrics.profit_stats(ROWS + [{"profit_loss": 50.0, "return_pct": None, "holding_days": 1}])
    assert stats["trade_count"] == 5
    assert stats["win_rate"] == 60.0


def test_holding_distribution_uses_fixed_buckets():
    buckets = metrics.holding_distribution(
        [{"return_pct": 1.0, "holding_days": day} for day in (2, 5, 9, 20, 45)]
    )
    assert [item["label"] for item in buckets] == ["1-3", "4-7", "8-15", "16-30", ">30"]
    assert [item["count"] for item in buckets] == [1, 1, 1, 1, 1]


def test_gap_in_holding_days_lands_in_the_nearest_bucket():
    buckets = metrics.holding_distribution([{"return_pct": 1.0, "holding_days": 31}])
    assert buckets[-1]["count"] == 1
    assert buckets[0]["count"] == 0


def test_summarize_flags_small_sample():
    small = metrics.summarize(ROWS[:2])
    assert small["sample_sufficient"] is False
    assert small["min_sample"] == metrics.MIN_SAMPLE
    assert small["metrics"]["win_rate"] == 50.0
    assert metrics.summarize(ROWS)["sample_sufficient"] is True


def test_group_stats_buckets_missing_keys_as_unknown():
    rows = ROWS + [{"profit_loss": 10.0, "return_pct": 1.0, "holding_days": 1, "strategy_id": None}]
    grouped = metrics.group_stats(ROWS, key_of=lambda row: row.get("strategy_id"))
    assert list(grouped) == ["unknown"]
    assert grouped["unknown"]["trade_count"] == 5
    assert metrics.group_stats(rows, key_of=lambda row: "a")["a"]["trade_count"] == 6


def test_as_float_rejects_junk_without_zero_filling():
    assert metrics.as_float("1.5") == 1.5
    assert metrics.as_float(None) is None
    assert metrics.as_float("abc") is None
    assert metrics.as_float(float("inf")) is None
