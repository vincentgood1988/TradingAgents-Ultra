"""席位识别与营业部画像。

三件事：把营业部名称归一成「席位类型 + 游资别名」，算出营业部维度的画像
（上榜次数 / 买卖净额 / 涉及标的），再给页面头部四张卡做当日汇总。

本模块是纯计算，不读库、不发请求，便于单测锁定口径。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

INSTITUTION = "机构专用"
YOUZI = "游资"
QUANT = "量化"
CONNECT = "沪深股通"
NORMAL = "普通营业部"

SEAT_TYPES: Tuple[str, ...] = (INSTITUTION, YOUZI, QUANT, CONNECT, NORMAL)


@dataclass(frozen=True)
class SeatInfo:
    """单条席位的识别结果。"""

    name: str
    seat_type: str
    branch: Optional[str] = None
    alias: Optional[str] = None
    confidence: float = 0.5

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "seat_type": self.seat_type,
            "branch": self.branch,
            "alias": self.alias,
            "confidence": round(self.confidence, 2),
        }


#: 知名游资席位库：别名 → 名称关键字。人工整理，可随行情变化维护；
#: 未命中关键字的席位落 ``普通营业部``，不猜、不编。
#:
#: 关键字只写「营业部名 + 证券营业部」，不写券商主体：券商更名、合并后主体名会变，
#: 营业部名相对稳定。城市名与街道名都保留，避免同名街道跨城误伤（人民中路在绍兴、
#: 昆明、盐城都有营业部）；同一条目按实际出现的写法并列登记，含区名的写法一并列出。
#: 「上海分公司」一类名称无法唯一定位席位，只在券商主体仍准确时按全名登记。
KNOWN_YOUZI: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("章盟主", ("上海溧阳路证券营业部", "虹口区溧阳路证券营业部", "华鑫证券有限责任公司上海分公司")),
    ("宁波桑田路", ("宁波桑田路证券营业部",)),
    ("深圳荣超商务中心", ("深圳益田路荣超商务中心证券营业部",)),
    ("杭州上塘路", ("杭州上塘路证券营业部",)),
    ("上海江苏路", ("上海江苏路证券营业部", "长宁区江苏路证券营业部")),
    ("上海武定路", ("上海武定路证券营业部",)),
    ("佛山季华六路", ("佛山季华六路证券营业部",)),
    ("成都槐树街", ("成都槐树街证券营业部",)),
    ("北京东直门南大街", ("北京东直门南大街证券营业部",)),
    ("绍兴人民中路", ("绍兴人民中路证券营业部",)),
    ("上海新闸路", ("上海新闸路证券营业部", "静安区新闸路证券营业部")),
)

#: 量化 / 散户聚合席位：拉萨系营业部与部分互联网开户集中地。
QUANT_KEYWORDS: Tuple[str, ...] = (
    "东方财富证券股份有限公司拉萨东环路",
    "东方财富证券股份有限公司拉萨团结路",
    "东方财富证券股份有限公司拉萨北京中路",
    "东方财富证券股份有限公司拉萨纳金路",
    "东方财富证券股份有限公司拉萨江苏东路",
    "中国银河证券股份有限公司北京中关村大街证券营业部",
)

INSTITUTION_KEYWORDS: Tuple[str, ...] = ("机构专用",)

CONNECT_KEYWORDS: Tuple[str, ...] = ("沪股通专用", "深股通专用", "港股通专用")

#: 席位类型 → 资金质量权重（游资最主动，量化最杂）。
CAPITAL_WEIGHTS: Dict[str, float] = {
    YOUZI: 1.0,
    INSTITUTION: 0.8,
    CONNECT: 0.6,
    NORMAL: 0.4,
    QUANT: 0.25,
}


def normalize_seat(name: Any) -> str:
    """去掉空白与标点噪音，便于关键字匹配。"""
    text = str(name or "").strip()
    return "".join(ch for ch in text if not ch.isspace())


def _branch_of(name: str) -> Optional[str]:
    for marker in ("证券股份有限公司", "证券有限责任公司", "证券有限公司"):
        if marker in name:
            tail = name.split(marker, 1)[1]
            return tail.replace("证券营业部", "").strip() or None
    return None


def classify_seat(name: Any) -> SeatInfo:
    """识别单个席位的类型与别名；识别不出类型时给 ``普通营业部``。"""
    text = str(name or "").strip()
    if not text:
        return SeatInfo(name="", seat_type=NORMAL, branch=None, alias=None, confidence=0.0)
    normalized = normalize_seat(text)
    for alias, keywords in KNOWN_YOUZI:
        for keyword in keywords:
            if normalize_seat(keyword) and normalize_seat(keyword) in normalized:
                return SeatInfo(
                    name=text,
                    seat_type=YOUZI,
                    branch=_branch_of(text),
                    alias=alias,
                    confidence=0.95,
                )
    if any(keyword in normalized for keyword in INSTITUTION_KEYWORDS):
        return SeatInfo(name=text, seat_type=INSTITUTION, branch=None, alias=None, confidence=1.0)
    if any(keyword in normalized for keyword in CONNECT_KEYWORDS):
        return SeatInfo(name=text, seat_type=CONNECT, branch=None, alias=None, confidence=1.0)
    if any(normalize_seat(keyword) in normalized for keyword in QUANT_KEYWORDS):
        return SeatInfo(name=text, seat_type=QUANT, branch=_branch_of(text), alias=None, confidence=0.8)
    return SeatInfo(
        name=text, seat_type=NORMAL, branch=_branch_of(text), alias=None, confidence=0.5
    )


def seat_type_of(name: Any) -> str:
    return classify_seat(name).seat_type


def is_youzi(name: Any) -> bool:
    return classify_seat(name).seat_type == YOUZI


def youzi_alias(name: Any) -> Optional[str]:
    return classify_seat(name).alias


def capital_weight(name: Any) -> float:
    return CAPITAL_WEIGHTS.get(seat_type_of(name), CAPITAL_WEIGHTS[NORMAL])


def group_by_symbol(records: Iterable[Mapping[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """把席位明细按标的聚合。"""
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in records:
        symbol = str(row.get("symbol") or "").strip()
        if not symbol:
            continue
        grouped.setdefault(symbol, []).append(dict(row))
    return grouped


def _amount(row: Mapping[str, Any], key: str) -> float:
    try:
        return float(row.get(key) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def profile(records: Iterable[Mapping[str, Any]], top_n: int = 20) -> List[Dict[str, Any]]:
    """营业部画像：上榜次数、涉及标的、买卖净额与席位类型。"""
    buckets: Dict[str, Dict[str, Any]] = {}
    for row in records:
        seat = str(row.get("seat") or "").strip()
        if not seat:
            continue
        info = classify_seat(seat)
        bucket = buckets.setdefault(
            seat,
            {
                "seat": seat,
                "seat_type": info.seat_type,
                "alias": info.alias,
                "branch": info.branch,
                "appearances": 0,
                "buy_amt": 0.0,
                "sell_amt": 0.0,
                "net_amt": 0.0,
                "symbols": set(),
                "trade_dates": set(),
            },
        )
        bucket["appearances"] += 1
        bucket["buy_amt"] += _amount(row, "buy_amt")
        bucket["sell_amt"] += _amount(row, "sell_amt")
        bucket["net_amt"] += _amount(row, "net_amt")
        bucket["symbols"].add(str(row.get("symbol") or ""))
        bucket["trade_dates"].add(str(row.get("trade_date") or ""))
    items: List[Dict[str, Any]] = []
    for bucket in buckets.values():
        items.append(
            {
                "seat": bucket["seat"],
                "seat_type": bucket["seat_type"],
                "alias": bucket["alias"],
                "branch": bucket["branch"],
                "appearances": bucket["appearances"],
                "symbol_count": len(bucket["symbols"]),
                "day_count": len(bucket["trade_dates"]),
                "buy_amt": round(bucket["buy_amt"], 2),
                "sell_amt": round(bucket["sell_amt"], 2),
                "net_amt": round(bucket["net_amt"], 2),
            }
        )
    items.sort(key=lambda item: (-item["net_amt"], -item["appearances"]))
    return items[: max(1, int(top_n))]


def breakdown(records: Iterable[Mapping[str, Any]]) -> Dict[str, Dict[str, float]]:
    """按席位类型汇总买、卖、净额（同一笔行只算一次）。"""
    summary: Dict[str, Dict[str, float]] = {
        seat_type: {"buy_amt": 0.0, "sell_amt": 0.0, "net_amt": 0.0, "rows": 0}
        for seat_type in SEAT_TYPES
    }
    for row in records:
        seat = str(row.get("seat") or "").strip()
        if not seat:
            continue
        info = classify_seat(seat)
        bucket = summary[info.seat_type]
        bucket["buy_amt"] += _amount(row, "buy_amt")
        bucket["sell_amt"] += _amount(row, "sell_amt")
        bucket["net_amt"] += _amount(row, "net_amt")
        bucket["rows"] += 1
    return {
        seat_type: {
            "buy_amt": round(value["buy_amt"], 2),
            "sell_amt": round(value["sell_amt"], 2),
            "net_amt": round(value["net_amt"], 2),
            "rows": int(value["rows"]),
        }
        for seat_type, value in summary.items()
    }


def symbol_frequency(
    records: Iterable[Mapping[str, Any]], history: Optional[Mapping[str, int]] = None
) -> Dict[str, int]:
    """上榜频率：当日次数 + 传入的历史次数（按标的累加）。"""
    counts: Dict[str, int] = {}
    for row in records:
        symbol = str(row.get("symbol") or "").strip()
        if not symbol:
            continue
        counts[symbol] = counts.get(symbol, 0) + 1
    merged = dict(history or {})
    for symbol, value in counts.items():
        merged[symbol] = int(merged.get(symbol, 0)) + int(value)
    return merged


def summarize(
    records: Iterable[Mapping[str, Any]], stocks: Sequence[Mapping[str, Any]] = ()
) -> Dict[str, Any]:
    """页面头部四张卡的口径：上榜家数、机构净买入、游资净买入、净卖出首位。"""
    rows = list(records)
    symbols = {str(row.get("symbol") or "") for row in rows if row.get("symbol")}
    if not symbols:
        symbols = {str(item.get("symbol") or "") for item in stocks if item.get("symbol")}
    stats = breakdown(rows)
    net_sell = 0.0
    if stocks:
        net_sell = min([_amount(item, "net_amt") for item in stocks] or [0.0])
    elif rows:
        per_symbol: Dict[str, float] = {}
        for row in rows:
            symbol = str(row.get("symbol") or "")
            per_symbol[symbol] = per_symbol.get(symbol, 0.0) + _amount(row, "net_amt")
        net_sell = min(per_symbol.values() or [0.0])
    return {
        "listed_stocks": len(symbols),
        "institution_net": stats[INSTITUTION]["net_amt"],
        "youzi_net": stats[YOUZI]["net_amt"],
        "worst_net": round(net_sell, 2),
        "by_type": stats,
    }


def seat_rows_for_symbol(records: Iterable[Mapping[str, Any]], symbol: str) -> List[Dict[str, Any]]:
    """某标的的席位明细，按净额降序；带识别结果，供前端直接渲染。"""
    code = str(symbol or "").strip()
    rows: List[Dict[str, Any]] = []
    for row in records:
        if str(row.get("symbol") or "").strip() != code:
            continue
        info = classify_seat(row.get("seat"))
        payload = dict(row)
        payload.update(
            {
                "seat_type": info.seat_type,
                "alias": info.alias,
                "branch": info.branch,
            }
        )
        rows.append(payload)
    rows.sort(key=lambda item: -_amount(item, "net_amt"))
    return rows
