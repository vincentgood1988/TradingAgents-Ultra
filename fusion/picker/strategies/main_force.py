"""主力选股：近 5 日涨幅、主力净流入、市盈率与非 ST 四条硬条件，行业按调用方输入可选。"""

from __future__ import annotations

import logging
from contextvars import ContextVar
from itertools import count
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from ..base import (
    MAX_TOP_N,
    SelectionResult,
    SelectionStrategy,
    as_number,
    format_metric,
    industry_text,
    linear_score,
    merge_notes,
    pick_value,
)
from ..sources import FIVE_DAY_REFINE_KEY

logger = logging.getLogger(__name__)

INFLOW_KEYS = ("主力资金净流入", "资金净流入", "净流入", "主力净流入")

#: 问财口径：条件串里显式要求「计算区间涨跌幅」，返回列就叫这个。
CHANGE_KEYS = ("区间涨跌幅", "涨跌幅")

#: 兜底现价表实测列名（2026-10-27 实取）：东财 / 新浪有当日「涨跌幅」，
#: 腾讯那档只有「最新价」「昨收」，三档都**没有**「区间涨跌幅」。
SPOT_CHANGE_KEYS = ("涨跌幅",)
SPOT_PRICE_KEYS = ("最新价", "现价")
SPOT_PREV_CLOSE_KEYS = ("昨收",)
#: 兜底现价表能用来排序的列：配置里的「区间涨跌幅」在现价表里不存在，取数时要换成它。
SPOT_ORDER_FIELD = SPOT_CHANGE_KEYS[0]

#: 折算涨跌幅的可信区间（%）。A 股单日涨跌幅上限是主板 ±10%、创业板 / 科创板 ±20%、北交所 ±30%，
#: 换算结果超出 ±35% 只可能是「昨收是极小非零占位值」这类脏数据：宁可不说，也不在理由里
#: 摆一个几百上千的百分比。
SPOT_CHANGE_LIMIT = 35.0

#: 上下文变量的名字序号：`id(self)` 会被回收复用，序号单调递增才唯一。
_INSTANCE_SEQ = count(1)


def _human_amount(value: float) -> str:
    if abs(value) >= 1e8:
        return f"{value / 1e8:.2f} 亿"
    return f"{value / 1e4:.0f} 万"


def _exact_number(row: Mapping[str, Any], keys: Iterable[str]) -> Optional[float]:
    """按**同名列**取值：现价表的列名是固定的，不做 ``pick_value`` 的前缀匹配。

    前缀匹配会把问财那种带后缀的同名不同义列（``涨跌幅[近5日]`` / ``涨跌幅[20261027]``）
    当成当日读数，口径就串了；现价表没有这类列，精确匹配即可。
    """
    for key in keys:
        if key in row:
            value = as_number(row[key])
            if value is not None:
                return value
    return None


def _spot_change_pct(row: Mapping[str, Any]) -> Optional[float]:
    """兜底现价表的当日涨跌幅：先读同名列「涨跌幅」，缺这一列时由最新价与昨收折算。

    折算用的两个数都是表里真有的列，且必须是正数（非正只可能是占位值）；折算结果还要落在
    :data:`SPOT_CHANGE_LIMIT` 之内。任何一步不满足都返回 ``None``，调用方据此不写涨跌幅
    短语 —— 理由里不出现没读到、或明显不可信的读数。
    """
    direct = _exact_number(row, SPOT_CHANGE_KEYS)
    if direct is not None:
        if abs(direct) > SPOT_CHANGE_LIMIT:
            logger.warning("现价表涨跌幅 %.2f%% 超出可信区间，按无可信读数处理", direct)
            return None
        return direct
    price = _exact_number(row, SPOT_PRICE_KEYS)
    previous = _exact_number(row, SPOT_PREV_CLOSE_KEYS)
    if price is None or price <= 0 or previous is None or previous <= 0:
        # 现价表结构与预期不符时这里会静默无涨跌幅，留一条日志便于排查
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("现价表缺当日涨跌幅与可折算的最低价/昨收列：%s", sorted(row))
        return None
    derived = (price - previous) / previous * 100
    if abs(derived) > SPOT_CHANGE_LIMIT:
        logger.warning("现价表折算涨跌幅 %.2f%% 超出可信区间，按无可信读数处理：%s", derived, price)
        return None
    return derived


