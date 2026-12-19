"""龙虎榜取数：数据源适配器、交易日解析、当日抓取 → 落库 → 打分编排。

取数调度一律走统一字段执行器（``fusion.adapters.field_executor.fetch_field``）：
本模块只声明字段支持哪些源、每个源怎么造适配器，按全局链逐级降级、空表按本级失败
换源、逐级留痕都由执行器完成；适配器内部仍只实现 ``_fetch``，开关判定、限流、重试、
错误码归一在适配器基类完成。

源内实现一行未改，换的只是调度层。源选择仍由 :func:`load_source_chain` 回答（入参 →
全局链 → 模块旧链 → 出厂默认），执行器再按全局链的顺序取舍与排序。
数据源全链失败时本模块降级为空结果并记日志，不把异常抛给前端。
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Mapping, Optional, Sequence

from fusion import db
from fusion.adapters import (
    ChainOutcome,
    FusionAdapter,
    FusionAdapterRegistry,
    FusionError,
    FusionErrorCode,
    SourceChain,
    auto_failover_enabled,
    build_chain,
    chain_from_csv,
    fallbacks_key,
    primary_key,
    remember,
    remember_failure,
    remember_partial_primary,
    role_from_chain,
    split_names,
)
from fusion.adapters.chain import resolve_sources
from fusion.adapters.errors import error_text
from fusion.adapters.field_spec import FieldSpec, get_field, register_field
from fusion.trading_days import is_trade_day, normalize_trade_date, resolve_trade_date

if TYPE_CHECKING:  # 仅类型标注；执行器在真正取数时才导入（见 fetch 内的说明）
    from fusion.adapters.field_executor import FieldOutcome

from . import score as score_mod
from . import seat as seat_mod
from .exchange import ExchangeLhbAdapter, lhb_sort_key, market_label

logger = logging.getLogger(__name__)

LHB_TABLE = "fusion_longhubang"

#: 本字段支持的取数源；生效顺序由全局链决定，这里只声明「有哪些」。
LHB_SOURCES: Sequence[str] = ("lhb_exchange", "lhb_akshare", "lhb_tushare")

#: 字段名：字段注册表里的键，也是执行器 ``get_field`` 的入参。
FIELD_DAILY = "longhubang.daily"

DEFAULT_CHAIN = "lhb_akshare,lhb_tushare"
CHAIN_KEY = "FUSION_LONGHUBANG_CHAIN"
TOP_N_KEY = "FUSION_LONGHUBANG_TOP_N"
DEFAULT_TOP_N = 20
MAX_TOP_N = 100

DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_longhubang (
        id         INTEGER NOT NULL AUTO_INCREMENT,
        trade_date VARCHAR(191) NOT NULL,
        symbol     VARCHAR(191) NOT NULL,
        name       TEXT,
        seat       VARCHAR(191),
        buy_amt    REAL,
        sell_amt   REAL,
        net_amt    REAL,
        reason     TEXT,
        source     VARCHAR(32),
        updated_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
        UNIQUE(trade_date, symbol, seat),
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE INDEX idx_fusion_lhb_symbol ON fusion_longhubang(symbol)
    """,
    """
    CREATE INDEX idx_fusion_lhb_day ON fusion_longhubang(trade_date)
    """,
)

#: 席位表写入列（顺序即插入列序）。
SEAT_COLUMNS: Sequence[str] = (
    "trade_date",
    "symbol",
    "name",
    "seat",
    "buy_amt",
    "sell_amt",
    "net_amt",
    "reason",
    "source",
    "updated_at",
)

STATUS_SUCCESS = "success"
STATUS_EMPTY = "empty"
STATUS_DEGRADED = "degraded"
STATUS_CLOSED = "closed"


def set_engine(engine: Any) -> None:
    db.set_engine(engine)


def get_engine() -> Any:
    return db.get_engine()


def ensure_schema(engine: Any = None) -> Any:
    """建表。表的最终形态由建表语句决定，不再为已存在的旧表补列。"""
    return db.ensure_schema(DDL, engine)


def _amount(value: Any) -> float:
    """取一格金额：读不出 / ``NaN`` / ``±inf`` 一律记 0（席位当日只买不卖时卖出额就是 0）。

    解析只在 :func:`fusion.db.finite_number` 一处，这里只决定「读不出来怎么落」。
    """
    number = db.finite_number(value)
    return 0.0 if number is None else number


def _symbol(value: Any) -> str:
    text = str(value or "").strip()
    if "." in text:
        text = text.split(".", 1)[0]
    digits = "".join(ch for ch in text if ch.isdigit())
    return digits.zfill(6) if digits else ""


