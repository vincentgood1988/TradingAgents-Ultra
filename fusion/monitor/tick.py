"""分钟级盯盘 tick：交易时段判定、行情取数、条件判定与告警串起来。

一次 tick 的动作固定为五步，任一步不满足就原样返回，不做半截动作：

1. 模块开关 ``FUSION_ENABLE_MONITOR`` 关闭 → ``status=disabled``，不读库、不取数；
2. 当前时刻不在交易时段（``FUSION_MONITOR_SESSION``）→ ``status=closed``，不取数；
3. 实采开关 ``FUSION_MONITOR_LIVE`` 关闭且没有注入行情 → ``status=disabled``，不发请求；
4. 逐标的判定，命中落事件并按 W5 四通道推送；
5. 回写运行态（上一 tick 成交价、推送节流时间戳）。

节奏由底座调度进程决定：本文件只把任务类型 ``fusion_monitor_tick`` 登记进任务类型注册表，
**不自建线程、不自建循环**；默认间隔 60 秒（``FUSION_MONITOR_INTERVAL_SEC``），
非交易时段休眠。
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from datetime import datetime, time, timezone, timedelta
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Tuple

from fusion.adapters import (
    ROLE_PRIMARY,
    UPSTREAM_EXCEPTIONS,
    ChainOutcome,
    SourceChain,
    auto_failover_enabled,
    build_chain,
    defect_cause,
    named_gap,
    remember,
    remember_degraded,
    remember_failure,
    remember_partial_primary,
)
from fusion.adapters import FusionError, FusionErrorCode
from fusion.adapters.chain import resolve_sources
from fusion.adapters.field_spec import FieldSpec, get_field, register_field
from fusion.config import DEFAULT_ENV, get_config

if TYPE_CHECKING:  # 仅类型标注；执行器在真正取数时才导入（见 fetch 内的说明）
    from fusion.adapters.field_executor import FieldOutcome

from . import alert, condition
from .watch import base_error, effective_watches, reset_base_error, update_runtime

logger = logging.getLogger(__name__)

#: 任务类型名（底座调度任务类型注册表里的键）。
TASK_TYPE = "fusion_monitor_tick"

#: 交易时段（上午 / 下午各一段，北京时间）：取配置里同一个键的出厂值，只有一份。
#: 起始 09:15 是为了覆盖集合竞价（09:15–09:25）：竞价成交也要盯；
#: 结束时刻是闭区间，15:00:00 仍算在时段内（见 :func:`in_session`）。
DEFAULT_SESSIONS = DEFAULT_ENV["FUSION_MONITOR_SESSION"]

#: 默认轮询间隔（秒）。
DEFAULT_INTERVAL_SEC = 60

#: 行情取数的源顺序：本地 TDX 优先，失败降级到公网源。
QUOTE_CHAIN: Tuple[str, ...] = ("tdx", "cn_akshare")

#: 本字段（盯盘实时行情）支持的取数源；生效顺序由全局链决定，这里只声明「有哪些」。
QUOTE_SOURCES: Tuple[str, ...] = ("monitor_tencent", "tdx", "cn_akshare")

#: 字段名：字段注册表里的键，也是执行器 ``get_field`` 的入参。
FIELD_QUOTE = "monitor_quote"


class _QuoteFieldAdapter:
    """字段执行器认的行情适配器：一次交出某一源这一轮的整份行情载荷。

    盯盘一个源的产出是 ``{标的: 行情}`` 一整包（带 ``MISSING_KEY`` 缺口位），拆成
    「一只一行」会把「这只这次没取到」与「这只没点名」的区分丢掉；执行器只判空与成败，
    载荷原样交回编排层。空载荷按本级失败返回空表：执行器据此换下一级（若声明了下一级）。
    """

    def __init__(self, name: str) -> None:
        self.name = name

    def fetch(self, ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
        errors = ctx.get("errors")
        try:
            adapter = _source_adapter(self.name, ctx)
            if adapter is None:
                raise FusionError(
                    FusionErrorCode.PROVIDER_UNAVAILABLE,
                    f"盯盘行情源 {self.name} 未注册",
                    provider=self.name,
                )
            symbols = list(ctx.get("symbols") or ())
            only = ctx.get("only_keys")
            if only:
                # 执行器在「行集有上限」时只把还缺的行键交下来：主源已经给过的标的
                # 不再问降级源一遍。行键是 ``(六位代码,)`` 的元组。
                wanted = {
                    _canonical(item[0]) for item in only if item and item[0]
                }
                narrowed = [
                    code for code in symbols if _canonical(_quote_key(code)) in wanted
                ]
                if narrowed:
                    symbols = narrowed
            payload = adapter.fetch(symbols)
        except Exception as exc:  # noqa: BLE001 - 原样抛给执行器降级，原文另存一份给主源缺口
            # 执行器的 attempts 只留失败类别与异常类名；主源异常明细里点名的缺口标的
            # （``details.missing`` / ``unreadable``）只有原始异常还带着，按源名捎回编排层。
            if isinstance(errors, dict):
                errors[self.name] = exc
            raise
        if not isinstance(payload, Mapping):
            raise TypeError(
                f"盯盘行情源 {self.name} 返回的不是行情映射（{type(payload).__name__}）"
            )
        from . import quotes as quotes_mod

        #: 源自己点名的缺口（``MISSING_KEY``）：执行器只认行，缺口名单原样带回编排层。
        missing = ctx.get("quote_missing")
        named = payload.get(quotes_mod.MISSING_KEY)
        if isinstance(named, (list, tuple, set)) and isinstance(missing, list):
            missing.extend(str(item) for item in named)
        #: 不是映射的行情节点（上游结构变了）：保留原值，不塞进缝合列。
        extra = ctx.get("quote_extra")
        rows: List[Dict[str, Any]] = []
        for key, quote in payload.items():
            if key == quotes_mod.MISSING_KEY:
                continue
            code = _quote_key(key)
            if not code:
                continue
            if isinstance(quote, Mapping):
                row = dict(quote)
                row["symbol"] = code
                rows.append(row)
            elif isinstance(extra, dict):
                extra[code] = quote
        return rows


def _source_adapter(name: str, ctx: Mapping[str, Any]) -> Any:
    """源名 → 实现：编排层注入了注册表就用它，否则按默认映射现造一个。

    注册表可能是 :class:`FusionAdapterRegistry`，也可能是一个 ``{源名: 取数对象}`` 的映射；
    两者都只要求 ``get(name)`` 返回带 ``fetch(symbols)`` 的对象。注册表坏了（没有 ``get``）
    是调用方契约错误，不许被当成「每个源都没注册」静默跑完整条链。
    """
    registry = ctx.get("registry")
    if registry is not None:
        getter = getattr(registry, "get", None)
        if not callable(getter):
            raise FusionError(
                FusionErrorCode.INVALID_PARAM,
                f"盯盘行情注册表没有 get()，无法按链取数（收到 {type(registry).__name__}）",
                details={"module": "monitor", "registry": type(registry).__name__},
            )
        found = getter(name)
        if found is not None:
            return found
        # 主源注册表只装腾讯一路：生产路径下 TDX / akshare 这两个降级源按源名现造。
        # 测试注入降级段（``fallback=``）时关掉这条回落，避免真去连外部行情服务。
        if not ctx.get("allow_default_adapters"):
            return None
        return _default_adapter(name)
    return _default_adapter(name)


def _default_adapter(name: str) -> Any:
    """没有注入注册表时按源名现造：腾讯主源走现成适配器，两个降级源按单源取数。"""
    from . import quotes as quotes_mod

    if name == quotes_mod.NAME:
        return quotes_mod.build_adapter()
    if name in ("tdx", "cn_akshare"):
        return ProviderQuoteSource(chain=(name,))
    return None


def _quote_field_adapter(name: str) -> _QuoteFieldAdapter:
    """按生效链给出的源名造执行器适配器。"""
    return _QuoteFieldAdapter(name)


def _make_quote_adapter(name: str) -> Optional[_QuoteFieldAdapter]:
    """``FieldSpec.make_adapter``：声明之外的源返回 ``None``，执行器记 unsupported 换下一级。"""
    if name not in QUOTE_SOURCES:
        return None
    return _quote_field_adapter(name)


#: 盯盘行情关心的列：全部取自行情字典的顶层键（腾讯分钟线快照与底座 TDX /
#: akshare provider 的报价字段并集），不为凑缝合新造列。``symbol`` 是行键，
#: ``source`` 是该行实际供数源；嵌套的 ``ticks`` 摘要随首源整行保留，不参与补列。
QUOTE_COLUMNS: Tuple[str, ...] = (
    "price",
    "open",
    "high",
    "low",
    "previous_close",
    "prev_close",
    "change",
    "change_pct",
    "turnover_rate",
    "volume_ratio",
    "avg_price",
    "amount",
    "volume",
    "time",
    "minute_rows",
    "source",
)

#: 字段声明：盯盘实时行情、不落本地表（既有裁定：现价类不建本地层），``local_tier``
#: 显式留空——执行器第 0 级不去读一个不存在的本地表。行键是六位代码；主源缺票时
#: 由执行器按 ``extend_keys`` 让降级源补出新行，模块不再自己写一遍逐票降级。
_FIELD_DECL = FieldSpec(
    name=FIELD_QUOTE,
    module="monitor",
    sources=QUOTE_SOURCES,
    make_adapter=_make_quote_adapter,
    local_tier=None,
    key=("symbol",),
    columns=QUOTE_COLUMNS,
    extend_keys=("symbol",),
)


def register_field_spec() -> None:
    """登记盯盘行情字段；同名同对象幂等，注册表被清空后（测试）也能重新登记。"""
    register_field(_FIELD_DECL)


register_field_spec()


def _field_spec_for(chain: SourceChain, names: Any = None) -> FieldSpec:
    """按本次生效链收窄字段声明的源：注册表声明「支持哪些」，链回答「这一轮用哪些」。

    主源与降级源现在都是 ``monitor_quote.sources`` 里的普通源，逐票补缺由执行器完成。
    这里只做两件事：把这一轮的源名钉死（注入的降级段只占链上第一个降级位），以及在
    ``FUSION_AUTO_FAILOVER`` 关掉时截到第一级——与 ``run_chain`` 的急停语义一致。
    """
    register_field_spec()
    selected = tuple(names if names is not None else chain.names())
    if selected and not auto_failover_enabled():
        selected = selected[:1]
    return replace(
        get_field(FIELD_QUOTE),
        sources=selected,
        make_adapter=_quote_field_adapter,
    )


#: 中国标准时间与 UTC 的固定偏移（A 股无夏令时）。
CST_OFFSET = timedelta(hours=8)

#: 轮询用户的三个来源：盯盘条件、底座自选股、底座导入持仓。只用于拼表名，不接受外部输入。
_USER_SOURCES: Tuple[str, ...] = (
    "fusion_monitor_watch",
    "watchlist_items",
    "imported_portfolio_positions",
)


def parse_sessions(raw: Any) -> List[Tuple[time, time]]:
    """``0930-1130,1300-1500`` → ``[(09:30, 11:30), (13:00, 15:00)]``；非法片段跳过。

    传入的已经是解析结果（ :func:`session_state` 会把 ``windows`` 原样回传给
    :func:`in_session` ）时直接返回，不再走字符串解析：``str([(time(9,15), ...)])``
    里没有 ``-`` 分隔符，逐段都会被跳过并回落 ``DEFAULT_SESSIONS``，会让判定与上屏的
    ``windows`` 不一致。判据从严——只有元素全是 ``(time, time)`` 二元组才直接返回；
    空 list / 字符串 / None 仍走原逻辑。
    """
    if isinstance(raw, (list, tuple)) and raw:
        if all(
            isinstance(item, (list, tuple))
            and len(item) == 2
            and isinstance(item[0], time)
            and isinstance(item[1], time)
            for item in raw
        ):
            return [(start, end) for start, end in raw]
    text = str(raw or DEFAULT_SESSIONS)
    windows: List[Tuple[time, time]] = []
    for chunk in text.replace("；", ",").replace(";", ",").split(","):
        part = chunk.strip()
        if "-" not in part:
            continue
        start_raw, end_raw = part.split("-", 1)
        try:
            start = _parse_clock(start_raw)
            end = _parse_clock(end_raw)
        except ValueError:
            logger.warning("交易时段片段无法识别，已跳过：%s", part)
            continue
        if start < end:
            windows.append((start, end))
    return windows or parse_sessions(DEFAULT_SESSIONS)


def _parse_clock(raw: str) -> time:
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if len(digits) == 4:
        return time(int(digits[:2]), int(digits[2:]))
    if len(digits) == 3:
        return time(int(digits[:1]), int(digits[1:]))
    raise ValueError(f"时间格式无法识别：{raw}")


def market_now(now: Optional[datetime] = None) -> datetime:
    """统一到北京时间；传入的无时区时间按 UTC 处理。"""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc) + CST_OFFSET


def in_session(now: Optional[datetime] = None, sessions: Any = None) -> bool:
    """当前是否落在任一交易时段内（含边界分钟）。"""
    clock = market_now(now).time()
    for start, end in parse_sessions(sessions):
        if start <= clock <= end:
            return True
    return False


def session_state(now: Optional[datetime] = None, sessions: Any = None) -> Dict[str, Any]:
    """交易时段状态：供健康检查与前端徽章展示。"""
    windows = parse_sessions(sessions)
    clock = market_now(now)
    return {
        "in_session": in_session(now, windows),
        "windows": [f"{start.strftime('%H:%M')}-{end.strftime('%H:%M')}" for start, end in windows],
        "market_time": clock.strftime("%Y-%m-%d %H:%M:%S"),
    }


class ProviderQuoteSource:
    """按 vendor 顺序取实时行情：TDX 本地源优先，失败换公网源。"""

    def __init__(self, chain: Sequence[str] = QUOTE_CHAIN, registry: Any = None) -> None:
        self._chain = tuple(chain)
        self._registry = registry

    def _providers(self) -> Any:
        if self._registry is not None:
            return self._registry
        from tradingagents.dataflows.providers import build_default_registry

        return build_default_registry()

    def fetch(self, symbols: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """返回 ``{symbol: 行情快照}``；全部源都失败时返回空字典。

        逐源取到的行情按 ``symbol`` 行键合并：先到者优先、只补缺的标的，合并本身调
        执行器的 ``_stitch``（全仓唯一一份合并实现），本类不再写第二套逐票合并。
        """
        codes = [str(item).strip() for item in symbols if str(item).strip()]
        if not codes:
            return {}
        from fusion.adapters.field_executor import _stitch

        providers = self._providers()
        rows: List[Dict[str, Any]] = []
        for name in self._chain:
            provider = providers.get(name) if hasattr(providers, "get") else None
            if provider is None:
                continue
            try:
                payload = json.loads(provider.get_realtime_quotes(codes) or "{}")
            except Exception as exc:
                logger.warning("行情源 %s 取数失败：%s", name, type(exc).__name__)
                continue
            part: List[Dict[str, Any]] = []
            for symbol, quote in payload.items():
                if isinstance(quote, Mapping) and quote.get("price") is not None:
                    row = dict(quote)
                    row.setdefault("source", name)
                    row["symbol"] = _canonical(symbol)
                    part.append(row)
            if part:
                rows, _ = _stitch(
                    rows,
                    part,
                    ("symbol",),
                    QUOTE_COLUMNS,
                    new_row_columns=QUOTE_COLUMNS,
                )
            if len(rows) >= len(codes):
                break
        return {
            str(row.get("symbol")): {
                key: value for key, value in row.items() if key != "symbol"
            }
            for row in rows
        }


class ChainedQuoteSource:
    """主源 → 降级行情源：腾讯分钟线/逐笔优先，失败落到 TDX → akshare。

    与 :class:`ProviderQuoteSource` 暴露同一个 ``fetch(symbols)``，
    ``run_tick`` 只认这个接口，不关心行情到底来自哪一级。

    ``last_source`` / ``last_degraded`` / ``last_missing`` 都是**每一轮**的读数，
    在 ``fetch`` 进门处一律清空：早退（标的清单为空）与取数抛异常这两种情形下，
    调用方读到的必须是「这一轮没取到」，不许沿用上一轮的成功值与缺口名单。
    """

    def __init__(
        self,
        chain: Any = None,
        registry: Any = None,
        fallback: Any = None,
    ) -> None:
        self._chain = chain
        self._registry = registry
        self._fallback = fallback
        self.last_source = ""
        self.last_degraded = False
        #: 本轮主源明确说「取不到」的标的：与「没点名」分开，避免静默丢弃。
        self.last_missing: List[str] = []

    @property
    def chain(self) -> Any:
        """生效链：显式注入优先，其次全局链 ∩ 本字段支持源，交集为空回退模块链。

        全局链未配置时 :func:`resolve_sources` 用出厂链，交集即
        ``monitor_tencent → tdx → cn_akshare``，与模块出厂声明逐条一致。
        全局链一个盯盘源都不含时回退到 :func:`build_chain` 的模块链，不报错。
        """
        if self._chain is not None:
            return self._chain
        names = resolve_sources(_FIELD_DECL)
        if names:
            return SourceChain(module="monitor", primary=names[0], fallbacks=names[1:])
        return build_chain("monitor")

    @property
    def registry(self) -> Any:
        if self._registry is None:
            from .quotes import build_registry

            self._registry = build_registry()
        return self._registry

    def reset_round(self) -> None:
        """清空上一轮的来源、降级标记与缺口名单：三个字段都是每一轮的读数。

        取数之前调它（:meth:`fetch` 自己进门就调一次，调用方另带取数对象时由
        :func:`_reset_readings` 调），否则对象上留着的是上一轮的读数。
        """
        self.last_source = ""
        self.last_degraded = False
        self.last_missing = []

    def readings(self) -> Dict[str, Any]:
        """这一轮的三个读数；取数对象对外只经这一处交出读数。"""
        return {
            "source_used": self.last_source,
            "degraded": self.last_degraded,
            "missing": list(self.last_missing),
        }

    def fetch(self, symbols: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        # 清空放在早退之前：标的清单为空的一轮同样是「这一轮没取到」，沿用上一轮的
        # source 与缺口名单会让调用方读到一份不存在的事实。
        self.reset_round()
        codes = [str(item).strip() for item in symbols if str(item).strip()]
        if not codes:
            return {}
        chain = self.chain
        names = tuple(chain.names())
        if self._fallback is not None and chain.primary and chain.fallbacks:
            # 注入的降级段是一个整体（测试与定点复核的注入口）：只占链上第一个降级位，
            # 逐票补缺仍由执行器在这两级之间完成，不在模块里再写一遍按票合并。
            names = tuple(name for name in names if name == chain.primary) + tuple(
                chain.fallbacks[:1]
            )
        spec = _field_spec_for(chain, names)
        #: 主源异常原文：执行器只留类别与类名，主源点名的缺口标的只有原对象还带着。
        errors: Dict[str, BaseException] = {}
        #: 源自己点名的缺口（``MISSING_KEY``）：从载荷里剥出来，按六位代码口径汇总。
        missing_hints: List[str] = []
        #: 不是映射的行情节点：原样带回，不塞进缝合列。
        extra: Dict[str, Any] = {}
        requested = [(_quote_key(code),) for code in codes if _quote_key(code)]
        from fusion.adapters.field_executor import fetch_field, run_sync

        outcome = run_sync(
            fetch_field(
                spec,
                {
                    "symbols": list(codes),
                    "registry": self._source_registry(chain, names),
                    "errors": errors,
                    "quote_missing": missing_hints,
                    "quote_extra": extra,
                    # 行集上限：本轮要问的标的全部出现后，执行器就不再为「补新行」白跑后面。
                    "requested_keys": requested,
                    # 生产路径允许按源名现造 TDX / akshare 降级源；注入降级段时关掉。
                    "allow_default_adapters": self._fallback is None,
                    # 注入的降级段是替身，不按它名字上的凭据门槛跳过。
                    "credential_exempt": (
                        (chain.fallbacks[0],)
                        if self._fallback is not None and chain.fallbacks
                        else ()
                    ),
                },
            ),
            thread_name="monitor-field-fetch",
        )
        #: 本轮点名要问的标的（六位代码）：返回体只留这些，降级源多回的缺口外标的不写进来。
        wanted = {_quote_key(code) for code in codes if _quote_key(code)}
        quotes: Dict[str, Any] = {}
        for row in outcome.rows:
            code = _canonical(row.get("symbol"))
            if not code or code not in wanted:
                continue
            quotes[code] = {key: value for key, value in row.items() if key != "symbol"}
        for code, value in extra.items():
            if code in wanted:
                quotes.setdefault(code, value)
        # 主源在异常里点名的缺口 + 载荷里剥出来的缺口 + 「本轮要问却没拿到」的标的。
        primary_named: List[str] = []
        if chain.primary:
            failure = errors.get(chain.primary)
            if isinstance(failure, FusionError):
                primary_named = _named_missing(failure)
        for item in missing_hints:
            key = _quote_key(item)
            if key:
                primary_named.append(key)
        covered = {_canonical(key) for key in quotes}
        # 主源点名但降级源已经补上的标的，不再算缺口。
        primary_named = [key for key in primary_named if key not in covered]
        missing = [
            key
            for key in dict.fromkeys(_quote_key(code) for code in codes)
            if key and key not in covered
        ]
        self.last_missing = list(dict.fromkeys(primary_named + missing))

        # 降级段的异常原文由执行器收在 errors 里；模块这一层补一条带上下文的日志：
        # 适配器自己写错要留完整栈，上游失败只留一行 warning（与链上同一把尺子）。
        for name, exc in errors.items():
            if chain.primary and name == chain.primary:
                continue
            if not isinstance(exc, UPSTREAM_EXCEPTIONS) or defect_cause(exc) is not None:
                logger.exception(
                    "盯盘降级段补缺口失败（%s），属适配器缺陷", type(exc).__name__
                )
            else:
                logger.warning("盯盘降级段补缺口失败：%s", type(exc).__name__)
        used = _quote_sources(quotes) if quotes else []
        if used:
            self.last_source = ",".join(used)
        elif quotes:
            self.last_source = ",".join(
                outcome.stitched_from or ((chain.primary,) if chain.primary else ())
            )
        else:
            # 一条行情都没交出去：来源照实留空，不许把「试过的主源」写成「供数的来源」。
            self.last_source = ""
        primary_supplied = bool(
            chain.primary and (chain.primary in outcome.stitched_from or chain.primary in used)
        )
        self.last_degraded = bool(quotes) and bool(chain.primary) and (
            not primary_supplied
            or any(name != chain.primary for name in used)
        )
        self._remember(chain, outcome, quotes, primary_supplied, used)
        return quotes

    def _source_registry(self, chain: Any, names: Sequence[str]) -> Any:
        """执行器看到的源表：注入降级段时把它的名字挂到链上第一个降级位上。"""
        if self._fallback is None or not chain.fallbacks:
            return self.registry
        fallback_name = chain.fallbacks[0]
        base = self.registry
        injected = self._fallback

        class _InjectedFallbackMap:
            def get(self, name: str) -> Any:
                if name == fallback_name:
                    return injected
                getter = getattr(base, "get", None)
                return getter(name) if callable(getter) else None

        return _InjectedFallbackMap()

    def _remember(
        self,
        chain: Any,
        outcome: Any,
        quotes: Mapping[str, Any],
        primary_supplied: bool,
        used: Sequence[str],
    ) -> None:
        """运行态只记这一轮真实发生的事：主源命中 / 主源残缺 / 降级供数 / 全轮失败。"""
        if not quotes:
            remember_failure(chain)
            return
        if not chain.primary:
            remember_degraded(chain, source_used=self.last_source, provider_used=self.last_source)
            return
        if self.last_degraded:
            providers = ",".join(name for name in used if name != chain.primary)
            remember_degraded(
                chain,
                source_used=self.last_source,
                provider_used=providers or self.last_source,
            )
            return
        if self.last_missing:
            remember_partial_primary(
                chain, source_used=self.last_source, provider_used=chain.primary
            )
            return
        remember(
            ChainOutcome(
                chain=SourceChain(
                    module=chain.module, primary=chain.primary, fallbacks=()
                ),
                payload={},
                provider_used=chain.primary,
                source_used=self.last_source,
                degraded=False,
                attempts=list(getattr(outcome, "attempts", None) or ()),
                role=ROLE_PRIMARY,
            )
        )


def _reset_readings(fetcher: Any) -> None:
    """取数之前清掉对象上的上一轮读数：读数归零由 tick 自己保证。

    读数写在取数对象上，取数之前不先清，读侧拿到的就是上一轮留下的缺口名单——
    「这一轮的读数」只在对象自己进门时清一次是不够的：调用方注入的取数对象未必这样做。
    ``reset_round()`` 是对象自己的清法，有就交给它；没有就由这里把三个字段直接归零，
    不要求注入方必须声明这个钩子——否则一个只有 ``last_*`` 属性的对象，本轮报的就是上一轮的事。
    """
    reset = getattr(fetcher, "reset_round", None)
    if callable(reset):
        reset()
        return
    # 只写对象上真有的字段：读侧对缺字段同样是「取不到就用默认值」，写侧不许比读侧更挑。
    for name, blank in (("last_source", ""), ("last_degraded", False), ("last_missing", [])):
        if hasattr(fetcher, name):
            setattr(fetcher, name, blank)


def _round_readings(fetcher: Any = None) -> Dict[str, Any]:
    """这一轮的三项取数读数：来源、是否降级、还没补上的缺口。

    写入点只留这一处，读侧也只经这里读。没有取数的一轮（注入行情、开关关闭、非交易时段）
    同样有读数：空来源、未降级、无缺口。三个字段都是默认值时也不许省掉——
    省掉之后「这一轮没取数」与「取到了且没降级」在上屏字典里长得一模一样。
    """
    reader = getattr(fetcher, "readings", None)
    payload: Any = reader() if callable(reader) else None
    if not isinstance(payload, Mapping):
        payload = {
            "source_used": getattr(fetcher, "last_source", ""),
            "degraded": getattr(fetcher, "last_degraded", False),
            "missing": getattr(fetcher, "last_missing", ()),
        }
    missing = payload.get("missing")
    return {
        "source_used": str(payload.get("source_used") or ""),
        "degraded": bool(payload.get("degraded")),
        "missing": list(missing) if isinstance(missing, (list, tuple, set)) else [],
    }


def _quote_key(symbol: Any) -> str:
    """缺口标的统一成行情键口径的六位代码；不是代码的入参返回空串。

    主源点名的缺口在 ``details`` 里本来就有两种写法：``missing`` 是带交易所前缀的请求代码
    （``sh600519``，这个形状被既有断言钉住），``unreadable`` 是段外代码的六位本体
    （``700001``）。异常路径原样收下来，``last_missing`` 就与成功路径（六位）成了两套键，
    同一条缺口在两个入口读出来不是同一个值；下游按六位比对补没补上时一律对不上。
    """
    text = str(symbol or "").strip()
    if not text:
        return ""
    from . import quotes as quotes_mod

    code = quotes_mod.tencent_code(text)
    if code:
        return code[2:]
    from fusion.picker.sources import normalize_code

    return normalize_code(text)


def _named_missing(exc: FusionError) -> List[str]:
    """主源在异常里点名的缺口标的：逐级 ``attempts[*]["gap"]`` 与异常明细都要读。

    主源整轮取空时缺口先写进适配器自己的 ``FusionError.details``（``missing`` +
    ``unreadable``，见 :mod:`fusion.monitor.quotes`），链上那一层再把它归到该级的尝试
    记录上。字段执行器不替我们归并异常，交回的是原始异常：这种形态下只有 ``missing`` /
    ``unreadable`` 两个键，没有 ``attempts``，所以两处都读。

    主源一条行情都没给、降级段又只补到一部分时，剩下的标的不会因为「只读了 message」而消失。
    返回值与成功路径同一套键（六位代码）：两种写法先归一，再按归一后的键去重。
    """
    details = exc.details if isinstance(exc.details, Mapping) else {}
    attempts = details.get("attempts") or ()
    candidates: List[Any] = []
    for item in attempts if isinstance(attempts, (list, tuple)) else ():
        if isinstance(item, Mapping):
            candidates.extend(item.get("gap") or ())
    # 原始适配器异常直接带 ``missing`` / ``unreadable``（没有 attempts 那一层）。
    candidates.extend(named_gap(details))
    named: List[str] = []
    for symbol in candidates:
        key = _quote_key(symbol)
        if key and key not in named:
            named.append(key)
    return named


def _quote_sources(quotes: Mapping[str, Any]) -> List[str]:
    """这一轮行情实际用到哪些源：逐个标的看 ``source``，去重保序。

    只看第一条会把混合来源报成单源：``ProviderQuoteSource`` 是逐标的合并的
    （TDX 先给一部分标的，akshare 只补其余），首条来自哪一级并不代表整轮只用了那一级，
    ``source_used`` 与健康检查里的 ``last_source`` 都会因此少报。
    """
    names: List[str] = []
    for value in quotes.values():
        name = value.get("source") if isinstance(value, Mapping) else ""
        text = str(name or "").strip()
        if text and text not in names:
            names.append(text)
    return names


def _canonical(symbol: Any) -> str:
    text = str(symbol or "").strip().upper()
    digits = "".join(ch for ch in text if ch.isdigit())
    return digits[:6] if len(digits) >= 6 else text


def _distinct_users(engine: Any = None) -> List[str]:
    """库里出现过的用户（盯盘条件 / 自选股 / 导入持仓，任一来源即算）。"""
    from fusion import db as fusion_db

    seen: List[str] = []
    known: set = set()
    for table in _USER_SOURCES:
        try:
            rows = fusion_db.fetch_all(f"SELECT DISTINCT user_id FROM {table}", engine=engine)
        except Exception as exc:
            logger.warning("读取 %s 的用户失败：%s", table, type(exc).__name__)
            continue
        for row in rows:
            uid = str(row.get("user_id") or "")
            if uid and uid not in known:
                known.add(uid)
                seen.append(uid)
    return seen


def _base_error_note() -> str:
    """底座读取失败的说明片段：按**实际失败的那几张表**拼，不一律说成「自选股」。"""
    subjects: List[str] = []
    for part in base_error().split("；"):
        subject = part.split("（")[0].strip()
        if subject and subject not in subjects:
            subjects.append(subject)
    return "、".join(subjects)


def run_tick(
    user_id: Optional[str] = None,
    quotes: Optional[Mapping[str, Mapping[str, Any]]] = None,
    engine: Any = None,
    router: Any = None,
    now: Optional[datetime] = None,
    live: Optional[bool] = None,
    auto_execute: Optional[bool] = None,
    source: Any = None,
    note_writer: Any = None,
) -> Dict[str, Any]:
    """跑一轮盯着：默认全部开关关闭时只返回状态，不读库、不发请求。"""
    reset_base_error()
    config = get_config()
    sessions = configured_sessions()
    interval = config.get_int("FUSION_MONITOR_INTERVAL_SEC", DEFAULT_INTERVAL_SEC)
    state = session_state(now, sessions)
    result: Dict[str, Any] = {
        "status": "ok",
        "task_type": TASK_TYPE,
        "interval_sec": interval,
        "session": state,
        "users": 0,
        "scanned": 0,
        "triggered": 0,
        "skipped": 0,
        "events": [],
        "channels": {},
        "base_error": "",
        # 三项取数读数的初值，正式发布由 :func:`_round_readings` 一处完成：
        # 没有取数的一轮也是「空来源、未降级、无缺口」，不是「这一轮没这几个字段」。
        "source_used": "",
        "degraded": False,
        # 主源明说取不到的标的：与「没点名」分开报，调用方不必去比对两个集合。
        "missing": [],
        "message": "",
    }
    if not config.enabled("monitor"):
        result.update({"status": "disabled", "message": "融合盯盘模块未启用，本轮不执行盯盘"})
        return result
    if not state["in_session"]:
        result.update({"status": "closed", "message": "非交易时段，本轮不轮询"})
        return result

    users = [str(user_id)] if user_id else _distinct_users(engine)
    result["users"] = len(users)
    if not users:
        result.update({"status": "empty", "message": "没有需要盯盘的标的"})
        return result

    live_switch = config.get_bool("FUSION_MONITOR_LIVE", False) if live is None else bool(live)
    auto_switch = config.get_bool("FUSION_AUTO_EXECUTE", False) if auto_execute is None else bool(auto_execute)

    # 按用户分组再逐组扫：拍平成一张表之后「这条是谁的」只能靠 watch 自己带着的 user_id
    # 反推，发通知那一步就再也不知道该发给谁。分组只改取数形状，不改扫描总量。
    grouped: List[Tuple[str, List[Dict[str, Any]]]] = [
        (uid, effective_watches(uid, engine=engine)) for uid in users
    ]
    watches: List[Dict[str, Any]] = [watch for _uid, items in grouped for watch in items]
    result["scanned"] = len(watches)
    if not watches:
        reason = base_error()
        if reason:
            # 底座读不出来时「一只都没扫到」不等于「用户没配标的」：显式降级并告知。
            result.update(
                {
                    "status": "degraded",
                    "base_error": reason,
                    "message": f"没有需要盯盘的标的（{_base_error_note()}，本轮未覆盖兜底标的）",
                }
            )
            return result
        result.update({"status": "empty", "message": "没有需要盯盘的标的"})
        return result

    snapshot: Dict[str, Mapping[str, Any]] = dict(quotes or {})
    if not snapshot:
        if not live_switch:
            result.update(
                {
                    "status": "disabled",
                    "message": "实采开关未开启，本轮不取行情",
                }
            )
            return result
        fetcher = source if source is not None else ChainedQuoteSource()
        _reset_readings(fetcher)
        try:
            snapshot = dict(fetcher.fetch(sorted({str(item["symbol"]) for item in watches})) or {})
        except Exception as exc:
            logger.warning("盯盘取行情失败：%s", type(exc).__name__)
            result.update({"status": "degraded", "message": f"行情取数失败：{type(exc).__name__}"})
            return result
        # 降级只写进返回体与健康检查，前端不做任何提示（Boss 2026-11-04 定）。
        result.update(_round_readings(fetcher))

    for uid, user_watches in grouped:
        for watch in user_watches:
            quote = snapshot.get(_canonical(watch.get("symbol"))) or snapshot.get(str(watch.get("symbol")))
            if not quote:
                result["skipped"] += 1
                continue
            evaluation = condition.evaluate(watch, quote)
            price = quote.get("price")
            if evaluation.hits:
                # 命中就按 ``uid`` 落事件、按 ``uid`` 私发：这条标的是谁的，通知就发给谁。
                outcome = alert.record_events(
                    uid,
                    watch,
                    evaluation.hits,
                    quote,
                    router=router,
                    now=now,
                    auto_execute_enabled=auto_switch,
                    note_writer=note_writer,
                    engine=engine,
                )
                result["triggered"] += 1
                result["events"].extend(outcome["events"])
                result["channels"].update(outcome["channels"])
                if watch.get("persisted") and outcome["channels"]:
                    update_runtime(
                        watch.get("id"),
                        engine=engine,
                        last_price=price,
                        notified_at=datetime.now(timezone.utc).isoformat(),
                    )
            elif watch.get("persisted") and price is not None:
                update_runtime(watch.get("id"), engine=engine, last_price=price)
    result["message"] = f"扫描 {result['scanned']} 条配置，命中 {result['triggered']} 条"
    if result["degraded"]:
        result["message"] += f"（行情已降级到 {result['source_used'] or '备用源'}）"
    if result["missing"]:
        # ``degraded`` 只说「降级源在供数」，缺口补不补得上它是另一件事：还缺几只必须写进
        # 这一轮的说明里，否则只读这句话的人会把一份残缺的行情当成完整的一轮。
        result["message"] += (
            f"（{len(result['missing'])} 只标的没取到行情：{'、'.join(result['missing'])}）"
        )
    reason = base_error()
    if reason:
        # 降级继续、不判整体失败；但本轮少覆盖了兜底标的这件事必须说出来。
        result["status"] = "degraded"
        result["base_error"] = reason
        result["message"] += f"（{_base_error_note()}，本轮未覆盖兜底标的）"
    return result


def configured_interval() -> int:
    """当前生效的轮询间隔（秒）：``FUSION_MONITOR_INTERVAL_SEC``，读不到用默认值。"""
    return get_config().get_int("FUSION_MONITOR_INTERVAL_SEC", DEFAULT_INTERVAL_SEC)


def configured_sessions() -> str:
    """当前生效的交易时段文本：``FUSION_MONITOR_SESSION``，读不到用默认值。"""
    return get_config().get_str("FUSION_MONITOR_SESSION", DEFAULT_SESSIONS)


def configured_windows() -> Tuple[Tuple[Tuple[int, int], Tuple[int, int]], ...]:
    """当前生效的交易时段，供派发器判定窗口（与 :func:`configured_sessions` 同源）。"""
    return tuple(
        ((start.hour, start.minute), (end.hour, end.minute))
        for start, end in parse_sessions(configured_sessions())
    )


def register(registry: Any = None) -> Any:
    """把 ``fusion_monitor_tick`` 登记进底座任务类型注册表（导入本模块时执行一次）。

    同时把「派发间隔」与「交易时段」的取数函数交给派发器：调度包不导入业务模块
    （依赖方向单一），这两项读哪个配置键由本侧注入，派发器只在派发前调用。
    """
    if registry is None:
        import scheduler as base_scheduler

        registry = base_scheduler
    registry.register_task_handler(TASK_TYPE, run_tick)
    from scheduler import fusion_dispatch

    fusion_dispatch.register_interval_resolver(TASK_TYPE, configured_interval)
    fusion_dispatch.register_window_resolver(TASK_TYPE, configured_windows)
    return registry


register()


__all__ = [
    "ChainedQuoteSource",
    "DEFAULT_INTERVAL_SEC",
    "DEFAULT_SESSIONS",
    "FIELD_QUOTE",
    "ProviderQuoteSource",
    "TASK_TYPE",
    "configured_interval",
    "configured_sessions",
    "configured_windows",
    "in_session",
    "parse_sessions",
    "register",
    "register_field_spec",
    "run_tick",
    "session_state",
]
