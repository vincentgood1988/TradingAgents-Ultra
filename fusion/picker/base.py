"""选股策略的统一结果结构与执行骨架。

五套策略只负责自己的条件串、命中原因与评分；取数、降级、排序、截断与列裁剪
由本文件统一承担，避免同一段取数逻辑在五个文件里各写一遍。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from abc import ABC, abstractmethod
from contextvars import ContextVar
from dataclasses import dataclass, field
from itertools import count
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from fusion.adapters.errors import error_text

logger = logging.getLogger(__name__)

DEFAULT_TOP_N = 10
MAX_TOP_N = 100
MAX_EXTRA_COLUMNS = 12

SYMBOL_KEYS = ("代码", "股票代码", "证券代码", "symbol", "code")
NAME_KEYS = ("名称", "股票简称", "证券简称", "name")


class PickerUnavailable(RuntimeError):
    """主取数通道与兜底通道均不可用。"""


class StrategyError(RuntimeError):
    """策略定义或条件串非法。"""


class StrategyExecutionError(StrategyError):
    """策略执行期抛出的未预期异常（服务端侧的错），与参数错分开。"""


class PickerDataUnavailable(PickerUnavailable):
    """本次筛选用到的取数项取不到数：明确报错，不按空集冒充「没有标的」。

    携带 ``empty_reason`` 与本次运行期的 ``attempts``，让上层与排障侧能分清
    「源全失败」「凭据未配置」「字段缺列」三类不可用与真正的市场空。
    """

    def __init__(
        self,
        message: str,
        *,
        empty_reason: Optional[str] = None,
        attempts: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> None:
        super().__init__(message)
        self.empty_reason = empty_reason
        self.attempts = [dict(item) for item in (attempts or ())]


#: 逐源记录里算「管道失败」的原因码：只要有一条，且没有任何源 ok，就不是合法空。
FAILURE_REASONS = frozenset(
    {
        "upstream",
        "defect",
        "error",
        "breaker",
        "unsupported",
        "unknown_source",
        "no_supported_source",
        "empty_slot",
    }
)

def classify_empty(
    attempts: Sequence[Mapping[str, Any]],
    missing_columns: Sequence[str] = (),
    evaluated: int = 0,
) -> str:
    """把一次运行期的 ``attempts`` 归成四类 ``empty_reason`` 之一（9.3.4 逐字口径）。

    只回答「为什么 count 是 0」；有结果时不调用本函数、返回体也不带该键。
    ``evaluated`` 是本次真正进入条件判定的候选数，用来支撑「数据完整但无人通过」。
    """
    items = [item for item in attempts if isinstance(item, Mapping)]
    if not items:
        # 合法空必须能拿出「源确实跑过且为空」的证据；一条 attempts 都没有就无从证明。
        return "sources_failed"
    reasons = [str(item.get("reason") or "") for item in items]
    any_ok = any(bool(item.get("ok")) for item in items)
    failed = any(reason in FAILURE_REASONS for reason in reasons)
    if not any_ok and failed:
        return "sources_failed"
    if not failed and not any_ok and any(reason == "unconfigured" for reason in reasons):
        return "credentials_unconfigured"
    if any_ok and missing_columns:
        return "columns_missing"
    # 合法空：全部源正常返回空；或至少一个源成功、列齐、可判定数 > 0 但无人通过。
    return "market_empty"


def empty_reason_message(reason: str) -> str:
    """四类空结果对应的错误分支文案；``market_empty`` 是成功分支，不走这里。"""
    return {
        "sources_failed": "取数失败：所有取数源均失败，本次没有可用的数据",
        "credentials_unconfigured": "取数失败：数据源凭据未配置，本次没有可用的取数源",
        "columns_missing": "取数失败：数据源返回缺列，结果不完整，不能当成没有符合标的",
    }.get(reason, "取数失败")


@dataclass
class SelectionResult:
    """单只候选股的标准化结果。"""

    symbol: str
    name: str
    strategy_id: str
    score: float
    match_reason: str
    buy_condition: str
    sell_condition: str
    trade_win_rate: Optional[float] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "symbol": self.symbol,
            "name": self.name,
            "strategy_id": self.strategy_id,
            "score": round(float(self.score), 2),
            "match_reason": self.match_reason,
            "buy_condition": self.buy_condition,
            "sell_condition": self.sell_condition,
            "trade_win_rate": self.trade_win_rate,
        }
        payload.update({k: v for k, v in self.extra.items() if not k.startswith("_")})
        return payload


@dataclass
class StrategySpec:
    """一套策略的声明式定义（来自 strategies.yaml，改配置即生效）。"""

    strategy_id: str
    name: str
    query: str
    #: 展示串：页面上给用户看的条件描述。为空时展示串退回 query（请求串）。
    display: str = ""
    fallbacks: Tuple[str, ...] = ()
    top_n: int = DEFAULT_TOP_N
    order_by: Optional[Dict[str, Any]] = None
    filters: Dict[str, Any] = field(default_factory=dict)
    buy_condition: str = ""
    sell_condition: str = ""
    tags: Tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, strategy_id: str, raw: Mapping[str, Any]) -> "StrategySpec":
        if not isinstance(raw, Mapping):
            raise StrategyError(f"策略 {strategy_id} 的定义必须是映射")
        query = str(raw.get("query") or "").strip()
        if not query:
            raise StrategyError(f"策略 {strategy_id} 缺少 query")
        order_by = raw.get("order_by") or None
        if order_by is not None and not isinstance(order_by, Mapping):
            raise StrategyError(f"策略 {strategy_id} 的 order_by 必须是映射")
        filters = dict(raw.get("filters") or {})
        for legacy, current in RENAMED_FILTER_KEYS.items():
            if legacy in filters:
                raise StrategyError(
                    f"策略 {strategy_id} 的 filters 使用了已改名的键 {legacy}；"
                    f"该键表示成交额门槛（元），现名为 {current}，请改配置"
                )
        return cls(
            strategy_id=str(strategy_id),
            name=str(raw.get("name") or strategy_id),
            query=query,
            display=str(raw.get("display") or "").strip(),
            fallbacks=tuple(str(item) for item in (raw.get("fallbacks") or ()) if str(item).strip()),
            top_n=int(raw.get("top_n") or DEFAULT_TOP_N),
            order_by=dict(order_by) if order_by else None,
            filters=filters,
            buy_condition=str(raw.get("buy_condition") or ""),
            sell_condition=str(raw.get("sell_condition") or ""),
            tags=tuple(str(item) for item in (raw.get("tags") or ())),
        )

    def describe(self) -> Dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "name": self.name,
            "query_template": self.display or self.query,
            "fallback_count": len(self.fallbacks),
            "default_top_n": self.top_n,
            "order_by": self.order_by,
            "buy_condition": self.buy_condition,
            "sell_condition": self.sell_condition,
            "tags": list(self.tags),
        }


def load_strategy_specs(path: Optional[os.PathLike[str] | str] = None) -> Dict[str, StrategySpec]:
    """读取策略配置；文件缺失或结构非法直接抛错，不做静默降级。"""
    import yaml

    target = Path(path) if path is not None else Path(__file__).with_name("strategies.yaml")
    if not target.exists():
        raise StrategyError(f"策略配置文件不存在：{target}")
    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    strategies = raw.get("strategies")
    if not isinstance(strategies, Mapping) or not strategies:
        raise StrategyError("策略配置缺少 strategies 段")
    return {str(sid): StrategySpec.from_mapping(str(sid), body) for sid, body in strategies.items()}


# 策略 filters 到徽标的映射键，顺序即徽标顺序（估值面 → 成长面 → 资金面 → 规模 → 排除 → 行业）。
BADGE_FILTER_KEYS: Tuple[str, ...] = (
    "max_price",
    "min_price",
    "max_pe",
    "max_pb",
    "股息率",
    "资产负债率",
    "营收同比增长",
    "净利润同比增长",
    "min_amount",
    "主力净流入",
    "区间涨幅",
    "max_market_cap",
    "min_market_cap",
    "exclude_st",
    "exclude_star",
    "exclude_bse",
    "industry",
    "industries",
)

#: 改过名的筛选键：旧键一律拒绝，避免旧配置里的「成交额门槛」被当成没写而静默失效。
RENAMED_FILTER_KEYS: Dict[str, str] = {"min_turnover": "min_amount"}

#: 兜底筛法真正能判定的条件键：与现价表列判据、精算快照键和行业白名单一一对应。
#: 不在这个集合里的键没有本地判据，才交给问财的整句查询；两边都拿不到即整单报错。
LOCAL_FILTER_KEYS = frozenset(
    {
        "max_price",
        "min_price",
        "max_pe",
        "max_pb",
        "max_market_cap",
        "min_market_cap",
        "min_amount",
        "exclude_st",
        "exclude_star",
        "exclude_bse",
        "营收同比增长",
        "净利润同比增长",
        "主力净流入",
        "区间涨幅",
        "股息率",
        "资产负债率",
        "industries",
    }
)

#: 新增本地判定键时必须同步补徽标：两边差集为空。
#: ``industry`` / ``industries`` 是同一语义的两种写法，比对时只保留后者。
assert not (set(BADGE_FILTER_KEYS) - set(LOCAL_FILTER_KEYS) - {"industry"}), (
    "BADGE_FILTER_KEYS 缺少本地判定键：新增 LOCAL_FILTER_KEYS 时要同步补徽标"
)
assert not (set(LOCAL_FILTER_KEYS) - set(BADGE_FILTER_KEYS)), (
    "LOCAL_FILTER_KEYS 含徽标不认识的键：请同步补 BADGE_FILTER_KEYS"
)


def industry_text(value: Any) -> str:
    """行业参数归一：字符串去空白；列表 / 元组 / 集合按「、」拼接；缺值返回空串。

    客户端 ``params`` 是松类型，同一个字段可能收到 ``"半导体"`` 或 ``["半导体", "消费"]``；
    两种写法都必须生成可读的行业段，不能把 Python repr 漏进条件串或徽标。
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, Mapping):
        value = list(value.values())
    if isinstance(value, (list, tuple, set, frozenset)):
        return "、".join(part for part in (str(item).strip() for item in value) if part)
    return str(value).strip()


