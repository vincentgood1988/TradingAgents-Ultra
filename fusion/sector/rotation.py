"""板块轮动：轮动打分、方向判定、趋势条 / 资金榜 / 信号解读与 ``SectorService`` 编排。

轮动判定的输入是 :mod:`fusion.sector.heat` 算好的横截面热度，输出三样东西：

- ``rotation_score``：热度 45% + 5 日资金趋势 25% + 上涨家数广度 15% + 名次变化 15%；
- ``direction``：涨跌幅与主力净流入同号才给「偏多 / 偏空」，其余一律「中性」；
- ``rotation_state``：热度与名次变化组合出「主线 / 接力 / 退潮 / 观察」。

``SectorService`` 把「取数 → 热度 → 轮动 → 落库 → 视图」串起来，供两个端点与调度任务共用。
板块热度依赖横截面数据，整链失败时降级为空结果（``status=degraded``），不阻塞其它任务。
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from fusion.adapters.local_tier import ensure_local_fresh, judge_freshness

from . import heat

logger = logging.getLogger(__name__)

DIRECTION_BULL = "偏多"
DIRECTION_BEAR = "偏空"
DIRECTION_NEUTRAL = "中性"

STATE_MAIN = "主线"
STATE_RELAY = "接力"
STATE_FADE = "退潮"
STATE_WATCH = "观察"

#: 样例数据的交易日（与视觉稿徽标一致）。
DEMO_TRADE_DATE = "2026-03-03"

#: 趋势条最大宽度（百分比），与视觉稿一致：18.4 亿 → 46%。
TREND_MAX_WIDTH = 46.0

def _num(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return default if number != number else number


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def rank_delta(rank: Any, prev_rank: Any) -> Optional[int]:
    """名次变化：负数表示名次上升（轮入），正数表示名次下滑（轮出）。"""
    if rank is None or prev_rank is None:
        return None
    try:
        return int(rank) - int(prev_rank)
    except (TypeError, ValueError):
        return None


def rotation_score(
    heat_value: Any,
    net_inflow_5d: Any,
    breadth: Any,
    delta: Optional[int],
    scale: float,
) -> float:
    """轮动打分 0-100：热度 + 5 日资金趋势 + 上涨家数广度 + 名次变化。"""
    trend = heat.inflow_score(None if net_inflow_5d is None else _num(net_inflow_5d), scale)
    breadth_score = 50.0 if breadth is None else _clamp(_num(breadth))
    rank_score = 50.0 if delta is None else _clamp(50.0 - float(delta) * 15.0)
    total = (
        0.45 * _clamp(_num(heat_value))
        + 0.25 * trend
        + 0.15 * breadth_score
        + 0.15 * rank_score
    )
    return round(_clamp(total), 1)


def direction_of(change_pct: Any, net_inflow: Any) -> str:
    """方向判定：涨跌幅与主力净流入同号才给方向，其余为中性。"""
    if change_pct is None or net_inflow is None:
        return DIRECTION_NEUTRAL
    change = _num(change_pct)
    inflow = _num(net_inflow)
    if change > 0 and inflow > 0:
        return DIRECTION_BULL
    if change < 0 and inflow < 0:
        return DIRECTION_BEAR
    return DIRECTION_NEUTRAL


def rotation_state(rank: Any, delta: Optional[int], heat_value: Any, net_inflow: Any) -> str:
    """轮动状态：热度靠前为「主线」，名次上升且有资金为「接力」，名次下滑且失血为「退潮」。"""
    current = _num(rank, 999)
    if _num(heat_value) >= 70.0 and current <= 3:
        return STATE_MAIN
    if delta is not None and delta <= -2 and _num(net_inflow) > 0:
        return STATE_RELAY
    if delta is not None and delta >= 2 and _num(net_inflow) < 0:
        return STATE_FADE
    return STATE_WATCH


def enrich(
    rows: Iterable[Mapping[str, Any]],
    previous: Optional[Iterable[Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """给热度行补齐轮动判定；``previous`` 为上一交易日的信号行（用于名次变化）。"""
    prev_ranks: Dict[str, int] = {}
    for item in previous or []:
        name = str(item.get("sector_name") or "").strip()
        if name and item.get("rank") is not None:
            prev_ranks[name] = int(item["rank"])
    items = [dict(row) for row in rows]
    scale = max(
        (abs(_num(item.get("net_inflow_5d"))) for item in items),
        default=0.0,
    ) or max((abs(_num(item.get("net_inflow"))) for item in items), default=0.0)
    enriched: List[Dict[str, Any]] = []
    for item in items:
        name = str(item.get("sector_name") or "").strip()
        prev_rank = prev_ranks.get(name)
        item["prev_rank"] = prev_rank
        delta = rank_delta(item.get("rank"), prev_rank)
        item["rank_delta"] = delta
        item["direction"] = direction_of(item.get("change_pct"), item.get("net_inflow"))
        item["rotation_score"] = rotation_score(
            item.get("heat"), item.get("net_inflow_5d"), item.get("breadth"), delta, scale
        )
        item["rotation_state"] = rotation_state(
            item.get("rank"), delta, item.get("heat"), item.get("net_inflow")
        )
        enriched.append(item)
    enriched.sort(key=lambda entry: (-_num(entry.get("rotation_score")), _num(entry.get("rank"), 999)))
    return enriched


def trend_rows(
    rows: Iterable[Mapping[str, Any]], limit_up: int = 5, limit_down: int = 3
) -> List[Dict[str, Any]]:
    """轮动趋势：资金净流入最高的 5 个板块 + 净流出最多的 3 个板块。

    条宽按最大正流入等比缩放（上限 :data:`TREND_MAX_WIDTH`），与视觉稿口径一致。
    """
    items = [dict(row) for row in rows if row.get("net_inflow_5d") is not None]
    ordered = sorted(items, key=lambda entry: _num(entry.get("net_inflow_5d")))
    negatives = [entry for entry in ordered if _num(entry.get("net_inflow_5d")) < 0][:limit_down]
    positives = [entry for entry in ordered if _num(entry.get("net_inflow_5d")) > 0][-limit_up:]
    positives.reverse()
    base = max((_num(entry.get("net_inflow_5d")) for entry in positives), default=0.0)
    base = base or max((abs(_num(entry.get("net_inflow_5d"))) for entry in items), default=0.0) or 1.0
    bars: List[Dict[str, Any]] = []
    for entry in positives + negatives:
        value = _num(entry.get("net_inflow_5d"))
        width = round(min(TREND_MAX_WIDTH, abs(value) / base * TREND_MAX_WIDTH), 1)
        bars.append(
            {
                "sector_name": str(entry.get("sector_name") or ""),
                "net_inflow_5d": value,
                "side": "up" if value >= 0 else "down",
                "width": width,
                "direction": entry.get("direction") or DIRECTION_NEUTRAL,
                "rotation_state": entry.get("rotation_state") or STATE_WATCH,
            }
        )
    return bars


def _driver(entry: Mapping[str, Any]) -> str:
    """资金榜的「驱动」列：优先用领涨股，没有就退回轮动状态，不臆造题材。"""
    detail = entry.get("detail") or {}
    leader = str(detail.get("leader") or entry.get("leader") or "").strip()
    outflow = _num(entry.get("net_inflow_5d")) < 0
    if leader:
        return f"龙头 {leader} 走弱" if outflow else f"领涨 {leader}"
    return str(entry.get("rotation_state") or STATE_WATCH)


def flow_ranking(
    rows: Iterable[Mapping[str, Any]], limit_up: int = 3, limit_down: int = 3
) -> List[Dict[str, Any]]:
    """资金流向榜：净流入前三 + 净流出前三，带涨跌幅与驱动说明。"""
    items = [dict(row) for row in rows if row.get("net_inflow_5d") is not None]
    ordered = sorted(items, key=lambda entry: _num(entry.get("net_inflow_5d")), reverse=True)
    picked = ordered[:limit_up] + [entry for entry in reversed(ordered) if _num(entry.get("net_inflow_5d")) < 0][:limit_down]
    return [
        {
            "sector_name": str(entry.get("sector_name") or ""),
            "net_inflow_5d": _num(entry.get("net_inflow_5d")),
            "change_pct": None if entry.get("change_pct") is None else _num(entry.get("change_pct")),
            "direction": entry.get("direction") or DIRECTION_NEUTRAL,
            "rotation_state": entry.get("rotation_state") or STATE_WATCH,
            "driver": _driver(entry),
        }
        for entry in picked
    ]


def _theme_of(entry: Mapping[str, Any]) -> str:
    detail = entry.get("detail") or {}
    return str(detail.get("theme") or entry.get("theme") or "").strip()


def signals(rows: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """轮动信号解读：给出偏多与偏空各一条，金额按成员板块净流入合计。

    有主题标记（样例数据）时按主题分组出标题，生产数据没有主题就退回板块名。
    5 日净流入缺值的板块不参与解读：宁可不出信号，也不用 0 顶替。
    """
    items = [dict(row) for row in rows if row.get("net_inflow_5d") is not None]
    if not items:
        return []
    themes: Dict[str, Dict[str, Any]] = {}
    for entry in items:
        theme = _theme_of(entry)
        if not theme:
            continue
        bucket = themes.setdefault(theme, {"amount": 0.0, "members": []})
        bucket["amount"] += _num(entry.get("net_inflow_5d"))
        bucket["members"].append(entry)
    if themes:
        ranked = sorted(themes.items(), key=lambda item: item[1]["amount"])
        low_theme, low = ranked[0]
        high_theme, high = ranked[-1]
        bullish = _signal_entry(
            key="rotation_bull",
            title=f"{high_theme}接棒",
            direction=DIRECTION_BULL,
            amount=high["amount"],
            members=high["members"],
            tone="rose",
        )
        bearish = _signal_entry(
            key="rotation_bear",
            title=f"{low_theme}资金外流",
            direction=DIRECTION_BEAR,
            amount=low["amount"],
            members=low["members"],
            tone="emerald",
        )
        return [bullish, bearish]
    ordered = sorted(items, key=lambda entry: _num(entry.get("net_inflow_5d")), reverse=True)
    top = ordered[0]
    bottom = ordered[-1]
    return [
        _signal_entry(
            key="rotation_bull",
            title=f"{top.get('sector_name')}资金净流入居前",
            direction=DIRECTION_BULL,
            amount=_num(top.get("net_inflow_5d")),
            members=[top],
            tone="rose",
        ),
        _signal_entry(
            key="rotation_bear",
            title=f"{bottom.get('sector_name')}资金净流出",
            direction=DIRECTION_BEAR,
            amount=_num(bottom.get("net_inflow_5d")),
            members=[bottom],
            tone="emerald",
        ),
    ]


def _signal_entry(
    key: str,
    title: str,
    direction: str,
    amount: float,
    members: Sequence[Mapping[str, Any]],
    tone: str,
) -> Dict[str, Any]:
    names = [str(item.get("sector_name") or "") for item in members][:3]
    joined = "、".join(name for name in names if name)
    verb = "资金净流入居前" if amount >= 0 else "资金净流出"
    return {
        "key": key,
        "title": title,
        "direction": direction,
        "amount": round(amount, 2),
        "tone": tone,
        "summary": f"{joined} {verb}，合计 {amount / heat.YI:+.1f} 亿",
        "members": [str(item.get("sector_name") or "") for item in members],
    }


def summarize(rows: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """横截面概览：涨跌板块数、方向分布、热度分档分布与平均热度。"""
    items = [dict(row) for row in rows]
    levels: Dict[str, int] = {}
    for entry in items:
        label = str(entry.get("heat_level") or heat.heat_level(_num(entry.get("heat"))))
        levels[label] = levels.get(label, 0) + 1
    up = sum(1 for entry in items if _num(entry.get("change_pct")) > 0)
    down = sum(1 for entry in items if _num(entry.get("change_pct")) < 0)
    average = round(sum(_num(entry.get("heat")) for entry in items) / len(items), 1) if items else 0.0
    return {
        "total": len(items),
        "up": up,
        "down": down,
        "bull": sum(1 for entry in items if entry.get("direction") == DIRECTION_BULL),
        "bear": sum(1 for entry in items if entry.get("direction") == DIRECTION_BEAR),
        "neutral": sum(1 for entry in items if entry.get("direction") == DIRECTION_NEUTRAL),
        "average_heat": average,
        "levels": levels,
    }


def _entry_field(entry: Mapping[str, Any], name: str) -> Any:
    """先读行顶层，再读 ``detail``：落库行的合成出处只存在 ``detail_json`` 里。"""
    value = entry.get(name)
    if value is not None:
        return value
    detail = entry.get("detail") if isinstance(entry.get("detail"), Mapping) else {}
    return detail.get(name)


def sector_card(entry: Mapping[str, Any]) -> Dict[str, Any]:
    """热力矩阵单元格 / 明细行：只带前端需要的字段，数值缺省为 ``None``。"""
    detail = entry.get("detail") or {}

    def _opt(name: str) -> Optional[float]:
        value = entry.get(name)
        if value is None:
            value = detail.get(name)
        return None if value is None else round(_num(value), 2)

    return {
        "sector_code": str(entry.get("sector_code") or entry.get("sector_name") or ""),
        "sector_name": str(entry.get("sector_name") or ""),
        "change_pct": _opt("change_pct"),
        "net_inflow": _opt("net_inflow"),
        "net_inflow_unit": str(
            entry.get("net_inflow_unit") or detail.get("amount_unit") or heat.UNIT_UNKNOWN
        ),
        "net_inflow_5d": _opt("net_inflow_5d"),
        "turnover": _opt("turnover"),
        # 换手率出处：东财直供 / 成分股合成一眼可分；落库行把它放在 detail 里。
        "turnover_source": str(_entry_field(entry, "turnover_source") or ""),
        # coverage=None 且 turnover_gap=composite_no_members 表示「没有分母」；
        # 前端要结合 gap 判断，不能把 null 当成「未知/未采集」。
        "turnover_coverage": _opt("turnover_coverage"),
        "breadth": _opt("breadth"),
        "source": str(entry.get("source") or ""),
        "leader_pct": _opt("leader_pct"),
        "heat": _opt("heat"),
        "missing_factors": _missing_of(entry),
        "weights_used": dict(detail.get("weights_used") or entry.get("weights_used") or {}),
        "heat_level": str(detail.get("heat_level") or entry.get("heat_level") or heat.heat_level(_num(entry.get("heat")))),
        "direction": str(entry.get("direction") or DIRECTION_NEUTRAL),
        "rotation_score": _opt("rotation_score"),
        "rotation_state": str(entry.get("rotation_state") or STATE_WATCH),
        "rank": entry.get("rank"),
        "prev_rank": entry.get("prev_rank"),
        "theme": str(detail.get("theme") or ""),
        "leader": str(detail.get("leader") or ""),
    }


def build_payload(
    day: str,
    rows: Iterable[Mapping[str, Any]],
    *,
    demo: bool = False,
    message: str = "",
    degraded: bool = False,
    updated_at: str = "",
) -> Dict[str, Any]:
    """把当日信号拼成 ``GET /v1/fusion/sector/rotation`` 的响应体。

    入口先折叠历史重复行（幂等，不回写库），避免同一板块的 Ⅱ/Ⅲ 后缀行重复上屏。
    """
    items = heat.collapse_duplicates(rows)
    ordered = sorted(items, key=lambda entry: _num(entry.get("rank"), 999))
    return {
        "status": heat.STATUS_SUCCESS if items else heat.STATUS_EMPTY,
        "demo": demo,
        "trade_date": day,
        "data_date": day,
        "updated_at": updated_at,
        "degraded": degraded,
        "message": message,
        "weights": dict(heat.WEIGHTS),
        "amount_unit": heat.UNIT_YUAN,
        "missing_factors": missing_factor_report(items),
        "levels": [{"min": threshold, "label": label} for threshold, label in heat.HEAT_LEVELS],
        "sectors": [sector_card(entry) for entry in ordered],
        "rotation_trend": trend_rows(items),
        "flow_ranking": flow_ranking(items),
        "signals": signals(items),
        "summary": summarize(items),
    }


def empty_payload(day: str = "", message: str = "", status: str = heat.STATUS_EMPTY) -> Dict[str, Any]:
    """无本地信号时的空响应：不返回空壳数字，只给提示与空列表。"""
    return {
        "status": status,
        "demo": False,
        "trade_date": day,
        "data_date": day,
        "updated_at": "",
        "degraded": status == heat.STATUS_DEGRADED,
        "message": message,
        "weights": dict(heat.WEIGHTS),
        "amount_unit": heat.UNIT_YUAN,
        "missing_factors": missing_factor_report([]),
        "levels": [{"min": threshold, "label": label} for threshold, label in heat.HEAT_LEVELS],
        "sectors": [],
        "rotation_trend": [],
        "flow_ranking": [],
        "signals": [],
        "summary": summarize([]),
    }


# ---------------------------------------------------------------------------
# 演示样例（``demo=true``，不读库、不写库、不联网）
# ---------------------------------------------------------------------------

def _demo_previous_ranks(rows: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """样例的上日名次：按板块名做稳定偏移，得出确定性的「接力 / 退潮」样例。"""
    previous: List[Dict[str, Any]] = []
    for entry in rows:
        name = str(entry.get("sector_name") or "")
        digest = hashlib.md5(name.encode("utf-8")).hexdigest()
        offset = int(digest[:2], 16) % 5 - 2  # -2..2
        previous.append({"sector_name": name, "rank": max(1, int(entry.get("rank") or 1) + offset)})
    return previous


def demo_rows() -> List[Dict[str, Any]]:
    """样例横截面 → 热度 → 轮动（含上日名次），与真实链路同一套计算。"""
    scored = heat.compute_heat(heat.demo_rows())
    return enrich(scored, _demo_previous_ranks(scored))


def demo_payload() -> Dict[str, Any]:
    rows = demo_rows()
    for entry in rows:
        entry["trade_date"] = DEMO_TRADE_DATE
    return build_payload(
        DEMO_TRADE_DATE,
        rows,
        demo=True,
        message="样例数据：不读库、不写库、不联网",
        updated_at=f"{DEMO_TRADE_DATE}T15:30:00+08:00",
    )


# ---------------------------------------------------------------------------
# 四维规则研判（不调用大模型）
# ---------------------------------------------------------------------------

AGENT_NAMES: Sequence[str] = ("宏观策略师", "板块诊断师", "资金流分析师", "市场情绪解码师")


def _stance(score: float) -> str:
    if score >= 60.0:
        return DIRECTION_BULL
    if score <= 40.0:
        return DIRECTION_BEAR
    return DIRECTION_NEUTRAL


def _confidence(score: float) -> float:
    """置信度：离中性 50 越远越高，区间 0.50-0.85，四舍五入到两位。"""
    return round(min(0.85, 0.5 + abs(score - 50.0) / 100.0), 2)


def _avg(values: Iterable[Optional[float]]) -> Optional[float]:
    numbers = [_num(value) for value in values if value is not None]
    if not numbers:
        return None
    return sum(numbers) / len(numbers)


def _total(values: Iterable[Optional[float]]) -> Optional[float]:
    """只累计有值的项；一项都没有回 ``None``，不拿 0 冒充合计。"""
    numbers = [_num(value) for value in values if value is not None]
    if not numbers:
        return None
    return sum(numbers)


def _yi_text(value: Optional[float], digits: int = 1) -> str:
    """元 → 「+N.N 亿」文案；无值给 ``—``，不写成 ``+0.0 亿``。"""
    if value is None:
        return "—"
    return f"{_num(value) / heat.YI:+.{digits}f} 亿"


#: 缺因子时资金类文案的兜底说明。
NO_FLOW_5D = "5 日主力净流入缺值（降级源无该口径），不计入合计"

#: 有值但行里没记出处的旧数据：``present_sources`` 里单列一档，
#: 保证各档计数之和等于 ``factors[*].present``，不让「有值」凭空消失。
UNRECORDED_SOURCE = "source_unrecorded"


def _missing_of(entry: Mapping[str, Any]) -> List[str]:
    """一条信号缺哪些热度因子：优先用算分时记下的清单，旧行按字段空值回推。"""
    stored = entry.get("missing_factors")
    if not isinstance(stored, (list, tuple)):
        detail = entry.get("detail")
        stored = detail.get("missing_factors") if isinstance(detail, Mapping) else None
    if isinstance(stored, (list, tuple)):
        return [str(name) for name in stored if name in heat.WEIGHTS]
    return [name for name in heat.WEIGHTS if entry.get(name) is None]


def _factor_source(entry: Mapping[str, Any], factor: str) -> str:
    """某个因子有值时，这个值实际来自哪一层；没有出处记空串。

    ``<factor>_source`` 由取数 / 合并阶段写进行或 ``detail``，读接口只读库：
    换手率的合成源与东财直供靠这一列区分。
    """
    detail = entry.get("detail") if isinstance(entry.get("detail"), Mapping) else {}
    recorded = str(entry.get(f"{factor}_source") or detail.get(f"{factor}_source") or "")
    if recorded:
        return recorded
    # 旧行没记出处：换手率有值时一定来自该行的板块源（合成级上线前只有东财直供）。
    if factor == "turnover" and entry.get("turnover") is not None:
        return str(entry.get("source") or "")
    return ""


def _gap_block(missing_rows: Iterable[Mapping[str, Any]], factor: str) -> Dict[str, Any]:
    """某个缺因子的归因：原因码分布 + 两段数据各自的源。

    原因码由取数 / 合并阶段按行写入 ``<factor>_gap``（落库行存在 ``detail`` 里）：
    ``source_lacks_field`` 是源本身没有该字段，``cross_source_unpaired`` /
    ``name_unmatched`` / ``flow_segment_empty`` 是两段数据没配上或没取到。
    """
    reasons: Dict[str, int] = {}
    board_sources: Dict[str, int] = {}
    flow_sources: Dict[str, int] = {}
    for entry in missing_rows:
        detail = entry.get("detail") if isinstance(entry.get("detail"), Mapping) else {}
        reason = str(entry.get(f"{factor}_gap") or detail.get(f"{factor}_gap") or "")
        if not reason:
            continue
        reasons[reason] = reasons.get(reason, 0) + 1
        board = str(entry.get("source") or "")
        if board:
            board_sources[board] = board_sources.get(board, 0) + 1
        flow = str(entry.get("flow_source") or detail.get("flow_source") or "")
        if flow:
            flow_sources[flow] = flow_sources.get(flow, 0) + 1
    return {"reasons": reasons, "board_sources": board_sources, "flow_sources": flow_sources}


def missing_factor_report(rows: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """横截面的缺因子清单：哪些因子缺、各影响多少个板块，供前端与运营核对口径。

    ``gaps`` 给缺因子的归因：按原因码计数，并列出两段数据的源，用来区分「源没有该字段」
    与「两段数据没配上」；没有可归因的行时为空字典，不编造原因。

    ``present_sources`` 给有值行的实际出处（如 ``sector_board`` / ``sector_board_composite``）：
    换手率的「源直供」与「成分股加权」靠它分开；有值但行里没记出处的旧数据记
    :data:`UNRECORDED_SOURCE`，因此各来源计数之和恒等于 ``factors[*].present``。

    ``missing`` 保持「因子名」字符串列表（既有下游按此读取），另给 ``missing_detail``：
    每项带 ``factor`` / ``missing`` / ``present``，用来区分「turnover 缺 14」与
    「net_inflow 缺 457」——严重程度不同，不能并列成一个扁平清单。
    """
    items = [dict(row) for row in rows]
    missing_lists = [_missing_of(entry) for entry in items]
    counts = {name: 0 for name in heat.WEIGHTS}
    for names in missing_lists:
        for name in names:
            counts[name] += 1
    gaps: Dict[str, Dict[str, Any]] = {}
    present_sources: Dict[str, Dict[str, int]] = {}
    for name in counts:
        entries = [entry for entry, names in zip(items, missing_lists) if name in names]
        block = _gap_block(entries, name)
        if block["reasons"]:
            gaps[name] = block
        # 有值的那些行还得分「源直供」与「成分股合成」：``source`` 不写进热度的
        # ``factors`` 里，单靠 missing/present 分不出合成口径。
        bucket: Dict[str, int] = {}
        for entry, names in zip(items, missing_lists):
            if name in names:
                continue
            source = _factor_source(entry, name) or UNRECORDED_SOURCE
            bucket[source] = bucket.get(source, 0) + 1
        if bucket:
            present_sources[name] = bucket
    missing_detail = [
        {"factor": name, "missing": counts[name], "present": len(items) - counts[name]}
        for name in counts
        if counts[name]
    ]
    return {
        "total": len(items),
        "factors": {
            name: {"missing": count, "present": len(items) - count}
            for name, count in counts.items()
        },
        "missing": [item["factor"] for item in missing_detail],
        "missing_detail": missing_detail,
        "gaps": gaps,
        "present_sources": present_sources,
    }


def agent_reports(rows: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """四个角色各给一段规则结论：宏观策略 / 板块诊断 / 资金流 / 市场情绪。"""
    items = [dict(row) for row in rows]
    if not items:
        return []
    by_rotation = sorted(items, key=lambda entry: _num(entry.get("rotation_score")), reverse=True)
    lead = by_rotation[0]
    tail = by_rotation[-1]
    total_inflow = _total(entry.get("net_inflow_5d") for entry in items)
    breadth_avg = _avg(entry.get("breadth") for entry in items) or 50.0
    heat_avg = _avg(entry.get("heat") for entry in items) or 50.0
    main_lines = [entry for entry in items if entry.get("rotation_state") == STATE_MAIN]
    fading = [entry for entry in items if entry.get("rotation_state") == STATE_FADE]
    hot = [entry for entry in items if _num(entry.get("heat")) >= 75.0]
    cold = [entry for entry in items if _num(entry.get("heat")) < 30.0]

    macro_score = _num(lead.get("rotation_score"))
    diagnosis_score = 50.0 + (breadth_avg - 50.0) * 0.8
    flow_score = 50.0 if total_inflow is None else _clamp(50.0 + (total_inflow / heat.YI) * 1.2)
    sentiment_score = 50.0 + (len(hot) - len(cold)) * 8.0 + (heat_avg - 50.0) * 0.5

    return [
        {
            "agent": AGENT_NAMES[0],
            "focus": "主线与轮动方向",
            "stance": _stance(macro_score),
            "confidence": _confidence(macro_score),
            "summary": f"轮动强度最高的是 {lead.get('sector_name')}（轮动分 {_num(lead.get('rotation_score')):.1f}），"
            f"主线板块 {len(main_lines)} 个，退潮板块 {len(fading)} 个",
            "evidence": [
                f"{entry.get('sector_name')}：{entry.get('rotation_state')}，热度 {_num(entry.get('heat')):.1f}"
                for entry in by_rotation[:3]
            ],
        },
        {
            "agent": AGENT_NAMES[1],
            "focus": "板块广度与换手",
            "stance": _stance(diagnosis_score),
            "confidence": _confidence(diagnosis_score),
            "summary": f"横截面上涨家数占比均值 {breadth_avg:.1f}%，板块平均热度 {heat_avg:.1f}",
            "evidence": [
                f"{entry.get('sector_name')}：上涨占比 {_num(entry.get('breadth')):.1f}%、换手 {_num(entry.get('turnover')):.2f}%"
                for entry in by_rotation[:3]
            ],
        },
        {
            "agent": AGENT_NAMES[2],
            "focus": "主力资金净流入",
            "stance": _stance(flow_score),
            "confidence": _confidence(flow_score),
            "summary": (
                f"前五交易日主力净流入合计 {_yi_text(total_inflow)}，"
                f"净流入最多 {lead.get('sector_name')}、净流出最多 {tail.get('sector_name')}"
                if total_inflow is not None
                else NO_FLOW_5D
            ),
            "evidence": [
                f"{entry.get('sector_name')}：5 日净流入 {_yi_text(entry.get('net_inflow_5d'))}"
                for entry in sorted(
                    items,
                    key=lambda entry: (entry.get("net_inflow_5d") is not None,
                                       _num(entry.get("net_inflow_5d"))),
                    reverse=True,
                )[:3]
            ],
        },
        {
            "agent": AGENT_NAMES[3],
            "focus": "市场情绪与温度",
            "stance": _stance(sentiment_score),
            "confidence": _confidence(sentiment_score),
            "summary": f"过热板块 {len(hot)} 个、寒冷板块 {len(cold)} 个，平均热度 {heat_avg:.1f}",
            "evidence": [
                f"{label}：{count} 个板块"
                for label, count in sorted(summarize(items)["levels"].items(), key=lambda item: -item[1])
            ],
        },
    ]


def analyze_payload(
    day: str,
    rows: Iterable[Mapping[str, Any]],
    *,
    top_n: int = 10,
    demo: bool = False,
    message: str = "",
) -> Dict[str, Any]:
    """``POST /v1/fusion/sector/analyze`` 的响应体：四维研判 + 逐板块明细。

    入口与轮动视图一样先折叠历史重复行，保证两个视图对同一交易日的板块数一致。
    """
    items = heat.collapse_duplicates(rows)
    if not items:
        return {
            "status": heat.STATUS_EMPTY,
            "demo": demo,
            "trade_date": day,
            "mode": "rule_based",
            "count": 0,
            "message": message or "本地尚无板块信号，先刷新一次板块数据",
            "agents": [],
            "items": [],
            "conclusion": {},
            "summary": summarize([]),
            "missing_factors": missing_factor_report([]),
        }
    ordered = sorted(items, key=lambda entry: _num(entry.get("rotation_score")), reverse=True)
    picked = ordered[: max(1, int(top_n))]
    total_5d = _total(entry.get("net_inflow_5d") for entry in items)
    conclusion = {
        "main_line": [str(entry.get("sector_name")) for entry in ordered if entry.get("rotation_state") == STATE_MAIN][:5],
        "rotation_in": [str(entry.get("sector_name")) for entry in ordered if entry.get("rotation_state") == STATE_RELAY][:5],
        "rotation_out": [str(entry.get("sector_name")) for entry in ordered if entry.get("rotation_state") == STATE_FADE][:5],
        "net_inflow_5d": None if total_5d is None else round(total_5d / heat.YI, 2),
    }
    return {
        "status": heat.STATUS_SUCCESS,
        "demo": demo,
        "trade_date": day,
        "mode": "rule_based",
        "count": len(picked),
        "message": message,
        "agents": agent_reports(items),
        "items": [sector_card(entry) for entry in picked],
        "conclusion": conclusion,
        "summary": summarize(items),
        "missing_factors": missing_factor_report(items),
    }


# ---------------------------------------------------------------------------
# 编排：取数 → 热度 → 轮动 → 落库 → 视图
# ---------------------------------------------------------------------------

LIVE_OFF = "实采开关未开启，未发起外部请求"
NO_SIGNAL = "本地尚无板块信号，可在开关开启后触发一次板块刷新"
SOURCE_DOWN = "横截面数据整链失败，降级为空结果"


def live_enabled() -> bool:
    """实采需同时满足：模块开关开启 + 实采开关开启（两者默认均为 false）。"""
    from fusion.config import get_config

    config = get_config()
    return bool(config.enabled("sector") and config.get_bool("FUSION_SECTOR_LIVE", False))


class SectorService:
    """板块编排：两个端点与调度任务共用这一条链路。"""

    def __init__(
        self,
        registry: Any = None,
        chain: Optional[str] = None,
        engine: Any = None,
        loader: Any = None,
        scheduler: Any = None,
        composite: bool = True,
    ) -> None:
        self._engine = engine
        #: 刷新路径直接调三个字段的 ``fetch_field``，不再经 ``sector_board`` /
        #: ``sector_flow`` 槽位适配器拼表；loader 与合成级在这里显式留一份。
        #: ``composite=False`` 供 loader-only 的单测使用：换手率第三级不读库、不联网。
        self._loader = loader
        self._composite = bool(composite)
        self._registry = (
            registry
            if registry is not None
            else heat.build_registry(loader, engine=self._engine, composite=self._composite)
        )
        self._chain = chain
        #: 后台补数调度器；缺省用进程内共享调度器，测试与定点复核可注入受控执行器。
        self._scheduler = scheduler

    @property
    def registry(self) -> Any:
        return self._registry

    @property
    def chain(self) -> str:
        return self._chain or heat.load_chain()

    def local_snapshot(self, trade_date: Any = None) -> Dict[str, Any]:
        """本地层读取：指定日期只读该日；未指定时按最近已收盘交易日判新鲜度。

        未指定日期且本地落后 / 为空时，投递一次后台补数（投递立即返回，不阻塞本次请求）。
        实采开关关闭时不投递：补数体自己也会被同一个开关拦下，投了只是空转。
        """
        requested = heat.normalize_trade_date(trade_date)
        if requested:
            rows = heat.load_day(requested, engine=self._engine)
            return {
                "day": requested,
                "state": "fresh" if rows else "empty",
                "rows": rows,
                "snapshot_day": requested if rows else "",
                "scheduled": False,
            }
        day = heat.resolve_trade_date()
        tier = heat.local_tier(self._engine)
        freshness = judge_freshness(tier)
        if freshness.state == "fresh":
            return {
                "day": day,
                "state": "fresh",
                "rows": heat.load_day(day, engine=self._engine),
                "snapshot_day": day,
                "scheduled": False,
            }
        snapshot_day = freshness.local_latest or ""
        rows = heat.load_day(snapshot_day, engine=self._engine) if snapshot_day else []
        scheduled = False
        if live_enabled():
            outcome = ensure_local_fresh(tier, scheduler=self._scheduler)
            scheduled = bool(outcome.backfill_scheduled)
        return {
            "day": day,
            "state": freshness.state,
            "rows": rows,
            "snapshot_day": snapshot_day,
            "scheduled": scheduled,
        }

    def fetch_cross_section(self, trade_date: Any = None) -> Dict[str, Any]:
        """请求路径的横截面读取：本地层优先，**不发起网络请求**。

        - ``fresh``：直接返回本地当日行；
        - ``stale`` / ``empty``：投递一次后台补数，本次返回本地最近一日行（stale）或空
          （empty），并在 ``attempts`` 里写明「本地快照落后 / 为空」。
        """
        snapshot = self.local_snapshot(trade_date)
        attempts: List[Dict[str, Any]] = []
        state = snapshot["state"]
        if state != "fresh":
            reason = "落后" if state == "stale" else "为空"
            tail = "，已投递后台补数" if snapshot["scheduled"] else ""
            attempts.append(
                {
                    "provider": "local",
                    "code": "FUSION_UPSTREAM_ERROR",
                    "message": f"板块本地快照{reason}{tail}",
                }
            )
        return {
            "rows": list(snapshot["rows"]),
            "trade_date": snapshot["day"],
            "data_date": snapshot["snapshot_day"] or "",
            "freshness": state,
            "scheduled": snapshot["scheduled"],
            "attempts": attempts,
        }

    def _fetch_from_chain(self, trade_date: Any = None) -> Dict[str, Any]:
        """刷新路径直接调三个字段的 ``fetch_field``，再按板块名合成横截面。

        旧写法按 ``sector_board`` / ``sector_flow`` 两个历史槽位取数：槽位适配器内部
        再调字段执行器，模块在这一层又拼一次表，等于给同一条链加了第二个入口。这里
        删掉槽位旁路，涨跌幅 / 换手率 / 净流入各走一次统一执行器；跨字段按板块名
        合成仍由 :func:`heat._assemble_board_rows` / :func:`heat.merge_cross_section`
        完成，逐字段内部的补列与重叠去重只由执行器的 ``_stitch`` 做。
        """
        day = heat.normalize_trade_date(trade_date) or heat.resolve_trade_date()
        ctx: Dict[str, Any] = {
            "trade_date": day,
            "loader": self._loader,
            "engine": self._engine,
            "composite_loader": (
                (lambda loader, engine: heat._load_turnover_composite(engine))
                if self._composite
                else None
            ),
            # 显式刷新按链实取：本地层不在这里顶替网络源。
            "skip_local": True,
        }
        change, turnover, net_inflow = heat._run_blocking(
            heat._fetch_cross_section_fields(ctx),
            thread_name="sector-field-fetch",
        )
        attempts: List[Dict[str, Any]] = []
        board = heat._assemble_board_rows(
            {heat.FIELD_CHANGE_PCT: change, heat.FIELD_TURNOVER: turnover}, attempts
        )
        attempts.extend(heat._field_attempts("sector_flow", heat.FIELD_NET_INFLOW, net_inflow))
        flow = list(net_inflow.rows)

        # 出处按「实际供这一列的源」重写：首源给了身份行、数值由下一源补齐时，
        # 行上原有的 source 是首源的，不重写就会把补来的数值记到首源名下。
        def _label(outcome: Any, column: str, labels: Mapping[str, str]) -> str:
            name = (getattr(outcome, "column_sources", None) or {}).get(column)
            return labels.get(name, "") if name else ""

        change_source = _label(change, "change_pct", heat.BOARD_SOURCE_LABEL)
        if change_source:
            for row in board:
                row["source"] = change_source
        turnover_source = _label(turnover, "turnover", heat.BOARD_SOURCE_LABEL)
        if turnover_source:
            for row in board:
                row["turnover_source"] = turnover_source
        flow_source = _label(net_inflow, "net_inflow", heat.FLOW_SOURCE_LABEL)
        if flow_source:
            for row in flow:
                row["source"] = flow_source
                # 资金流各源出口都已折成元；出处与单位随实际供数源写。
                row["net_inflow_unit"] = heat.UNIT_YUAN
                # 同花顺与腾讯二级行业不是同一套命名：数值由它补齐时按精确同名挂接。
                if flow_source == heat.THS_FLOW_SOURCE:
                    row["align_by_name"] = True
        for name, outcome in (
            ("sector_board", change),
            ("sector_board", turnover),
            ("sector_flow", net_inflow),
        ):
            if not outcome.ok:
                logger.warning(
                    "板块字段整段失败 %s：来源尝试 %s",
                    name,
                    "、".join(str(item.get("provider")) for item in outcome.attempts) or "无",
                )
        return {"board": board, "flow": flow, "attempts": attempts, "trade_date": day}

    def refresh(self, trade_date: Any = None, persist: bool = True) -> Dict[str, Any]:
        """刷新一个交易日的板块信号；开关未开启或数据整链失败时只降级，不写脏数据。

        未指定日期时先判本地新鲜度：已经新鲜就直接返回本地行，不再打网络；落后或为空
        才按字段链实取。指定日期是显式刷新，一律按链实取。

        返回里的 ``pairing`` 是两段数据的配对留痕：各自的源与命名体系、是否做了键对齐、
        行情/资金流行数，以及配上与没配上的行数。
        """
        requested = heat.normalize_trade_date(trade_date)
        day = requested or heat.resolve_trade_date()
        if not live_enabled():
            return {
                "trade_date": day,
                "status": heat.STATUS_DISABLED,
                "degraded": False,
                "count": 0,
                "message": LIVE_OFF,
                "attempts": [],
                "summary": summarize([]),
            }
        if not requested:
            snapshot = self.local_snapshot()
            if snapshot["state"] == "fresh" and snapshot["rows"]:
                rows = list(snapshot["rows"])
                return {
                    "trade_date": snapshot["day"],
                    "status": heat.STATUS_SUCCESS,
                    "degraded": False,
                    "count": len(rows),
                    "stored": 0,
                    "message": "本地当日快照已新鲜，未重新取数",
                    "attempts": [],
                    "pairing": {},
                    "summary": summarize(rows),
                    "missing_factors": missing_factor_report(rows),
                }
        payload = self._fetch_from_chain(day)
        pairing: Dict[str, Any] = {}
        merged = heat.merge_cross_section(payload["board"], payload["flow"], pairing)
        if not merged:
            status = heat.STATUS_DEGRADED if payload["attempts"] else heat.STATUS_EMPTY
            return {
                "trade_date": day,
                "status": status,
                "degraded": status == heat.STATUS_DEGRADED,
                "count": 0,
                "message": SOURCE_DOWN if status == heat.STATUS_DEGRADED else "当日无板块数据",
                "attempts": payload["attempts"],
                "pairing": pairing,
                "summary": summarize([]),
            }
        history = heat.load_recent(heat.HISTORY_DAYS, engine=self._engine) if persist else {}
        previous_days = [key for key in history if key < day]
        previous = history[max(previous_days)] if previous_days else None
        rows = enrich(heat.compute_heat(merged), previous)
        for entry in rows:
            entry["trade_date"] = day
        stored = 0
        if persist:
            try:
                stored = heat.replace_day(day, rows, engine=self._engine)
            except Exception as exc:  # 落库失败只记日志，返回仍可用
                logger.warning("板块信号落库失败（不影响返回结果）：%s", exc)
        return {
            "trade_date": day,
            "status": heat.STATUS_SUCCESS if rows else heat.STATUS_EMPTY,
            "degraded": bool(payload["attempts"]),
            "count": len(rows),
            "stored": stored,
            "message": "刷新完成" if rows else "当日无板块数据",
            "attempts": payload["attempts"],
            "pairing": pairing,
            "summary": summarize(rows),
            "missing_factors": missing_factor_report(rows),
        }

    def rotation(self, trade_date: Any = None, demo: bool = False) -> Dict[str, Any]:
        """轮动视图：本地优先，不发同步网络请求；落后 / 为空时只投递后台补数。"""
        if demo:
            return demo_payload()
        requested = heat.normalize_trade_date(trade_date)
        if requested:
            rows = heat.load_day(requested, engine=self._engine)
            if not rows:
                return empty_payload(requested, NO_SIGNAL)
            return build_payload(
                requested, rows, updated_at=str(rows[0].get("created_at") or "")
            )
        snapshot = self.fetch_cross_section()
        rows = list(snapshot["rows"])
        if not rows:
            return empty_payload(str(snapshot["trade_date"] or ""), NO_SIGNAL)
        return build_payload(
            str(snapshot["data_date"] or snapshot["trade_date"] or ""),
            rows,
            updated_at=str(rows[0].get("created_at") or ""),
            degraded=snapshot["freshness"] != "fresh",
        )

    def analyze(
        self,
        trade_date: Any = None,
        top_n: int = 10,
        sync: bool = False,
        demo: bool = False,
    ) -> Dict[str, Any]:
        """四维研判：读本地信号；``sync=true`` 先尝试刷新一次（受实采开关约束）。"""
        if demo:
            rows = demo_rows()
            for entry in rows:
                entry["trade_date"] = DEMO_TRADE_DATE
            return analyze_payload(DEMO_TRADE_DATE, rows, top_n=top_n, demo=True)
        # 刷新目标只认用户指定的日期；没指定就让 refresh 按「最近已收盘交易日」判，
        # 不能拿本地最新一天当目标——那会把今天的数据写到上一个交易日名下。
        requested = heat.normalize_trade_date(trade_date)
        message = ""
        if sync:
            refreshed = self.refresh(requested or None)
            message = str(refreshed.get("message") or "")
            if refreshed.get("status") == heat.STATUS_SUCCESS:
                requested = str(refreshed.get("trade_date") or requested or "")
        day = requested or heat.latest_trade_date(engine=self._engine) or ""
        if not day:
            return analyze_payload("", [], top_n=top_n, message=message or NO_SIGNAL)
        rows = heat.load_day(day, engine=self._engine)
        return analyze_payload(day, rows, top_n=top_n, message=message)
