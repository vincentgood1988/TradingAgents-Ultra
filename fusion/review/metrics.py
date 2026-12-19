"""五项绩效指标与持仓天数分布，全部是纯函数，不读库、不写库。

口径固定且唯一：

- 胜率 = 盈利笔数 ÷ 已平仓笔数，盈利按扣除费用后的净额（``profit_loss > 0``）判定；
- 盈亏比 = 平均盈利额 ÷ 平均亏损额（取绝对值），区间内没有亏损交易时返回 ``None``，
  不输出无穷大；
- 平均收益率 = 已平仓交易收益率的算术平均；
- 最大单笔盈亏 = 最大单笔盈利与最大单笔回撤同时给出（``max_win`` / ``max_loss``）；
- 平均持仓天数 = 建仓日到平仓日的自然日天数均值。

所有指标只在「算得出收益率的已平仓交易」上统计：卖出没有匹配到在先买入的那类记录计入
``unmatched_count``，不进分母，避免用缺失值拉低或抬高读数。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

#: 五项指标：代号 → 展示名、单位与口径说明（顺序即页面展示顺序）。
METRICS: Dict[str, Dict[str, str]] = {
    "win_rate": {
        "label": "胜率",
        "unit": "%",
        "rule": "盈利笔数 ÷ 已平仓笔数，盈利按净额判定",
    },
    "profit_loss_ratio": {
        "label": "盈亏比",
        "unit": "倍",
        "rule": "平均盈利额 ÷ 平均亏损额（取绝对值），无亏损交易时留空",
    },
    "avg_return_pct": {
        "label": "平均收益率",
        "unit": "%",
        "rule": "已平仓交易收益率的算术平均",
    },
    "max_single_pnl": {
        "label": "最大单笔盈亏",
        "unit": "%",
        "rule": "最大单笔盈利与最大单笔回撤同时给出",
    },
    "avg_holding_days": {
        "label": "平均持仓天数",
        "unit": "天",
        "rule": "建仓日到平仓日的自然日均值",
    },
}

#: 持仓天数分桶（下界含、上界含；``None`` 表示无上界）。
HOLDING_BUCKETS: Sequence[Sequence[Any]] = (
    ("1-3", 1, 3),
    ("4-7", 4, 7),
    ("8-15", 8, 15),
    ("16-30", 16, 30),
    (">30", 31, None),
)

#: 出结论的最小样本：已平仓不足这个笔数时只出指标、不出结论。
MIN_SAMPLE = 5

#: 收益率绝对值不超过这个百分点时按「基本持平」处理。
FLAT_RETURN_PCT = 0.5

#: 分组统计时表示「取不到该维度」的组键。
UNKNOWN_KEY = "unknown"


def as_float(value: Any) -> Optional[float]:
    """把库里的数值转成 float；空值与非法值一律返回 ``None``，不做 0 兜底。"""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _mean(values: Sequence[float]) -> Optional[float]:
    return round(sum(values) / len(values), 4) if values else None


def priced_rows(rows: Iterable[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """只保留算得出收益率的行（已平仓且有 ``return_pct``）。"""
    return [row for row in rows if as_float(row.get("return_pct")) is not None]


def profit_stats(rows: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """一组已平仓交易的指标：笔数、胜率、盈亏比、最大盈亏、平均持仓天数。"""
    usable = priced_rows(rows)
    profits = [as_float(row.get("profit_loss")) for row in usable]
    profits = [value for value in profits if value is not None]
    returns = [as_float(row.get("return_pct")) for row in usable]
    returns = [value for value in returns if value is not None]
    wins = [value for value in profits if value > 0]
    losses = [value for value in profits if value < 0]
    holding = [as_float(row.get("holding_days")) for row in usable]
    holding = [value for value in holding if value is not None]

    avg_win = _mean(wins)
    avg_loss = _mean(losses)
    ratio: Optional[float] = None
    if avg_win is not None and avg_loss not in (None, 0):
        ratio = round(avg_win / abs(avg_loss), 4)

    trade_count = len(usable)
    win_count = len(wins)
    win_rate = round(win_count / trade_count * 100, 2) if trade_count else None
    return {
        "trade_count": trade_count,
        "win_count": win_count,
        "loss_count": len(losses),
        "flat_count": trade_count - win_count - len(losses),
        "win_rate": win_rate,
        "avg_return_pct": _mean(returns),
        "profit_loss_ratio": ratio,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "max_win": max(profits) if profits else None,
        "max_loss": min(profits) if profits else None,
        "max_win_pct": max(returns) if returns else None,
        "max_loss_pct": min(returns) if returns else None,
        "avg_holding_days": _mean(holding),
        "total_profit_loss": round(sum(profits), 2) if profits else None,
    }


def holding_distribution(rows: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """持仓天数分桶计数（桶固定五档，空桶也给 0，便于前端画固定顺序的条形）。"""
    counts: Dict[str, int] = {label: 0 for label, _low, _high in HOLDING_BUCKETS}
    for row in priced_rows(rows):
        days = as_float(row.get("holding_days"))
        if days is None:
            continue
        for label, low, high in HOLDING_BUCKETS:
            if days >= low and (high is None or days <= high):
                counts[label] += 1
                break
    total = sum(counts.values())
    return [
        {
            "label": label,
            "min": low,
            "max": high,
            "count": counts[label],
            "pct": round(counts[label] / total * 100, 2) if total else 0.0,
        }
        for label, low, high in HOLDING_BUCKETS
    ]


def group_stats(
    rows: Iterable[Mapping[str, Any]],
    key_of: Callable[[Mapping[str, Any]], Optional[str]],
) -> Dict[str, Dict[str, Any]]:
    """按 ``key_of`` 分组后逐组算同一套指标；组键为空归入 ``unknown``。"""
    buckets: Dict[str, List[Mapping[str, Any]]] = {}
    for row in rows:
        key = key_of(row)
        label = str(key) if key not in (None, "") else UNKNOWN_KEY
        buckets.setdefault(label, []).append(row)
    return {label: profit_stats(items) for label, items in sorted(buckets.items())}


def summarize(rows: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """区间总览：五项指标 + 分桶 + 样本是否够出结论。"""
    items = list(rows)
    stats = profit_stats(items)
    sufficient = stats["trade_count"] >= MIN_SAMPLE
    return {
        "metrics": stats,
        "holding_distribution": holding_distribution(items),
        "sample_sufficient": sufficient,
        "min_sample": MIN_SAMPLE,
        "unmatched_count": sum(1 for row in items if as_float(row.get("return_pct")) is None),
        "definitions": METRICS,
    }
