"""三维归因与逐笔命中判定：策略 / 分析师 / 市场阶段。

每笔已平仓交易都被摆成「当时论据 vs 实际走势」两条并列文本，再给一个四值结论
（``right`` / ``wrong`` / ``partial`` / ``unknown``）：判断对在哪、错在哪写进 ``reason``，
逐分析师对照写进 ``analyst_json``。

判定是**确定性规则**，不调用模型、不猜测：方向取自当时报告的方向 / 决策字段，
结果取自这笔成交的实际收益率；两侧任一缺失就只能给 ``unknown`` 并写明缺哪一侧。
没有关联分析报告的手动单不反推、不补一份「最像的报告」，只单列一档参与统计。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

from . import metrics

#: 三维归因：键 = 维度代号，值 = 展示名、说明与取不到时的组名。
DIMENSIONS: Dict[str, Dict[str, Any]] = {
    "strategy": {
        "label": "按选股策略",
        "short": "策略",
        "note": "按每笔成交入池时用的策略归组",
        "unknown_label": "无候选池来源",
    },
    "analyst": {
        "label": "按分析师",
        "short": "分析师",
        "note": "按该笔分析里参与发言的分析师归组",
        "unknown_label": "未记录分析师",
    },
    "market_phase": {
        "label": "按市场阶段",
        "short": "市场阶段",
        "note": "以当日宏观快照的时钟象限为准",
        "unknown_label": "未识别",
    },
}

#: 四值结论的展示名与色阶键。
VERDICTS: Dict[str, str] = {
    "right": "命中",
    "wrong": "未命中",
    "partial": "部分命中",
    "unknown": "无法归因",
}

#: 市场阶段固定顺序；未识别永远排在最后。
PHASE_ORDER: Sequence[str] = ("复苏", "过热", "滞胀", "衰退")

BULL_WORDS = ("看多", "偏多", "买入", "增持", "做多", "bull", "buy")
BEAR_WORDS = ("看空", "偏空", "卖出", "减持", "做空", "bear", "sell")
NEUTRAL_WORDS = ("中性", "观望", "持有", "hold", "neutral")

CONFIDENCE_HIGH = 70
CONFIDENCE_MID = 40


def stance_of(text: Any) -> Optional[str]:
    """把方向 / 决策文字归一成 ``bull`` / ``bear`` / ``neutral``；认不出返回 ``None``。"""
    raw = str(text or "").strip().lower()
    if not raw:
        return None
    for word in BULL_WORDS:
        if word in raw:
            return "bull"
    for word in BEAR_WORDS:
        if word in raw:
            return "bear"
    for word in NEUTRAL_WORDS:
        if word in raw:
            return "neutral"
    return None


def confidence_label(value: Any) -> str:
    number = metrics.as_float(value)
    if number is None:
        return "未知"
    if number >= CONFIDENCE_HIGH:
        return "高"
    if number >= CONFIDENCE_MID:
        return "中"
    return "低"


def _report_of(row: Mapping[str, Any]) -> Mapping[str, Any]:
    report = row.get("report")
    return report if isinstance(report, Mapping) else {}


def expected_text(row: Mapping[str, Any]) -> str:
    """当时论据：方向 / 决策、信心档、目标价与止损价，缺哪个就不写哪个。"""
    report = _report_of(row)
    if not report:
        return "无分析来源（手动下单）"
    parts: List[str] = []
    stance = str(report.get("decision") or report.get("direction") or "").strip()
    if stance:
        parts.append(stance)
    if report.get("direction") and report.get("decision"):
        parts.append(str(report["direction"]))
    parts.append(f"信心{confidence_label(report.get('confidence'))}")
    target = metrics.as_float(report.get("target_price"))
    if target is not None:
        parts.append(f"目标价 {target:.2f}")
    stop = metrics.as_float(report.get("stop_loss_price"))
    if stop is not None:
        parts.append(f"止损价 {stop:.2f}")
    return " · ".join(parts)


def actual_text(row: Mapping[str, Any]) -> str:
    """实际走势：平仓日、成交价、成本、收益率、持仓天数与是否触及止盈止损。"""
    parts: List[str] = []
    close_day = str(row.get("close_date") or "")[:10]
    if close_day:
        parts.append(f"{close_day} 平仓")
    price = metrics.as_float(row.get("price"))
    if price is not None:
        parts.append(f"成交价 {price:.2f}")
    cost = metrics.as_float(row.get("cost_price"))
    if cost is not None:
        parts.append(f"成本 {cost:.2f}")
    ret = metrics.as_float(row.get("return_pct"))
    if ret is not None:
        parts.append(f"收益率 {ret:+.2f}%")
    else:
        parts.append("收益率不可算（无匹配买入）")
    days = metrics.as_float(row.get("holding_days"))
    if days is not None:
        parts.append(f"持仓 {int(days)} 天")
    event = row.get("event")
    if isinstance(event, Mapping) and event.get("trigger_type"):
        parts.append(f"触发 {event.get('trigger_type')}")
    return "，".join(parts)


def _analyst_rows(report: Mapping[str, Any], ret: Optional[float]) -> List[Dict[str, Any]]:
    traces = report.get("analyst_traces")
    if isinstance(traces, str):
        try:
            import json

            traces = json.loads(traces)
        except ValueError:
            traces = None
    if not isinstance(traces, Sequence) or isinstance(traces, (str, bytes)):
        return []
    result: List[Dict[str, Any]] = []
    for trace in traces:
        if not isinstance(trace, Mapping):
            continue
        stance = stance_of(trace.get("verdict"))
        result.append(
            {
                "agent": str(trace.get("agent") or ""),
                "verdict": str(trace.get("verdict") or ""),
                "stance": stance,
                "key_finding": str(trace.get("key_finding") or ""),
                "matched": match_stance(stance, ret),
            }
        )
    return result


def match_stance(stance: Optional[str], ret: Optional[float]) -> str:
    """单个方向与结果的一致性：``right`` / ``wrong`` / ``partial`` / ``unknown``。"""
    if stance is None or ret is None:
        return "unknown"
    if abs(ret) <= metrics.FLAT_RETURN_PCT:
        return "partial"
    if stance == "bull":
        return "right" if ret > 0 else "wrong"
    if stance == "bear":
        return "right" if ret < 0 else "wrong"
    return "partial"


def verdict_of(row: Mapping[str, Any]) -> Dict[str, Any]:
    """一笔成交的归因结论：四值 + 中文理由 + 逐分析师对照。"""
    report = _report_of(row)
    ret = metrics.as_float(row.get("return_pct"))
    expected = expected_text(row)
    actual = actual_text(row)
    analysts = _analyst_rows(report, ret)

    if not report:
        return {
            "verdict": "unknown",
            "reason": "该笔为手动下单，未关联当时的分析报告，只计入统计、不出归因结论。",
            "expected": expected,
            "actual": actual,
            "analyst_json": analysts,
        }
    if ret is None:
        return {
            "verdict": "unknown",
            "reason": "这笔卖出没有匹配到同标的的在先买入，收益率算不出来，本次不归因。",
            "expected": expected,
            "actual": actual,
            "analyst_json": analysts,
        }

    stance = stance_of(report.get("direction")) or stance_of(report.get("decision"))
    if stance is None:
        return {
            "verdict": "unknown",
            "reason": "当时的报告没给出可判读的方向或决策，无法与实际结果对照。",
            "expected": expected,
            "actual": actual,
            "analyst_json": analysts,
        }

    verdict = match_stance(stance, ret)
    words = {"bull": "看多", "bear": "看空", "neutral": "中性"}[stance]
    if verdict == "right":
        reason = f"当时判断为{words}，这笔实际收益率 {ret:+.2f}%，方向与结果一致。"
    elif verdict == "wrong":
        reason = f"当时判断为{words}，这笔实际收益率 {ret:+.2f}%，方向与结果相反。"
    elif verdict == "partial":
        if stance == "neutral":
            reason = f"当时判断为中性（HOLD），这笔实际收益率 {ret:+.2f}%，方向未表态，按部分命中记。"
        else:
            reason = (
                f"当时判断为{words}，这笔实际收益率 {ret:+.2f}%，"
                f"落在 ±{metrics.FLAT_RETURN_PCT}% 的持平区间，方向对但幅度不足。"
            )
    else:
        reason = f"当时判断为{words}，这笔收益率 {ret:+.2f}%，无法判定对错。"
    return {
        "verdict": verdict,
        "reason": reason,
        "expected": expected,
        "actual": actual,
        "analyst_json": analysts,
    }


def build_attributions(rows: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """逐笔归因记录（对齐落库字段），一笔已平仓成交一条。"""
    items: List[Dict[str, Any]] = []
    for row in rows:
        detail = verdict_of(row)
        items.append(
            {
                "trade_id": row.get("trade_id"),
                "report_id": row.get("report_id"),
                "pool_id": row.get("pool_id"),
                "expected": detail["expected"],
                "actual": detail["actual"],
                "verdict": detail["verdict"],
                "reason": detail["reason"],
                "analyst_json": detail["analyst_json"],
            }
        )
    return items


def _strategy_key(row: Mapping[str, Any]) -> Optional[str]:
    pool = row.get("pool")
    if isinstance(pool, Mapping) and pool.get("strategy_id"):
        return str(pool["strategy_id"])
    return None


def _strategy_label(row: Mapping[str, Any]) -> str:
    pool = row.get("pool")
    if isinstance(pool, Mapping):
        name = str(pool.get("strategy_name") or "").strip()
        if name:
            return name
        if pool.get("strategy_id"):
            return str(pool["strategy_id"])
    return DIMENSIONS["strategy"]["unknown_label"]


def _market_key(row: Mapping[str, Any]) -> Optional[str]:
    phase = str(row.get("market_phase") or "").strip()
    return phase or None


def _analyst_names(row: Mapping[str, Any]) -> List[str]:
    names: List[str] = []
    for item in _analyst_rows(_report_of(row), metrics.as_float(row.get("return_pct"))):
        if item["agent"]:
            names.append(item["agent"])
    return names


def members_of(dimension: str, rows: Iterable[Mapping[str, Any]]) -> Dict[str, List[Mapping[str, Any]]]:
    """按维度把成交分组；分析师维度允许一笔成交出现在多个组里。"""
    buckets: Dict[str, List[Mapping[str, Any]]] = {}
    unknown = DIMENSIONS[dimension]["unknown_label"]
    for row in rows:
        if dimension == "analyst":
            names = _analyst_names(row)
            for name in names or [unknown]:
                buckets.setdefault(name, []).append(row)
            continue
        key = _strategy_key(row) if dimension == "strategy" else _market_key(row)
        buckets.setdefault(str(key) if key else unknown, []).append(row)
    return buckets


def _label_of(dimension: str, key: str, rows: Sequence[Mapping[str, Any]]) -> str:
    if dimension == "strategy":
        for row in rows:
            label = _strategy_label(row)
            if label != DIMENSIONS["strategy"]["unknown_label"]:
                return label
        return DIMENSIONS["strategy"]["unknown_label"]
    return key


def _sort_key(dimension: str, key: str, stats: Mapping[str, Any]) -> Any:
    if dimension == "market_phase":
        order = list(PHASE_ORDER)
        rank = order.index(key) if key in order else len(order)
        return (rank, -int(stats.get("trade_count") or 0))
    return (-int(stats.get("trade_count") or 0), key)


def group_summary(dimension: str, rows: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """一个维度的分组表现：组名、笔数、胜率、平均收益率与逐分析师命中率。"""
    if dimension not in DIMENSIONS:
        raise KeyError(f"未知归因维度：{dimension}")
    items = list(rows)
    buckets = members_of(dimension, items)
    result: List[Dict[str, Any]] = []
    for key, members in buckets.items():
        stats = metrics.profit_stats(members)
        entry: Dict[str, Any] = {
            "key": key,
            "label": _label_of(dimension, key, members),
            "dimension": dimension,
        }
        entry.update(stats)
        if dimension == "analyst":
            hits = [
                match_stance(item["stance"], metrics.as_float(row.get("return_pct")))
                for row in members
                for item in _analyst_rows(_report_of(row), metrics.as_float(row.get("return_pct")))
                if item["agent"] == key
            ]
            decided = [value for value in hits if value in ("right", "wrong")]
            entry["stance_hit_count"] = sum(1 for value in decided if value == "right")
            entry["stance_decided"] = len(decided)
            entry["stance_hit_rate"] = (
                round(entry["stance_hit_count"] / len(decided) * 100, 2) if decided else None
            )
        result.append(entry)
    result.sort(key=lambda item: _sort_key(dimension, str(item["key"]), item))
    return result


def group_all(
    rows: Iterable[Mapping[str, Any]],
    dimensions: Optional[Iterable[str]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """三维分组一次算齐；``dimensions`` 可限定只算其中几维。"""
    items = list(rows)
    picked = list(dimensions) if dimensions is not None else list(DIMENSIONS)
    return {name: group_summary(name, items) for name in picked}
