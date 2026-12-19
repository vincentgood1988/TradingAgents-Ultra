"""回测采样日：区间内按自然日间隔取交易日，起点落在周末时顺延。

背景（缺陷①）：原实现按 ``interval_days`` 做日历跳步，起点是周日、步长 7 天时
每一步都还是周日，被「只取工作日」过滤后返回空列表，回测任务因此 0 次循环直接
completed、total_dates=0、结果全空。这里把三种验收入参、起点为周一、起点为周六
都钉死。
"""

from __future__ import annotations

from datetime import datetime

from api.services.backtest_service import _get_trading_dates

FMT = "%Y-%m-%d"


def _parse(dates):
    return [datetime.strptime(item, FMT) for item in dates]


def _assert_all_weekdays(dates):
    for item in dates:
        assert datetime.strptime(item, FMT).weekday() < 5, f"{item} 不是交易日"


def _assert_gaps_at_least(dates, step):
    parsed = _parse(dates)
    for earlier, later in zip(parsed, parsed[1:]):
        assert (later - earlier).days >= step, f"{earlier.date()} → {later.date()} 采样间隔不足 {step} 天"


def test_weekly_sampling_from_sunday_start_returns_more_than_20():
    """起点 2026-04-26（周日）、步长 7：必须顺延到 2026-04-27（周一）再每周取一个。"""
    dates = _get_trading_dates("2026-04-26", "2026-10-27", 7)

    assert len(dates) > 20, "周日起点 + 7 天步长不得再返回空列表"
    assert dates[0] == "2026-04-27", "起点非交易日时顺延到其后第一个交易日"
    assert dates == sorted(dates), "采样日必须严格升序"
    assert dates[-1] <= "2026-10-27"
    _assert_all_weekdays(dates)
    _assert_gaps_at_least(dates, 7)


def test_daily_interval_keeps_all_weekdays():
    """步长 1：区间内全部工作日，共 132 个（与修复前对同一区间的工作日总数一致）。"""
    dates = _get_trading_dates("2026-04-26", "2026-10-27", 1)

    assert len(dates) == 132, f"步长 1 应取到区间内全部工作日，实测 {len(dates)}"
    assert dates[0] == "2026-04-27"
    assert dates[-1] == "2026-10-27"
    _assert_all_weekdays(dates)
    parsed = _parse(dates)
    for earlier, later in zip(parsed, parsed[1:]):
        assert (later - earlier).days <= 3, "步长 1 不应跳过工作日（仅跨周末时相差 3 天）"


def test_weekend_only_range_returns_empty():
    """2026-10-24（周六）→ 2026-10-25（周日）：区间内确实没有交易日，空列表才算对。"""
    assert _get_trading_dates("2026-10-24", "2026-10-25", 7) == []


def test_start_on_monday_is_kept_as_first_sample():
    """起点本身是交易日的，直接作为首个采样日，不再顺延。"""
    dates = _get_trading_dates("2026-04-27", "2026-05-31", 7)

    assert dates == ["2026-04-27", "2026-05-04", "2026-05-11", "2026-05-18", "2026-05-25"]


def test_start_on_saturday_shifts_to_next_trading_day():
    """起点 2026-05-02（周六）顺延到下周一 2026-05-04，其后按 7 天自然日间隔继续。"""
    dates = _get_trading_dates("2026-05-02", "2026-05-20", 7)

    assert dates == ["2026-05-04", "2026-05-11", "2026-05-18"]
    assert dates[0] == "2026-05-04"


def test_fortnight_sampling_from_tuesday():
    """步长 14：2026-09-01（周二）起每两周取一个交易日，末位落在 2026-10-27。"""
    dates = _get_trading_dates("2026-09-01", "2026-10-31", 14)

    assert dates == ["2026-09-01", "2026-09-15", "2026-09-29", "2026-10-13", "2026-10-27"]
    _assert_gaps_at_least(dates, 14)


def test_invalid_interval_falls_back_to_daily():
    """interval 传 0 或 None 时按 1 天处理，不抛异常也不返回空。"""
    assert _get_trading_dates("2026-04-26", "2026-04-30", 0) == [
        "2026-04-27", "2026-04-28", "2026-04-29", "2026-04-30",
    ]
    assert _get_trading_dates("2026-04-26", "2026-04-30", None) == [
        "2026-04-27", "2026-04-28", "2026-04-29", "2026-04-30",
    ]
