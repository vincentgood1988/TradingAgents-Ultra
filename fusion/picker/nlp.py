"""正则条件串解析：把一句中文条件串拆成结构化条件。

本模块是**内部规则工具**，不是自然语言入口的解析路径：自然语言先走
``fusion.picker.llm_parse`` 的模型解析，模型失败直接整单报错，不退回这里。
``parse()`` 保留给内部其它用途（历史调用与测试），行为保持不变；行业、排除词
与市场范围的规则仍由 ``extract_scope()`` 供模型解析复用。

解析结果同时供前端做条件徽标展示、供问财通道拼语句。规则命中不了的整条
直接报错，不返回部分条件——条件被悄悄丢掉，结果就与用户输入对不上。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Tuple

FACET_LABELS: Dict[str, str] = {
    "fund": "资金面",
    "technical": "技术面",
    "valuation": "估值面",
    "growth": "成长面",
    "exclude": "排除",
    "industry": "行业",
}

UNIT_SCALE = {"亿": 1e8, "万": 1e4, "元": 1.0, None: 1.0}

CLAUSE_SPLIT = re.compile(r"[，,；;。]+")
INDUSTRY_SPLIT = re.compile(r"[与和、/]+")

DEFAULT_MARKET = "沪深A股"

#: 市场范围写法：它是默认股票池，不是可筛条件；认出后跳过，不当作解析失败。
MARKET_SCOPE_CLAUSES = frozenset({"沪深A股", "沪深A", "A股", "沪深两市"})


@dataclass
class Condition:
    facet: str
    field: str
    op: str
    value: float
    unit: str
    raw: str
    extra: Dict[str, Any] = field(default_factory=dict)

    @property
    def facet_label(self) -> str:
        return FACET_LABELS.get(self.facet, self.facet)

    def badge(self) -> str:
        return f"{self.facet_label}：{self.display()}"

    def display(self) -> str:
        symbol = ">" if self.op == "gt" else "<"
        if self.field == "change_pct":
            period = self.extra.get("period", 5)
            return f"{period} 日涨幅 {symbol} {self.value:g}%"
        if self.field == "net_inflow":
            text = _amount_text(self.value)
            return f"主力净流入 {symbol} {text}"
        if self.field in ("pe", "pb"):
            return f"{FIELD_NAMES[self.field]} {symbol} {self.value:g}"
        if self.field in ("dividend", "debt_ratio", "growth", "revenue_growth"):
            return f"{FIELD_NAMES[self.field]} {symbol} {self.value:g}%"
        if self.field == "market_cap":
            return f"总市值 {symbol} {_amount_text(self.value)}"
        if self.field == "turnover":
            return f"成交额 {symbol} {_amount_text(self.value)}"
        return f"{FIELD_NAMES.get(self.field, self.field)} {symbol} {self.value:g}"


FIELD_NAMES = {
    "net_inflow": "主力净流入",
    "change_pct": "涨幅",
    "price": "股价",
    "pe": "市盈率",
    "pb": "市净率",
    "dividend": "股息率",
    "debt_ratio": "资产负债率",
    "growth": "净利润增长率",
    "revenue_growth": "营收增长率",
    "market_cap": "总市值",
    "turnover": "成交额",
}

RULES: Tuple[Tuple[str, str, str, str, re.Pattern], ...] = (
    (
        "net_inflow",
        "fund",
        "gt",
        "money",
        re.compile(r"(?:主力)?(?:资金)?净流入\s*(?:大于|超过|高于|不低于|≥|>)\s*([0-9.]+)\s*(亿|万|元)?"),
    ),
    (
        "change_pct",
        "technical",
        "lt",
        "percent",
        re.compile(r"(\d{1,3})\s*日涨幅\s*(?:小于|低于|不超过|≤|<)\s*([0-9.]+)\s*%?"),
    ),
    (
        "price",
        "valuation",
        "lt",
        "money",
        re.compile(r"(?:股价|价格)\s*(?:低于|小于|不超过|≤|<)\s*([0-9.]+)\s*(亿|万|元)?"),
    ),
    ("pe", "valuation", "lt", "number", re.compile(r"市盈率\s*(?:低于|小于|不超过|≤|<)\s*([0-9.]+)")),
    ("pb", "valuation", "lt", "number", re.compile(r"市净率\s*(?:低于|小于|不超过|≤|<)\s*([0-9.]+)")),
    (
        "dividend",
        "valuation",
        "gt",
        "percent",
        re.compile(r"股息率\s*(?:大于|高于|不低于|≥|>)\s*([0-9.]+)\s*%?"),
    ),
    (
        "debt_ratio",
        "valuation",
        "lt",
        "percent",
        re.compile(r"资产负债率\s*(?:低于|小于|不超过|≤|<)\s*([0-9.]+)\s*%?"),
    ),
    (
        "market_cap",
        "valuation",
        "lt",
        "money",
        re.compile(r"总市值\s*(?:低于|小于|不超过|≤|<)\s*([0-9.]+)\s*(亿|万|元)?"),
    ),
    (
        "growth",
        "growth",
        "gt",
        "percent",
        re.compile(r"净利(?:润)?(?:增长率|增速|增长)\s*(?:大于|高于|不低于|≥|>)\s*([0-9.]+)\s*%?"),
    ),
    (
        "revenue_growth",
        "growth",
        "gt",
        "percent",
        re.compile(r"(?:营业收入|营收|收入)(?:增长率|增速|增长)?\s*(?:大于|高于|不低于|≥|>)\s*([0-9.]+)\s*%?"),
    ),
    (
        "turnover",
        "fund",
        "gt",
        "money",
        re.compile(r"(?:成交额|成交金额)\s*(?:大于|高于|≥|>)\s*([0-9.]+)\s*(亿|万|元)?"),
    ),
)

EXCLUDE_RULES: Tuple[Tuple[re.Pattern, str], ...] = (
    (re.compile(r"非\s*ST|排除\s*ST|剔除\s*ST|不看\s*ST", re.IGNORECASE), "ST"),
    (re.compile(r"退市"), "退市风险"),
    (re.compile(r"非科创板|排除科创板|剔除科创板"), "科创板"),
    (re.compile(r"非北交所|排除北交所|剔除北交所"), "北交所"),
)

INDUSTRY_RULE = re.compile(r"行业\s*(?:为|是|：|:)\s*([^，,；;。]+)")

#: 词尾写法：「半导体行业」「半导体行业的股票」。只认整段 clause，不从句中任意位置截词；
#: 行业名去掉「行业」二字后交给映射表校验层判定是否存在。
INDUSTRY_TAIL_RULE = re.compile(r"^(?P<body>.+?)行业(?:的?(?:股票|个股|板块|公司))?$")


@dataclass
class ParsedQuery:
    raw: str
    conditions: List[Condition] = field(default_factory=list)
    excludes: List[str] = field(default_factory=list)
    industries: List[str] = field(default_factory=list)
    unmatched: List[str] = field(default_factory=list)

    @property
    def strategy_tokens(self) -> List[str]:
        return sorted({item.field for item in self.conditions})

    def badges(self) -> List[str]:
        output = [item.badge() for item in self.conditions]
        if self.excludes:
            output.append(f"排除：{'、'.join(self.excludes)}")
        if self.industries:
            output.append(f"行业：{'、'.join(self.industries)}")
        return output

    def to_dict(self) -> Dict[str, Any]:
        return {
            "raw": self.raw,
            "badges": self.badges(),
            "conditions": [
                {
                    "facet": item.facet,
                    "facet_label": item.facet_label,
                    "field": item.field,
                    "op": item.op,
                    "value": item.value,
                    "unit": item.unit,
                    "raw": item.raw,
                }
                for item in self.conditions
            ],
            "excludes": list(self.excludes),
            "industries": list(self.industries),
            "unmatched": list(self.unmatched),
            "wencai_query": self.to_wencai(),
        }

    def to_wencai(self) -> str:
        """拼成问财可接受的自然语言语句；原文片段优先，缺省补市场范围。"""
        clauses = [item.raw for item in self.conditions]
        clauses.extend(item for item in self.unmatched if item)
        if self.excludes:
            clauses.append("非ST")
        if self.industries:
            clauses.append("行业为" + "、".join(self.industries))
        if not clauses:
            raise ValueError("条件串为空，无法生成选股语句")
        if DEFAULT_MARKET not in clauses:
            clauses.append(DEFAULT_MARKET)
        return "，".join(clauses)


def extract_scope(text: str) -> Tuple[List[str], List[str], List[str]]:
    """拆出（行业、排除项、剩余条件子句）。

    只复用本文件已有的行业 / 排除 / 市场范围规则，供 ``llm_parse`` 在调用模型前
    把非数值条件摘出来；剩余子句原样交给模型。这里不是自然语言兜底：解析失败由
    ``llm_parse`` 整单报错，不会退回 ``parse()``。
    """
    industries: List[str] = []
    excludes: List[str] = []
    clauses: List[str] = []
    raw = str(text or "").strip()
    for clause in [item.strip() for item in CLAUSE_SPLIT.split(raw) if item.strip()]:
        industry = INDUSTRY_RULE.search(clause)
        if industry:
            industries.extend(
                token for token in INDUSTRY_SPLIT.split(industry.group(1)) if token.strip()
            )
            continue
        tail_industries = _industry_tail_names(clause)
        if tail_industries:
            industries.extend(tail_industries)
            continue
        if clause in MARKET_SCOPE_CLAUSES:
            continue
        matched_exclude = False
        for pattern, label in EXCLUDE_RULES:
            if pattern.search(clause):
                excludes.append(label)
                matched_exclude = True
        if matched_exclude:
            continue
        clauses.append(clause)
    return industries, excludes, clauses


def parse(text: str) -> ParsedQuery:
    """把中文条件串解析成结构化结果（内部规则工具，自然语言入口不再调用）。"""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("选股条件不能为空")
    industries, excludes, clauses = extract_scope(raw)
    parsed = ParsedQuery(raw=raw, industries=industries, excludes=excludes)

    for clause in clauses:
        condition = _match_condition(clause)
        if condition is not None:
            parsed.conditions.append(condition)
            continue
        parsed.unmatched.append(clause)

    if not parsed.conditions and not parsed.industries:
        raise ValueError(f"无法从条件串解析出可用条件：{raw}")
    if parsed.unmatched:
        raise ValueError(
            "无法识别以下条件：" + "；".join(parsed.unmatched)
            + "。支持写法示例：股价<10元、净利润增长率≥100%、营收增长≥10%、"
            "总市值≤50亿、成交额>1亿、市盈率低于30、非ST、行业为半导体"
        )
    return parsed


def _industry_tail_names(clause: str) -> List[str]:
    """从「X行业」词尾写法里取出行业名；不是这种整段 clause 就返回空列表。

    多个行业仍按 ``INDUSTRY_SPLIT`` 的与/和/、// 语义拆分；每段再各自去掉「行业」
    及「的股票」一类后缀。这里只负责拆名字，不判断板块是否存在——校验留给
    ``sources.industry_code_whitelist`` 的映射表三分支。
    """
    found = INDUSTRY_TAIL_RULE.match(clause)
    if not found:
        return []
    names: List[str] = []
    for token in INDUSTRY_SPLIT.split(found.group("body")):
        token = token.strip()
        if not token:
            continue
        nested = INDUSTRY_TAIL_RULE.match(token)
        if nested:
            token = nested.group("body").strip()
        if token:
            names.append(token)
    return names


def _match_condition(clause: str) -> Optional[Condition]:
    for field_name, facet, op, kind, pattern in RULES:
        found = pattern.search(clause)
        if not found:
            continue
        extra: Dict[str, Any] = {}
        if field_name == "change_pct":
            extra["period"] = int(found.group(1))
            number = float(found.group(2))
            unit = "%"
        elif kind == "money":
            number = float(found.group(1))
            unit = found.group(2) or "元"
            number *= UNIT_SCALE.get(unit, 1.0)
        else:
            number = float(found.group(1))
            unit = "%" if kind == "percent" else ""
        return Condition(
            facet=facet,
            field=field_name,
            op=op,
            value=number,
            unit=unit,
            raw=clause,
            extra=extra,
        )
    return None


def _amount_text(value: float) -> str:
    if abs(value) >= 1e8:
        return f"{value / 1e8:g} 亿"
    if abs(value) >= 1e4:
        return f"{value / 1e4:g} 万"
    return f"{value:g} 元"
