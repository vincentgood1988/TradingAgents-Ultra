"""小市值：总市值上限内挑营收与净利同时高增长的标的。"""

from __future__ import annotations

from typing import Any, Mapping

from ..base import SelectionStrategy, as_number, format_metric, linear_score, merge_notes, pick_value

CAP_KEYS = ("总市值", "流通市值")
PROFIT_KEYS = ("净利润增长率", "净利增长率")
REVENUE_KEYS = ("营业收入增长率", "营收增长率")


class SmallCapStrategy(SelectionStrategy):
    """市值越小、净利增速越高，评分越高。"""

    def reason(self, row: Mapping[str, Any]) -> str:
        cap = as_number(pick_value(row, CAP_KEYS))
        return merge_notes(
            f"总市值 {cap / 1e8:.1f} 亿" if cap is not None else "",
            format_metric("营收增长", pick_value(row, REVENUE_KEYS), "{value:.0f}%"),
            format_metric("净利增长", pick_value(row, PROFIT_KEYS), "{value:.0f}%"),
            fallback="小市值成长股",
        )

    def score(self, row: Mapping[str, Any]) -> float:
        cap_score = linear_score(as_number(pick_value(row, CAP_KEYS)), 1e9, 5e9, invert=True)
        profit = as_number(pick_value(row, PROFIT_KEYS))
        if profit is None:
            return cap_score
        return round((cap_score * 0.4) + (linear_score(profit, 100.0, 500.0) * 0.6), 2)
