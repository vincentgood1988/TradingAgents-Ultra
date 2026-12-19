"""a-stock-data 宏观通道（二级源：给统计局直连补缺）。

Boss 2026-11-07 定稿的宏观级序是「统计局直连为主 → a-stock-data 补缺 → akshare 兜底」。
这一层只登记**统计局确实没有**的口径，剩下的一律登记成缺口、交给三级源：

- ``social_financing``（社会融资规模增量）：统计局月度数据只有货币供应量，没有社融；
  社融由人民银行按月在「社会融资规模增量统计表」xlsx 里发布。a-stock-data 的宏观口径
  走的也是这张表，本适配器复用 :func:`fusion.macro.official_api.fetch_pbc_social_financing`
  同一份解析（单位亿元 → 万亿元、未发布月份整行丢弃），不写第二份同源代码。

其余四个数据集（``pmi`` / ``cpi_ppi`` / ``gdp`` / ``trade``）在 a-stock-data 里与一级**同源**
（都是统计局国家数据接口）：再写一条同源二级只会把「一级失败」原样重放一遍，读数还多打一次
外网请求。故它们在这里按 ``UNAVAILABLE`` 登记成「无同口径」，直接落到三级 akshare。

三条约束与一、三级一致：默认不发请求（``FUSION_ENABLE_MACRO`` + ``FUSION_MACRO_LIVE``）、
单条序列失败只进 ``errors``、取不到就留空而不是拿别的指标顶替。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Mapping, Sequence

from . import collect, official_api

logger = logging.getLogger(__name__)

#: 数据源名（落库 ``source`` 列与前端标签共用）。
SOURCE = "astock"

#: 二级源在 ``attempts`` 里的 provider 名。
PROVIDER = "astock"

#: 本层真能产出的序列：形状与另两级完全一致（``series_code`` 等十个键）。
SERIES: tuple = (
    {
        "key": "social_financing",
        "name": "社会融资规模增量",
        "dataset": "social_financing_m2",
        "unit": "万亿",
        "transform": "yi_to_wanyi",
        "indicator": "social_financing",
        "source": "pbc",
    },
)

SERIES_MAP: Dict[str, Dict[str, Any]] = {item["key"]: item for item in SERIES}

#: 登记成缺口的序列：与一级同源，不做重复取数。
UNAVAILABLE: tuple = (
    {
        "series": "pmi",
        "name": "制造业 PMI",
        "reason": "a-stock-data 的 PMI 与一级同源（统计局），不做同源二级，交三级 akshare",
    },
    {
        "series": "non_pmi",
        "name": "非制造业商务活动指数",
        "reason": "a-stock-data 的非制造业 PMI 与一级同源（统计局），交三级 akshare",
    },
    {
        "series": "cpi_yoy",
        "name": "CPI 当月同比",
        "reason": "a-stock-data 的 CPI 与一级同源（统计局），交三级 akshare",
    },
    {
        "series": "ppi_yoy",
        "name": "PPI 当月同比",
        "reason": "a-stock-data 的 PPI 与一级同源（统计局），交三级 akshare",
    },
    {
        "series": "gdp_yoy",
        "name": "GDP 当季同比",
        "reason": "a-stock-data 的 GDP 与一级同源（统计局），交三级 akshare",
    },
    {
        "series": "export_yoy",
        "name": "出口金额同比",
        "reason": "a-stock-data 的进出口与一级同源（统计局 / 海关），交三级 akshare",
    },
)


def live_enabled() -> bool:
    """实采开关与一级同一把尺子：``FUSION_ENABLE_MACRO`` 与 ``FUSION_MACRO_LIVE`` 同时为真。"""
    return official_api.live_enabled()


def fetch_series(
    spec: Mapping[str, Any],
    *,
    http: Any = None,
    pbc_reader: Any = None,
) -> List[Dict[str, Any]]:
    """取单条序列：本层只登记了社融一条，它走人民银行那张 xlsx。"""
    key = str(spec.get("key") or "")
    if key == "social_financing":
        return official_api.fetch_pbc_social_financing(spec, http=http, reader=pbc_reader)
    raise KeyError(f"a-stock-data 宏观通道没有登记 {key} 的口径")


def _make_fetch(*, http: Any = None, pbc_reader: Any = None) -> Any:
    """这一级的取数口子：按 ``http`` / ``pbc_reader`` 打人民银行那张社融表。"""
    return lambda spec: fetch_series(spec, http=http, pbc_reader=pbc_reader)


#: 缺口原因的查表入口：`UNAVAILABLE` 里逐条登记的原因文字，回执里读的就是这一份。
UNAVAILABLE_REASONS: Dict[str, str] = {
    str(item["series"]): str(item["reason"]) for item in UNAVAILABLE
}

#: 调用方多要了一条连缺口都没登记的序列时给的原因（不冒充「与一级同源」那类理由）。
NO_CALIBER_REASON = "a-stock-data 无同口径数据"


def _missing_reason(spec: Mapping[str, Any]) -> str:
    """这一条在本级有没有口径：能产出的返回空串，没口径的给**登记过的那句原因**。

    只按「key 在不在 ``SERIES_MAP``」判、再补一句通用话，``UNAVAILABLE`` 里的 ``reason``
    就成了没人读的死数据：逐条登记了「与一级同源，交三级 akshare」，回执里却全是同一句
    「无同口径数据」，运维看不出这级是「同源不做」还是「压根没有这条口径」。
    """
    key = str(spec.get("key") or "")
    if key in SERIES_MAP:
        return ""
    # 调用方按数据集改写原因（``spec["reason"]``）优先，其次读登记表，最后才是通用那句。
    return str(spec.get("reason") or UNAVAILABLE_REASONS.get(key) or NO_CALIBER_REASON)


fetch_all = collect.source_fetch_all(
    SERIES,
    source=SOURCE,
    enabled=live_enabled,
    skip_reason=_missing_reason,
    make_fetch=_make_fetch,
    doc="拉取本层登记的全部序列：逐条容错，取不到只记 ``errors`` / ``missing``。",
)


def dataset_series(dataset: str) -> Sequence[str]:
    """本层为某个数据集能产出的序列键：数据集在没有同口径时拿到的就是空元组。"""
    return tuple(
        key for key, spec in SERIES_MAP.items() if str(spec.get("dataset") or "") == dataset
    )
