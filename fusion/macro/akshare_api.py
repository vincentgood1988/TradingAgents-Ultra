"""宏观序列的 akshare 取数实现（金十等非统计局源）。

统计局 ``easyquery.htm`` 在部分机房出口被对端拒绝返回空表，本模块提供一条
**同口径替代管道**：用 akshare 的 ``macro_china_*`` 系列取同样的宏观指标，
逐行转成 :func:`fusion.macro.nbs_api.parse_payload` 完全一致的行格式，
使 ``snapshot.compose`` / ``indicator_overrides`` 不需要任何改动。

四条硬约束：

1. **只换管道，不动算法**：``AK_SERIES`` 的字段与 ``NBS_SERIES`` 对齐
   （``key`` / ``name`` / ``unit`` / ``transform`` / ``indicator``），算法侧无感知。
2. **取不到就留空**：``fetch`` 为空的序列是「akshare 没有同口径数据」的显式登记，
   这些序列**不产出行**，也绝不拿别的指标顶替（例如价格指数不能冒充销售面积）。
3. **口径随行返回**：``index_minus_100`` 把「指数」换算成百分点，
   ``yi_to_wanyi`` 把「亿元」换算成「万亿元」（九维里社融的口径是万亿元）。
4. **默认不发请求**：与统计局直连共用 ``FUSION_ENABLE_MACRO`` + ``FUSION_MACRO_LIVE``
   两个开关，任一为 false 时 ``fetch_all`` 直接返回 ``live=false`` 的空结果。

备注：金十口径的序列以**发布月**作为期间码（``period_code`` 仅用于排序与展示），
与统计局的自然月期间不是同一个概念；季度数据同理按发布月归档。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from fusion.config import get_config

from . import collect

logger = logging.getLogger(__name__)

#: 数据源名（落库 ``source`` 列与前端标签共用）。
SOURCE = "akshare"

#: 口径变换的三种取值。
TRANSFORM_NONE = "none"
TRANSFORM_INDEX_MINUS_100 = "index_minus_100"
TRANSFORM_YI_TO_WANYI = "yi_to_wanyi"

#: 序列规格：``fetch`` 是 akshare 函数名，``column`` 是取值列，``period_column`` 是期间列。
#: ``fetch`` 为空表示 akshare 没有该指标的同口径数据（见 ``reason``），该序列不产出行。
AK_SERIES: Tuple[Dict[str, Any], ...] = (
    {
        "key": "gdp_yoy",
        "name": "GDP 当季同比",
        "dataset": "gdp",
        "unit": "%",
        "transform": TRANSFORM_NONE,
        "indicator": "",
        "nbs_code": "",
        "fetch": "macro_china_gdp_yearly",
        "column": "今值",
        "period_column": "日期",
        "reason": "",
    },
    {
        "key": "gdp_second_yoy",
        "name": "第二产业增加值同比",
        "dataset": "gdp",
        "unit": "%",
        "transform": TRANSFORM_NONE,
        "indicator": "",
        "nbs_code": "",
        "fetch": "",
        "column": "",
        "period_column": "",
        "reason": "akshare 无同口径序列：分产业增加值只有季度累计同比，与当季同比口径不同",
    },
    {
        "key": "gdp_third_yoy",
        "name": "第三产业增加值同比",
        "dataset": "gdp",
        "unit": "%",
        "transform": TRANSFORM_NONE,
        "indicator": "",
        "nbs_code": "",
        "fetch": "",
        "column": "",
        "period_column": "",
        "reason": "akshare 无同口径序列：分产业增加值只有季度累计同比，与当季同比口径不同",
    },
    {
        "key": "cpi_yoy",
        "name": "CPI 当月同比",
        "dataset": "cpi_ppi",
        "unit": "%",
        "transform": TRANSFORM_NONE,
        "indicator": "cpi",
        "nbs_code": "",
        "fetch": "macro_china_cpi_yearly",
        "column": "今值",
        "period_column": "日期",
        "reason": "",
    },
    {
        "key": "cpi_mom",
        "name": "CPI 环比",
        "dataset": "cpi_ppi",
        "unit": "%",
        "transform": TRANSFORM_NONE,
        "indicator": "",
        "nbs_code": "",
        "fetch": "macro_china_cpi_monthly",
        "column": "今值",
        "period_column": "日期",
        "reason": "",
    },
    {
        "key": "ppi_yoy",
        "name": "PPI 当月同比",
        "dataset": "cpi_ppi",
        "unit": "%",
        "transform": TRANSFORM_NONE,
        "indicator": "ppi",
        "nbs_code": "",
        "fetch": "macro_china_ppi_yearly",
        "column": "今值",
        "period_column": "日期",
        "reason": "",
    },
    {
        "key": "ppi_mom",
        "name": "PPI 环比",
        "dataset": "cpi_ppi",
        "unit": "%",
        "transform": TRANSFORM_NONE,
        "indicator": "",
        "nbs_code": "",
        "fetch": "",
        "column": "",
        "period_column": "",
        "reason": "akshare 无 PPI 环比序列（只有同比 / 当月指数），不拿同比顶替",
    },
    {
        "key": "pmi",
        "name": "制造业 PMI",
        "dataset": "pmi",
        "unit": "",
        "transform": TRANSFORM_NONE,
        "indicator": "pmi",
        "nbs_code": "",
        "fetch": "macro_china_pmi_yearly",
        "column": "今值",
        "period_column": "日期",
        "reason": "",
    },
    {
        "key": "non_pmi",
        "name": "非制造业商务活动指数",
        "dataset": "pmi",
        "unit": "",
        "transform": TRANSFORM_NONE,
        "indicator": "",
        "nbs_code": "",
        "fetch": "macro_china_non_man_pmi",
        "column": "今值",
        "period_column": "日期",
        "reason": "",
    },
    {
        "key": "m2_yoy",
        "name": "M2 余额同比",
        "dataset": "social_financing_m2",
        "unit": "%",
        "transform": TRANSFORM_NONE,
        "indicator": "m2",
        "nbs_code": "",
        "fetch": "macro_china_m2_yearly",
        "column": "今值",
        "period_column": "日期",
        "reason": "",
    },
    {
        "key": "social_financing",
        "name": "社会融资规模增量",
        "dataset": "social_financing_m2",
        "unit": "万亿",
        "transform": TRANSFORM_YI_TO_WANYI,
        "indicator": "social_financing",
        "nbs_code": "",
        "fetch": "macro_china_shrzgm",
        "column": "社会融资规模增量",
        "period_column": "月份",
        "reason": "",
    },
    {
        "key": "sales_area_yoy",
        "name": "商品房销售面积同比",
        "dataset": "social_financing_m2",
        "unit": "%",
        "transform": TRANSFORM_NONE,
        "indicator": "sales_area",
        "nbs_code": "",
        "fetch": "",
        "column": "",
        "period_column": "",
        "reason": "akshare 只有房价指数（价格口径），没有销售面积口径，不拿价格指数冒充面积",
    },
    {
        "key": "export_yoy",
        "name": "出口金额同比",
        "dataset": "trade",
        "unit": "%",
        "transform": TRANSFORM_NONE,
        "indicator": "",
        "nbs_code": "",
        "fetch": "macro_china_exports_yoy",
        "column": "今值",
        "period_column": "日期",
        "reason": "",
    },
)

#: 序列键 → 规格。
SERIES_MAP: Dict[str, Dict[str, Any]] = {item["key"]: item for item in AK_SERIES}

#: 已知缺口：akshare 没有同口径数据的序列（显式登记，不产出行）。
UNAVAILABLE: Tuple[Dict[str, Any], ...] = tuple(
    {"series": item["key"], "name": item["name"], "reason": item["reason"]}
    for item in AK_SERIES
    if not item["fetch"]
)


# ---------------------------------------------------------------------------
# 开关
# ---------------------------------------------------------------------------

def live_enabled() -> bool:
    """实采开关：``FUSION_ENABLE_MACRO`` 与 ``FUSION_MACRO_LIVE`` 同时为 true 才联网。"""
    config = get_config()
    return config.enabled("macro") and config.get_bool("FUSION_MACRO_LIVE", False)


# ---------------------------------------------------------------------------
# 口径变换与行构造
# ---------------------------------------------------------------------------

def transform_value(value: Optional[float], transform: str = TRANSFORM_NONE) -> Optional[float]:
    """口径变换：指数→百分点（``-100``），亿元→万亿元（``/10000``）。"""
    if value is None:
        return None
    number = float(value)
    if transform == TRANSFORM_INDEX_MINUS_100:
        return round(number - 100.0, 2)
    if transform == TRANSFORM_YI_TO_WANYI:
        return round(number / 10000.0, 4)
    return number


#: 年月列的三种写法：``M/YYYY``（金十）、``YYYY/M`` 或 ``YYYY-M``、``YYYYMM``。
_MONTH_YEAR = re.compile(r"^(\d{1,2})/(\d{4})$")
_YEAR_MONTH = re.compile(r"^(\d{4})([-/])(\d{1,2})$")
_COMPACT_MONTH = re.compile(r"^(\d{4})(\d{2})$")

#: 日期列：``YYYY-MM-DD`` / ``YYYY/M/D``，后面可以带时间（``2015-01-15 10:00:00``）。
_DATE_LIKE = re.compile(r"^(\d{4})([-/])(\d{1,2})(?:[-/]\d{1,2})?(?:[ T].*)?$")


def _month_code(year: Any, month: Any) -> str:
    """年 + 月 → ``YYYYMM``；月份不在 1~12 之间时返回空串（不造一个不存在的期间）。"""
    try:
        number = int(month)
        value = int(year)
    except (TypeError, ValueError):
        return ""
    if not 1 <= number <= 12:
        return ""
    return f"{value:04d}{number:02d}"


def period_code_of(raw: Any) -> str:
    """期间列 → ``YYYYMM`` 期间码；解析不出返回空串。

    **按单元格的写法认，不按规格里的声明认。** 真实响应里这几种写法都出现过：

    - ``M/YYYY``（金十的年月列）→ ``202609``；
    - 日期与时间戳（``2015-01-15 10:00:00`` / ``2026/9/1`` / ``2026-09-30`` / ``2026-09``）→ 取年月；
    - 紧凑月（``202601`` / ``202604``）→ 年月。

    三种写法互不排斥，因为列声明会漂移：把年月列写成日期列这类偏差在真实规格里出现过，
    声明一旦参与分支，一次漂移就把整批行判成解析失败，缺口还会被记成「源没有数据」。

    旧实现把整串非数字字符抹掉再取前六位：``9/2026`` 抹成 ``92026``（只有五位，整行丢弃）、
    ``2026/9/1`` 抹成 ``202691``（期码错位，排序与「2026年91月」这样的期间标签一起被污染）。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    # ``M/YYYY`` 与任何日期写法都不可能互相误判（一个以月打头、一个以四位年打头），先认它。
    match = _MONTH_YEAR.match(text)
    if match:
        return _month_code(match.group(2), match.group(1))
    match = _DATE_LIKE.match(text) or _YEAR_MONTH.match(text)
    if match:  # 两个写法的分组一致：1=年、2=分隔符、3=月
        return _month_code(match.group(1), match.group(3))
    match = _COMPACT_MONTH.match(text)
    if match:  # ``202601``：1=年、2=月
        return _month_code(match.group(1), match.group(2))
    return ""


