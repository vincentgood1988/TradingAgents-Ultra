"""盯盘条件判定：15 项条件的键名、阈值口径与命中结果。

条件清单与盯盘中心齿轮弹窗逐行对齐，**恰好 15 项、不增不减**：

| 序号 | 键 | 弹窗行 | 类别 | 阈值来源 |
|---|---|---|---|---|
| 1 | ``change_pct`` | 涨跌幅阈值 | 逐 tick 判定 | ``conditions.change_up / change_down`` |
| 2 | ``price_cross_up`` | 价格上穿 | 逐 tick 判定 | ``conditions.cross_up`` |
| 3 | ``price_cross_down`` | 价格下穿 | 逐 tick 判定 | ``conditions.cross_down`` |
| 4 | ``entry_range`` | 进场区间 | 逐 tick 判定 | ``entry_low / entry_high`` |
| 5 | ``take_profit`` | 止盈价 | 逐 tick 判定 | ``take_profit`` |
| 6 | ``stop_loss`` | 止损价 | 逐 tick 判定 | ``stop_loss`` |
| 7 | ``volume_ratio`` | 量比阈值 | 逐 tick 判定 | ``conditions.volume_ratio`` |
| 8 | ``turnover_rate`` | 换手率阈值 | 逐 tick 判定 | ``conditions.turnover_rate`` |
| 9 | ``custom_price_1`` | 自定义价格1 | 逐 tick 判定 | ``conditions.custom_price_1`` |
| 10 | ``custom_price_2`` | 自定义价格2 | 逐 tick 判定 | ``conditions.custom_price_2`` |
| 11 | ``custom_price_3`` | 自定义价格3 | 逐 tick 判定 | ``conditions.custom_price_3`` |
| 12 | ``combine_mode`` | 条件组合方式 | 命中后策略 | ``conditions.combine``（OR / AND） |
| 13 | ``cooldown_minutes`` | 告警冷却时间 | 命中后策略 | ``conditions.cooldown_minutes`` |
| 14 | ``auto_execute`` | 自动执行 | 命中后策略 | 列 ``auto_execute``（默认 0） |
| 15 | ``position_size_pct`` | 单标的仓位上限 | 命中后策略 | 列 ``position_size_pct``（默认 20） |

前 11 项逐 tick 判定，后 4 项决定「命中之后怎么办」（组合方式、推送冷却、是否自动下单、
单笔仓位上限），它们与价格判定同处一个弹窗，因此一并登记，但**不参与命中计算**。

判定口径：

- 涨跌幅、量比、换手率直接取行情快照字段；快照没有该字段时条件记为 ``skipped``，
  不伪造命中（本地 TDX 快照与东财快照都不提供量比，量比需要外部字段时才可判）；
- 上穿 / 下穿需要上一 tick 的成交价，``last_price`` 为空时同样记为 ``skipped``，
  避免开盘第一分钟把「当前价高于阈值」误判成「刚刚穿越」；
- 自定义价格是双向触及：上一 tick 在价位一侧、本 tick 到另一侧或正好等于价位即命中；
  三个槽位各自独立判定、各成一条事件。槽位为空、为 0 或解析不出数字时不参与判定，
  也不记 ``skipped``；上一 tick 没有成交价时不判定为命中（不知道从哪边来），记 ``skipped``；
- 进场区间是「价在区间内」，止盈是「价不低于止盈价」，止损是「价不高于止损价」；
- 组合方式 ``OR`` 时逐条命中各成一条事件，``AND`` 时要求全部启用的判定项同时命中，
  合成一条 ``combo`` 事件。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

#: 逐 tick 判定的条件（前 11 项）。
TRIGGER_KIND = "trigger"
#: 命中之后的策略项（后 4 项）。
POLICY_KIND = "policy"

#: 事件类型：三项价格主链路（进场 / 止盈 / 止损）+ 四项量价补充 + 三项自定义价格 + 一项组合命中。
TRIGGER_TYPES: Dict[str, str] = {
    "entry_range": "entry",
    "take_profit": "take_profit",
    "stop_loss": "stop_loss",
    "change_pct": "change_pct",
    "price_cross_up": "cross_up",
    "price_cross_down": "cross_down",
    "volume_ratio": "volume_ratio",
    "turnover_rate": "turnover_rate",
    "custom_price_1": "custom_price_1",
    "custom_price_2": "custom_price_2",
    "custom_price_3": "custom_price_3",
    "combine_mode": "combo",
}

#: 组合方式取值。
COMBINE_MODES: Tuple[str, str] = ("OR", "AND")

#: 冷却时间默认值（分钟），与弹窗「30 分钟」一致。
DEFAULT_COOLDOWN_MINUTES = 30


@dataclass(frozen=True)
class Condition:
    """单个条件的登记项。"""

    code: str
    label: str
    kind: str
    field: str
    unit: str
    default: Any
    requires: Tuple[str, ...] = ()
    description: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "label": self.label,
            "kind": self.kind,
            "field": self.field,
            "unit": self.unit,
            "default": self.default,
            "requires": list(self.requires),
            "description": self.description,
        }


CONDITIONS: Dict[str, Condition] = {
    "change_pct": Condition(
        code="change_pct",
        label="涨跌幅阈值",
        kind=TRIGGER_KIND,
        field="change_up,change_down",
        unit="%",
        default={"up": 3.0, "down": -2.0},
        requires=("change_pct",),
        description="涨幅达到上限或跌幅达到下限即命中",
    ),
    "price_cross_up": Condition(
        code="price_cross_up",
        label="价格上穿",
        kind=TRIGGER_KIND,
        field="cross_up",
        unit="元",
        default=None,
        requires=("price",),
        description="上一 tick 在阈值下方、本 tick 站上阈值才算穿越",
    ),
    "price_cross_down": Condition(
        code="price_cross_down",
        label="价格下穿",
        kind=TRIGGER_KIND,
        field="cross_down",
        unit="元",
        default=None,
        requires=("price",),
        description="上一 tick 在阈值上方、本 tick 跌破阈值才算穿越",
    ),
    "entry_range": Condition(
        code="entry_range",
        label="进场区间",
        kind=TRIGGER_KIND,
        field="entry_low,entry_high",
        unit="元",
        default=None,
        requires=("price",),
        description="成交价落在进场区间内即命中",
    ),
    "take_profit": Condition(
        code="take_profit",
        label="止盈价",
        kind=TRIGGER_KIND,
        field="take_profit",
        unit="元",
        default=None,
        requires=("price",),
        description="成交价不低于止盈价即命中",
    ),
    "stop_loss": Condition(
        code="stop_loss",
        label="止损价",
        kind=TRIGGER_KIND,
        field="stop_loss",
        unit="元",
        default=None,
        requires=("price",),
        description="成交价不高于止损价即命中",
    ),
    "volume_ratio": Condition(
        code="volume_ratio",
        label="量比阈值",
        kind=TRIGGER_KIND,
        field="volume_ratio",
        unit="倍",
        default=1.8,
        requires=("volume_ratio",),
        description="量比不低于阈值即命中",
    ),
    "turnover_rate": Condition(
        code="turnover_rate",
        label="换手率阈值",
        kind=TRIGGER_KIND,
        field="turnover_rate",
        unit="%",
        default=3.0,
        requires=("turnover_rate",),
        description="换手率不低于阈值即命中",
    ),
    "custom_price_1": Condition(
        code="custom_price_1",
        label="自定义价格1",
        kind=TRIGGER_KIND,
        field="custom_price_1",
        unit="元",
        default=None,
        requires=("price",),
        description="价格双向触及该价位即命中（上触 / 下触都算）",
    ),
    "custom_price_2": Condition(
        code="custom_price_2",
        label="自定义价格2",
        kind=TRIGGER_KIND,
        field="custom_price_2",
        unit="元",
        default=None,
        requires=("price",),
        description="价格双向触及该价位即命中（上触 / 下触都算）",
    ),
    "custom_price_3": Condition(
        code="custom_price_3",
        label="自定义价格3",
        kind=TRIGGER_KIND,
        field="custom_price_3",
        unit="元",
        default=None,
        requires=("price",),
        description="价格双向触及该价位即命中（上触 / 下触都算）",
    ),
    "combine_mode": Condition(
        code="combine_mode",
        label="条件组合方式",
        kind=POLICY_KIND,
        field="combine",
        unit="",
        default="OR",
        description="满足任一（OR）或全部满足（AND）",
    ),
    "cooldown_minutes": Condition(
        code="cooldown_minutes",
        label="告警冷却时间",
        kind=POLICY_KIND,
        field="cooldown_minutes",
        unit="分钟",
        default=DEFAULT_COOLDOWN_MINUTES,
        description="同一标的在冷却时间内只推一次",
    ),
    "auto_execute": Condition(
        code="auto_execute",
        label="自动执行",
        kind=POLICY_KIND,
        field="auto_execute",
        unit="",
        default=False,
        description="默认关闭；命中只发通知，不生成委托",
    ),
    "position_size_pct": Condition(
        code="position_size_pct",
        label="单标的仓位上限",
        kind=POLICY_KIND,
        field="position_size_pct",
        unit="%",
        default=20,
        description="自动执行时的单标的仓位上限，超限截断",
    ),
}

#: 逐 tick 判定的条件键（顺序即判定顺序）。
TRIGGER_CODES: Tuple[str, ...] = tuple(
    code for code, item in CONDITIONS.items() if item.kind == TRIGGER_KIND
)

#: 策略项键。
POLICY_CODES: Tuple[str, ...] = tuple(
    code for code, item in CONDITIONS.items() if item.kind == POLICY_KIND
)

#: 自定义价格槽位：没有独立开关，按阈值是否配置决定是否参与判定。
CUSTOM_PRICE_CODES: Tuple[str, ...] = ("custom_price_1", "custom_price_2", "custom_price_3")

#: 每项条件的开关默认值：与弹窗首屏一致（价格下穿与换手率默认关闭）。
DEFAULT_SWITCHES: Dict[str, bool] = {
    "change_pct": True,
    "price_cross_up": True,
    "price_cross_down": False,
    "entry_range": True,
    "take_profit": True,
    "stop_loss": True,
    "volume_ratio": True,
    "turnover_rate": False,
}


def default_conditions() -> Dict[str, Any]:
    """各条件的默认取值（可被用户覆盖）。"""
    return {
        "change_up": 3.0,
        "change_down": -2.0,
        "cross_up": None,
        "cross_down": None,
        "volume_ratio": 1.8,
        "turnover_rate": 3.0,
        "custom_price_1": None,
        "custom_price_2": None,
        "custom_price_3": None,
        "combine": "OR",
        "cooldown_minutes": DEFAULT_COOLDOWN_MINUTES,
        "switches": dict(DEFAULT_SWITCHES),
    }


def _as_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number


def merge_conditions(raw: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """把用户输入合到默认值上；非法值回落默认，不抛异常。"""
    merged = default_conditions()
    if not raw:
        return merged
    switches = raw.get("switches")
    if isinstance(switches, Mapping):
        for code, flag in switches.items():
            if code in DEFAULT_SWITCHES:
                merged["switches"][code] = bool(flag)
    for key in (
        "change_up",
        "change_down",
        "cross_up",
        "cross_down",
        "volume_ratio",
        "turnover_rate",
        "custom_price_1",
        "custom_price_2",
        "custom_price_3",
    ):
        if key in raw:
            number = _as_float(raw.get(key))
            if number is None:
                continue
            # 自定义价格只接受正数与 0（0 表示槽位关闭）；负数与非有限值不落库，回落默认 None。
            if key in CUSTOM_PRICE_CODES and (number < 0 or not math.isfinite(number)):
                continue
            merged[key] = number
    mode = str(raw.get("combine") or "").strip().upper()
    if mode in COMBINE_MODES:
        merged["combine"] = mode
    minutes = _as_float(raw.get("cooldown_minutes"))
    if minutes is not None and minutes >= 0:
        merged["cooldown_minutes"] = int(minutes)
    return merged


def switch_on(conditions: Mapping[str, Any], code: str) -> bool:
    """条件开关是否打开；未登记的键按关闭处理。"""
    switches = conditions.get("switches") or {}
    if code not in DEFAULT_SWITCHES:
        return False
    return bool(switches.get(code, DEFAULT_SWITCHES[code]))


def entry_range(watch: Mapping[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    low = _as_float(watch.get("entry_low"))
    high = _as_float(watch.get("entry_high"))
    return low, high


@dataclass
class TriggerHit:
    """一条命中记录。"""

    code: str
    trigger_type: str
    label: str
    message: str
    price: Optional[float] = None
    threshold: Optional[float] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "trigger_type": self.trigger_type,
            "label": self.label,
            "message": self.message,
            "price": self.price,
            "threshold": self.threshold,
            "extra": dict(self.extra),
        }


@dataclass
class Evaluation:
    """一轮判定的结果：命中 + 因缺数据跳过的条件。"""

    hits: List[TriggerHit] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    mode: str = "OR"

    @property
    def triggered(self) -> bool:
        return bool(self.hits)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "triggered": self.triggered,
            "mode": self.mode,
            "hits": [hit.to_dict() for hit in self.hits],
            "skipped": list(self.skipped),
        }


def _fmt(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _hit(code: str, message: str, price: Optional[float], threshold: Optional[float], **extra: Any) -> TriggerHit:
    return TriggerHit(
        code=code,
        trigger_type=TRIGGER_TYPES[code],
        label=CONDITIONS[code].label,
        message=message,
        price=price,
        threshold=threshold,
        extra=dict(extra),
    )


def _judge_change_pct(
    conditions: Mapping[str, Any], quote: Mapping[str, Any]
) -> Tuple[List[TriggerHit], bool]:
    change = _as_float(quote.get("change_pct"))
    price = _as_float(quote.get("price"))
    if change is None:
        return [], False
    up = _as_float(conditions.get("change_up"))
    down = _as_float(conditions.get("change_down"))
    hits: List[TriggerHit] = []
    if up is not None and change >= up:
        hits.append(
            _hit(
                "change_pct",
                f"涨幅 {change:+.2f}% 达到阈值 {_fmt(up)}%",
                price,
                up,
                change_pct=change,
                side="up",
            )
        )
    if down is not None and change <= down:
        hits.append(
            _hit(
                "change_pct",
                f"跌幅 {change:+.2f}% 达到阈值 {_fmt(down)}%",
                price,
                down,
                change_pct=change,
                side="down",
            )
        )
    return hits, True


def _judge_cross(
    code: str, threshold: Optional[float], price: Optional[float], last_price: Optional[float]
) -> Tuple[List[TriggerHit], bool]:
    if threshold is None:
        return [], True
    if price is None or last_price is None:
        return [], False
    if code == "price_cross_up" and last_price < threshold <= price:
        return [_hit(code, f"价格上穿 {_fmt(threshold)}（上一 tick {_fmt(last_price)} → 现价 {_fmt(price)}）", price, threshold)], True
    if code == "price_cross_down" and last_price > threshold >= price:
        return [_hit(code, f"价格下穿 {_fmt(threshold)}（上一 tick {_fmt(last_price)} → 现价 {_fmt(price)}）", price, threshold)], True
    return [], True


def _judge_custom_price(
    code: str, threshold: Optional[float], price: Optional[float], last_price: Optional[float]
) -> Tuple[List[TriggerHit], bool]:
    """自定义价格的双向触及：直接复用 ``_judge_cross`` 的上穿 / 下穿判据。

    空值与 0 表示该槽位不参与判定；上一 tick 没有成交价时记缺值、不判命中。
    """
    if threshold is None or threshold <= 0:
        return [], True
    if (
        price is None
        or last_price is None
        or not math.isfinite(price)
        or not math.isfinite(last_price)
    ):
        return [], False
    for direction, side, verb in (
        ("price_cross_up", "up", "上触"),
        ("price_cross_down", "down", "下触"),
    ):
        hits, _ = _judge_cross(direction, threshold, price, last_price)
        if hits:
            return [
                _hit(
                    code,
                    f"价格{verb}自定义价位 {_fmt(threshold)}（上一 tick {_fmt(last_price)} → 现价 {_fmt(price)}）",
                    price,
                    threshold,
                    side=side,
                )
            ], True
    return [], True


def _judge_entry_range(watch: Mapping[str, Any], price: Optional[float]) -> Tuple[List[TriggerHit], bool]:
    low, high = entry_range(watch)
    if low is None or high is None:
        return [], True
    if price is None:
        return [], False
    if low <= price <= high:
        return [_hit("entry_range", f"现价 {_fmt(price)} 落在进场区间 {_fmt(low)} ~ {_fmt(high)}", price, high)], True
    return [], True


def _judge_level(
    code: str, watch: Mapping[str, Any], price: Optional[float]
) -> Tuple[List[TriggerHit], bool]:
    level = _as_float(watch.get(code))
    if level is None:
        return [], True
    if price is None:
        return [], False
    if code == "take_profit" and price >= level:
        return [_hit(code, f"现价 {_fmt(price)} 站上止盈价 {_fmt(level)}", price, level)], True
    if code == "stop_loss" and price <= level:
        return [_hit(code, f"现价 {_fmt(price)} 跌破止损价 {_fmt(level)}", price, level)], True
    return [], True


def _judge_ratio(
    code: str, conditions: Mapping[str, Any], quote: Mapping[str, Any], key: str
) -> Tuple[List[TriggerHit], bool]:
    value = _as_float(quote.get(key))
    if value is None:
        return [], False
    limit = _as_float(conditions.get(code))
    if limit is None:
        return [], True
    if value >= limit:
        unit = CONDITIONS[code].unit
        noun = "量比" if code == "volume_ratio" else "换手率"
        return [
            _hit(
                code,
                f"{noun} {_fmt(value)}{unit} 达到阈值 {_fmt(limit)}{unit}",
                _as_float(quote.get("price")),
                limit,
                value=value,
            )
        ], True
    return [], True


def _has_threshold(code: str, watch: Mapping[str, Any], conditions: Mapping[str, Any]) -> bool:
    """该条件是否配了阈值（没配阈值的条件不参与 AND 组合）。"""
    if code in ("entry_range",):
        low, high = entry_range(watch)
        return low is not None and high is not None
    if code in ("take_profit", "stop_loss"):
        return _as_float(watch.get(code)) is not None
    if code == "change_pct":
        return _as_float(conditions.get("change_up")) is not None or _as_float(conditions.get("change_down")) is not None
    key = {"price_cross_up": "cross_up", "price_cross_down": "cross_down"}.get(code, code)
    return _as_float(conditions.get(key)) is not None


def _combo_hit(codes: Sequence[str], hits: Sequence[TriggerHit], price: Optional[float]) -> TriggerHit:
    """AND 模式把多条命中合成一条组合事件。"""
    messages = "；".join(hit.message for hit in hits)
    return TriggerHit(
        code="combine_mode",
        trigger_type=TRIGGER_TYPES["combine_mode"],
        label="条件组合命中",
        message=f"组合条件全部满足（{len(codes)} 项）：{messages}",
        price=price,
        threshold=None,
        extra={"conditions": list(codes)},
    )


def describe(watch: Mapping[str, Any], conditions: Optional[Mapping[str, Any]] = None) -> str:
    """把配置渲染成列表页「触发条件」列的一句话说明。"""
    settings = merge_conditions(conditions if conditions is not None else watch.get("conditions"))
    parts: List[str] = []
    if switch_on(settings, "change_pct"):
        up = _as_float(settings.get("change_up"))
        down = _as_float(settings.get("change_down"))
        if up is not None and down is not None:
            parts.append(f"涨幅 ≥ {_fmt(up)}% 或 ≤ {_fmt(down)}%")
    if switch_on(settings, "price_cross_up") and _as_float(settings.get("cross_up")) is not None:
        parts.append(f"价格上穿 {_fmt(_as_float(settings.get('cross_up')))}")
    if switch_on(settings, "price_cross_down") and _as_float(settings.get("cross_down")) is not None:
        parts.append(f"价格下穿 {_fmt(_as_float(settings.get('cross_down')))}")
    low, high = entry_range(watch)
    if switch_on(settings, "entry_range") and low is not None and high is not None:
        parts.append(f"进场区间 {_fmt(low)} ~ {_fmt(high)}")
    take_profit = _as_float(watch.get("take_profit"))
    if switch_on(settings, "take_profit") and take_profit is not None:
        parts.append(f"止盈 {_fmt(take_profit)}")
    stop_loss = _as_float(watch.get("stop_loss"))
    if switch_on(settings, "stop_loss") and stop_loss is not None:
        parts.append(f"止损 {_fmt(stop_loss)}")
    if switch_on(settings, "volume_ratio") and _as_float(settings.get("volume_ratio")) is not None:
        parts.append(f"量比 ≥ {_fmt(_as_float(settings.get('volume_ratio')))}")
    if switch_on(settings, "turnover_rate") and _as_float(settings.get("turnover_rate")) is not None:
        parts.append(f"换手 ≥ {_fmt(_as_float(settings.get('turnover_rate')))}%")
    for code in CUSTOM_PRICE_CODES:
        level = _as_float(settings.get(code))
        if level is not None and level > 0:
            parts.append(f"{CONDITIONS[code].label} 触及 {_fmt(level)}")
    joiner = " 且 " if settings.get("combine") == "AND" else "；"
    return joiner.join(parts) if parts else "未配置触发条件"


def evaluate(
    watch: Mapping[str, Any],
    quote: Mapping[str, Any],
    last_price: Optional[float] = None,
    conditions: Optional[Mapping[str, Any]] = None,
) -> Evaluation:
    """判定一条盯盘配置在给定行情下是否命中。

    ``watch`` 是盯盘行（含 ``entry_low / entry_high / take_profit / stop_loss``），
    ``quote`` 是行情快照（``price / change_pct / volume_ratio / turnover_rate``）；
    缺字段的条件进 ``skipped``，不当作命中也不当作未命中。
    """
    settings = merge_conditions(conditions if conditions is not None else watch.get("conditions"))
    price = _as_float(quote.get("price"))
    if last_price is None:
        last_price = _as_float(watch.get("last_price"))
    result = Evaluation(mode=str(settings.get("combine") or "OR"))

    def collect(code: str, hits: List[TriggerHit], usable_data: bool) -> None:
        if not usable_data:
            result.skipped.append(code)
            return
        result.hits.extend(hits)

    if switch_on(settings, "change_pct"):
        hits, ok = _judge_change_pct(settings, quote)
        collect("change_pct", hits, ok)
    if switch_on(settings, "price_cross_up"):
        hits, ok = _judge_cross("price_cross_up", _as_float(settings.get("cross_up")), price, last_price)
        collect("price_cross_up", hits, ok)
    if switch_on(settings, "price_cross_down"):
        hits, ok = _judge_cross("price_cross_down", _as_float(settings.get("cross_down")), price, last_price)
        collect("price_cross_down", hits, ok)
    if switch_on(settings, "entry_range"):
        hits, ok = _judge_entry_range(watch, price)
        collect("entry_range", hits, ok)
    if switch_on(settings, "take_profit"):
        hits, ok = _judge_level("take_profit", watch, price)
        collect("take_profit", hits, ok)
    if switch_on(settings, "stop_loss"):
        hits, ok = _judge_level("stop_loss", watch, price)
        collect("stop_loss", hits, ok)
    if switch_on(settings, "volume_ratio"):
        hits, ok = _judge_ratio("volume_ratio", settings, quote, "volume_ratio")
        collect("volume_ratio", hits, ok)
    if switch_on(settings, "turnover_rate"):
        hits, ok = _judge_ratio("turnover_rate", settings, quote, "turnover_rate")
        collect("turnover_rate", hits, ok)
    for code in CUSTOM_PRICE_CODES:
        hits, ok = _judge_custom_price(code, _as_float(settings.get(code)), price, last_price)
        collect(code, hits, ok)

    if result.mode == "AND":
        active: List[str] = []
        for code in TRIGGER_CODES:
            if code in CUSTOM_PRICE_CODES:
                # 0 / 空值表示关闭；缺上一 tick 的槽位不进组合，避免一条历史缺失永久压住整组。
                level = _as_float(settings.get(code))
                enabled = level is not None and level > 0 and code not in result.skipped
            else:
                enabled = switch_on(settings, code)
            if enabled and _has_threshold(code, watch, settings):
                active.append(code)
        fired = {hit.code for hit in result.hits}
        if active and all(code in fired for code in active):
            result.hits = [_combo_hit(active, result.hits, price)]
        else:
            result.hits = []
    return result
