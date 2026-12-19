"""净利增长：只要业绩增速达标，再按成交额从小到大取容易被忽略的标的。"""

from __future__ import annotations

from typing import Any, Mapping

from ..base import SelectionStrategy, as_number, format_metric, linear_score, merge_notes, pick_value

GROWTH_KEYS = ("净利润增长率", "净利润同比增长率")
TURNOVER_KEYS = ("成交额", "成交金额")


class ProfitGrowthStrategy(SelectionStrategy):
    """业绩增速单条件，成交额升序给出关注度偏低的一批。"""

    def reason(self, row: Mapping[str, Any]) -> str:
        return merge_notes(
            format_metric("净利润增长率", pick_value(row, GROWTH_KEYS), "{value:.1f}%"),
            format_metric("成交额", pick_value(row, TURNOVER_KEYS), "{value:.0f} 元"),
            fallback="净利润增速待核对",
        )

    def score(self, row: Mapping[str, Any]) -> float:
        growth_score = linear_score(as_number(pick_value(row, GROWTH_KEYS)), 10.0, 150.0)
        turnover = as_number(pick_value(row, TURNOVER_KEYS))
        if turnover is None:
            return growth_score
        return round(min(growth_score + (0.8 if turnover < 3e8 else 0.0), 10.0), 2)
