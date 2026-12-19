"""交易安全闸门：人工确认四道（①~④）+ 自动执行五道（⑤~⑨）。

判定是纯函数：输入闸门状态、这一笔委托与当日台账，输出逐条判定快照，
落库与下单由 ``fusion.trading.order`` 承担。

强制项口径：

- ④ 二次确认、⑨ 全量审计**不读配置**，任何情况下都按开启判定，也不提供关闭开关；
- ① 实盘开关关闭时，任何委托（含模拟盘）都被拦在通道之外，不留旁路；
- ② 运行模式未显式声明 ``live`` 时一律按模拟盘处理，实盘还需要 ① 同时开启；
- ⑥ 双开关串联是路由门：① 与 ⑤ 同时开启才走实盘，任一关闭则整单降级模拟盘。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from fusion.config import get_config

#: 二次确认凭据最短长度（前端二次确认后生成的一次性令牌）。
MIN_CONFIRM_TOKEN_LENGTH = 16

#: 单个委托的股数步长（A 股 100 股一手）。
LOT_SIZE = 100

#: 闸门清单，顺序即 ①~⑨；``force`` 为真表示强制项、无关闭开关。
GATES: Tuple[Dict[str, Any], ...] = (
    {
        "code": "①",
        "key": "live_switch",
        "name": "实盘交易全局开关",
        "kind": "switch",
        "default": False,
        "force": False,
        "config_key": "FUSION_ENABLE_TRADING",
        "rule": "关闭时任何下单请求都会被拦在券商通道之外",
    },
    {
        "code": "②",
        "key": "mode",
        "name": "运行模式",
        "kind": "select",
        "default": "sim",
        "force": False,
        "config_key": "FUSION_TRADE_MODE",
        "rule": "未显式指定实盘时强制走模拟撮合",
    },
    {
        "code": "③",
        "key": "amount_limit",
        "name": "金额上限",
        "kind": "number",
        "default": {"max_order": 500000.0, "max_daily": 500000.0},
        "force": False,
        "config_key": "FUSION_TRADE_MAX_ORDER",
        "rule": "单笔超出即拒单，日累计按自然日计算",
    },
    {
        "code": "④",
        "key": "confirm",
        "name": "二次确认",
        "kind": "token",
        "default": True,
        "force": True,
        "config_key": "",
        "rule": "下单前必须逐项核对并勾选确认，强制开启、不可关闭",
    },
    {
        "code": "⑤",
        "key": "auto_switch",
        "name": "自动执行总开关",
        "kind": "switch",
        "default": False,
        "force": False,
        "config_key": "FUSION_AUTO_EXECUTE",
        "rule": "关闭时盯盘命中只发通知，打开后还要逐只标的开启才会下单",
    },
    {
        "code": "⑥",
        "key": "dual_switch",
        "name": "双开关串联",
        "kind": "logic",
        "default": True,
        "force": False,
        "config_key": "FUSION_ENABLE_TRADING + FUSION_AUTO_EXECUTE",
        "rule": "两个开关同时开启才会下真实单，任一关闭则自动单只进模拟撮合",
    },
    {
        "code": "⑦",
        "key": "position_cap",
        "name": "单标的仓位上限",
        "kind": "number",
        "default": 20.0,
        "force": False,
        "config_key": "FUSION_AUTO_POSITION_SIZE_PCT_MAX",
        "rule": "超过上限时先截断到上限再下单，不报错也不拒单",
    },
    {
        "code": "⑧",
        "key": "daily_order_limit",
        "name": "日自动下单笔数上限",
        "kind": "number",
        "default": 10,
        "force": False,
        "config_key": "FUSION_AUTO_DAILY_ORDER_LIMIT",
        "rule": "当日自动单用满即停，需人工重置后才继续",
    },
    {
        "code": "⑨",
        "key": "audit",
        "name": "全量审计",
        "kind": "force",
        "default": True,
        "force": True,
        "config_key": "",
        "rule": "每笔委托都记录闸门判定快照与溯源字段，强制开启、不可关闭",
    },
)

#: 闸门默认状态（全部关闭 / 模拟盘 / 强制项开启）。
DEFAULT_STATE: Dict[str, Any] = {
    "live_enabled": False,
    "mode": "sim",
    "max_order": 500000.0,
    "max_daily": 500000.0,
    "confirm_required": True,
    "auto_execute": False,
    "dual_switch": True,
    "position_pct_max": 20.0,
    "daily_order_limit": 10,
    "audit": True,
}

#: 强制项：这些键不接受配置覆盖，判定时始终按开启处理。
FORCED_DEFAULTS: Dict[str, Any] = {"confirm_required": True, "audit": True}

_BUY = "buy"


def _money(value: Any) -> str:
    try:
        return "¥{:,.2f}".format(float(value))
    except (TypeError, ValueError):
        return "—"


def _positive(value: Any, default: float) -> float:
    """取正数；缺失、非数字或非正数一律回落默认值。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _state_int(state: Mapping[str, Any], key: str, default: int) -> int:
    try:
        value = int(float(state.get(key)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def state_from_config(config: Any = None) -> Dict[str, Any]:
    """从融合配置取闸门状态；④ ⑨ 两项强制开启，配置文件写 false 也不生效。"""
    cfg = config if config is not None else get_config()
    requested = str(cfg.get_str("FUSION_TRADE_MODE", DEFAULT_STATE["mode"])).strip().lower()
    state = {
        "live_enabled": cfg.get_bool("FUSION_ENABLE_TRADING", False),
        "mode": "live" if requested == "live" else "sim",
        "max_order": cfg.get_float("FUSION_TRADE_MAX_ORDER", DEFAULT_STATE["max_order"]),
        "max_daily": cfg.get_float("FUSION_TRADE_MAX_DAILY", DEFAULT_STATE["max_daily"]),
        "auto_execute": cfg.get_bool("FUSION_AUTO_EXECUTE", False),
        "position_pct_max": cfg.get_float(
            "FUSION_AUTO_POSITION_SIZE_PCT_MAX", DEFAULT_STATE["position_pct_max"]
        ),
        "daily_order_limit": cfg.get_int(
            "FUSION_AUTO_DAILY_ORDER_LIMIT", DEFAULT_STATE["daily_order_limit"]
        ),
    }
    state.update(FORCED_DEFAULTS)
    return state


def resolve_mode(state: Mapping[str, Any], requested: Any = None) -> Tuple[str, bool]:
    """定这笔委托最终走哪条通道；返回 ``(mode, degraded)``，降级只降不升。"""
    want_live = str(requested if requested is not None else state.get("mode") or "sim").strip().lower()
    if want_live != "live":
        return "sim", False
    if not bool(state.get("live_enabled")):
        return "sim", True
    return "live", False


def _is_market(order: Mapping[str, Any]) -> bool:
    """价格类型是不是市价（缺省按限价处理）。"""
    return str(order.get("price_type") or "limit").strip().lower() == "market"


def _risk_price(order: Mapping[str, Any]) -> float:
    """风控计价：市价单只认下单入口写入的 ``risk_price``（实时参考价），限价单按委托价。

    市价单缺参考价时返回 0——不拿委托价、0 或任何默认值替代，闸门③ 据此拒单。
    非有限值（NaN / ±Inf）原样返回、不落成 0：0 是「缺参考价」的约定信号，拿它冒充非有限值
    等于把闸门变宽，改由闸门③ 判「金额不是有限数」并明确拒单。
    取价不在这里做：行情取数的责任留在下单入口一处，本模块仍是纯函数。
    """
    for key in ("risk_price",) if _is_market(order) else ("price", "risk_price"):
        try:
            value = float(order.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            return value
        if value > 0:
            return value
    return 0.0


def _amount(order: Mapping[str, Any]) -> float:
    """本笔风控金额；非有限金额原样返回，交给闸门③ 判非有限并拒单，不静默当成 0。"""
    try:
        amount = float(order.get("qty") or 0) * _risk_price(order)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(amount):
        return amount
    return round(amount, 2)


def _check(code: str, passed: bool, detail: str) -> "GateCheck":
    spec = next(item for item in GATES if item["code"] == code)
    return GateCheck(
        code=code,
        key=str(spec["key"]),
        name=str(spec["name"]),
        force=bool(spec["force"]),
        passed=bool(passed),
        detail=detail,
    )


@dataclass(frozen=True)
class GateCheck:
    """单道闸门的判定结果（逐条可见，随委托一起落库）。"""

    code: str
    key: str
    name: str
    force: bool
    passed: bool
    detail: str

    def as_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "key": self.key,
            "name": self.name,
            "force": self.force,
            "passed": self.passed,
            "detail": self.detail,
        }


@dataclass
class GateDecision:
    """九道闸门的整体判定：是否放行、通道、截断后的股数、逐条快照与拒单原因。"""

    allowed: bool
    mode: str
    is_sim: bool
    qty: int
    amount: float
    checks: Tuple[GateCheck, ...] = field(default_factory=tuple)
    rejections: Tuple[Dict[str, str], ...] = field(default_factory=tuple)
    adjustments: Tuple[Dict[str, Any], ...] = field(default_factory=tuple)
    risk_price: Optional[float] = None

    @property
    def reason(self) -> str:
        """拒单原因；命中多道时按 ①~⑨ 顺序拼接。"""
        return "；".join(
            "闸门{code} {name}：{message}".format(**item) for item in self.rejections
        )

    def snapshot(self) -> List[Dict[str, Any]]:
        return [item.as_dict() for item in self.checks]

    def as_dict(self) -> Dict[str, Any]:
        return {
            "allowed": self.allowed,
            "mode": self.mode,
            "is_sim": self.is_sim,
            "qty": self.qty,
            "amount": self.amount,
            "risk_price": self.risk_price,
            "gates": self.snapshot(),
            "rejections": [dict(item) for item in self.rejections],
            "adjustments": [dict(item) for item in self.adjustments],
            "reason": self.reason,
        }


def evaluate(
    order: Mapping[str, Any],
    state: Optional[Mapping[str, Any]] = None,
    context: Optional[Mapping[str, Any]] = None,
) -> GateDecision:
    """按 ①~⑨ 逐道判定这一笔委托；任一不满足即不放行（不静默放行、不跳闸）。"""
    merged: Dict[str, Any] = dict(DEFAULT_STATE)
    merged.update(dict(state or {}))
    merged.update(FORCED_DEFAULTS)
    ctx = dict(context or {})

    source = str(order.get("source") or "manual").strip().lower()
    is_auto = source == "auto"
    mode, _degraded = resolve_mode(merged, order.get("mode"))
    auto_on = bool(merged.get("auto_execute"))
    live_on = bool(merged.get("live_enabled"))
    live_path = mode == "live" and (not is_auto or auto_on)
    effective_mode = "live" if live_path else "sim"

    checks: List[GateCheck] = []
    rejections: List[Dict[str, str]] = []
    adjustments: List[Dict[str, Any]] = []

    def reject(code: str, message: str) -> None:
        spec = next(item for item in GATES if item["code"] == code)
        rejections.append({"code": code, "key": str(spec["key"]), "name": str(spec["name"]), "message": message})

    live_ok = live_on
    if live_ok:
        live_detail = "已开启，委托可进入{}通道".format("实盘" if effective_mode == "live" else "模拟盘")
    else:
        live_detail = "关闭：任何下单请求都被拦在券商通道之外"
    checks.append(_check("①", live_ok, live_detail))
    if not live_ok:
        reject("①", "实盘交易通道当前已关闭，无法下单")

    requested_mode = str(order.get("mode") or merged.get("mode") or "sim").strip().lower()
    if requested_mode != "live":
        mode_detail = "模拟盘（未显式指定实盘，强制走模拟撮合）"
    elif live_path:
        mode_detail = "实盘（① 全局开关与 ⑥ 双开关均满足）"
    else:
        mode_detail = "模拟盘（请求实盘但条件不足，降级模拟撮合）"
    checks.append(_check("②", True, mode_detail))

    max_order = _positive(merged.get("max_order"), DEFAULT_STATE["max_order"])
    max_daily = _positive(merged.get("max_daily"), DEFAULT_STATE["max_daily"])
    amount = _amount(order)
    is_market = _is_market(order)
    priced = _risk_price(order)
    used_today = _positive(ctx.get("today_amount"), 0.0)
    amount_finite = math.isfinite(amount)
    amount_detail = "单笔上限 {} / 日累计上限 {} / 当日已用 {}".format(
        _money(max_order), _money(max_daily), _money(used_today)
    )
    if is_market and amount_finite:
        amount_detail += (
            "；市价单按实时参考价 {} 折算本笔 {}".format(_money(priced), _money(amount))
            if priced > 0
            else "；市价单还没有实时参考价，本笔金额无法折算"
        )
    if not amount_finite:
        amount_detail += "；本笔金额不是有限数（价格或金额为 NaN / ±Inf），不参与上限比较"
    unpriced = is_market and amount_finite and amount <= 0
    over_order = amount_finite and amount > max_order
    over_daily = amount_finite and used_today + amount > max_daily
    checks.append(
        _check(
            "③",
            amount_finite and not (unpriced or over_order or over_daily),
            amount_detail
            + ("；市价单没有实时参考价，无法折算风控金额" if unpriced else "")
            + ("；本笔 {} 超出单笔上限".format(_money(amount)) if over_order else "")
            + ("；当日累计将超出上限" if over_daily else ""),
        )
    )
    if not amount_finite:
        reject(
            "③",
            "本笔风控金额不是有限数（价格或金额为 NaN / ±Inf），无法与单笔、日累计上限比较，"
            "拒单（不按 0、上次价或昨收价放行）",
        )
    if unpriced:
        reject("③", "市价单未取到实时参考价，风控金额无法计算，拒单（不按 0 或历史价放行）")
    if over_order:
        reject("③", "单笔金额 {} 超出上限 {}".format(_money(amount), _money(max_order)))
    if over_daily:
        reject(
            "③",
            "日累计金额将达 {}，超出上限 {}".format(_money(used_today + amount), _money(max_daily)),
        )

    token = str(order.get("confirm_token") or "").strip()
    token_used = bool(ctx.get("confirm_token_used"))
    if is_auto:
        checks.append(_check("④", True, "自动单不签发人工凭据，改由 ⑤⑥ 双开关与 ⑨ 溯源约束（强制项保持开启）"))
    else:
        confirm_ok = len(token) >= MIN_CONFIRM_TOKEN_LENGTH and not token_used
        if not token:
            detail = "未携带二次确认凭据，拒单（强制开启，不可关闭）"
        elif len(token) < MIN_CONFIRM_TOKEN_LENGTH:
            detail = "二次确认凭据长度不足 {} 位".format(MIN_CONFIRM_TOKEN_LENGTH)
        elif token_used:
            detail = "二次确认凭据已被使用，不能重复提交同一笔委托"
        else:
            detail = "已携带一次性确认凭据并逐项核对（强制开启，不可关闭）"
        checks.append(_check("④", confirm_ok, detail))
        if not confirm_ok:
            reject("④", detail)

    if is_auto:
        watch_flag = ctx.get("watch_auto_execute")
        watch_on = True if watch_flag is None else bool(watch_flag)
        auto_ok = auto_on and watch_on
        if not auto_on:
            auto_detail = "自动执行总开关关闭，本轮只发通知"
        elif not watch_on:
            auto_detail = "该标的未开启自动执行，本轮只发通知"
        else:
            auto_detail = "自动执行总开关与标的开关均已开启"
        checks.append(_check("⑤", auto_ok, auto_detail))
        if not auto_ok:
            reject("⑤", auto_detail)
    else:
        checks.append(_check("⑤", True, "人工单不经自动执行路径，不受本开关约束"))

    checks.append(
        _check(
            "⑥",
            True,
            "两个开关同时开启 → 实盘" if live_path else "任一开关关闭 → 只走模拟撮合",
        )
    )

    qty = 0
    try:
        qty = int(float(order.get("qty") or 0))
    except (TypeError, ValueError):
        qty = 0
    price = _risk_price(order)
    pct_max = _positive(merged.get("position_pct_max"), DEFAULT_STATE["position_pct_max"])
    total_assets = _positive(ctx.get("total_assets"), 0.0)
    if is_auto and total_assets > 0 and price > 0:
        cap_amount = total_assets * pct_max / 100.0
        cap_qty = int(cap_amount / price / LOT_SIZE) * LOT_SIZE
        if qty > cap_qty:
            adjustments.append(
                {
                    "gate": "⑦",
                    "from_qty": qty,
                    "to_qty": cap_qty,
                    "message": "单标的仓位上限 {}%，股数由 {} 截断到 {}".format(pct_max, qty, cap_qty),
                }
            )
            qty = cap_qty
        cap_ok = qty >= LOT_SIZE
        cap_detail = "上限 {}% = {}，折算 {} 股（100 股整数倍向下取整）".format(
            pct_max, _money(cap_amount), max(cap_qty, 0)
        )
        checks.append(_check("⑦", cap_ok, cap_detail))
        if not cap_ok:
            reject("⑦", "按仓位上限折算不足 100 股，无法下单")
    else:
        checks.append(_check("⑦", qty > 0, "人工单按闸门③ 金额上限约束，仓位上限只作用于自动单"))

    daily_limit = _state_int(merged, "daily_order_limit", DEFAULT_STATE["daily_order_limit"])
    auto_used = 0
    try:
        auto_used = int(float(ctx.get("auto_orders_today") or 0))
    except (TypeError, ValueError):
        auto_used = 0
    if is_auto:
        limit_ok = auto_used < daily_limit
        checks.append(
            _check(
                "⑧",
                limit_ok,
                "日上限 {} 笔 / 已用 {} 笔".format(daily_limit, auto_used)
                + ("" if limit_ok else "，已用满，需人工重置后才继续"),
            )
        )
        if not limit_ok:
            reject("⑧", "当日自动下单已达上限 {} 笔，需人工重置".format(daily_limit))
    else:
        checks.append(_check("⑧", True, "人工单不占用自动下单笔数（已用 {} 笔）".format(auto_used)))

    if is_auto:
        traced = bool(order.get("watch_id")) and bool(order.get("event_id"))
        audit_detail = (
            "已记录 watch_id={} / event_id={} 与闸门判定快照".format(order.get("watch_id"), order.get("event_id"))
            if traced
            else "自动单缺少 watch_id / event_id 溯源字段，无法逐笔回溯"
        )
    else:
        traced = bool(str(order.get("symbol") or "").strip()) and bool(order.get("side"))
        audit_detail = (
            "已记录标的、方向、数量、价格与九道闸门判定快照"
            if traced
            else "委托缺少标的或方向，无法审计"
        )
    checks.append(_check("⑨", traced, audit_detail))
    if not traced:
        reject("⑨", audit_detail)

    checks.sort(key=lambda item: [spec["code"] for spec in GATES].index(item.code))
    final_qty = qty if qty > 0 else 0
    return GateDecision(
        allowed=not rejections,
        mode=effective_mode,
        is_sim=effective_mode != "live",
        qty=final_qty,
        amount=_amount({"qty": final_qty, "price": price}),
        checks=tuple(checks),
        rejections=tuple(rejections),
        adjustments=tuple(adjustments),
        # 非有限价的取价读数记 None（与「缺参考价」同一口径）：NaN / Infinity 不是合法 JSON 字面量，
        # 落进闸门快照会让快照整段解析不了；拒单原因里已逐字写明是哪个价格非有限。
        risk_price=priced if math.isfinite(priced) and priced > 0 else None,
    )


def _gate_value(code: str, state: Mapping[str, Any]) -> str:
    if code == "①":
        return "已开启" if state.get("live_enabled") else "关闭"
    if code == "②":
        return "实盘" if state.get("mode") == "live" and state.get("live_enabled") else "模拟盘"
    if code == "③":
        return "单笔 {} / 日累计 {}".format(
            _money(state.get("max_order")), _money(state.get("max_daily"))
        )
    if code == "④":
        return "强制开启，不可关闭"
    if code == "⑤":
        return "已开启" if state.get("auto_execute") else "关闭"
    if code == "⑥":
        both = bool(state.get("live_enabled")) and bool(state.get("auto_execute"))
        return "两个都要开（当前{}）".format("已满足" if both else "未满足，只走模拟盘")
    if code == "⑦":
        return "{}%".format(state.get("position_pct_max"))
    if code == "⑧":
        return "{} 笔".format(state.get("daily_order_limit"))
    return "强制开启，不可关闭"


def describe(state: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
    """供页面「交易安全闸门」弹窗逐条展示：九行固定顺序，强制项带标记。"""
    merged: Dict[str, Any] = dict(DEFAULT_STATE)
    merged.update(dict(state or {}))
    merged.update(FORCED_DEFAULTS)
    return [
        {
            "code": spec["code"],
            "key": spec["key"],
            "name": spec["name"],
            "kind": spec["kind"],
            "force": bool(spec["force"]),
            "rule": spec["rule"],
            "config_key": spec["config_key"],
            "value": _gate_value(str(spec["code"]), merged),
        }
        for spec in GATES
    ]


__all__ = [
    "DEFAULT_STATE",
    "FORCED_DEFAULTS",
    "GATES",
    "GateCheck",
    "GateDecision",
    "LOT_SIZE",
    "MIN_CONFIRM_TOKEN_LENGTH",
    "describe",
    "evaluate",
    "resolve_mode",
    "state_from_config",
]
