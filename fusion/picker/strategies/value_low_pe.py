"""低估值价值：低市盈率、低市净率、高股息率与低负债的组合筛选。"""

from __future__ import annotations

from typing import Any, Mapping

from ..base import SelectionStrategy, as_number, format_metric, linear_score, merge_notes, pick_value

PE_KEYS = ("市盈率", "市盈率-动态")
PB_KEYS = ("市净率",)
DIVIDEND_KEYS = ("股息率",)


class ValueLowPeStrategy(SelectionStrategy):
    """四条件价值筛选，按股息率降序。"""

    def reason(self, row: Mapping[str, Any]) -> str:
        return merge_notes(
            format_metric("市盈率", pick_value(row, PE_KEYS), "{value:.1f} 倍"),
            format_metric("市净率", pick_value(row, PB_KEYS), "{value:.2f} 倍"),
            format_metric("股息率", pick_value(row, DIVIDEND_KEYS), "{value:.2f}%"),
            fallback="低估值价值股",
        )

    def score(self, row: Mapping[str, Any]) -> float:
        dividend_score = linear_score(as_number(pick_value(row, DIVIDEND_KEYS)), 1.0, 6.0)
        pe = as_number(pick_value(row, PE_KEYS))
        if pe is None or pe <= 0:
            return dividend_score
        return round((dividend_score * 0.6) + (linear_score(pe, 3.0, 20.0, invert=True) * 0.4), 2)
