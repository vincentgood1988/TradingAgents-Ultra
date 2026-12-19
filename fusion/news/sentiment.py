"""新闻情绪增强与市场情绪三指标。

新闻侧：23 平台产物按「流量规模 / 财经平台活跃度 / 关键词覆盖」三因子合成 0-100 情绪指数，
三因子权重来自配置；产物可拼成一段摘要文本，作为底座 ``news_analyst`` 的输入
（换源不换脑：只换数据源，Agent 的 prompt、结构化输出与图连接都不动）。

市场侧：ARBR 人气意愿、大盘涨跌家数与恐慌贪婪指数。实采开关关闭时不取任何行情，
统一返回占位；取数失败同样只降级为占位并附原因，不把异常抛给调用方。
"""

from __future__ import annotations

import csv
import io
from datetime import date, timedelta
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import platforms as platform_mod
from . import score as score_mod

#: 情绪指数五档：上界与标签，逐档比较。
SENTIMENT_BANDS: Tuple[Tuple[float, str], ...] = (
    (20.0, "极度悲观"),
    (40.0, "悲观"),
    (60.0, "中性"),
    (80.0, "乐观"),
    (100.0, "极度乐观"),
)

#: 样本为空时的档位标签：一条样本都没有就不落档，不把缺数据说成某种情绪。
EMPTY_SAMPLE_LABEL = "样本不足"

#: 流量规模分档：条数下界与得分，从高到低匹配。
FLOW_BANDS: Tuple[Tuple[int, int], ...] = ((500, 90), (300, 70), (150, 50), (50, 30))
FLOW_FLOOR = 10

#: 三因子权重键与缺省值（声明式配置里的同名项优先）。
WEIGHT_KEYS: Dict[str, str] = {
    "flow": "FUSION_SENTIMENT_FLOW_WEIGHT",
    "platform": "FUSION_SENTIMENT_PLATFORM_WEIGHT",
    "keyword": "FUSION_SENTIMENT_KEYWORD_WEIGHT",
}
DEFAULT_WEIGHTS: Dict[str, int] = {"flow": 40, "platform": 30, "keyword": 30}

#: 关键词覆盖的四组词表；一条新闻命中任一词即算该组命中。
KEYWORD_GROUPS: Dict[str, Tuple[str, ...]] = {
    "政策": ("政策", "监管", "补贴", "降准", "降息", "减税", "规划", "会议", "部署", "试点"),
    "资金": ("主力", "北向", "外资", "净流入", "净买入", "增持", "回购", "融资", "加仓", "成交额"),
    "业绩": ("业绩", "营收", "净利", "毛利", "预增", "扭亏", "订单", "中标", "产能", "扩产"),
    "风险": ("跌停", "亏损", "违规", "处罚", "立案", "退市", "违约", "爆雷", "减持", "问询"),
}

#: ARBR 解读阈值：AR 四档、BR 两档。
AR_OVERBOUGHT_EXTREME = 180.0
AR_OVERBOUGHT = 150.0
AR_OVERSOLD_EXTREME = 40.0
AR_OVERSOLD = 70.0
BR_OVERBOUGHT_EXTREME = 400.0
BR_OVERBOUGHT = 300.0

#: 恐慌贪婪分档：下界与标签，从高到低匹配。
FEAR_GREED_BANDS: Tuple[Tuple[float, str], ...] = (
    (80.0, "极度贪婪"),
    (60.0, "偏贪婪"),
    (40.0, "中性"),
    (20.0, "偏恐慌"),
    (0.0, "极度恐慌"),
)

#: 大盘情绪块的键位；取不到快照时这些键全为 ``None``。
INDEX_KEYS: Tuple[str, ...] = (
    "index_code",
    "index_name",
    "index_value",
    "index_pct",
    "advancers",
    "decliners",
    "unchanged",
    "total",
    "advance_ratio",
    "breadth_label",
)

#: 市场情绪占位的固定键；取不到数据时这些键全为 ``None``。
MARKET_KEYS: Tuple[str, ...] = (
    "ar",
    "br",
    "arbr_verdict",
    "fear_greed",
    "fear_greed_label",
    "advancers",
    "decliners",
    "unchanged",
    "index_name",
    "index_value",
    "index_pct",
)