class AkshareLhbAdapter(FusionAdapter):
    """akshare 龙虎榜通道：全市场榜单 + 逐标的买卖席位明细。"""

    name = "lhb_akshare"
    module = "longhubang"

    def __init__(self, *args: Any, loader: Any = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._loader = loader

    @property
    def loader(self) -> Any:
        if self._loader is None:
            import akshare as ak

            self._loader = ak
        return self._loader

    def health(self) -> Dict[str, Any]:
        payload = super().health()
        payload["source"] = "akshare.stock_lhb_detail_em"
        return payload

    def _fetch(
        self, trade_date: str, top_n: int = DEFAULT_TOP_N, include_seats: bool = True
    ) -> Dict[str, Any]:
        from tradingagents.dataflows.providers.cn_akshare_provider import AKSHARE_CALL_LOCK

        ak = self.loader
        compact = normalize_trade_date(trade_date).replace("-", "")
        with AKSHARE_CALL_LOCK:
            frame = ak.stock_lhb_detail_em(start_date=compact, end_date=compact)
        stocks = _stock_rows(frame)
        if not stocks:
            return {"source": self.name, "records": [], "stocks": []}
        picked = sorted(stocks, key=lhb_sort_key)[: max(1, int(top_n))]
        records: List[Dict[str, Any]] = []
        if include_seats:
            for item in picked:
                records.extend(_akshare_seats(ak, item["symbol"], compact, item))
        return {"source": self.name, "records": records, "stocks": picked}


class TushareLhbAdapter(FusionAdapter):
    """tushare 龙虎榜通道：榜单 + 营业部明细，作为 akshare 的备选源。"""

    name = "lhb_tushare"
    module = "longhubang"

    def __init__(self, *args: Any, provider: Any = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._provider = provider

    @property
    def provider(self) -> Any:
        if self._provider is None:
            from tradingagents.dataflows.providers.tushare_provider import TushareProvider

            self._provider = TushareProvider()
        return self._provider

    def health(self) -> Dict[str, Any]:
        payload = super().health()
        payload["configured"] = bool(getattr(self.provider, "configured", False))
        return payload

    def _fetch(
        self, trade_date: str, top_n: int = DEFAULT_TOP_N, include_seats: bool = True
    ) -> Dict[str, Any]:
        if not getattr(self.provider, "configured", False):
            raise FusionError(
                FusionErrorCode.NOT_CONFIGURED, "tushare 未配置 token", provider=self.name
            )
        try:
            api = self.provider._pro()
        except NotImplementedError as exc:
            raise FusionError(
                FusionErrorCode.NOT_CONFIGURED, str(exc), provider=self.name
            ) from exc
        compact = normalize_trade_date(trade_date).replace("-", "")
        listing = api.top_list(trade_date=compact)
        stocks = _stock_rows(listing, symbol_field="ts_code", date_field="trade_date")
        if not stocks:
            return {"source": self.name, "records": [], "stocks": []}
        picked = sorted(stocks, key=lhb_sort_key)[: max(1, int(top_n))]
        records: List[Dict[str, Any]] = []
        if include_seats:
            inst = api.top_inst(trade_date=compact)
            records = _tushare_seats(inst, {item["symbol"] for item in picked}, trade_date)
        return {"source": self.name, "records": records, "stocks": picked}


def _stock_rows(
    frame: Any,
    symbol_field: str = "代码",
    date_field: str = "上榜日",
) -> List[Dict[str, Any]]:
    """把榜单原始表转成统一字段；缺列按空值处理，不抛异常。"""
    if frame is None or getattr(frame, "empty", True):
        return []
    rows: List[Dict[str, Any]] = []
    for record in frame.to_dict(orient="records"):
        symbol = _symbol(record.get(symbol_field))
        if not symbol:
            continue
        # 买卖两列分开记「读到数」与「记成 0」：净额缺列时要靠这两列派生，
        # 而 ``_amount`` 把缺列映射成 0.0，读完就分不出「真的 0」与「这一列没有」。
        buy_value = _optional(record.get("龙虎榜买入额", record.get("l_buy")))
        sell_value = _optional(record.get("龙虎榜卖出额", record.get("l_sell")))
        buy = 0.0 if buy_value is None else buy_value
        sell = 0.0 if sell_value is None else sell_value
        turnover = _optional(record.get("龙虎榜成交额", record.get("l_amount")))
        if turnover is None:
            # 成交额列不在时用买卖合计顶上：这一行自己带着交易所给的金额，仍是已知读数。
            turnover = round(buy + sell, 2) if (buy or sell) else None
        net_value = _optional(record.get("龙虎榜净买额", record.get("net_amount")))
        if net_value is None and (buy_value is not None or sell_value is not None):
            # 源给了买卖、没给净额：净额就是这两列的差，与席位合计回填、五维打分同一个口径。
            # 缺列按 0 记会让排序键拿 abs(0) 把这行按到榜尾，再被 top_n 直接截掉。
            net_value = round(buy - sell, 2)
        rows.append(
            {
                "trade_date": normalize_trade_date(record.get(date_field)) or "",
                "symbol": symbol,
                "name": str(record.get("名称") or record.get("name") or "").strip(),
                "reason": str(record.get("上榜原因") or record.get("reason") or "").strip(),
                "pct_chg": _optional(record.get("涨跌幅", record.get("pct_change"))),
                "turnover": _optional(record.get("换手率", record.get("turnover_rate"))),
                "close": _optional(record.get("收盘价", record.get("close"))),
                "buy_amt": buy,
                "sell_amt": sell,
                "net_amt": 0.0 if net_value is None else net_value,
                "turnover_amount": turnover,
                # 排序键按金额是否已知分段：不标这一位，净额真实为 0 的行会被当成缺值。
                # 净额读不出来（既没有净额列、也没有买卖列）同样进缺值段，按成交额排。
                "amount_missing": turnover is None or net_value is None,
            }
        )
    return rows


def _optional(value: Any) -> Optional[float]:
    """千分位与空值都能读；读不出 / ``NaN`` / ``±inf`` 返回 ``None``（缺值不拿 0 顶替）。

    与 :func:`_amount` 只差落点，解析共用 :func:`fusion.db.finite_number` 这一份实现。
    """
    return db.finite_number(value)


def _akshare_seats(ak: Any, symbol: str, compact: str, stock: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """单个标的的买卖席位明细；接口无数据时退回当日汇总行。"""
    from tradingagents.dataflows.providers.cn_akshare_provider import AKSHARE_CALL_LOCK

    rows: List[Dict[str, Any]] = []
    for flag in ("买入", "卖出"):
        try:
            with AKSHARE_CALL_LOCK:
                frame = ak.stock_lhb_stock_detail_em(symbol=symbol, date=compact, flag=flag)
        except Exception as exc:
            logger.warning("席位明细取数失败 %s %s：%s", symbol, flag, exc)
            continue
        if frame is None or getattr(frame, "empty", True):
            continue
        for record in frame.to_dict(orient="records"):
            seat_name = str(record.get("交易营业部名称") or "").strip()
            if not seat_name:
                continue
            buy = _amount(record.get("买入金额"))
            sell = _amount(record.get("卖出金额"))
            rows.append(
                {
                    "trade_date": stock["trade_date"],
                    "symbol": symbol,
                    "name": stock["name"],
                    "seat": seat_name,
                    "buy_amt": buy,
                    "sell_amt": sell,
                    "net_amt": _amount(record.get("净额")) or (buy - sell),
                    "reason": stock["reason"],
                }
            )
    if rows:
        return rows
    return [_aggregate_row(stock)]


def _aggregate_row(stock: Mapping[str, Any]) -> Dict[str, Any]:
    """无席位明细时的标的级汇总行（seat 为空串，表示未拆分到营业部）。"""
    return {
        "trade_date": stock["trade_date"],
        "symbol": stock["symbol"],
        "name": stock["name"],
        "seat": "",
        "buy_amt": _amount(stock.get("buy_amt")),
        "sell_amt": _amount(stock.get("sell_amt")),
        "net_amt": _amount(stock.get("net_amt")),
        "reason": stock["reason"],
    }


def _tushare_seats(
    frame: Any, symbols: Iterable[str], trade_date: str
) -> List[Dict[str, Any]]:
    if frame is None or getattr(frame, "empty", True):
        return []
    wanted = {str(item) for item in symbols}
    rows: List[Dict[str, Any]] = []
    for record in frame.to_dict(orient="records"):
        symbol = _symbol(record.get("ts_code"))
        if symbol not in wanted:
            continue
        seat_name = str(record.get("exalter") or "").strip()
        if not seat_name:
            continue
        buy = _amount(record.get("buy"))
        sell = _amount(record.get("sell"))
        rows.append(
            {
                "trade_date": normalize_trade_date(trade_date),
                "symbol": symbol,
                "name": "",
                "seat": seat_name,
                "buy_amt": buy,
                "sell_amt": sell,
                "net_amt": _amount(record.get("net_buy")) or (buy - sell),
                "reason": "",
            }
        )
    return rows


# ---------------------------------------------------------------------------
# 字段声明与各源适配器：统一执行器按全局链调度，本模块只回答「哪个源怎么造」
# ---------------------------------------------------------------------------


def _adapter_for(
    name: str,
    loader: Any = None,
    provider: Any = None,
    exchange_http: Any = None,
) -> Optional[FusionAdapter]:
    """源名 → 适配器实例；三个源的内部取数实现一行未改，这里只把构造点收成一处。"""
    if name == "lhb_exchange":
        return ExchangeLhbAdapter(http=exchange_http)
    if name == "lhb_akshare":
        return AkshareLhbAdapter(loader=loader)
    if name == "lhb_tushare":
        return TushareLhbAdapter(provider=provider)
    return None


class _LhbFieldAdapter:
    """字段执行器认的适配器：一次返回某一源的整份载荷。

    这里的「一行」是一份源载荷，不是一条席位：龙虎榜一个源的产出是
    ``{stocks, records, warnings, missing_markets, ...}`` 一整包，拆成行会把
    「缺半个市场」「哪几只票没取到席位」这些元信息丢掉。执行器只判空与成败，
    载荷原样交回编排层。

    空榜按本级失败返回空表（不把「这一级没取到人」当成取数成功）；主源只覆盖
    半个市场（载荷自带 ``degraded``）是残缺而不是空，仍原样交回，缺口不能被吞掉。
    """

    def __init__(self, source: str) -> None:
        self.name = source

    def fetch(self, ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
        try:
            adapter = _source_adapter(self.name, ctx)
            if adapter is None:
                raise FusionError(
                    FusionErrorCode.PROVIDER_UNAVAILABLE,
                    f"龙虎榜源 {self.name} 未注册",
                    provider=self.name,
                )
            payload = adapter.fetch(
                ctx.get("trade_date"),
                ctx.get("top_n"),
                bool(ctx.get("include_seats", True)),
            )
        except Exception as exc:  # noqa: BLE001 - 照旧抛给执行器降级，原文另存一份给回执
            # 执行器的 attempts 只记失败类别与异常类名；运营端页面读的是 message，
            # 这里把每一级的原始错误文本按源名捎回编排层（仅本次取数有效）。
            failures = ctx.get("failures")
            if isinstance(failures, dict):
                raw = exc.message if isinstance(exc, FusionError) else str(exc)
                failures[self.name] = error_text(exc, raw=raw or type(exc).__name__)
            raise
        if not isinstance(payload, Mapping):
            raise TypeError(
                f"龙虎榜源 {self.name} 返回的不是载荷映射（{type(payload).__name__}）"
            )
        if (
            not payload.get("stocks")
            and not payload.get("records")
            and not payload.get("degraded")
        ):
            return []
        return [dict(payload)]


def _source_adapter(name: str, ctx: Mapping[str, Any]) -> Optional[Any]:
    """源名 → 实现：编排层注入了注册表就用它，否则按同样的映射现造一个。

    注册表里装的就是这三个适配器（可带 loader / provider / exchange_http 注入），
    执行器只负责调度；直接调执行器的调用方不传注册表时按同一份映射现造。
    """
    registry = ctx.get("registry")
    if registry is not None:
        return registry.get(name)
    return _adapter_for(
        name,
        loader=ctx.get("loader"),
        provider=ctx.get("provider"),
        exchange_http=ctx.get("exchange_http"),
    )


def _make_lhb_adapter(name: str) -> Optional[_LhbFieldAdapter]:
    """``FieldSpec.make_adapter``：不支持的源返回 ``None``，由执行器记 unsupported 并换下一级。"""
    if name not in LHB_SOURCES:
        return None
    return _LhbFieldAdapter(name)


#: 字段声明：龙虎榜明细每日实时取数、不落本地明细表（``fusion_longhubang_score`` 是
#: 评分结果，不是原始明细），本卡与「现价表不建本地层」同口径，``local_tier`` 显式留空。
_FIELD_DECL = FieldSpec(
    name=FIELD_DAILY,
    module="longhubang",
    sources=LHB_SOURCES,
    make_adapter=_make_lhb_adapter,
    local_tier=None,
)


def register_field_spec() -> None:
    """登记龙虎榜字段；同名同对象幂等，注册表被清空后（测试）也能重新登记。"""
    register_field(_FIELD_DECL)


register_field_spec()


def _field_spec_for(chain: SourceChain) -> FieldSpec:
    """按本次生效链收窄字段声明的源：注册表声明「支持哪些」，链回答「这次用哪些」。

    收窄后用同一个执行器调度（空表换源、熔断、逐级 attempts 都不变）；全局链仍是
    顺序与取舍的唯一口径——``resolve_sources`` 只保留全局链里的源，并按全局链排序。

    ``FUSION_AUTO_FAILOVER`` 关掉时只跑链上第一级：这是运维的急停开关，语义与
    ``run_chain`` 的同名开关一致（关闭后不尝试降级链）。
    """
    register_field_spec()
    names = chain.names()
    if names and not auto_failover_enabled():
        names = names[:1]
    return replace(get_field(FIELD_DAILY), sources=tuple(names))


def build_registry(
    loader: Any = None, provider: Any = None, exchange_http: Any = None
) -> FusionAdapterRegistry:
    """本模块专用的适配器注册表（不污染进程级默认注册表）。

    主源（沪深交易所官方）与两个降级源都注册进同一张表：链只决定取数顺序，
    三个适配器的定义与实现一行未改。
    """
    registry = FusionAdapterRegistry()
    for name in LHB_SOURCES:
        adapter = _adapter_for(
            name, loader=loader, provider=provider, exchange_http=exchange_http
        )
        if adapter is not None:
            registry.register(adapter)
    return registry


def load_chain() -> str:
    """vendor 链：融合配置优先，其次底座 ``data_vendors["dragon_tiger"]``。"""
    from fusion.config import get_config

    raw = get_config().get_str(CHAIN_KEY, "")
    if raw:
        return raw
    try:
        from tradingagents.dataflows.config import get_config as ta_config

        chain = (ta_config().get("data_vendors") or {}).get("dragon_tiger")
        if chain:
            return str(chain)
    except Exception as exc:
        logger.warning("读取 dragon_tiger vendor 链失败，用内置默认链：%s", exc)
    return DEFAULT_CHAIN


def vendor_default_chain() -> tuple:
    """底座 ``data_vendors["dragon_tiger"]`` 的出厂值：底座模块读不出来时按没有出厂值算。"""
    try:
        from tradingagents.default_config import DEFAULT_CONFIG

        declared = (DEFAULT_CONFIG.get("data_vendors") or {}).get("dragon_tiger")
    except Exception as exc:  # 底座模块缺失：没有出厂值可比，配置值一律按显式处理
        logger.warning("读取 dragon_tiger 的出厂值失败：%s", exc)
        return ()
    return split_names(declared) if declared else ()


def explicit_legacy_chain() -> tuple:
    """运维显式配置的旧链（``FUSION_LONGHUBANG_CHAIN`` 或底座 data_vendors）。

    与 :func:`load_chain` 的区别：这里**只认显式配置**，没有配置就返回空，
    用来判断「运维是否自己指定过整条链」；``load_chain`` 仍按原口径带出内置默认链。

    底座那一条要跟它的出厂值比：``data_vendors["dragon_tiger"]`` 出厂就是
    ``lhb_akshare,lhb_tushare``，把它当显式链，运营把降级段留空表达「不跑降级链」
    就会失效——留空只在「没配过」时回落到出厂声明，这里却把出厂声明又补了回来。
    主源或降级段被显式配置过时同理：链的形态已由那两项决定，不再补一条旧链进去。
    """
    from fusion.config import get_config

    config = get_config()
    raw = config.get_str(CHAIN_KEY, "")
    if raw:
        return split_names(raw)
    module = "longhubang"
    if config.override(primary_key(module)) is not None:
        return ()
    if config.override(fallbacks_key(module)) is not None:
        return ()
    try:
        from tradingagents.dataflows.config import get_config as ta_config

        chain = (ta_config().get("data_vendors") or {}).get("dragon_tiger")
    except Exception as exc:  # 底座配置读不出来就当没配，不影响主源取数
        logger.warning("读取 dragon_tiger vendor 链失败，按未配置处理：%s", exc)
        return ()
    names = split_names(chain) if chain else ()
    return () if names == vendor_default_chain() else names


def load_source_chain(chain: Optional[str] = None) -> SourceChain:
    """本模块生效的显式链：主源在前，原有 akshare / tushare 标降级。

    按以下优先级取链：
    1. 入参 ``chain``（构造时显式注入或旧调用点）按「第一条即主源」拆解；
    2. 配了全局链 ``FUSION_DATA_CHAIN`` 时，取「全局链 ∩ 本字段支持源」，
       顺序完全由全局链决定（全项目一个链配置项的唯一入口）；
    3. 全局链一个龙虎榜源都不含（交集为空）时回退到模块级旧链，不报错；
    4. 没配全局链时沿用模块级旧链：``FUSION_LONGHUBANG_CHAIN`` 是整条链、
       ``_PRIMARY`` / ``_FALLBACKS`` 决定主源与降级段，出厂默认仍是
       ``lhb_exchange → lhb_akshare → lhb_tushare``。
    """
    if chain:
        return chain_from_csv("longhubang", chain)
    from fusion.config import get_config

    config = get_config()
    if config.get_str("FUSION_DATA_CHAIN", "").strip():
        names = resolve_sources(_FIELD_DECL)
        if names:
            return SourceChain(
                module="longhubang", primary=names[0], fallbacks=names[1:]
            )

    configured = config.get_str(CHAIN_KEY, "")
    if configured:
        return chain_from_csv("longhubang", configured)
    base = build_chain("longhubang")
    legacy = explicit_legacy_chain()
    if not legacy:
        return base
    fallbacks = legacy + tuple(name for name in base.fallbacks if name not in legacy)
    return SourceChain(module=base.module, primary=base.primary, fallbacks=fallbacks)


def load_top_n(default: int = DEFAULT_TOP_N) -> int:
    from fusion.config import get_config

    value = get_config().get_int(TOP_N_KEY, default) or default
    return max(1, min(MAX_TOP_N, int(value)))


def replace_day(
    trade_date: str,
    records: Iterable[Mapping[str, Any]],
    engine: Any = None,
    *,
    source: Optional[str] = None,
) -> int:
    """同日重抓覆盖：先删当日旧行再写，避免同一 (date, symbol, seat) 重复堆积。

    ``source`` 是本次取到数的源名；记录自带 ``source`` 时以记录为准，两者都没有落 ``NULL``。
    """
    target = ensure_schema(engine)
    rows = [_seat_row(row, trade_date, source=source) for row in records]
    # 同日重抓是「先删后插」：这里显式写本次时间，不依赖建表默认值。
    stamp = db.china_now_stamp()
    rows = [{**row, "updated_at": stamp} for row in rows]
    return db.replace_day_rows(LHB_TABLE, trade_date, rows, SEAT_COLUMNS, engine=target)


def _seat_row(
    row: Mapping[str, Any], trade_date: str, *, source: Optional[str] = None
) -> Dict[str, Any]:
    """一条席位记录 → 写库行：三个金额列在这一步按 :func:`_amount` 的同一口径归一。

    这一层是**写库前最后一道**：记录可能来自任一适配器或直接调 :func:`replace_day` 的调用点，
    ``float(row.get(...) or 0.0)`` 挡不住 ``NaN``（NaN 为真，``or`` 不生效），
    MySQL 收到 ``nan`` 参数会拒掉整条 INSERT，当日一行都写不进去。
    """
    return {
        "trade_date": str(row.get("trade_date") or trade_date),
        "symbol": str(row.get("symbol") or ""),
        "name": str(row.get("name") or ""),
        "seat": str(row.get("seat") or ""),
        "buy_amt": _amount(row.get("buy_amt")),
        "sell_amt": _amount(row.get("sell_amt")),
        "net_amt": _amount(row.get("net_amt")),
        "reason": str(row.get("reason") or ""),
        # 来源只认调用方给的源名或记录自带的源名，读不到就留空（落 NULL），不编造。
        "source": str(row.get("source") or source or "").strip() or None,
    }


def load_seats(trade_date: str, engine: Any = None) -> List[Dict[str, Any]]:
    target = ensure_schema(engine)
    from sqlalchemy import text

    with target.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT trade_date, symbol, name, seat, buy_amt, sell_amt, net_amt, reason, "
                "source FROM fusion_longhubang WHERE trade_date = :trade_date ORDER BY symbol ASC"
            ),
            {"trade_date": str(trade_date)},
        ).fetchall()
    return [dict(row._mapping) for row in rows]


def latest_trade_date(engine: Any = None) -> Optional[str]:
    target = ensure_schema(engine)
    from sqlalchemy import text

    with target.connect() as conn:
        row = conn.execute(
            text("SELECT MAX(trade_date) AS day FROM fusion_longhubang")
        ).fetchone()
    value = dict(row._mapping).get("day") if row else None
    return str(value) if value else None


#: 空榜口径：这一天确实没人上榜（属正常），与「数据源坏了」分开写。
EMPTY_BOARD_TEXT = "当日无龙虎榜数据（非异动日属正常）"

#: 执行器没带异常原文的那几档失败，翻译成一句能直接上屏的中文。
_REASON_TEXT: Mapping[str, str] = {
    "empty": "未取到数据（空表）",
    "breaker": "连续失败进入冷却，本轮跳过",
    "unsupported": "该源不支持本字段",
}


def _reason_text(reason: str, error: Any = None) -> str:
    """执行器的失败类别 → 回执里的一句话；有异常类名时一并写出来便于排障。"""
    text = _REASON_TEXT.get(reason)
    if text:
        return text
    return f"取数失败（{reason}：{error}）" if error else f"取数失败（{reason}）"


def _field_attempts(
    chain: SourceChain, field: FieldOutcome, failures: Mapping[str, str]
) -> List[Dict[str, Any]]:
    """执行器的 attempts → 回执里的逐级记录：只留没取到数的源，附上链上的角色。

    ``reason`` / ``error`` 原样保留（空表、熔断、未注册与上游异常、适配器缺陷分得开）；
    ``message`` 是这一级的原始错误文本，空表 / 熔断 / 未注册没有异常原文时写成本档说明。
    """
    rows: List[Dict[str, Any]] = []
    for item in field.attempts:
        name = str(item.get("provider") or "")
        if not name or item.get("ok"):
            continue
        reason = str(item.get("reason") or "")
        row: Dict[str, Any] = {
            "provider": name,
            "role": role_from_chain(chain, name),
            "reason": reason,
            "message": failures.get(name) or _reason_text(reason, item.get("error")),
        }
        if item.get("error"):
            row["error"] = str(item["error"])
        rows.append(row)
    return rows


def _only_empty(field: FieldOutcome) -> bool:
    """整条链每一级都只是「空表」：没有任何一级报错，按「当日无榜」记。"""
    reasons = [
        str(item.get("reason") or "")
        for item in field.attempts
        if str(item.get("provider") or "") != "local"
    ]
    return bool(reasons) and all(reason == "empty" for reason in reasons)


def _field_failure_payload(
    day: str,
    chain: SourceChain,
    field: FieldOutcome,
    attempts: Sequence[Mapping[str, Any]],
    failures: Mapping[str, str],
) -> Dict[str, Any]:
    """全链没取到数：每一级都只是空表记「当日无榜」，有真失败记「链不可用」。

    两者必须分开：前者是这一天确实没人上榜（属正常），后者是数据源坏了（运营要处置）。
    混成一句会让真正的故障变成「非异动日属正常」。
    """
    if _only_empty(field):
        first = next(
            (
                str(item.get("provider") or "")
                for item in field.attempts
                if str(item.get("provider") or "") != "local"
            ),
            "",
        )
        # 旧口径下空载荷是「这一级成功、只是没有行」：运行态照旧记这一级供数，
        # 不把安静的一天记成主源故障。
        remember(
            ChainOutcome(
                chain=chain,
                payload=None,
                provider_used=first,
                source_used=first,
                degraded=False,
                attempts=list(attempts),
                role=role_from_chain(chain, first),
            )
        )
        empty = _empty_payload(day, STATUS_EMPTY, EMPTY_BOARD_TEXT)
        # 空榜也是这一级取到的（只是没有行）：来源照实写，与改前回执同口径。
        empty["source"] = first
        empty["source_used"] = first
        empty["sources"] = [first] if first else []
        empty["attempts"] = list(attempts)
        return empty
    remember_failure(chain)
    message = _chain_failure_message(chain, failures)
    logger.warning("龙虎榜取数失败，降级为空结果：%s", message)
    failed = _empty_payload(day, STATUS_DEGRADED, message)
    failed["attempts"] = list(attempts)
    return failed


class LonghubangService:
    """龙虎榜编排：抓取 → 落库 → 打分 → 排行 / 研判。"""

    def __init__(
        self,
        registry: Any = None,
        chain: Optional[str] = None,
        engine: Any = None,
        loader: Any = None,
        provider: Any = None,
        exchange_http: Any = None,
    ) -> None:
        self._registry = (
            registry if registry is not None else build_registry(loader, provider, exchange_http)
        )
        self._chain = chain
        self._engine = engine
        # 注册表是执行器取数的第一入口；没有注册表时按同样的映射现造，注入项一并带过去。
        self._loader = loader
        self._provider = provider
        self._exchange_http = exchange_http

    @property
    def registry(self) -> Any:
        return self._registry

    @property
    def chain(self) -> str:
        """旧口径的整条链文本（上游配置与既有调用点仍在读它）。"""
        return self._chain or load_chain()

    @property
    def source_chain(self) -> SourceChain:
        """生效的显式链：主源 + 降级源，附 ``role`` 标识。"""
        return load_source_chain(self._chain)

    def fetch(
        self,
        trade_date: Any = None,
        top_n: Optional[int] = None,
        include_seats: bool = True,
        persist: bool = True,
    ) -> Dict[str, Any]:
        """抓取某交易日龙虎榜；任何数据源问题都降级为空结果，不抛给前端。"""
        day = resolve_trade_date(trade_date)
        if not is_trade_day(day):
            logger.info("龙虎榜跳过：%s 非交易日", day)
            return _empty_payload(day, STATUS_CLOSED, "非交易日，无龙虎榜数据")
        limit = max(1, min(MAX_TOP_N, int(top_n or load_top_n())))
        chain = self.source_chain
        #: 本次取数逐源的原始错误文本（只有异常那一档有）：执行器只记类别与类名，
        #: 运营端回执要读原文，由源适配器在抛出前按源名写进来。
        failures: Dict[str, str] = {}
        # 执行器按需导入：它经熔断器取阈值常量时会执行 ``fusion.picker`` 的包初始化，
        # 在模块导入期就把选股任务登记进来，破坏「单独导入某个包只登记自己的任务」。
        from fusion.adapters.field_executor import fetch_field, run_sync

        field = run_sync(
            fetch_field(
                _field_spec_for(chain),
                {
                    "trade_date": day,
                    "top_n": limit,
                    "include_seats": include_seats,
                    "registry": self._registry,
                    "loader": self._loader,
                    "provider": self._provider,
                    "exchange_http": self._exchange_http,
                    "failures": failures,
                },
            ),
            thread_name="longhubang-field-fetch",
        )
        attempts = _field_attempts(chain, field, failures)
        if not field.ok:
            return _field_failure_payload(day, chain, field, attempts, failures)
        payload = dict(field.rows[0])
        outcome = ChainOutcome(
            chain=chain,
            payload=payload,
            provider_used=field.source or "",
            source_used=str(payload.get("source") or field.source or ""),
            degraded=bool(chain.primary) and field.source != chain.primary,
            attempts=attempts,
            role=role_from_chain(chain, field.source or ""),
        )
        # 运行态（健康检查只读这里）按这一次真实取数记：主源命中 / 降级源供数两档由
        # ``remember`` 按角色写，主源残缺那一档下面单独记，与改前同一套语义。
        remember(outcome)
        records = list(payload.get("records") or [])
        stocks = list(payload.get("stocks") or [])
        missing_markets = [str(item) for item in (payload.get("missing_markets") or [])]
        # 「缺半个市场」是主源自己的口径（主源跑成功、只覆盖到一家交易所）。降级源的载荷
        # 也可能带 ``degraded`` / ``missing_markets``：那是它自己的缺口，不能记成主源的，
        # 也不能据此再记一笔「本次走降级源」——链上本来就已按降级记过了。
        from_primary = bool(chain.primary) and outcome.provider_used == chain.primary
        partial = from_primary and (bool(missing_markets) or bool(payload.get("degraded")))
        if partial:
            logger.warning(
                "龙虎榜只覆盖了部分市场，缺：%s（source=%s）",
                ",".join(market_label(code) for code in missing_markets) or "未知",
                outcome.source_used,
            )
            # 这一档是主源自己供上了数据、降级段一条都没跑：运行态按「主源残缺」记，
            # 不许记成「降级在跑」——那会把 ``last_provider`` 写成主源、``fallback_in_use``
            # 写成真，两句话自相矛盾。缺口本身由 ``missing_markets`` / ``degraded`` 表达。
            remember_partial_primary(
                chain,
                source_used=outcome.source_used,
                provider_used=outcome.provider_used,
            )
        if persist:
            _safe_call(
                replace_day,
                day,
                records,
                engine=self._engine,
                source=outcome.source_used,
            )
        history = score_mod.history_counts(day, engine=self._engine) if persist else {}
        results = score_mod.score_day(day, records, stocks, history)
        if persist and results:
            _safe_call(score_mod.replace_scores, day, results, engine=self._engine)
        status = STATUS_SUCCESS if (records or stocks) else STATUS_EMPTY
        return {
            "trade_date": day,
            "status": status,
            "degraded": bool(outcome.degraded) or partial,
            "source": outcome.source_used,
            "source_used": outcome.source_used,
            "count": len(stocks),
            "seat_rows": len(records),
            "missing_markets": missing_markets,
            "warnings": list(payload.get("warnings") or []),
            # 标的级缺席位（榜单行在、席位明细没解析出来）与市场级失败分开给：
            # 前者不影响这一级的成败，但运营要能看见哪几只票的席位是缺的。
            "seat_warnings": list(payload.get("seat_warnings") or []),
            "message": _message(status, outcome, missing_markets),
            "summary": seat_mod.summarize(records, stocks),
            "items": [item.to_dict() for item in results],
            "sources": [outcome.source_used],
            "attempts": list(outcome.attempts),
        }

    def ranking(
        self, trade_date: Any = None, limit: int = 20, symbol: Optional[str] = None
    ) -> Dict[str, Any]:
        """读本地打分榜，不发外部请求。"""
        day = normalize_trade_date(trade_date) or score_mod.latest_trade_date(engine=self._engine)
        if not day:
            return _ranking_payload("", [], [], {}, [])
        items = score_mod.load_scores(day, limit=limit, engine=self._engine)
        records = load_seats(day, engine=self._engine)
        profiles = seat_mod.profile(records)
        summary = seat_mod.summarize(records)
        seats = seat_mod.seat_rows_for_symbol(records, symbol) if symbol else []
        return _ranking_payload(day, items, profiles, summary, seats)

    def analyze(self, trade_date: Any = None, top_n: int = 10) -> Dict[str, Any]:
        """对当日榜单做规则研判：五维打分 + 席位画像 + 游资追踪。"""
        day = normalize_trade_date(trade_date) or score_mod.latest_trade_date(engine=self._engine)
        if not day:
            return {
                "trade_date": "",
                "count": 0,
                "mode": "rule_based",
                "note": "尚无榜单数据，先抓取一次",
                "items": [],
                "summary": {},
                "youzi_tracking": [],
                "seat_profile": [],
            }
        items = score_mod.load_scores(day, limit=top_n, engine=self._engine)
        records = load_seats(day, engine=self._engine)
        profiles = seat_mod.profile(records)
        youzi = [item for item in profiles if item["seat_type"] == seat_mod.YOUZI][:5]
        enriched: List[Dict[str, Any]] = []
        for item in items:
            result = score_mod.StockScore(
                trade_date=item["trade_date"],
                symbol=item["symbol"],
                name=item.get("name", ""),
                score=float(item.get("score") or 0.0),
                rank=int(item.get("rank") or 0),
                detail=dict(item.get("detail") or {}),
            )
            payload = dict(item)
            payload["reasons"] = score_mod.explain(result)
            payload["seats"] = seat_mod.seat_rows_for_symbol(records, item["symbol"])
            payload["youzi"] = [
                {"alias": row["alias"], "seat": row["seat"]}
                for row in payload["seats"]
                if row.get("alias")
            ]
            enriched.append(payload)
        return {
            "trade_date": day,
            "count": len(enriched),
            "mode": "rule_based",
            "note": "本端点按五维打分与席位规则给出研判，未调用大模型",
            "items": enriched,
            "summary": seat_mod.summarize(records),
            "youzi_tracking": youzi,
            "seat_profile": profiles[:10],
        }


def _safe_call(func: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return func(*args, **kwargs)
    except Exception as exc:
        logger.warning("龙虎榜落库失败（不影响返回结果）：%s", exc)
        return None


def failure_text(error: Any) -> str:
    """一段异常文本 → 一行能直接上屏的原文。

    只取第一行非空文本：SQLAlchemy 会在真错误后面追加一行
    ``(Background on this error at: https://sqlalche.me/...)`` 的文档链接，那是它自己的注脚，
    不是上游的错。完整文本仍留在 ``attempts`` / ``error.details`` 里，这里只削掉注脚。

    不做概括、不改写：**运营端**页面渲染的就是这段文字（``Longhubang.tsx`` 直接上屏 ``data.message``），
    写成「抓取异常」四个字等于把这一条的需求原地退回。

    用户端出口另走一套：按裁定表第 22 行（任务 I-7）错误文本分级——运营端读原文，用户端出口
    （``/v1/**`` 响应）读「摘要 + request_id」。分级发生在取数层拼装 ``message`` 时
    （:func:`fusion.adapters.errors.error_text`，出口类型随 ``contextvar`` 传播），本函数
    只负责把原文削成一行，不参与分级。
    """
    lines = [line.strip() for line in str(error if error is not None else "").splitlines() if line.strip()]
    return lines[0] if lines else ""


def _chain_failure_message(chain: SourceChain, failures: Mapping[str, str]) -> str:
    """全链失败的提示语：链名 + 第一条源错误的原文与源名。

    页面只读 ``message``：只说「数据源链 … 全部失败」时，运营看到的仍是二十来个字里
    没有一个字说明哪里坏了。取第一条有原文的失败，把源名和原文一起带出来；一条都没有
    （例如源压根没注册、或每一级都只是空表）就退回链名那句。原文由源适配器在抛出前
    按源名记进 ``failures``，此处只削成一行，分级已在写入时完成。
    """
    names = ",".join(chain.names())
    for name, text in failures.items():
        line = failure_text(text)
        if line:
            return f"数据源链 {names} 全部失败：{name}：{line}"
    return f"数据源链 {names} 全部失败"


def _message(status: str, outcome: Any, missing_markets: Sequence[str] = ()) -> str:
    """完成提示：降级时说出实际用了哪一级，只覆盖部分市场时点名缺哪个。

    两件事同时成立时都要说出来：先判降级就返回，缺哪家交易所这句话永远看不到，
    而调用方明明把 ``missing_markets`` 传了进来。
    """
    if status != STATUS_SUCCESS:
        return EMPTY_BOARD_TEXT
    absent = "、".join(market_label(code) for code in missing_markets)
    if outcome.degraded:
        text = f"主源未取到数，已降级到 {outcome.provider_used}"
        return f"{text}（缺{absent}）" if absent else text
    if absent:
        return f"抓取完成，但{absent}取数失败，本次只覆盖另一家交易所"
    return "抓取完成"


def _empty_payload(day: str, status: str, message: str) -> Dict[str, Any]:
    """空结果回执：字段与成功回执同集合，调用方按一个契约读，不按分支分支。

    非交易日与全链失败这两条路以前少 ``missing_markets`` / ``warnings``，无条件按成功
    回执读这两个键的调用方会在这里 KeyError；``seat_warnings`` 是同一种字段。
    """
    return {
        "trade_date": day,
        "status": status,
        "degraded": status == STATUS_DEGRADED,
        "source": "",
        "source_used": "",
        "count": 0,
        "seat_rows": 0,
        "missing_markets": [],
        "warnings": [],
        "seat_warnings": [],
        "message": message,
        "summary": seat_mod.summarize([]),
        "items": [],
        "sources": [],
        "attempts": [],
    }


def _ranking_payload(
    day: str,
    items: Sequence[Dict[str, Any]],
    profiles: Sequence[Dict[str, Any]],
    summary: Mapping[str, Any],
    seats: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    return {
        "trade_date": day,
        "count": len(items),
        "items": list(items),
        "summary": dict(summary),
        "seat_profile": list(profiles),
        "seats": list(seats),
    }
