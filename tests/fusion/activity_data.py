"""资金活跃度用例的公共读数：三项指标各取一组固定值，用例只改自己关心的那一项。"""

from __future__ import annotations

from typing import Any, Dict

#: 三项指标齐全的一组读数（涨跌停 / 融资融券 / 换手率）。
READINGS: Dict[str, Any] = {
    "limit_up_count": 42,
    "limit_down_count": 6,
    "lianban_dist": {"1": 30, "2": 8, "3": 2},
    "margin_balance": 1.7e12,
    "short_balance": 8.2e10,
    "margin_change_pct": 0.31,
    "turnover_rate": 2.05,
    "turnover_ma5": 1.98,
}


def values(**overrides: Any) -> Dict[str, Any]:
    """这组读数的副本，``overrides`` 覆盖指定项（不改共用基底的字典）。"""
    merged = dict(READINGS)
    merged.update(overrides)
    return merged