def _float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> Optional[int]:
    number = _float(value)
    return None if number is None else int(number)


# ---------------------------------------------------------------------------
# 新闻侧：三因子情绪指数
# ---------------------------------------------------------------------------

def config_weights() -> Dict[str, int]:
    """取三因子权重；读不到配置或之和不为 100 时回落到缺省值。"""
    try:
        from fusion.config import get_config

        config = get_config()
        weights = {key: config.get_int(env, DEFAULT_WEIGHTS[key]) for key, env in WEIGHT_KEYS.items()}
    except Exception:
        return dict(DEFAULT_WEIGHTS)
    if sum(weights.values()) != 100:
        return dict(DEFAULT_WEIGHTS)
    return weights


def flow_factor(count: Any) -> Dict[str, Any]:
    """流量规模分档：条数越多分越高，低于 50 条给下限分。"""
    total = _int(count) or 0
    for lower, score in FLOW_BANDS:
        if total >= lower:
            return {"score": score, "count": total, "band": lower}
    return {"score": FLOW_FLOOR, "count": total, "band": 0}


def platform_factor(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """财经平台活跃度：财经类目条数占比放大 200 倍后封顶 100。"""
    total = len(rows)
    finance = sum(
        1
        for row in rows
        if str((platform_mod.platform(row.get("platform")) or {}).get("category") or row.get("category") or "")
        == "finance"
    )
    ratio = round(finance / total, 4) if total else 0.0
    return {"score": min(int(ratio * 200), 100), "finance_items": finance, "total": total, "ratio": ratio}


def _group_hits(text: str) -> List[str]:
    return [name for name, words in KEYWORD_GROUPS.items() if any(word in text for word in words)]


def keyword_factor(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """关键词覆盖：四组词逐组统计命中条数占比，取四组均值作得分。"""
    total = len(rows)
    hits: Dict[str, int] = {name: 0 for name in KEYWORD_GROUPS}
    for row in rows:
        for name in _group_hits(str(row.get("title") or "")):
            hits[name] += 1
    coverage = {
        name: {"hits": hits[name], "ratio": round(hits[name] / total, 4) if total else 0.0}
        for name in KEYWORD_GROUPS
    }
    average = sum(item["ratio"] for item in coverage.values()) / len(coverage) if coverage else 0.0
    return {"score": min(int(average * 100), 100), "coverage": coverage, "total": total}


def calculate_sentiment_index(rows: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """三因子加权成 0-100 情绪指数；样本为空时不给指数也不落档，只标 ``empty``。

    零样本下 ``index`` 为 ``None``、``label`` 为「样本不足」，``factors`` 一并留空：
    没有样本就没有三因子读数，给 0 分会与「算出来是 0 分」混成同一回事。
    """
    items = [dict(row) for row in (rows or [])]
    weights = config_weights()
    if not items:
        return {
            "index": None,
            "label": EMPTY_SAMPLE_LABEL,
            "status": "empty",
            "weights": weights,
            "factors": {},
            "sample": 0,
        }
    factors = {
        "flow": flow_factor(len(items)),
        "platform": platform_factor(items),
        "keyword": keyword_factor(items),
    }
    index = sum(factors[key]["score"] * weights[key] for key in weights) / 100
    return {
        "index": round(index, 2),
        "label": classify_sentiment(index),
        "status": "ok",
        "weights": weights,
        "factors": factors,
        "sample": len(items),
    }


def classify_sentiment(index: Any) -> str:
    """情绪指数落档；越界值就近夹到 0 / 100。"""
    value = _float(index)
    if value is None:
        return "中性"
    value = max(0.0, min(100.0, value))
    for upper, label in SENTIMENT_BANDS:
        if value < upper:
            return label
    return SENTIMENT_BANDS[-1][1]


def news_sentiment(rows: Optional[Iterable[Mapping[str, Any]]]) -> Dict[str, Any]:
    """新闻情绪结果：三因子指数 + 立场分布 + 强势类目，供页面与 Agent 输入共用。"""
    items = [dict(row) for row in (rows or [])]
    result = calculate_sentiment_index(items)
    stance = score_mod.sentiment(items)
    categories = sorted(
        score_mod.category_heat(items), key=lambda item: item["heat"], reverse=True
    )
    result["stance"] = {
        "score": stance["score"],
        "label": stance["label"],
        "bullish": stance["bullish"],
        "bearish": stance["bearish"],
        "neutral": stance["neutral"],
    }
    result["dominant_category"] = categories[0] if categories and categories[0]["heat"] > 0 else None
    return result


def sample_platforms(rows: Iterable[Mapping[str, Any]]) -> List[str]:
    """这一批行实际来自哪些平台（去空、保序）。

    抬头上的「N 平台」必须按**这批行**算，不能按启用中的平台定义算：``as_analyst_input``
    收的是任意一批行——样例数据、回放出来的历史行、只点名几家平台的子集——按定义表写就会把
    「22 家的历史行」说成 6 家、「只有一家」说成 6 家，抬头的样本来源与实际样本对不上。
    """
    seen: List[str] = []
    for row in rows:
        key = str(row.get("platform") or "").strip()
        if key and key not in seen:
            seen.append(key)
    return seen


def as_analyst_input(rows: Optional[Iterable[Mapping[str, Any]]], symbol: Optional[str] = None, limit: int = 5) -> str:
    """把一批新闻行拼成一段摘要文本，作为 ``news_analyst`` 的输入材料。

    平台家数取自这批行实际来自的平台（见 :func:`sample_platforms`），不取启用中的平台定义：
    抬头要回答的是「这份材料覆盖了哪些源」，不是「系统配了几家源」。
    这批行一条平台都读不出来时，抬头不写家数，改写「平台未标注」——「0 平台」是另一件事
    （覆盖 0 个源），写进去就成了喂给 ``news_analyst`` 的一条假事实。
    """
    items = [dict(row) for row in (rows or [])]
    result = news_sentiment(items)
    lines: List[str] = []
    platforms = sample_platforms(items)
    # 一行都取不到平台时不写「0 平台」：那句话会被 ``news_analyst`` 当事实读成「材料覆盖了
    # 0 个源」，而这批行只是没带 ``platform`` 字段（空样本、回放行、只留标题的行）。
    # 抬头缺的是来源标注，不是平台家数为零，所以把这一项单独说出来。
    head = f"## {len(platforms)} 平台新闻舆情摘要" if platforms else "## 新闻舆情摘要"
    head += f"（样本 {result['sample']} 条"
    if not platforms:
        head += "，平台未标注"
    head += f"，标的 {symbol}）" if symbol else "）"
    lines.append(head)
    if result["index"] is None:
        lines.append(f"- 情绪指数：{result['label']}（{result['status']}），本次不给指数与档位")
    else:
        lines.append(
            f"- 情绪指数：{result['index']:.2f} / 100（{result['label']}）"
            f"；三因子权重 流量 {result['weights']['flow']}% / 财经活跃 {result['weights']['platform']}%"
            f" / 关键词 {result['weights']['keyword']}%"
        )
    lines.append(
        f"- 立场分布：利好 {result['stance']['bullish']} 条 / 利空 {result['stance']['bearish']} 条"
        f" / 中性 {result['stance']['neutral']} 条；加权立场分 {result['stance']['score']:+.2f}"
    )
    if result["factors"]:
        factor_parts = [
            f"流量 {result['factors']['flow']['score']}",
            f"财经活跃 {result['factors']['platform']['score']}",
            f"关键词 {result['factors']['keyword']['score']}",
        ]
        lines.append(f"- 三因子得分：{' / '.join(factor_parts)}")
    if result["dominant_category"]:
        category = result["dominant_category"]
        lines.append(f"- 最热类目：{category['label']}（热度 {category['heat']:.2f}，占比 {category['share'] * 100:.1f}%）")
    scored = score_mod.scored_rows(items)[: max(1, int(limit))]
    if scored:
        lines.append("- 高权重条目：")
        for item in scored:
            info = platform_mod.platform(item.get("platform")) or {}
            lines.append(
                f"  - [{info.get('name', item.get('platform'))}] {item.get('title')}"
                f"（{score_mod.stance_label(item.get('stance'))}，权重 {item.get('weight')}）"
            )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 市场侧：ARBR / 大盘情绪 / 恐慌贪婪
# ---------------------------------------------------------------------------

def normalize_bars(payload: Any) -> List[Dict[str, Any]]:
    """把 OHLCV 归一成升序日线列表；缺列或解析不出的行直接丢弃。"""
    bars: List[Dict[str, Any]] = []
    for row in payload or []:
        if not isinstance(row, Mapping):
            continue
        close = _float(row.get("close", row.get("Close")))
        if close is None:
            continue
        bar = {
            "date": str(row.get("date", row.get("Date")) or ""),
            "open": _float(row.get("open", row.get("Open"))),
            "high": _float(row.get("high", row.get("High"))),
            "low": _float(row.get("low", row.get("Low"))),
            "close": close,
        }
        if bar["open"] is None or bar["high"] is None or bar["low"] is None:
            continue
        bars.append(bar)
    bars.sort(key=lambda item: item["date"])
    return bars


def parse_bars_text(text: Any) -> List[Dict[str, Any]]:
    """解析底座 ``get_stock_data`` 返回的 CSV 文本（表头前带若干 ``#`` 说明行）。"""
    if not text or not isinstance(text, str):
        return []
    body = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#")).strip()
    reader = csv.DictReader(io.StringIO(body))
    return normalize_bars(list(reader))


def _calculate_arbr(bars: Sequence[Mapping[str, Any]], period: int = 26) -> Dict[str, Any]:
    """ARBR 人气意愿：AR 看开盘后多空力量，BR 看相对昨收的买卖意愿。

    AR = 窗口内 Σ(最高 - 开盘) / Σ(开盘 - 最低) × 100；
    BR = 窗口内 Σ max(0, 最高 - 昨收) / Σ max(0, 昨收 - 最低) × 100。
    窗口取最近 ``period`` 根日线；昨收缺失的首根不参与 BR。
    """
    window = max(2, int(period or 26))
    items = list(bars or [])
    if len(items) < 2:
        return {"status": "insufficient", "ar": None, "br": None, "samples": len(items), "period": window}
    tail = items[-window:]
    numerator = 0.0
    denominator = 0.0
    buy = 0.0
    sell = 0.0
    for index, bar in enumerate(tail):
        high = _float(bar.get("high"))
        low = _float(bar.get("low"))
        open_ = _float(bar.get("open"))
        if high is None or low is None or open_ is None:
            continue
        numerator += high - open_
        denominator += open_ - low
        if not index:
            continue
        prev_close = _float(tail[index - 1].get("close"))
        if prev_close is None:
            continue
        buy += max(0.0, high - prev_close)
        sell += max(0.0, prev_close - low)
    ar = round(numerator / denominator * 100, 2) if denominator > 0 else None
    br = round(buy / sell * 100, 2) if sell > 0 else None
    return {
        "status": "ok" if ar is not None else "insufficient",
        "ar": ar,
        "br": br,
        "samples": len(tail),
        "period": window,
        "date": str(tail[-1].get("date") or ""),
    }


def _interpret_arbr(ar: Any, br: Any) -> Dict[str, Any]:
    """ARBR 分档解读：AR 五档、BR 三档，再给一句综合判定。"""
    ar_value = _float(ar)
    br_value = _float(br)
    if ar_value is None:
        return {"ar_zone": None, "br_zone": None, "verdict": None, "signals": []}
    if ar_value > AR_OVERBOUGHT_EXTREME:
        ar_zone = "极度超买"
    elif ar_value > AR_OVERBOUGHT:
        ar_zone = "超买"
    elif ar_value < AR_OVERSOLD_EXTREME:
        ar_zone = "极度超卖"
    elif ar_value < AR_OVERSOLD:
        ar_zone = "超卖"
    else:
        ar_zone = "正常"
    if br_value is None:
        br_zone = None
    elif br_value > BR_OVERBOUGHT_EXTREME:
        br_zone = "极度超买"
    elif br_value > BR_OVERBOUGHT:
        br_zone = "超买"
    else:
        br_zone = "正常"
    if ar_zone == "极度超买":
        verdict = "情绪过热"
    elif ar_zone == "超买":
        verdict = "人气偏热"
    elif ar_zone in ("超卖", "极度超卖"):
        verdict = "情绪偏冷"
    elif br_zone == "极度超买":
        verdict = "买盘拥挤"
    elif br_zone == "超买":
        verdict = "买盘偏强"
    else:
        verdict = "情绪相对平稳"
    return {"ar_zone": ar_zone, "br_zone": br_zone, "verdict": verdict,
            "signals": _generate_arbr_signals(ar_zone, br_zone)}


def _generate_arbr_signals(ar_zone: Optional[str], br_zone: Optional[str]) -> List[Dict[str, str]]:
    """按 AR / BR 档位给操作提示；两档都正常时不硬造信号。"""
    signals: List[Dict[str, str]] = []
    if ar_zone == "极度超买":
        signals.append({"level": "warning", "text": "人气过热，追高需谨慎，留意回落风险"})
    elif ar_zone == "超买":
        signals.append({"level": "info", "text": "人气偏强，可持股但不宜加杠杆"})
    elif ar_zone == "超卖":
        signals.append({"level": "info", "text": "人气偏弱，等待放量企稳再确认"})
    elif ar_zone == "极度超卖":
        signals.append({"level": "warning", "text": "人气冰点，反弹需成交量配合"})
    if br_zone == "极度超买":
        signals.append({"level": "warning", "text": "买盘拥挤，短线获利盘可能兑现"})
    elif br_zone == "超买":
        signals.append({"level": "info", "text": "买盘偏强，关注量价是否同步"})
    if ar_zone in ("超买", "极度超买") and br_zone in ("超买", "极度超买"):
        signals.append({"level": "danger", "text": "AR 与 BR 同步过热，情绪见顶概率上升"})
    if not signals:
        signals.append({"level": "info", "text": "人气意愿处于常态区间，无需额外动作"})
    return signals


def _empty_index_sentiment(reason: Optional[str] = None) -> Dict[str, Any]:
    """大盘情绪的空值结构：键位固定，不填任何估算值。"""
    payload: Dict[str, Any] = {"status": "unavailable", "distribution": {}, "reason": reason}
    for key in INDEX_KEYS:
        payload[key] = None
    return payload


def _market_totals(snapshot: Mapping[str, Any]) -> Dict[str, Any]:
    """从全市场快照取涨跌平家数与涨跌幅分布。"""
    up = _int(snapshot.get("up_count")) or 0
    down = _int(snapshot.get("down_count")) or 0
    flat = _int(snapshot.get("flat_count")) or 0
    total = _int(snapshot.get("total_count")) or (up + down + flat)
    distribution = snapshot.get("distribution") or {}
    return {
        "advancers": up,
        "decliners": down,
        "unchanged": flat,
        "total": total,
        "distribution": {str(key): _int(value) or 0 for key, value in dict(distribution).items()},
    }


def _get_market_index_sentiment(snapshot: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """大盘情绪：指数点位与涨跌幅、全市场涨跌家数、强弱占比。

    快照缺失时整块返回空值；家数为 0 时不计算占比，避免把「没有数据」当成「全线走平」。
    """
    if not snapshot:
        return _empty_index_sentiment()
    totals = _market_totals(snapshot)
    index_value = _float(snapshot.get("index_value"))
    index_pct = _float(snapshot.get("index_pct"))
    traded = totals["advancers"] + totals["decliners"]
    ratio = round(totals["advancers"] / traded, 4) if traded else None
    if ratio is None:
        breadth = None
    elif ratio >= 0.65:
        breadth = "普涨"
    elif ratio >= 0.55:
        breadth = "偏强"
    elif ratio > 0.45:
        breadth = "分化"
    elif ratio > 0.35:
        breadth = "偏弱"
    else:
        breadth = "普跌"
    has_any = index_value is not None or traded > 0
    return {
        "status": "ok" if has_any else "unavailable",
        "index_code": str(snapshot.get("index_code") or "") or None,
        "index_name": str(snapshot.get("index_name") or "") or None,
        "index_value": round(index_value, 2) if index_value is not None else None,
        "index_pct": round(index_pct, 2) if index_pct is not None else None,
        "advancers": totals["advancers"],
        "decliners": totals["decliners"],
        "unchanged": totals["unchanged"],
        "total": totals["total"],
        "advance_ratio": ratio,
        "breadth_label": breadth,
        "distribution": totals["distribution"],
    }


def _distribution_bias(distribution: Mapping[str, Any]) -> Optional[float]:
    """涨跌幅分布的多空偏移，落在 [-100, 100]：大涨家数占比减低跌家数占比。"""
    counts = {str(key): _int(value) or 0 for key, value in dict(distribution or {}).items()}
    total = sum(counts.values())
    if not total:
        return None
    strong = counts.get("up_gt_5", 0) + counts.get("up_2_to_5", 0)
    weak = counts.get("down_gt_5", 0) + counts.get("down_2_to_5", 0)
    return round((strong - weak) / total * 100, 2)


def _get_fear_greed_index(
    index_sentiment: Mapping[str, Any],
    arbr: Mapping[str, Any],
) -> Dict[str, Any]:
    """恐慌贪婪指数：涨跌家数、涨跌幅分布与 ARBR 位置三项合成 0-100。

    家数与分布都取不到时返回空值；只有部分因子可用时按可用权重归一。
    """
    ratio = _float(index_sentiment.get("advance_ratio"))
    bias = _distribution_bias(index_sentiment.get("distribution") or {})
    ar = _float(arbr.get("ar"))
    br = _float(arbr.get("br"))
    parts: List[Tuple[float, float]] = []
    if ratio is not None:
        parts.append((ratio * 100, 0.5))
    if bias is not None:
        parts.append((max(0.0, min(100.0, 50 + bias)), 0.25))
    arbr_score: Optional[float] = None
    if ar is not None or br is not None:
        ar_part = min(100.0, max(0.0, (ar or br) / 2)) if ar is not None else 50.0
        br_part = min(100.0, max(0.0, (br or ar) / 4)) if br is not None else 50.0
        arbr_score = round(ar_part * 0.6 + br_part * 0.4, 2)
        parts.append((arbr_score, 0.25))
    if not parts:
        return {"value": None, "label": None, "factors": {}, "status": "unavailable"}
    weight_sum = sum(weight for _, weight in parts)
    value = round(sum(score * weight for score, weight in parts) / weight_sum, 2)
    return {
        "value": value,
        "label": fear_greed_label(value),
        "status": "ok",
        "factors": {
            "advance_ratio": None if ratio is None else round(ratio * 100, 2),
            "distribution_bias": bias,
            "arbr_position": arbr_score,
        },
    }


def fear_greed_label(value: Any) -> str:
    number = _float(value)
    if number is None:
        return ""
    for lower, label in FEAR_GREED_BANDS:
        if number >= lower:
            return label
    return FEAR_GREED_BANDS[-1][1]


# ---------------------------------------------------------------------------
# 取数：日线与全市场快照
# ---------------------------------------------------------------------------

def _akshare_provider() -> Any:
    """底座 ``cn_akshare`` provider 实例：复用 ``interface`` 的进程级注册表。

    每次 ``build_default_registry()`` 都会重造整套 provider（tdx / wencai 各带一个
    ``requests.Session``）；用 ``interface._registry`` 里那一个实例，连续两次取数拿到的
    就是同一个 provider，不再每个请求新建一轮会话。
    """
    from tradingagents.dataflows.interface import _registry

    return _registry.get("cn_akshare")


def _akshare_accessor() -> Any:
    """复用底座 ``cn_akshare`` provider 的 akshare 入口，不另建会话。"""
    provider = _akshare_provider()
    if provider is not None:
        return provider._ak()
    import akshare as ak  # type: ignore

    return ak


def _akshare_lock() -> Any:
    from tradingagents.dataflows.providers.cn_akshare_provider import AKSHARE_CALL_LOCK

    return AKSHARE_CALL_LOCK


def load_bars(symbol: str, period: int = 26, today: Optional[date] = None) -> List[Dict[str, Any]]:
    """经底座 ``route_to_vendor`` 取日线，再解析成 OHLCV 列表。"""
    from tradingagents.dataflows.interface import route_to_vendor

    end = today or date.today()
    start = end - timedelta(days=max(60, int(period) * 3))
    text = route_to_vendor("get_stock_data", symbol, start.isoformat(), end.isoformat())
    return parse_bars_text(text)


def load_index_snapshot(symbol: str = "000001") -> Dict[str, Any]:
    """取指数点位与全市场涨跌家数分布；任一段失败只影响对应字段。"""
    ak = _akshare_accessor()
    lock = _akshare_lock()
    payload: Dict[str, Any] = {"index_code": symbol}
    with lock:
        try:
            frame = ak.stock_zh_index_spot_em(symbol="上证系列指数")
        except TypeError:
            frame = ak.stock_zh_index_spot_em()
        record = _index_row(frame, symbol)
        if record:
            payload["index_name"] = record.get("名称")
            payload["index_value"] = record.get("最新价")
            payload["index_pct"] = record.get("涨跌幅")
        try:
            market = ak.stock_zh_a_spot_em()
        except Exception:
            market = None
        payload.update(_market_counts(market))
    payload["source"] = "akshare"
    return payload


def _index_row(frame: Any, symbol: str) -> Optional[Dict[str, Any]]:
    records = frame.to_dict(orient="records") if frame is not None and not getattr(frame, "empty", True) else []
    for record in records:
        if str(record.get("代码") or "").strip() == str(symbol).strip():
            return record
    return records[0] if records else None


def _market_counts(frame: Any) -> Dict[str, Any]:
    """统计涨跌平家数与涨跌幅分布档位。"""
    if frame is None or getattr(frame, "empty", True):
        return {}
    up = down = flat = 0
    distribution = {"up_gt_5": 0, "up_2_to_5": 0, "flat": 0, "down_2_to_5": 0, "down_gt_5": 0}
    for record in frame.to_dict(orient="records"):
        pct = _float(record.get("涨跌幅"))
        if pct is None:
            continue
        if pct > 0:
            up += 1
        elif pct < 0:
            down += 1
        else:
            flat += 1
        if pct > 5:
            distribution["up_gt_5"] += 1
        elif pct > 2:
            distribution["up_2_to_5"] += 1
        elif pct >= -2:
            distribution["flat"] += 1
        elif pct >= -5:
            distribution["down_2_to_5"] += 1
        else:
            distribution["down_gt_5"] += 1
    return {
        "up_count": up,
        "down_count": down,
        "flat_count": flat,
        "total_count": up + down + flat,
        "distribution": distribution,
    }


class MarketSentimentService:
    """市场情绪三项指标的拼装；取数函数可注入，测试不触网。"""

    def __init__(
        self,
        bar_loader: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        index_loader: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> None:
        self._bar_loader = bar_loader
        self._index_loader = index_loader

    def _config(self) -> Any:
        from fusion.config import get_config

        return get_config()

    def enabled(self) -> bool:
        """市场情绪实采要求「新闻流量模块 + 市场情绪实采」两个开关同时打开。"""
        config = self._config()
        return bool(config.get_bool("FUSION_MARKET_LIVE", False) and config.enabled("newsflow"))

    def arbr(self) -> Dict[str, Any]:
        """取标的日线算 ARBR；取数失败时返回空值并附原因。"""
        config = self._config()
        symbol = config.get_str("FUSION_MARKET_ARBR_SYMBOL", "510300")
        period = config.get_int("FUSION_MARKET_ARBR_PERIOD", 26)
        loader = self._bar_loader or load_bars
        try:
            bars = normalize_bars(loader(symbol, period))
        except Exception as exc:
            return {"status": "unavailable", "reason": type(exc).__name__, "symbol": symbol}
        result = _calculate_arbr(bars, period)
        result["symbol"] = symbol
        result.update(_interpret_arbr(result.get("ar"), result.get("br")))
        return result

    def index_sentiment(self) -> Dict[str, Any]:
        config = self._config()
        symbol = config.get_str("FUSION_MARKET_INDEX_SYMBOL", "000001")
        loader = self._index_loader or load_index_snapshot
        try:
            return _get_market_index_sentiment(loader(symbol))
        except Exception as exc:
            return _empty_index_sentiment(type(exc).__name__)

    def snapshot(self, enabled: Optional[bool] = None) -> Dict[str, Any]:
        """三项指标合影；``enabled`` 显式传 ``False`` 时直接回占位。"""
        active = self.enabled() if enabled is None else bool(enabled)
        if not active:
            return _placeholder("market_live_disabled")
        arbr = self.arbr()
        index_sentiment = self.index_sentiment()
        fear_greed = _get_fear_greed_index(index_sentiment, arbr)
        return _compose(arbr, index_sentiment, fear_greed)


def _placeholder(reason: str) -> Dict[str, Any]:
    payload: Dict[str, Any] = {key: None for key in MARKET_KEYS}
    payload.update({"status": "unavailable", "reason": reason, "as_of": None})
    return payload


def _compose(
    arbr: Mapping[str, Any],
    index_sentiment: Mapping[str, Any],
    fear_greed: Mapping[str, Any],
) -> Dict[str, Any]:
    """把三块结果压成全站统一的 13 键结构，另附明细与原因。"""
    payload: Dict[str, Any] = {key: None for key in MARKET_KEYS}
    payload.update(
        {
            "ar": arbr.get("ar"),
            "br": arbr.get("br"),
            "arbr_verdict": arbr.get("verdict"),
            "fear_greed": fear_greed.get("value"),
            "fear_greed_label": fear_greed.get("label"),
            "advancers": index_sentiment.get("advancers"),
            "decliners": index_sentiment.get("decliners"),
            "unchanged": index_sentiment.get("unchanged"),
            "index_name": index_sentiment.get("index_name"),
            "index_value": index_sentiment.get("index_value"),
            "index_pct": index_sentiment.get("index_pct"),
        }
    )
    reasons: List[str] = []
    if arbr.get("status") != "ok" and arbr.get("reason"):
        reasons.append(str(arbr["reason"]))
    if index_sentiment.get("reason"):
        reasons.append(str(index_sentiment["reason"]))
    available = any(payload[key] is not None for key in ("ar", "br", "fear_greed", "index_value", "advancers"))
    payload.update(
        {
            "status": "ok" if available else "unavailable",
            "reason": "；".join(dict.fromkeys(reasons)) or None,
            "as_of": date.today().isoformat() if available else None,
            "arbr": dict(arbr),
            "index_sentiment": dict(index_sentiment),
            "fear_greed_detail": dict(fear_greed),
        }
    )
    return payload


def market_sentiment(
    enabled: Optional[bool] = None,
    service: Optional[MarketSentimentService] = None,
) -> Dict[str, Any]:
    """模块级入口：页面与端点都走这里，实采开关关闭时只回占位。"""
    impl = service or MarketSentimentService()
    return impl.snapshot(enabled=enabled)


__all__ = [
    "DEFAULT_WEIGHTS",
    "KEYWORD_GROUPS",
    "MARKET_KEYS",
    "MarketSentimentService",
    "SENTIMENT_BANDS",
    "as_analyst_input",
    "calculate_sentiment_index",
    "classify_sentiment",
    "config_weights",
    "fear_greed_label",
    "flow_factor",
    "keyword_factor",
    "load_bars",
    "load_index_snapshot",
    "market_sentiment",
    "news_sentiment",
    "normalize_bars",
    "parse_bars_text",
    "platform_factor",
]