class MainForceStrategy(SelectionStrategy):
    """主力资金维度选股：条件串与兜底筛选共用同一份行业参数，理由只写真实生效的条件。"""

    def __init__(self, spec: Any, source: Any = None, fallback: Any = None) -> None:
        # 调用级状态（合并后的 filters、本次结果来自哪个通道）走上下文变量：
        # 同一实例被并发 / 连续调用时互不污染，实例上只留配置本身。
        slot = next(_INSTANCE_SEQ)
        self._call_filters: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
            f"main_force_filters_{slot}", default=None
        )
        self._call_source: ContextVar[Optional[str]] = ContextVar(
            f"main_force_source_{slot}", default=None
        )
        super().__init__(spec, source=source, fallback=fallback)

    def resolve_params(self, params: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """占位符参数：行业段只在调用方给了行业时才出现，空行业不会留下空壳或星号占位。"""
        merged = super().resolve_params(params)
        industry = industry_text(merged.get("industry"))
        merged["industry"] = industry
        merged["industry_clause"] = f"，行业为{industry}" if industry else ""
        return merged

    def industry_of(self, params: Optional[Mapping[str, Any]] = None) -> str:
        return industry_text(self.resolve_params(params).get("industry"))

    def effective_filters(self, params: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """下发给兜底源的条件集：配置里的条件 + 调用方给出的行业（未给则不下发）。

        行业走兜底源认识的 ``industries`` 键，由本地成分股白名单真正执行；这样行业条件
        不会只出现在请求串里而在兜底通道被悄悄跳过。
        """
        filters = dict(self._spec.filters)
        industry = self.industry_of(params)
        if industry:
            filters["industries"] = (industry,)
        return filters

    def requested_filters(self, params: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """本次要执行的条件集：配置条件加上调用级行业。"""
        return self.effective_filters(params)

    def call_filters(self) -> Dict[str, Any]:
        """本次调用生效的筛选条件；不在 ``run`` 里时退回按配置算出的那一份。"""
        scoped = self._call_filters.get()
        return dict(scoped) if scoped is not None else self.effective_filters()

    def call_order_by(self, order_by: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
        """兜底通道取数时改用的排序规则：区间涨跌幅换成现价表真有的同名列。

        不换的话 ``AkshareSource.fetch`` 按「区间涨跌幅」排序时每行都是空值，等于在原始顺序上
        直接截断，之后再排序也补不回被截掉的候选。
        """
        rule = dict(order_by or {})
        for key in ("field", "field2"):
            if str(rule.get(key) or "") in CHANGE_KEYS:
                rule[key] = SPOT_ORDER_FIELD
        return rule or None

    async def run(
        self, top_n: Optional[int] = None, params: Optional[Mapping[str, Any]] = None
    ) -> List[SelectionResult]:
        """跑一次取数：调用级参数只进上下文变量，不写进实例状态。"""
        filters_token = self._call_filters.set(self.effective_filters(params))
        source_token = self._call_source.set(None)
        try:
            return await super().run(top_n=top_n, params=params)
        finally:
            self._call_filters.reset(filters_token)
            self._call_source.reset(source_token)

    def _source_error_text(self, exc: BaseException) -> str:
        """主通道单条条件串失败的文案；主通道保留异常类名与原文。"""
        return f"{type(exc).__name__}: {exc}"

    _reraise_fallback_strategy_error = False

    async def _fetch_fallback(self, limit: int) -> List[Dict[str, Any]]:
        """兜底现价表按满候选集取数，排序键先换成现价表真有的同名列。"""
        return await self._fallback.fetch(
            self.call_filters(),
            MAX_TOP_N,
            order_by=self.call_order_by(getattr(self._spec, "order_by", None)),
        )

    def _fallback_error_text(self, fallback_name: str, exc: BaseException) -> str:
        """兜底通道失败的文案：点名兜底源，保留异常类名与原文。"""
        return f"兜底源 {fallback_name} {type(exc).__name__}: {exc}"

    def build_results(
        self,
        rows: Sequence[Mapping[str, Any]],
        source_name: str = "wencai",
    ) -> List[SelectionResult]:
        """出结果：把本次通道写进上下文变量，出完立刻还原，不留残留状态给调用方。"""
        token = self._call_source.set(str(source_name or ""))
        try:
            return super().build_results(rows, source_name=source_name)
        finally:
            self._call_source.reset(token)

    @property
    def on_fallback(self) -> bool:
        """本次结果是否来自兜底通道：只有兜底通道才按 filters 段真正过滤。

        「本次」指 ``run`` 调用期间：``build_results`` 会先把通道写进上下文变量，``reason`` /
        ``score`` / ``order_value`` 紧随其后读取，``run`` 退出时清空。在 ``run`` 之外直接调
        ``reason(row)`` 时按主通道口径拼（区间涨跌幅），因为那时没有任何通道信息。
        """
        name = str(getattr(self._fallback, "name", "") or "")
        return bool(name) and self._call_source.get() == name

    def change_pct(self, row: Mapping[str, Any]) -> Optional[float]:
        """涨跌幅读数：问财给区间涨跌幅，兜底现价表只给当日涨跌幅。"""
        if self.on_fallback:
            return _spot_change_pct(row)
        return as_number(pick_value(row, CHANGE_KEYS))

    def order_value(self, row: Mapping[str, Any]) -> Optional[float]:
        """排序依据：涨跌幅这一族按通道各读自己的列，与理由里的措辞一致。

        按基类口径只看主排序字段 ``field``（基类 ``order_results`` 也只按它排序）；``field2``
        只影响兜底源取数时的排序键（见 ``call_order_by``）。取值用本类统一读数：兜底通道读现价
        表的同名列或按最新价与昨收折算，主通道读区间涨跌幅，两次都拿不到时不参与排序。
        """
        fieldname = str((self._spec.order_by or {}).get("field") or "")
        if fieldname in CHANGE_KEYS:
            return self.change_pct(row)
        return super().order_value(row)

    def reason(self, row: Mapping[str, Any]) -> str:
        """命中理由只写本次真正执行的条件与这一行的真实读数，不写「本次未做」。"""
        inflow = as_number(pick_value(row, INFLOW_KEYS))
        industry = pick_value(row, ("所属行业",))
        parts: List[str] = []
        if inflow is not None:
            parts.append(f"区间主力净流入 {_human_amount(inflow)}")
        elif self.on_fallback and self._executed("主力净流入"):
            # 条件执行了、只是这一行没有读数。
            parts.append("主力净流入无读数")
        if self.on_fallback:
            if self._executed(FIVE_DAY_REFINE_KEY):
                five_day = as_number(row.get(FIVE_DAY_REFINE_KEY))
                if five_day is not None:
                    parts.append(f"近5日涨幅 {five_day:+.2f}%（已按本地日线精算）")
                else:
                    parts.append("近5日涨幅无读数")
            parts.append(format_metric("当日涨跌幅", self.change_pct(row), "{value:+.2f}%"))
            parts.extend(self._filter_notes())
        else:
            parts.append(format_metric("区间涨跌幅", self.change_pct(row), "{value:+.2f}%"))
        if industry:
            parts.append(f"所属行业 {industry}")
        return merge_notes(*parts, fallback="主力资金条件命中")

    def _executed(self, key: str) -> bool:
        """本次调用是否真的下发了某项精算条件：有数值界限才算，非数值按未配置处理。"""
        return as_number(self.call_filters().get(key)) is not None

    def _filter_notes(self) -> List[str]:
        """把兜底通道实际执行的筛选条件写成短语，避免理由与条件串脱节。

        行业不在这里：现价表没有行业字段，写进理由就成了把「未生效」说成「已过滤」。
        """
        filters = self.call_filters()
        notes: List[str] = []
        max_pe = as_number(filters.get("max_pe"))
        if max_pe is not None:
            notes.append(f"市盈率 < {max_pe:g}")
        if filters.get("exclude_st"):
            notes.append("剔除 ST")
        return notes

    def score(self, row: Mapping[str, Any]) -> float:
        base = linear_score(self.change_pct(row), -8.0, 25.0)
        inflow = as_number(pick_value(row, INFLOW_KEYS))
        if inflow is None or inflow <= 0:
            return round(max(base - 1.5, 0.0), 2)
        return round(min(base + 1.0, 10.0), 2)