def _flag(value: Any) -> bool:
    """把 yaml 里的开关值统一成布尔：字符串 true/1/yes/on 也算真。"""
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y", "on")
    if value is None:
        return False
    return bool(value)


def strategy_badges(
    spec: StrategySpec,
    filters: Optional[Mapping[str, Any]] = None,
    *,
    industry_matches: Optional[Sequence[Any]] = None,
) -> List[str]:
    """用策略 filters 拼徽标，文案结构与 nlp.ParsedQuery.badges() 一致。

    ``filters`` 给定时用它（调用级参数合并后的那一份，例如带上了行业），否则用配置里的。
    徽标表示「本次请求的条件」。
    top_n 是取数上限而不是筛选条件，不进徽标；未知键跳过并留一条告警。
    ``industry_matches`` 是本次运行取数侧解析出的行业映射（``sources.IndustryMatch``）；
    不传时读取当前任务上下文里取数侧留下的那一份。模糊匹配必须显式写出输入词、实际板块
    与候选数，不允许只显示输入词。
    """
    filters = dict((spec.filters if filters is None else filters) or {})
    badges: List[str] = []

    max_price = as_number(filters.get("max_price"))
    if max_price is not None:
        badges.append(f"估值面：股价 < {max_price:g} 元")
    min_price = as_number(filters.get("min_price"))
    if min_price is not None:
        badges.append(f"估值面：股价 > {min_price:g} 元")
    max_pe = as_number(filters.get("max_pe"))
    if max_pe is not None:
        badges.append(f"估值面：市盈率 < {max_pe:g}")
    max_pb = as_number(filters.get("max_pb"))
    if max_pb is not None:
        badges.append(f"估值面：市净率 < {max_pb:g}")
    dividend = as_number(filters.get("股息率"))
    if dividend is not None:
        badges.append(f"估值面：股息率 > {dividend:g}%")
    debt_ratio = as_number(filters.get("资产负债率"))
    if debt_ratio is not None:
        badges.append(f"估值面：资产负债率 < {debt_ratio:g}%")

    revenue_growth = as_number(filters.get("营收同比增长"))
    if revenue_growth is not None:
        badges.append(f"成长面：营收增速 > {revenue_growth:g}%")
    profit_growth = as_number(filters.get("净利润同比增长"))
    if profit_growth is not None:
        badges.append(f"成长面：净利增速 > {profit_growth:g}%")

    min_amount = as_number(filters.get("min_amount"))
    if min_amount is not None:
        badges.append(f"资金面：成交额 > {min_amount / 1e8:.1f} 亿")
    net_inflow = as_number(filters.get("主力净流入"))
    if net_inflow is not None:
        badges.append(f"资金面：主力净流入 > {net_inflow / 1e8:.1f} 亿")
    five_day_change = as_number(filters.get("区间涨幅"))
    if five_day_change is not None:
        badges.append(f"资金面：涨幅 < {five_day_change:g}%")

    min_cap = as_number(filters.get("min_market_cap"))
    max_cap = as_number(filters.get("max_market_cap"))
    if min_cap is not None and max_cap is not None:
        badges.append(f"规模：市值 {min_cap / 1e8:.0f}~{max_cap / 1e8:.0f} 亿")
    elif max_cap is not None:
        badges.append(f"规模：市值 < {max_cap / 1e8:.0f} 亿")
    elif min_cap is not None:
        badges.append(f"规模：市值 > {min_cap / 1e8:.0f} 亿")

    if _flag(filters.get("exclude_st")):
        badges.append("排除：ST / 退市风险")
    if _flag(filters.get("exclude_star")):
        badges.append("排除：科创板")
    if _flag(filters.get("exclude_bse")):
        badges.append("排除：北交所")

    from .sources import current_industry_matches, industry_names

    names = industry_names(filters.get("industry") or filters.get("industries"))
    if names:
        if industry_matches is None:
            industry_matches = current_industry_matches()
        mapped = {match.keyword: match for match in industry_matches}
        text = "、".join(
            mapped[name].badge_text() if name in mapped else name for name in names
        )
        badges.append(f"行业：{text}")

    unknown = sorted(key for key in filters if key not in BADGE_FILTER_KEYS)
    if unknown:
        logger.warning(
            "策略 %s 的 filters 有未映射成徽标的键：%s，这些条件不会出现在徽标里",
            spec.strategy_id,
            "、".join(unknown),
        )
    return badges


