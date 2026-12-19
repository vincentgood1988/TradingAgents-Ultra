"""美林投资时钟四象限判定（M4 宏观周期的短周期环节）。

四象限按「增长方向 × 通胀方向」切分，资产偏好与阶段结论如下：

    复苏：增长↑ 通胀↓ → 股票、可选消费占优
    过热：增长↑ 通胀↑ → 大宗商品、周期占优
    滞胀：增长↓ 通胀↑ → 现金、红利防御
    衰退：增长↓ 通胀↓ → 债券、黄金占优

判定是**确定性规则**，公式写在 ``growth_score`` / ``inflation_score`` 里：
九维读数 → 两个 [0, 1] 分数 → 四象限。同一份读数永远得到同一象限，
不依赖模型、不随机、不写库；0.5 是分界线，边界值按「上行 / 高位」处理并写进 ``reason``。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence

#: 四象限展示顺序（页面 cycle-track 的四块，不随判定变化）。
PHASE_ORDER: Sequence[str] = ("复苏", "过热", "滞胀", "衰退")

#: 每个象限的资产偏好、阶段结论与建议仓位。
PHASES: Dict[str, Dict[str, str]] = {
    "复苏": {
        "growth": "上行",
        "inflation": "温和",
        "sectors": "可选消费 / 电力设备 / 半导体",
        "asset": "股票、可选消费占优",
        "stocks": "股票偏多",
        "bonds": "债券中性",
        "commodities": "大宗商品谨慎",
        "position": "60%～70%",
    },
    "过热": {
        "growth": "上行",
        "inflation": "上行",
        "sectors": "有色 / 煤炭 / 化工",
        "asset": "大宗商品、周期占优",
        "stocks": "股票中性",
        "bonds": "债券偏空",
        "commodities": "大宗商品偏多",
        "position": "50%～60%",
    },
    "滞胀": {
        "growth": "下行",
        "inflation": "高位",
        "sectors": "公用事业 / 高股息 / 农业",
        "asset": "现金、红利防御",
        "stocks": "股票偏空",
        "bonds": "债券中性",
        "commodities": "大宗商品谨慎",
        "position": "30%～40%",
    },
    "衰退": {
        "growth": "下行",
        "inflation": "回落",
        "sectors": "银行 / 黄金 / 债券",
        "asset": "债券、黄金占优",
        "stocks": "股票谨慎",
        "bonds": "债券偏多",
        "commodities": "黄金占优",
        "position": "40%～50%",
    },
}

#: 分界线：增长与通胀分数都以 0.5 为界。
MIDLINE = 0.5

#: 政策取向叠加（M4 的第三维）：货币 / 财政 / 基调随象限与信用读数调整。
POLICY_BY_PHASE: Dict[str, Dict[str, str]] = {
    "复苏": {"monetary": "稳健略宽", "fiscal": "积极加力", "tone": "稳增长优先，兼顾汇率"},
    "过热": {"monetary": "稳健偏紧", "fiscal": "结构性发力", "tone": "防风险优先，压地产杠杆"},
    "滞胀": {"monetary": "稳健从紧", "fiscal": "保民生为主", "tone": "控通胀优先，补贴中下游"},
    "衰退": {"monetary": "宽松", "fiscal": "逆周期扩张", "tone": "稳就业优先，扩内需"},
}


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def growth_score(values: Mapping[str, float]) -> float:
    """增长分数：PMI 偏离荣枯线的幅度 + M2 与社融的方向修正，落在 [0, 1]。

    ``0.5 + (PMI - 50) × 0.12 ± 0.05（M2 ≥ 8%）± 0.05（社融 ≥ 4 万亿）``。
    """
    pmi = float(values.get("pmi", 50.0))
    m2 = float(values.get("m2", 8.0))
    credit = float(values.get("social_financing", 4.0))
    score = MIDLINE + (pmi - 50.0) * 0.12
    score += 0.05 if m2 >= 8.0 else -0.05
    score += 0.05 if credit >= 4.0 else -0.05
    return round(_clamp(score), 4)


def inflation_score(values: Mapping[str, float]) -> float:
    """通胀分数：CPI / PPI 同比 + CRB 相对 130 的偏离，落在 [0, 1]。

    ``0.5 + CPI × 0.08 + PPI × 0.04 + (CRB - 130) × 0.002``。
    """
    cpi = float(values.get("cpi", 0.0))
    ppi = float(values.get("ppi", 0.0))
    crb = float(values.get("crb", 130.0))
    score = MIDLINE + cpi * 0.08 + ppi * 0.04 + (crb - 130.0) * 0.002
    return round(_clamp(score), 4)


def classify(growth: float, inflation: float) -> str:
    """两分数 → 四象限；边界（= 0.5）按「上行 / 高位」一侧处理。"""
    rising_growth = float(growth) >= MIDLINE
    rising_inflation = float(inflation) >= MIDLINE
    if rising_growth and not rising_inflation:
        return "复苏"
    if rising_growth and rising_inflation:
        return "过热"
    if not rising_growth and rising_inflation:
        return "滞胀"
    return "衰退"


def _growth_label(score: float) -> str:
    if score >= 0.55:
        return "上行"
    if score <= 0.45:
        return "下行"
    return "走平"


def _inflation_label(score: float) -> str:
    if score >= 0.60:
        return "高位"
    if score >= MIDLINE:
        return "上行"
    if score >= 0.40:
        return "温和"
    return "回落"


def phase_steps(quadrant: str) -> List[Dict[str, Any]]:
    """页面 cycle-track 的四块：阶段名、资产偏好、是否当前阶段。"""
    return [
        {
            "phase": phase,
            "asset": PHASES[phase]["asset"],
            "active": phase == quadrant,
        }
        for phase in PHASE_ORDER
    ]


def conclusions(quadrant: str) -> List[Dict[str, str]]:
    """阶段结论四胶囊：股票 / 债券 / 大宗 / 仓位。"""
    phase = PHASES[quadrant]
    return [
        {"key": "stock", "label": phase["stocks"], "tone": "rose"},
        {"key": "bond", "label": phase["bonds"], "tone": "slate"},
        {"key": "commodity", "label": phase["commodities"], "tone": "emerald"},
        {"key": "position", "label": f"建议仓位 {phase['position']}", "tone": "amber"},
    ]


def policy_stance(
    values: Optional[Mapping[str, float]] = None,
    quadrant: Optional[str] = None,
) -> Dict[str, str]:
    """政策取向：以象限为底盘，信用读数走弱时把财政一档抬高。"""
    readings = dict(values or {})
    phase = quadrant or classify(growth_score(readings), inflation_score(readings))
    stance = dict(POLICY_BY_PHASE.get(phase, POLICY_BY_PHASE["复苏"]))
    credit = float(readings.get("social_financing", 4.0))
    if credit < 3.0 and stance["fiscal"] == "积极加力":
        stance["fiscal"] = "加力提效"
    return stance


def evaluate(values: Optional[Mapping[str, float]] = None) -> Dict[str, Any]:
    """九维读数 → 象限判定结果（页面「周期阶段指针」卡的整体载荷）。"""
    readings = dict(values or {})
    growth = growth_score(readings)
    inflation = inflation_score(readings)
    quadrant = classify(growth, inflation)
    phase = PHASES[quadrant]
    growth_label = _growth_label(growth)
    inflation_label = _inflation_label(inflation)
    return {
        "quadrant": quadrant,
        "subtitle": f"增长{growth_label} + 通胀{inflation_label}",
        "growth": growth_label,
        "inflation": inflation_label,
        "asset": phase["asset"],
        "sectors": phase["sectors"],
        "position": phase["position"],
        "phases": phase_steps(quadrant),
        "conclusion": conclusions(quadrant),
        "signals": {
            "growth_score": growth,
            "inflation_score": inflation,
            "reason": (
                f"PMI {readings.get('pmi', 50.0):.2f} 与 M2 {readings.get('m2', 8.0):.2f}% 定增长"
                f"（{growth:.2f}），CPI {readings.get('cpi', 0.0):.2f}% 与 CRB"
                f" {readings.get('crb', 130.0):.1f} 定通胀（{inflation:.2f}），"
                f"分界 0.50 → {quadrant}"
            ),
        },
    }
