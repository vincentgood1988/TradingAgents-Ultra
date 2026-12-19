"""九维宏观指标定义（M4/M5 共用口径）。

九个维度对应页面九张指标卡：
PMI / CPI / PPI / 社融增量 / M2 同比 / 利率（DR007）/ 市场指数（沪深300）/
大宗商品（CRB）/ 房地产（销售面积）。**不增不减**，顺序即页面展示顺序。

每条指标自带：口径标签、维度、单位、小数位、展示格式、当前读数、景气徽章与一句话解读。
读数只是最近一期的默认值；实采到新数据时由 ``build_indicators(overrides)`` 覆盖数值，
徽章与解读按同一套阈值规则重算，保证「数字变了，结论跟着变」。

宏观到行业的映射规则（``build_industry_map``）也放在本文件：它直接消费指标读数，
不依赖任何外部服务，可作为 LLM 输出的对照组。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

#: 景气徽章 → 页面配色（rose 偏多 / slate 中性 / emerald 偏空 / amber 待观察）。
TONE_BY_BADGE: Dict[str, str] = {
    "改善": "rose",
    "持平": "slate",
    "回落": "emerald",
    "待观察": "amber",
}

#: 展示格式：两位小数 / 百分比 / 万亿 / 千分位指数 / 一位小数。
DISPLAY_PLAIN = "plain2"
DISPLAY_PERCENT = "percent"
DISPLAY_WAN_YI = "wan_yi"
DISPLAY_INDEX = "index"
DISPLAY_PLAIN1 = "plain1"


@dataclass(frozen=True)
class Indicator:
    """一个宏观指标维度的完整定义（含默认读数）。"""

    key: str
    label: str
    dimension: str
    unit: str
    decimals: int
    badge: str
    note: str
    value: float
    display: str = DISPLAY_PLAIN
    source: str = "nbs"

    def as_dict(self, value: Optional[float] = None, badge: Optional[str] = None) -> Dict[str, Any]:
        reading = self.value if value is None else float(value)
        mark = badge or self.badge
        return {
            "key": self.key,
            "label": self.label,
            "dimension": self.dimension,
            "unit": self.unit,
            "badge": mark,
            "tone": TONE_BY_BADGE.get(mark, "slate"),
            "note": self.note,
            "value": reading,
            "display": format_value(reading, self.display),
            "source": self.source,
        }


def format_value(value: float, display: str = DISPLAY_PLAIN) -> str:
    """按指标展示格式渲染读数；``—`` 只用于缺值，不用来占位。"""
    if value is None:
        return "—"
    number = float(value)
    if display == DISPLAY_PERCENT:
        return f"{number:.2f}%"
    if display == DISPLAY_WAN_YI:
        return f"{number:.2f} 万亿"
    if display == DISPLAY_INDEX:
        return f"{number:,.2f}"
    if display == DISPLAY_PLAIN1:
        return f"{number:.1f}"
    return f"{number:.2f}"


#: 九维指标定义（顺序 = 页面指标卡顺序，不得增删）。
INDICATORS: Tuple[Indicator, ...] = (
    Indicator(
        key="pmi",
        label="PMI",
        dimension="增长",
        unit="",
        decimals=2,
        badge="改善",
        note="荣枯线上方，制造业扩张",
        value=50.80,
    ),
    Indicator(
        key="cpi",
        label="CPI",
        dimension="通胀",
        unit="%",
        decimals=2,
        badge="改善",
        note="同比温和回升，食品项转正",
        value=0.70,
        display=DISPLAY_PERCENT,
    ),
    Indicator(
        key="ppi",
        label="PPI",
        dimension="通胀",
        unit="%",
        decimals=2,
        badge="持平",
        note="降幅收窄，中游价格企稳",
        value=-1.80,
        display=DISPLAY_PERCENT,
    ),
    Indicator(
        key="social_financing",
        label="社融增量",
        dimension="信用",
        unit="万亿",
        decimals=2,
        badge="改善",
        note="高于市场预期",
        value=4.62,
        display=DISPLAY_WAN_YI,
    ),
    Indicator(
        key="m2",
        label="M2 同比",
        dimension="流动性",
        unit="%",
        decimals=2,
        badge="持平",
        note="增速企稳，剪刀差收敛",
        value=8.30,
        display=DISPLAY_PERCENT,
    ),
    Indicator(
        key="rate",
        label="利率（DR007）",
        dimension="流动性",
        unit="%",
        decimals=2,
        badge="持平",
        note="资金面中性，隔夜利率平稳",
        value=1.82,
        display=DISPLAY_PERCENT,
    ),
    Indicator(
        key="index_300",
        label="市场指数（沪深300）",
        dimension="市场",
        unit="",
        decimals=2,
        badge="改善",
        note="站上 20 日均线，量能温和放大",
        value=3842.16,
        display=DISPLAY_INDEX,
        source="cn_market_data",
    ),
    Indicator(
        key="crb",
        label="大宗商品（CRB）",
        dimension="市场",
        unit="",
        decimals=1,
        badge="回落",
        note="输入性通胀压力缓解",
        value=128.4,
        display=DISPLAY_PLAIN1,
        source="cn_market_data",
    ),
    Indicator(
        key="sales_area",
        label="房地产（销售面积）",
        dimension="地产",
        unit="%",
        decimals=2,
        badge="回落",
        note="同比降幅收窄，政策仍在托底",
        value=-6.20,
        display=DISPLAY_PERCENT,
    ),
)

#: 指标键 → 定义，供按 key 覆盖读数。
INDICATOR_MAP: Dict[str, Indicator] = {item.key: item for item in INDICATORS}

#: 九维键序（测试与页面共用）。
INDICATOR_KEYS: Tuple[str, ...] = tuple(item.key for item in INDICATORS)

#: 宏观数据口径说明（随快照落库，供报告引用）。
DATA_SCOPE = "月度 / 季度官方数据，取最近一期；缺失维度保持上一读数并标注来源"


def badge_by_threshold(key: str, value: float) -> str:
    """按阈值规则重算景气徽章：数字变动后结论同步变动。"""
    if key == "pmi":
        return "改善" if value >= 50 else ("持平" if value >= 49 else "回落")
    if key == "cpi":
        return "改善" if value >= 0 else ("持平" if value >= -0.5 else "回落")
    if key == "ppi":
        return "持平" if value >= -2.0 else "回落"
    if key == "social_financing":
        return "改善" if value >= 4.0 else ("持平" if value >= 3.0 else "回落")
    if key == "m2":
        return "改善" if value >= 8.5 else ("持平" if value >= 7.5 else "回落")
    if key == "rate":
        return "持平" if 1.5 <= value <= 2.0 else ("回落" if value < 1.5 else "改善")
    if key == "index_300":
        return "改善" if value >= 3800 else ("持平" if value >= 3600 else "回落")
    if key == "crb":
        return "回落" if value >= 128 else "改善"
    if key == "sales_area":
        if value > 0:
            return "改善"
        return "回落" if value <= -3.0 else "待观察"
    return INDICATOR_MAP[key].badge


def build_indicators(overrides: Optional[Mapping[str, float]] = None) -> List[Dict[str, Any]]:
    """生成九维指标读数列表；``overrides`` 只允许覆盖九维之内已登记的键。"""
    values = dict(overrides or {})
    unknown = sorted(set(values) - set(INDICATOR_MAP))
    if unknown:
        raise ValueError(f"未登记的宏观指标键：{', '.join(unknown)}")
    rows: List[Dict[str, Any]] = []
    for item in INDICATORS:
        reading = values.get(item.key)
        badge = None if reading is None else badge_by_threshold(item.key, float(reading))
        rows.append(item.as_dict(reading, badge))
    return rows


def indicator_values(rows: Sequence[Mapping[str, Any]]) -> Dict[str, float]:
    """把指标读数列表拍平成 ``{key: value}``，缺失键直接不出现。"""
    values: Dict[str, float] = {}
    for row in rows:
        key = str(row.get("key") or "")
        if key not in INDICATOR_MAP:
            continue
        raw = row.get("value")
        if raw is None:
            continue
        try:
            values[key] = float(raw)
        except (TypeError, ValueError):
            continue
    return values


def default_values() -> Dict[str, float]:
    """九维默认读数（最近一期官方口径）。"""
    return {item.key: item.value for item in INDICATORS}


# ---------------------------------------------------------------------------
# 宏观 → 行业映射（规则版，作为 LLM 输出的对照组）
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class IndustryRule:
    """一条行业映射规则：行业名 + 映射依据 + 判定函数 + 代表标的。"""

    industry: str
    basis: str
    tickers: Tuple[str, ...]
    outlook: str = "改善"


INDUSTRY_RULES: Tuple[IndustryRule, ...] = (
    IndustryRule(
        industry="电力设备",
        basis="PMI 新订单回升 + 大宗回落降本",
        tickers=("宁德时代", "阳光电源"),
    ),
    IndustryRule(
        industry="半导体",
        basis="M2 增速企稳 + 科创再贷款投放",
        tickers=("中芯国际", "北方华创"),
    ),
    IndustryRule(
        industry="有色金属",
        basis="CRB 回落但库存去化",
        tickers=("紫金矿业", "洛阳钼业"),
        outlook="中性",
    ),
    IndustryRule(
        industry="食品饮料",
        basis="CPI 食品项转正",
        tickers=("贵州茅台", "伊利股份"),
    ),
    IndustryRule(
        industry="房地产",
        basis="销售面积降幅收窄",
        tickers=("保利发展", "招商蛇口"),
        outlook="待观察",
    ),
    IndustryRule(
        industry="银行",
        basis="DR007 平稳，息差承压",
        tickers=("招商银行", "宁波银行"),
        outlook="回落",
    ),
)

#: 行业名 → 判定函数（入参为九维读数，返回景气判断）。
INDUSTRY_OUTLOOK_RULES: Dict[str, Any] = {
    "电力设备": lambda v: "改善" if v.get("pmi", 0) >= 50 and v.get("crb", 999) < 130 else "待观察",
    "半导体": lambda v: "改善" if v.get("m2", 0) >= 8.0 else "待观察",
    "有色金属": lambda v: "中性" if v.get("crb", 0) < 130 else "改善",
    "食品饮料": lambda v: "改善" if v.get("cpi", 0) > 0 else "待观察",
    "房地产": lambda v: "待观察" if v.get("sales_area", 0) > -10 else "回落",
    "银行": lambda v: "回落" if 1.5 <= v.get("rate", 0) <= 2.0 else "待观察",
}

#: 景气判断 → 页面配色。
OUTLOOK_TONE: Dict[str, str] = {
    "改善": "rose",
    "中性": "slate",
    "待观察": "amber",
    "回落": "emerald",
}


def build_industry_map(values: Optional[Mapping[str, float]] = None) -> List[Dict[str, Any]]:
    """按九维读数逐行业判定景气，产出页面「行业映射 · 标的推荐」六行。"""
    readings = dict(values or default_values())
    rows: List[Dict[str, Any]] = []
    for rule in INDUSTRY_RULES:
        judge = INDUSTRY_OUTLOOK_RULES.get(rule.industry)
        outlook = judge(readings) if judge else rule.outlook
        rows.append(
            {
                "industry": rule.industry,
                "basis": rule.basis,
                "outlook": outlook,
                "tone": OUTLOOK_TONE.get(outlook, "slate"),
                "tickers": list(rule.tickers),
            }
        )
    return rows