#: 实例序号：ContextVar 的名字要唯一，``id(self)`` 会被回收复用，单调序号才不会撞。
_INSTANCE_SEQ = count(1)


def source_attempts(
    source: Any,
    *,
    ok: bool,
    reason: str,
    error: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """一次源调用的逐源记录：字段源直接给运行期 ``attempts``，测试替身按同一形状补一条。

    ``attempts`` 的键名与 9.3.2 一致；替身没有该属性时才合成记录，不另造结构。
    """
    items = getattr(source, "attempts", None)
    if items:
        return [dict(item) for item in items]
    item: Dict[str, Any] = {
        "provider": str(getattr(source, "name", "") or "unknown"),
        "ok": bool(ok),
        "reason": str(reason),
    }
    if error:
        item["error"] = str(error)
    return [item]


def merge_attempts(target: List[Dict[str, Any]], items: Iterable[Mapping[str, Any]]) -> None:
    """把逐源记录并入本次运行清单；同源同结论的记录只留一条（多次候选条件串会重复）。"""
    seen = {
        (
            item.get("provider"),
            bool(item.get("ok")),
            item.get("reason"),
            item.get("error"),
        )
        for item in target
    }
    for item in items:
        key = (
            item.get("provider"),
            bool(item.get("ok")),
            item.get("reason"),
            item.get("error"),
        )
        if key in seen:
            continue
        seen.add(key)
        target.append(dict(item))


class SelectionStrategy(ABC):
    """策略骨架：子类只实现条件串、命中原因与评分。"""

    def __init__(self, spec: StrategySpec, source: Any = None, fallback: Any = None) -> None:
        self._spec = spec
        self._source = source
        self._fallback = fallback
        # 本次取数实际返回数据的通道：由 ``run`` 从 ``fetch_rows`` 的第二个返回值写入。
        # 用 ContextVar 而不是实例属性：同一实例可能被并发调用，各任务之间不能互相覆盖。
        self._last_source: ContextVar[str] = ContextVar(
            f"picker_source_{next(_INSTANCE_SEQ)}", default=""
        )
        slot = next(_INSTANCE_SEQ)
        #: 本次运行期逐源记录：直接沿用 ``FieldOutcome.attempts`` 的八键形状，
        #: 不在选股模块另造一套降级结构。
        self._last_attempts: ContextVar[List[Dict[str, Any]]] = ContextVar(
            f"picker_attempts_{slot}", default=[]
        )
        #: 本次仍缺的列（来自字段执行器）；空集时用来判定 ``columns_missing``。
        self._last_missing_columns: ContextVar[Tuple[str, ...]] = ContextVar(
            f"picker_missing_columns_{slot}", default=()
        )
        #: 本次真正进入条件判定的候选数，支撑「数据完整但无人通过」的合法空。
        self._last_evaluated: ContextVar[int] = ContextVar(
            f"picker_evaluated_{slot}", default=0
        )

    @property
    def last_source(self) -> str:
        """最近一次 ``run`` 实际取到数的通道名；空集时也是真实跑完的那条通道。"""
        return self._last_source.get()

    @property
    def last_attempts(self) -> List[Dict[str, Any]]:
        """本次运行期逐源记录；与 ``FieldOutcome.attempts`` 同形状。"""
        return [dict(item) for item in self._last_attempts.get()]

    @property
    def last_missing_columns(self) -> Tuple[str, ...]:
        """本次取数仍缺的列；用于区分 ``columns_missing`` 与市场空。"""
        return tuple(self._last_missing_columns.get())

    @property
    def last_evaluated(self) -> int:
        """本次真正进入条件判定的候选数。"""
        return int(self._last_evaluated.get())

    def _remember(
        self,
        attempts: Sequence[Mapping[str, Any]],
        *,
        missing_columns: Sequence[str] = (),
        evaluated: int = 0,
    ) -> None:
        """把一次取数的运行期事实写进上下文变量（并发调用之间互不覆盖）。"""
        self._last_attempts.set([dict(item) for item in attempts])
        self._last_missing_columns.set(tuple(str(item) for item in missing_columns))
        self._last_evaluated.set(int(evaluated))

    def _record_source_attempt(
        self,
        attempts: List[Dict[str, Any]],
        *,
        source: Any = None,
        items: Optional[Iterable[Mapping[str, Any]]] = None,
        ok: bool,
        reason: str,
        error: Optional[str] = None,
    ) -> None:
        """把一次源调用并入逐源清单；``items`` 已是逐源记录时原样采用。"""
        merge_attempts(
            attempts,
            items
            or source_attempts(
                self._source if source is None else source,
                ok=ok,
                reason=reason,
                error=error,
            ),
        )

    def _source_error_text(self, exc: BaseException) -> str:
        """主通道单条条件串失败的文案；按出口分级，运营端保留原文。"""
        return error_text(exc, raw=f"{type(exc).__name__}: {exc}")

    async def _fetch_primary(
        self,
        limit: int,
        params: Optional[Mapping[str, Any]],
        attempts: List[Dict[str, Any]],
        errors: List[str],
        empty_reason_hint: Optional[str],
    ) -> Tuple[List[Dict[str, Any]], str, Optional[str]]:
        """跑主通道的条件串；取到行时返回通道名，否则通道名为空串。"""
        if self._source is None or not getattr(self._source, "available", False):
            return [], "", empty_reason_hint
        for question in self.candidate_queries(params):
            try:
                rows = await self._source.fetch(question, limit)
            except PickerDataUnavailable as exc:
                errors.append(self._source_error_text(exc))
                self._record_source_attempt(
                    attempts,
                    items=getattr(exc, "attempts", None),
                    ok=False,
                    reason="error",
                    error=type(exc).__name__,
                )
                empty_reason_hint = getattr(exc, "empty_reason", None) or empty_reason_hint
                logger.warning("策略 %s 条件串失败：%s", self.strategy_id, exc)
                continue
            except Exception as exc:  # 单条条件串失败即换下一条
                errors.append(self._source_error_text(exc))
                self._record_source_attempt(
                    attempts,
                    ok=False,
                    reason="error",
                    error=type(exc).__name__,
                )
                logger.warning("策略 %s 条件串失败：%s", self.strategy_id, exc)
                continue
            self._record_source_attempt(
                attempts,
                ok=bool(rows),
                reason="ok" if rows else "empty",
            )
            if rows:
                rows = await self._industry_filtered_rows(rows, params)
                if rows:
                    self._remember(attempts, evaluated=len(rows))
                    return rows, str(getattr(self._source, "name", "wencai")), empty_reason_hint
        return [], "", empty_reason_hint

    @property
    def spec(self) -> StrategySpec:
        return self._spec

    @property
    def strategy_id(self) -> str:
        return self._spec.strategy_id

    @property
    def strategy_name(self) -> str:
        return self._spec.name

    def resolve_params(self, params: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        """把调用方参数整理成条件串占位符；缺省值由各策略自己补。"""
        return dict(params or {})

    def requested_filters(self, params: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """本次要执行的条件集；调用级参数（例如行业）由各策略按自己的口径并入。"""
        return dict(self._spec.filters)

    def local_missing_keys(self, params: Optional[Mapping[str, Any]] = None) -> Tuple[str, ...]:
        """本次条件里本地兜底筛法没有判据的键：只有这些才交给问财的整句查询。"""
        return tuple(
            key for key in self.requested_filters(params) if key not in LOCAL_FILTER_KEYS
        )

    def _missing_local_text(self, keys: Sequence[str]) -> str:
        """本地缺字段的文案：点名每个键，行业键按用户熟悉的说法写。"""
        labels = ["行业" if key in ("industry", "industries") else str(key) for key in keys]
        return "本地兜底筛法无法执行：" + "、".join(dict.fromkeys(labels))

    def build_query(self, params: Optional[Mapping[str, Any]] = None) -> str:
        """发给问财的请求串：始终用配置里的 query，排序指令不能丢。"""
        return self._format_template(self._spec.query, params, "条件串")

    def build_display(self, params: Optional[Mapping[str, Any]] = None) -> str:
        """页面上的展示串：优先用配置里的 display，没配时退回请求串。"""
        return self._format_template(self._spec.display or self._spec.query, params, "展示串")

    def _format_template(
        self, template: str, params: Optional[Mapping[str, Any]], label: str
    ) -> str:
        merged = self.resolve_params(params)
        try:
            return template.format(**merged)
        except KeyError as exc:
            raise StrategyError(f"策略 {self.strategy_id} 的{label}缺少占位符参数 {exc}") from exc

    def candidate_queries(self, params: Optional[Mapping[str, Any]] = None) -> List[str]:
        """主条件串 + 降级条件串（占位符缺失的降级项跳过）。"""
        merged = self.resolve_params(params)
        queries = [self.build_query(params)]
        for template in self._spec.fallbacks:
            try:
                queries.append(template.format(**merged))
            except KeyError:
                continue
        return queries

    def industry_names_for(self, params: Optional[Mapping[str, Any]] = None) -> List[str]:
        """本次条件里的行业名：配置 filters 与调用级参数合并后取，未指定返回空列表。

        ``industries`` 是自然语言入口下发的多值键，``industry`` 是策略模式页面传入的文本键；
        两种写法都认，解析时复用取数侧同一份 ``industry_names``。
        """
        from .sources import industry_names

        merged: Dict[str, Any] = dict(self._spec.filters)
        merged.update(self.resolve_params(params))
        for key in ("industries", "industry"):
            names = [name for name in industry_names(merged.get(key)) if name]
            if names:
                return names
        return []

    async def _industry_filtered_rows(
        self, rows: Sequence[Mapping[str, Any]], params: Optional[Mapping[str, Any]] = None
    ) -> List[Mapping[str, Any]]:
        """问财通道的行业硬约束：有行业条件时按本地成分股白名单二次过滤。

        解析复用 ``industry_code_whitelist``：未知行业名照旧抛 ``StrategyError``（用户条件
        不合法，接口层回 400），映射表缺失抛 ``PickerDataUnavailable``。未指定行业时原样
        返回，不做任何多余过滤。
        """
        names = self.industry_names_for(params)
        if not names:
            return list(rows)
        from .sources import industry_code_whitelist, remember_industry_matches

        whitelist = await asyncio.to_thread(industry_code_whitelist, names)
        remember_industry_matches(getattr(whitelist, "matches", ()))
        kept = [
            row
            for row in rows
            if normalize_symbol(pick_value(row, SYMBOL_KEYS)) in whitelist
        ]
        if len(kept) != len(rows):
            logger.info(
                "策略 %s 的问财结果按行业白名单过滤：%d → %d 只（行业：%s）",
                self.strategy_id,
                len(rows),
                len(kept),
                "、".join(names),
            )
        return kept

    @abstractmethod
    def reason(self, row: Mapping[str, Any]) -> str:
        """命中原因，供前端展示与下游 AI 上下文。"""

    @abstractmethod
    def score(self, row: Mapping[str, Any]) -> float:
        """策略评分，归一到 0-10。"""

    def order_value(self, row: Mapping[str, Any]) -> Optional[float]:
        """排序依据的数值；无该列时返回 None（排在末尾）。"""
        rule = self._spec.order_by or {}
        fieldname = str(rule.get("field") or "")
        if not fieldname:
            return None
        return as_number(pick_value(row, (fieldname,)))

    async def run(
        self, top_n: Optional[int] = None, params: Optional[Mapping[str, Any]] = None
    ) -> List[SelectionResult]:
        limit = min(max(int(top_n or self._spec.top_n), 1), MAX_TOP_N)
        from .sources import clear_industry_matches

        # 本次调用的行业解析只在本次运行内有效：上下文变量按任务隔离，并发调用互不串。
        clear_industry_matches()
        rows, source_name = await self.fetch_rows(limit, params)
        self._last_source.set(str(source_name))
        results = self.build_results(rows, source_name=source_name)
        return self.order_results(results)[:limit]

    async def _fetch_fallback(self, limit: int) -> List[Dict[str, Any]]:
        """走兜底通道取数；参数口径由各策略自己定。"""
        return await self._fallback.fetch(
            self._spec.filters, limit, order_by=self._spec.order_by
        )

    def _fallback_error_text(self, fallback_name: str, exc: BaseException) -> str:
        """兜底通道失败的文案：点名兜底源，再按出口分级。"""
        return f"兜底源 {fallback_name} {error_text(exc, raw=f'{type(exc).__name__}: {exc}')}"

    #: 兜底通道抛 StrategyError 时直接上抛：参数错误按 400 处理，不折成取数失败。
    _reraise_fallback_strategy_error = True

    async def fetch_rows(
        self, limit: int, params: Optional[Mapping[str, Any]] = None
    ) -> Tuple[List[Dict[str, Any]], str]:
        """先跑本地兜底筛法；本地缺字段或取数失败时才问财，两边都拿不到即报错。"""
        errors: List[str] = []
        attempts: List[Dict[str, Any]] = []
        missing_columns: Tuple[str, ...] = ()
        evaluated = 0
        empty_reason_hint: Optional[str] = None
        fallback_name = str(getattr(self._fallback, "name", "akshare"))
        missing_keys = self.local_missing_keys(params)

        # 本地覆盖本次全部条件时，兜底筛法就是唯一通道：数据完整却无标的属于正常空集。
        if self._fallback is not None and not missing_keys:
            rows: List[Dict[str, Any]] = []
            try:
                rows = await self._fetch_fallback(limit)
            except PickerDataUnavailable as exc:
                errors.append(self._fallback_error_text(fallback_name, exc))
                self._record_source_attempt(
                    attempts,
                    source=self._fallback,
                    items=getattr(exc, "attempts", None),
                    ok=False,
                    reason="error",
                    error=type(exc).__name__,
                )
                empty_reason_hint = getattr(exc, "empty_reason", None) or empty_reason_hint
            except Exception as exc:
                if isinstance(exc, StrategyError) and self._reraise_fallback_strategy_error:
                    # 用户侧的条件或参数不合法：与上游取数通道坏了是两类事，接口层按 400 / 503
                    # 分开处理，这里不许折进 errors 再包成 PickerUnavailable，否则归错类变成 503。
                    raise
                errors.append(self._fallback_error_text(fallback_name, exc))
                self._record_source_attempt(
                    attempts,
                    source=self._fallback,
                    ok=False,
                    reason="error",
                    error=type(exc).__name__,
                )
            else:
                self._record_source_attempt(
                    attempts,
                    source=self._fallback,
                    ok=bool(rows),
                    reason="ok" if rows else "empty",
                )
                missing_columns = tuple(getattr(self._fallback, "missing_columns", ()) or ())
                evaluated = int(getattr(self._fallback, "evaluated", 0) or 0)
                self._remember(
                    attempts,
                    missing_columns=missing_columns,
                    evaluated=evaluated or len(rows),
                )
                return rows, fallback_name
        elif missing_keys:
            errors.append(self._missing_local_text(missing_keys))

        # 本地缺字段或取数失败：用整句查询向问财要这些条件。
        (
            primary_rows,
            source_name,
            empty_reason_hint,
        ) = await self._fetch_primary(limit, params, attempts, errors, empty_reason_hint)
        if source_name:
            return primary_rows, source_name

        self._remember(
            attempts,
            missing_columns=missing_columns,
            evaluated=evaluated,
        )
        if errors:
            detail = "；".join(errors)
            reason = empty_reason_hint or classify_empty(attempts, missing_columns, evaluated)
            raise PickerDataUnavailable(
                f"策略 {self.strategy_id} 取数失败：{detail}",
                empty_reason=reason,
                attempts=attempts,
            )
        return self.empty_rows()

    def empty_rows(self) -> Tuple[List[Dict[str, Any]], str]:
        """两条通道都取完、没有任何报错，只是没有标的达标：返回空集。

        这是市场现状，不是故障，所以不能抛取数失败。一条通道都没启用是配置 / 管道问题，
        不属于「没有标的」，仍按取数失败上抛。
        """
        if self._fallback is not None:
            return [], str(getattr(self._fallback, "name", "akshare"))
        if self._source is not None and getattr(self._source, "available", False):
            return [], str(getattr(self._source, "name", "wencai"))
        raise PickerUnavailable(
            f"策略 {self.strategy_id} 取数失败：主取数通道未启用，兜底源也未启用"
        )

    def build_results(
        self,
        rows: Sequence[Mapping[str, Any]],
        source_name: str = "wencai",
    ) -> List[SelectionResult]:
        output: List[SelectionResult] = []
        seen = set()
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            symbol = normalize_symbol(pick_value(row, SYMBOL_KEYS))
            if not symbol or symbol in seen:
                continue
            seen.add(symbol)
            extra = trim_columns(row, self._spec.filters, exclude=SYMBOL_KEYS + NAME_KEYS)
            extra["source"] = source_name
            extra["_order_value"] = self.order_value(row)
            output.append(
                SelectionResult(
                    symbol=symbol,
                    name=str(pick_value(row, NAME_KEYS) or symbol),
                    strategy_id=self.strategy_id,
                    score=self.score(row),
                    match_reason=self.reason(row),
                    buy_condition=self._spec.buy_condition,
                    sell_condition=self._spec.sell_condition,
                    extra=extra,
                )
            )
        return output

    def order_results(self, results: List[SelectionResult]) -> List[SelectionResult]:
        rule = self._spec.order_by or {}
        if not rule.get("field"):
            return results
        desc = bool(rule.get("desc", True))
        ranked = sorted(
            enumerate(results),
            key=lambda item: _order_key(item[1].extra.get("_order_value"), desc, item[0]),
        )
        return [item[1] for item in ranked]


def _order_key(value: Any, desc: bool, index: int) -> Tuple[int, float, int]:
    number = as_number(value)
    if number is None:
        return (1, 0.0, index)
    return (0, -number if desc else number, index)


def pick_value(row: Mapping[str, Any], keys: Iterable[str]) -> Any:
    """按候选列名顺序取值；问财返回的列名带日期后缀，故支持前缀匹配。"""
    for key in keys:
        if key in row:
            return row[key]
    for key in keys:
        for column, value in row.items():
            text = str(column)
            if text == key or text.startswith(f"{key}["):
                return value
    return None


def as_number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return None if number != number else number
    text = str(value).strip().replace(",", "").replace("%", "")
    if not text or text in ("--", "-", "None", "nan"):
        return None
    scale = 1.0
    if text.endswith("亿"):
        scale, text = 1e8, text[:-1]
    elif text.endswith("万"):
        scale, text = 1e4, text[:-1]
    try:
        return float(text) * scale
    except ValueError:
        return None


_SYMBOL_DIGITS = re.compile(r"(\d{6})")


def normalize_symbol(value: Any) -> str:
    """统一成 6 位代码；兼容 600519.SH / SH600519 / 600519 三种写法。"""
    if value is None:
        return ""
    found = _SYMBOL_DIGITS.search(str(value))
    return found.group(1) if found else ""


def trim_columns(
    row: Mapping[str, Any], filters: Mapping[str, Any], exclude: Iterable[str] = ()
) -> Dict[str, Any]:
    """按策略保留关键列：优先命中的筛选列，其余按原顺序补齐，最多 12 列。"""
    excluded = set(exclude)
    priority = [key for key in filters if key in row]
    ordered: List[str] = []
    for key in priority:
        if key not in excluded and key not in ordered:
            ordered.append(key)
    for key in row:
        if len(ordered) >= MAX_EXTRA_COLUMNS:
            break
        if key in excluded or key in ordered:
            continue
        ordered.append(str(key))
    return {str(key): _plain(row[key]) for key in ordered[:MAX_EXTRA_COLUMNS]}


def _plain(value: Any) -> Any:
    if value is None:
        return None
    if hasattr(value, "item"):
        try:
            value = value.item()
        except (ValueError, AttributeError):
            pass
    if isinstance(value, float) and value != value:
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def merge_notes(*parts: Any, fallback: str = "") -> str:
    """把命中原因的片段拼成一句话，空片段自动丢弃。"""
    text = "，".join(str(item) for item in parts if item)
    return text or fallback


def format_metric(label: str, value: Any, template: str = "{value:.2f}") -> str:
    """把「标签 + 数值」格式化成片段；缺值返回空串。"""
    if value is None or value == "":
        return ""
    number = as_number(value)
    if number is None:
        return f"{label} {value}"
    return f"{label} {template.format(value=number)}"


def linear_score(value: Optional[float], low: float, high: float, invert: bool = False) -> float:
    """把一个数值线性映射到 0-10（越界截断）；缺值给 5 分中性分。"""
    if value is None or high == low:
        return 5.0
    ratio = (value - low) / (high - low)
    ratio = min(max(ratio, 0.0), 1.0)
    return round((1.0 - ratio if invert else ratio) * 10.0, 2)