def period_label(code: str) -> str:
    """期间码 → 可读期间：``202609`` → ``2026年9月``。"""
    text = str(code or "").strip()
    if len(text) == 6 and text.isdigit():
        return f"{text[:4]}年{int(text[4:])}月"
    return text


def _records(frame: Any) -> List[Mapping[str, Any]]:
    """把 DataFrame / 行字典列表统一成行字典列表（测试里可以完全不装 pandas）。"""
    if frame is None:
        return []
    to_dict = getattr(frame, "to_dict", None)
    if callable(to_dict):
        try:
            return list(to_dict("records"))
        except TypeError:
            pass
    return [item for item in frame if isinstance(item, Mapping)]


def parse_frame(frame: Any, spec: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """把 akshare 的 DataFrame 转成与 ``parse_payload`` 逐字段一致的行。"""
    column = str(spec.get("column") or "")
    period_column = str(spec.get("period_column") or "")
    transform = str(spec.get("transform") or TRANSFORM_NONE)
    rows: List[Dict[str, Any]] = []
    #: 期码解析不出、被丢掉的行：**按帧汇总成一条日志**，不逐行打。
    #: 一整帧的期间列都是陌生写法时（正是这条日志要描述的情形），逐行打等于把这个数据集
    #: 的每一次取数都变成几百条 WARNING，日志被灌满、排查线索反而更难找。
    dropped: List[Any] = []
    for record in _records(frame):
        value = collect.finite_number(record.get(column))
        if value is None:  # 金十数据末尾常有未发布的空行，直接丢
            continue
        code = period_code_of(record.get(period_column))
        if not code:
            dropped.append(record.get(period_column))
            continue
        rows.append(
            collect.make_row(
                spec,
                nbs_code=str(spec.get("nbs_code") or ""),
                period_code=code,
                period=period_label(code),
                value=transform_value(value, transform),
                transform=transform,
            )
        )
    if dropped:
        # 丢行要留痕，但一帧一条：条数 + 前三个原值，够定位是什么写法对不上。
        logger.warning(
            "akshare %s 的期间列「%s」有 %d 行解析不出，已丢弃；样例：%s",
            str(spec.get("key") or ""),
            period_column,
            len(dropped),
            "、".join(repr(item) for item in dropped[:3]),
        )
    rows.sort(key=lambda item: item["period_code"])
    return rows


# ---------------------------------------------------------------------------
# 取数
# ---------------------------------------------------------------------------

def call_akshare(name: str) -> Any:
    """按函数名调 akshare（函数在调用时才导入，导入本模块不加载 pandas 与网络）。"""
    import akshare  # 局部导入：只有真正取数时才付出这个代价

    return getattr(akshare, name)()


def fetch_series(
    spec: Mapping[str, Any],
    *,
    fetcher: Any = None,
) -> List[Dict[str, Any]]:
    """取单条序列；``fetch`` 为空的规格直接返回空表（不产出行）。"""
    name = str(spec.get("fetch") or "")
    if not name:
        return []
    frame = (fetcher or call_akshare)(name)
    return parse_frame(frame, spec)


def _make_fetch(*, fetcher: Any = None) -> Any:
    """这一级的取数口子：按注入的 akshare 函数解析器逐条取数（不注入就打真实 akshare）。"""
    return lambda spec: fetch_series(spec, fetcher=fetcher)


#: 这一条在 akshare 有没有口径：没有取数函数名即「没有」。
_has_caliber = collect.missing_caliber(
    "akshare 无同口径数据", lambda spec: bool(str(spec.get("fetch") or ""))
)

fetch_all = collect.source_fetch_all(
    AK_SERIES,
    source=SOURCE,
    enabled=live_enabled,
    skip_reason=_has_caliber,
    make_fetch=_make_fetch,
    doc="拉取全部序列：逐条容错，失败只记 ``errors``，缺口只记 ``missing``。",
)

