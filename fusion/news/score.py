"""加权热度与情绪打分。

权重口径只有一条：单条权重 = 平台权重 × 类目权重（`fusion.news.platforms`），
所有热度、情绪与聚合指标都由这条口径推导，不另设第二套权重。

热度口径：
- 归一化热度 `hot_factor` = 该条热度值 / 同平台本轮最高热度值，落在 [0, 1]；
- 单条得分 = 单条权重 × (1 + hot_factor)，即热榜越靠前得分越高，但权重仍由平台决定；
- 平台热度 = 该平台全部单条得分之和；类目热度 = 类目下各平台热度之和。

情绪口径：立场分 `stance` 落在 [-1, 1]，由正负词表双路判定；
加权情绪分 = Σ(单条权重 × 立场分) / Σ单条权重，结果同区间但按平台权重倾斜。
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import platforms as platform_mod

#: 利好词表（财经语境下的偏多表述）。
POSITIVE_WORDS: Tuple[str, ...] = (
    "上涨", "涨停", "新高", "反弹", "回暖", "回升", "转正", "增长", "超预期", "利好",
    "净买入", "增持", "回购", "签约", "中标", "获批", "突破", "扩产", "提振", "复苏",
    "降息", "降准", "减税", "补贴", "放量", "企稳", "创新高", "盈利", "扭亏", "上调",
    "加仓", "看多", "买入", "受益", "强劲", "扩张", "加速", "落地", "订单", "涨价",
)

#: 利空词表。
NEGATIVE_WORDS: Tuple[str, ...] = (
    "下跌", "跌停", "新低", "回落", "走弱", "下滑", "转负", "下降", "不及预期", "利空",
    "净卖出", "减持", "违规", "处罚", "问询", "退市", "爆雷", "违约", "亏损", "下调",
    "裁员", "停产", "减产", "涨价潮", "抛售", "风险", "警示", "立案", "冻结", "延期",
    "减仓", "看空", "卖出", "承压", "萎缩", "放缓", "库存", "降价", "解禁", "缩量",
)

#: 判定为「有立场」的最小绝对值；低于该值记中性。
STANCE_THRESHOLD = 0.15

#: 立场分上限（正负各 1）。
STANCE_LIMIT = 1.0


def classify_stance(title: Any) -> float:
    """按正负词表给标题打立场分；两类词数量相同时为 0（中性）。"""
    text = str(title or "")
    if not text:
        return 0.0
    positive = sum(1 for word in POSITIVE_WORDS if word in text)
    negative = sum(1 for word in NEGATIVE_WORDS if word in text)
    total = positive + negative
    if not total:
        return 0.0
    raw = (positive - negative) / total
    return round(max(-STANCE_LIMIT, min(STANCE_LIMIT, raw)), 4)


def stance_label(stance: Any) -> str:
    """立场分 → 中文标签（新闻流标签列使用）。"""
    try:
        value = float(stance)
    except (TypeError, ValueError):
        return "中性"
    if value > STANCE_THRESHOLD:
        return "利好"
    if value < -STANCE_THRESHOLD:
        return "利空"
    return "中性"


def row_weight(row: Mapping[str, Any]) -> float:
    """单条权重 = 平台权重 × 类目权重；平台未登记时退回行内 weight 字段。"""
    key = str(row.get("platform") or "")
    weight = platform_mod.base_weight(key)
    if weight:
        return weight
    try:
        return float(row.get("weight") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _rows(rows: Optional[Iterable[Mapping[str, Any]]]) -> List[Dict[str, Any]]:
    items = [dict(row) for row in (rows or [])]
    for item in items:
        item.setdefault("category", (platform_mod.platform(item.get("platform")) or {}).get("category", ""))
        if item.get("stance") is None:
            item["stance"] = classify_stance(item.get("title"))
    return items


def hot_factors(rows: Sequence[Mapping[str, Any]]) -> Dict[int, float]:
    """按平台归一化的热度系数，键为行下标。"""
    peak: Dict[str, float] = defaultdict(float)
    for row in rows:
        try:
            value = float(row.get("hot_value") or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        key = str(row.get("platform") or "")
        peak[key] = max(peak[key], value)
    factors: Dict[int, float] = {}
    for index, row in enumerate(rows):
        key = str(row.get("platform") or "")
        try:
            value = float(row.get("hot_value") or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        top = peak.get(key, 0.0)
        factors[index] = round(value / top, 4) if top > 0 else 0.0
    return factors


def scored_rows(rows: Optional[Iterable[Mapping[str, Any]]]) -> List[Dict[str, Any]]:
    """逐行补齐 ``weight`` / ``stance`` / ``hot_factor`` / ``score``。"""
    items = _rows(rows)
    factors = hot_factors(items)
    result: List[Dict[str, Any]] = []
    for index, row in enumerate(items):
        weight = row_weight(row)
        factor = factors.get(index, 0.0)
        entry = dict(row)
        entry["weight"] = weight
        entry["hot_factor"] = factor
        entry["score"] = round(weight * (1.0 + factor), 4)
        result.append(entry)
    return result


def weighted_heat(rows: Optional[Iterable[Mapping[str, Any]]]) -> float:
    """加权热度：全部单条得分之和。"""
    return round(sum(item["score"] for item in scored_rows(rows)), 4)


def platform_heat(rows: Optional[Iterable[Mapping[str, Any]]]) -> List[Dict[str, Any]]:
    """逐平台热度汇总，含在线标记与立场均值。"""
    buckets: Dict[str, Dict[str, Any]] = {}
    for item in scored_rows(rows):
        key = str(item.get("platform") or "")
        info = platform_mod.platform(key) or {}
        bucket = buckets.setdefault(
            key,
            {
                "key": key,
                "name": info.get("name", key or "未知"),
                "category": info.get("category", item.get("category", "")),
                "category_label": platform_mod.CATEGORY_LABEL.get(info.get("category", ""), ""),
                "weight": float(info.get("weight") or item.get("weight") or 0.0),
                "category_weight": platform_mod.category_weight(info.get("category", "")),
                "count": 0,
                "heat": 0.0,
                "stance_sum": 0.0,
            },
        )
        bucket["count"] += 1
        bucket["heat"] = round(bucket["heat"] + item["score"], 4)
        bucket["stance_sum"] = round(bucket["stance_sum"] + float(item.get("stance") or 0.0), 4)
    ordered: List[Dict[str, Any]] = []
    for key in platform_mod.platform_keys():
        bucket = buckets.get(key)
        if bucket is None:
            info = platform_mod.platform(key) or {}
            ordered.append(
                {
                    "key": key,
                    "name": info.get("name", key),
                    "category": info.get("category", ""),
                    "category_label": platform_mod.CATEGORY_LABEL.get(info.get("category", ""), ""),
                    "weight": float(info.get("weight") or 0.0),
                    "category_weight": platform_mod.category_weight(info.get("category", "")),
                    "count": 0,
                    "heat": 0.0,
                    "stance": 0.0,
                    "online": False,
                }
            )
            continue
        entry = dict(bucket)
        count = entry.pop("count", 0)
        stance_sum = entry.pop("stance_sum", 0.0)
        entry["count"] = count
        entry["stance"] = round(stance_sum / count, 4) if count else 0.0
        entry["online"] = count > 0
        ordered.append(entry)
    return ordered


def category_heat(rows: Optional[Iterable[Mapping[str, Any]]]) -> List[Dict[str, Any]]:
    """四类目热度汇总与占比，占比用于页面四档权重对照。"""
    heats: Dict[str, float] = {category: 0.0 for category in platform_mod.CATEGORY_ORDER}
    for item in score_by_category(rows):
        heats[item["category"]] = item["heat"]
    total = sum(heats.values())
    result: List[Dict[str, Any]] = []
    for category in platform_mod.CATEGORY_ORDER:
        heat = round(heats.get(category, 0.0), 4)
        result.append(
            {
                "category": category,
                "label": platform_mod.CATEGORY_LABEL[category],
                "category_weight": platform_mod.CATEGORY_WEIGHT[category],
                "heat": heat,
                "share": round(heat / total, 4) if total else 0.0,
                "platform_count": len(platform_mod.platforms_in(category)),
            }
        )
    return result


def score_by_category(rows: Optional[Iterable[Mapping[str, Any]]]) -> List[Dict[str, Any]]:
    """类目级得分（不含占比，供 :func:`category_heat` 复用）。"""
    heats: Dict[str, float] = {category: 0.0 for category in platform_mod.CATEGORY_ORDER}
    for item in scored_rows(rows):
        category = str(item.get("category") or "")
        if category in heats:
            heats[category] = round(heats[category] + item["score"], 4)
    return [{"category": category, "heat": heats[category]} for category in platform_mod.CATEGORY_ORDER]


def sentiment(rows: Optional[Iterable[Mapping[str, Any]]]) -> Dict[str, Any]:
    """新闻情绪结果：加权情绪分、利好利空条数、最高权重平台、异常波动平台。"""
    items = scored_rows(rows)
    total_weight = sum(item["weight"] for item in items)
    weighted = (
        round(sum(item["weight"] * float(item.get("stance") or 0.0) for item in items) / total_weight, 4)
        if total_weight
        else 0.0
    )
    bullish = sum(1 for item in items if float(item.get("stance") or 0.0) > STANCE_THRESHOLD)
    bearish = sum(1 for item in items if float(item.get("stance") or 0.0) < -STANCE_THRESHOLD)
    neutral = len(items) - bullish - bearish
    platforms = platform_heat(items)
    active = [item for item in platforms if item["count"]]
    top_platform = max(active, key=lambda item: item["weight"], default=None)
    return {
        "score": weighted,
        "label": stance_label(weighted) if abs(weighted) > STANCE_THRESHOLD else "中性",
        "bullish": bullish,
        "bearish": bearish,
        "neutral": neutral,
        "total": len(items),
        "top_platform": _platform_brief(top_platform),
        "abnormal_platform": _abnormal_platform(active),
    }


def _platform_brief(item: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    if not item:
        return None
    weight = int(item.get("weight") or 0)
    category_weight = float(item.get("category_weight") or 0.0)
    return {
        "key": item.get("key"),
        "name": item.get("name"),
        "category": item.get("category"),
        "category_label": item.get("category_label"),
        "weight": weight,
        "category_weight": category_weight,
        "caption": f"{item.get('category_label') or ''} {weight} × {category_weight:g}".strip(),
    }


def _abnormal_platform(items: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """条数占比显著高于均值的平台视为异常波动（阈值 1.8 倍均值）。"""
    if len(items) < 2:
        return None
    total = sum(int(item.get("count") or 0) for item in items)
    if not total:
        return None
    mean_share = 1.0 / len(items)
    abnormal = max(items, key=lambda item: int(item.get("count") or 0))
    share = int(abnormal.get("count") or 0) / total
    if share < mean_share * 1.8:
        return None
    brief = _platform_brief(abnormal)
    if brief is None:
        return None
    brief["share"] = round(share, 4)
    brief["surge_pct"] = round((share / mean_share - 1.0) * 100)
    return brief


def market_sentiment(snapshot: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """市场情绪三指标：ARBR 人气意愿、恐慌贪婪指数、大盘涨跌与指数。

    取不到行情快照时统一返回空值，前端以占位符展示，不以任何估算值冒充实测。
    """
    base: Dict[str, Any] = {
        "status": "unavailable",
        "ar": None,
        "br": None,
        "arbr_verdict": None,
        "fear_greed": None,
        "fear_greed_label": None,
        "advancers": None,
        "decliners": None,
        "unchanged": None,
        "index_name": None,
        "index_value": None,
        "index_pct": None,
    }
    if not snapshot:
        return base
    for key in base:
        if key in snapshot:
            base[key] = snapshot[key]
    base["status"] = "ok" if any(base[key] is not None for key in ("ar", "br", "fear_greed", "index_value")) else "unavailable"
    return base


def fear_greed_label(value: Any) -> str:
    """恐慌贪婪指数 → 中文区间标签。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    if number >= 80:
        return "极度贪婪"
    if number >= 60:
        return "偏贪婪"
    if number >= 40:
        return "中性"
    if number >= 20:
        return "偏恐慌"
    return "极度恐慌"


def arbr_verdict(ar: Any, br: Any) -> str:
    """ARBR 判定：BR 低于 AR 视为人气跟不上意愿，同区间给出不同措辞。"""
    try:
        ar_value, br_value = float(ar), float(br)
    except (TypeError, ValueError):
        return ""
    if ar_value >= 180:
        return "情绪过热"
    if ar_value >= 120 and br_value >= 100:
        return "人气旺盛"
    if abs(ar_value - br_value) <= 20:
        return "情绪相对平稳"
    return "情绪分化"


__all__ = [
    "NEGATIVE_WORDS",
    "POSITIVE_WORDS",
    "STANCE_THRESHOLD",
    "arbr_verdict",
    "category_heat",
    "classify_stance",
    "fear_greed_label",
    "hot_factors",
    "market_sentiment",
    "platform_heat",
    "row_weight",
    "score_by_category",
    "scored_rows",
    "sentiment",
    "stance_label",
    "weighted_heat",
]
