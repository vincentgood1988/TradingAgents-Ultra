"""低价擒牛：低价股里挑净利润成倍增长的标的。"""

from __future__ import annotations

from typing import Any, Mapping

from ..base import SelectionStrategy, as_number, format_metric, merge_notes, pick_value

PRICE_KEYS = ("最新价", "股价", "现价")
GROWTH_KEYS = ("净利润增长率", "净利润同比增长率")


class LowPriceBullStrategy(SelectionStrategy):
    """价格与业绩双条件，按净利润增长率降序取前几只。"""

    def reason(self, row: Mapping[str, Any]) -> str:
        return merge_notes(
            format_metric("净利润增长率", pick_value(row, GROWTH_KEYS), "{value:.0f}%"),
            format_metric("股价", pick_value(row, PRICE_KEYS), "{value:.2f} 元"),
            fallback="低价股业绩反转",
        )

    def score(self, row: Mapping[str, Any]) -> float:
        growth = as_number(pick_value(row, GROWTH_KEYS))
        if growth is None:
            return 5.0
        base = linear_score(growth, 100.0, 600.0)
        price = as_number(pick_value(row, PRICE_KEYS))
        if price is not None and price < 5.0:
            base = min(base + 0.5, 10.0)
        return round(base, 2)
