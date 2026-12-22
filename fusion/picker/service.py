"""选股服务：策略执行、错误隔离、候选池读写与自然语言入口。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import llm_parse, nlp, repository
from .base import (
    PickerDataUnavailable,
    PickerUnavailable,
    SelectionStrategy,
    StrategyError,
    StrategyExecutionError,
    StrategySpec,
    classify_empty,
    empty_reason_message,
    strategy_badges,
)
from .registry import FACTORIES, build_all_strategies, canonical_id
from .sources import build_default_sources

logger = logging.getLogger(__name__)

NL_STRATEGY_ID = "nlp"

NL_FIVE_DAY_KEY = "区间涨幅"
NL_FIVE_DAY_PERIOD = 5
NL_INDUSTRY_KEY = "industries"

#: 解析字段 → 兜底过滤器键与方向。键名与 strategies.yaml 现有写法一致，不新造同义键。
#: ``change_pct`` 还要判 period、``industries`` 是多值白名单，两者单独处理；这里保留
#: ``change_pct`` 一项，是为了让模型解析的字段白名单与本表仍是同一份集合。
NL_FILTER_RULES: Dict[str, Tuple[str, str]] = {
    "price": ("max_price", "lt"),
    "pe": ("max_pe", "lt"),
    "pb": ("max_pb", "lt"),
    "dividend": ("股息率", "gt"),
    "debt_ratio": ("资产负债率", "lt"),
    "growth": ("净利润同比增长", "gt"),
    "revenue_growth": ("营收同比增长", "gt"),
    "market_cap": ("max_market_cap", "lt"),
    "turnover": ("min_amount", "gt"),
    "net_inflow": ("主力净流入", "gt"),
    "change_pct": (NL_FIVE_DAY_KEY, "lt"),
}

#: 严格模式报错时列给用户的条件清单；与 :data:`NL_FILTER_RULES` 同源维护。
NL_SUPPORTED_TEXT = (
    "股价、市盈率、市净率、股息率、资产负债率、净利润增长率、营收增长率、"
    "总市值、成交额、主力净流入、近5日涨幅、非ST/科创板/北交所/退市、行业"
)

#: 解析出的排除项 → 兜底过滤器开关；同样只用 strategies.yaml 已有的键名。
NL_EXCLUDE_RULES: Dict[str, str] = {
    "ST": "exclude_st",
    "退市风险": "exclude_st",
    "科创板": "exclude_star",
    "北交所": "exclude_bse",
}


def nl_filters(parsed: nlp.ParsedQuery) -> Dict[str, Any]:
    """把自然语言解析结果落成兜底过滤器字典；任一条落不了就整单报错。

    严格模式：能映射的条件按 strategies.yaml 已有键名落地，与内置五策略共用同一条
    筛法通路；映射不到、方向不符、非五日的区间涨幅一律先收集，最后一次性抛
    :class:`StrategyError` 点名每一条与当前支持的字段。不存在「部分条件生效」的中间态。
    行业名匹配不到时由取数侧（``sources.industry_code_whitelist``）报错点名。
    """
    filters: Dict[str, Any] = {}
    failures: List[str] = []

    for condition in parsed.conditions:
        if condition.field == "change_pct":
            period = int(condition.extra.get("period", NL_FIVE_DAY_PERIOD))
            if period != NL_FIVE_DAY_PERIOD:
                failures.append(
                    f"「{condition.raw}」：区间涨幅仅支持 {NL_FIVE_DAY_PERIOD} 日，当前为 {period} 日"
                )
                continue
            rule: Optional[Tuple[str, str]] = (NL_FIVE_DAY_KEY, "lt")
        else:
            rule = NL_FILTER_RULES.get(condition.field)
        if rule is None:
            failures.append(f"「{condition.raw}」：字段 {condition.field} 不支持")
            continue
        key, op = rule
        if condition.op != op:
            failures.append(
                f"「{condition.raw}」：方向与兜底筛法不一致，{key} 只支持 {op} 方向"
            )
            continue
        filters[key] = condition.value

    for label in parsed.excludes:
        key = NL_EXCLUDE_RULES.get(label)
        if key is None:
            failures.append(f"排除项「{label}」不支持")
            continue
        filters[key] = True

    for clause in parsed.unmatched:
        failures.append(f"「{clause}」无法识别")

    if failures:
        raise StrategyError(
            "以下选股条件无法全部落地：" + "；".join(failures)
            + f"。当前支持的字段：{NL_SUPPORTED_TEXT}"
        )

    if parsed.industries:
        filters[NL_INDUSTRY_KEY] = tuple(parsed.industries)
    return filters


class NaturalLanguageStrategy(SelectionStrategy):
    """自然语言条件串的执行体：条件与徽标来自解析结果（``ParsedQuery``）。"""

    def __init__(self, spec: StrategySpec, parsed: nlp.ParsedQuery, source: Any = None, fallback: Any = None) -> None:
        super().__init__(spec, source=source, fallback=fallback)
        self.parsed = parsed

    def reason(self, row: Mapping[str, Any]) -> str:
        labels = self.parsed.badges()
        return "；".join(labels) if labels else "自然语言条件命中"

    def score(self, row: Mapping[str, Any]) -> float:
        hits = len(self.parsed.conditions)
        return round(min(5.0 + 0.6 * hits, 9.0), 2)


#: 构造参数缺省哨兵：未传 = 走统一链默认；显式传 ``None`` = 明确关闭该通道。
_UNSET = object()


class StockPickerService:
    def __init__(
        self,
        source: Any = _UNSET,
        fallback: Any = _UNSET,
        specs: Optional[Mapping[str, StrategySpec]] = None,
        engine: Any = None,
    ) -> None:
        defaults = build_default_sources() if source is _UNSET or fallback is _UNSET else {}
        self._source = defaults.get("source") if source is _UNSET else source
        self._fallback = defaults.get("fallback") if fallback is _UNSET else fallback
        self._specs = specs
        self._engine = engine
        self._strategies: Dict[str, SelectionStrategy] = {}

    @property
    def specs(self) -> Mapping[str, StrategySpec]:
        if self._specs is None:
            from .base import load_strategy_specs

            self._specs = load_strategy_specs()
        return self._specs

    def strategies(self) -> Dict[str, SelectionStrategy]:
        if not self._strategies:
            self._strategies = build_all_strategies(
                source=self._source, fallback=self._fallback, specs=self.specs
            )
        return self._strategies

    def list_strategies(self) -> List[Dict[str, Any]]:
        """策略清单：query_template 是展示模板，query_preview 是按默认参数算好的展示串。"""
        available = self.strategies()
        entries: List[Dict[str, Any]] = []
        for key in FACTORIES:
            strategy = available.get(key)
            if strategy is None:
                continue
            entry = strategy.spec.describe()
            # 预览串与展示模板同源（build_display / display），页面看到的不是问财请求串；算不出来就退回模板
            entry["query_preview"] = _built_display(strategy, None)
            entries.append(entry)
        return entries

    def adhoc_strategy(
        self,
        text: str,
        top_n: Optional[int] = None,
        model_overrides: Optional[Mapping[str, Any]] = None,
    ) -> NaturalLanguageStrategy:
        # 自然语言入口只走模型解析；模型不可用或返回不合格时 llm_parse 抛带原因的
        # StrategyError，整单报错。nlp 的正则解析器保留给内部其它用途，不在这里兜底。
        # ``model_overrides`` 是调用方取来的用户自带模型接入（含解密后的 Key）：有则优先，
        # 无可用用户 Key 时解析层回落到系统兜底 Key。
        parsed = llm_parse.parse(text, model_overrides=model_overrides)
        filters = nl_filters(parsed)
        spec = StrategySpec(
            strategy_id=NL_STRATEGY_ID,
            name="自然语言选股",
            query=parsed.to_wencai(),
            top_n=int(top_n or 10),
            buy_condition="按解析出的条件分批建仓",
            sell_condition="条件失效或跌破建仓价 8%",
            filters=filters,
            tags=tuple(sorted({item.facet for item in parsed.conditions})),
        )
        return NaturalLanguageStrategy(
            spec, parsed, source=self._source, fallback=self._fallback
        )

    async def run(
        self,
        strategy_id: Optional[str] = None,
        text: Optional[str] = None,
        top_n: Optional[int] = None,
        params: Optional[Mapping[str, Any]] = None,
        persist: bool = True,
        model_overrides: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        strategy, parsed = await self._resolve_strategy(
            strategy_id, text, top_n, model_overrides
        )
        run_id = _safe_attr(repository.start_run, strategy.strategy_id, engine=self._engine)
        try:
            results = await strategy.run(top_n=top_n, params=params)
            channel = strategy.last_source
            empty_reason: Optional[str] = None
            if not results:
                attempts = strategy.last_attempts
                empty_reason = classify_empty(
                    attempts,
                    strategy.last_missing_columns,
                    strategy.last_evaluated,
                )
                if empty_reason != "market_empty":
                    # 只有「源都正常跑过、数据完整、无人通过」才是成功空集；其余三类
                    # 是取数不可用，必须走错误分支，不能用 count=0 冒充成功。
                    raise PickerDataUnavailable(
                        f"策略 {strategy.strategy_id} {empty_reason_message(empty_reason)}",
                        empty_reason=empty_reason,
                        attempts=attempts,
                    )
        except PickerUnavailable as exc:
            _safe_attr(repository.finish_run, run_id, "failed", 0, str(exc), engine=self._engine)
            raise
        except StrategyError as exc:
            # 策略自己判定的参数/条件串错是用户侧的错：原样上抛，接口层按 400 退款。
            # 这一条必须排在 Exception 之前——被它包成执行错，用户侧错就变成 500 且不退额度。
            _safe_attr(repository.finish_run, run_id, "failed", 0, str(exc), engine=self._engine)
            message = str(exc)
            raw_text = str(text or "").strip()
            if parsed is not None and raw_text and raw_text not in message:
                # 词尾写法解析出的行业名已去掉「行业」二字，错误文案里补回用户原句，
                # 用户才知道被拒的是哪一句；纯策略模式的错误文案保持原样不动。
                raise StrategyError(f"{message}（原始条件串：{raw_text}）") from exc
            raise
        except Exception as exc:
            _safe_attr(repository.finish_run, run_id, "failed", 0, repr(exc), engine=self._engine)
            raise StrategyExecutionError(f"策略 {strategy.strategy_id} 执行失败：{exc}") from exc
        if persist and results:
            repository.replace_pool(
                strategy.strategy_id, results, channel, engine=self._engine
            )
        _safe_attr(repository.finish_run, run_id, "success", len(results), None, engine=self._engine)
        payload: Dict[str, Any] = {
            "strategy_id": strategy.strategy_id,
            "name": strategy.strategy_name,
            "status": "success",
            "run_id": run_id,
            "count": len(results),
            "query": parsed.to_wencai() if parsed is not None else _built_query(strategy, params),
            "source": channel,
            "attempts": strategy.last_attempts,
            "items": [item.to_dict() for item in results],
        }
        if not results and empty_reason:
            payload["empty_reason"] = empty_reason
        if parsed is not None:
            payload["parsed"] = parsed.to_dict()
        elif strategy_id:
            # 策略模式没有 NLP 解析，用策略自身条件拼同格式徽标，来源标注为策略配置；
            # 调用级参数（例如页面传进来的行业）合并进 filters 后再拼，徽标才与本次条件一致。
            effective = getattr(strategy, "effective_filters", None)
            filters = effective(params) if callable(effective) else dict(strategy.spec.filters)
            payload["parsed"] = {
                "badges": strategy_badges(strategy.spec, filters),
                "source": "strategy_spec",
            }
        return payload

    async def run_all(
        self,
        strategy_ids: Optional[Sequence[str]] = None,
        top_n: Optional[int] = None,
        persist: bool = True,
    ) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
        keys = [canonical_id(item) for item in (strategy_ids or list(FACTORIES))]
        targets = [self.strategies()[key] for key in keys if key in self.strategies()]
        outcomes = await asyncio.gather(
            *[
                self.run(strategy_id=item.strategy_id, top_n=top_n, persist=persist)
                for item in targets
            ],
            return_exceptions=True,
        )
        output: Dict[str, Dict[str, Any]] = {}
        failures: Dict[str, str] = {}
        for key, outcome in zip([item.strategy_id for item in targets], outcomes):
            if isinstance(outcome, BaseException):
                output[key] = {"strategy_id": key, "status": "failed", "count": 0, "items": []}
                failures[key] = repr(outcome)
                continue
            output[key] = outcome
        return output, failures

    def pool(self, strategy_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        key = canonical_id(strategy_id) if strategy_id else None
        return repository.list_pool(strategy_id=key, limit=limit, engine=self._engine)

    def latest_run(self, strategy_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        key = canonical_id(strategy_id) if strategy_id else None
        return repository.latest_run(strategy_id=key, engine=self._engine)

    async def _resolve_strategy(
        self,
        strategy_id: Optional[str],
        text: Optional[str],
        top_n: Optional[int],
        model_overrides: Optional[Mapping[str, Any]] = None,
    ) -> Tuple[SelectionStrategy, Optional[nlp.ParsedQuery]]:
        if text and str(text).strip():
            # 模型解析是同步网络调用：放进线程，不堵事件循环。
            adhoc = await asyncio.to_thread(
                self.adhoc_strategy, str(text), top_n, model_overrides
            )
            return adhoc, adhoc.parsed
        key = canonical_id(strategy_id or "main_force")
        available = self.strategies()
        if key not in available:
            raise StrategyError(f"未知策略：{strategy_id}")
        return available[key], None


def _built_query(strategy: SelectionStrategy, params: Optional[Mapping[str, Any]]) -> str:
    try:
        return strategy.build_query(params)
    except StrategyError:
        return strategy.spec.query


def _built_display(strategy: SelectionStrategy, params: Optional[Mapping[str, Any]]) -> str:
    try:
        return strategy.build_display(params)
    except StrategyError:
        return strategy.spec.display or strategy.spec.query


def _safe_attr(func: Any, *args: Any, **kwargs: Any) -> int:
    try:
        return int(func(*args, **kwargs) or 0)
    except Exception as exc:
        logger.warning("候选池落库失败（不影响选股结果）：%s", exc)
        return 0
