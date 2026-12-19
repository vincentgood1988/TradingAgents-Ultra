"""选股取数通道：问财为主，现价表兜底按腾讯、新浪逐级降级（东财 push2 实测掐断）。

现价表是宽表（几十列 × 约 5000 只股票），按「字段组」注册成一个
:class:`~fusion.adapters.field_spec.FieldSpec`（``picker.spot_table``），由统一字段执行器
:func:`~fusion.adapters.field_executor.fetch_field` 调度：空表按本级失败降级、连续失败进
熔断冷却、逐级留痕全部复用执行器，本模块没有私有加载链。按既有裁定，现价表不建本地层
（``local_tier=None``），请求直达网络链。

两条通道都做成可注入对象，测试与离线环境不需要真实网络。兜底通道分两段筛选：先用现价表
字段粗筛，再对候选（上限 :data:`fusion.picker.fin_snapshot.MAX_CANDIDATES` 只）补业绩、
资金流、五日涨幅、股息率与资产负债率后精算。个股资金流取同花顺源，行业条件只读本地
成分股映射表（见 :mod:`fusion.picker.industry_map_store`），两条都不再依赖东财实时接口。
判据两条硬规则：市盈率小于等于零（亏损）一律不合格；任何判据的实值取不到时一律不通过，
不把缺数据当成达标。本次筛选用到的精算快照取不到数时直接报错并点名是哪条管道（业绩 /
资金流 / 比率），不按空表继续把全部标的判掉后返回空集；数据完整取到、只是没有标的达标时
仍正常返回空结果。

现价表的复用时长与单源熔断参数都走配置：``FUSION_SPOT_CACHE_TTL_SEC`` 决定缓存有效期，
``FUSION_FETCH_TIMEOUT_SEC`` 决定腾讯通道的单次请求超时；任一键读不到时回落到本文件的
兜底常量，取数不受配置层异常牵连。单个来源连续失败到阈值即进入冷却，冷却期内直接跳过该
来源，冷却到期只放行一次试探。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from fusion import db
from fusion.adapters.errors import FusionError, FusionErrorCode
from fusion.adapters.field_spec import FieldSpec, get_field, register_field
from fusion.config.values import positive_float
from fusion.trading_days import normalize_trade_date, resolve_trade_date

from .base import (
    PickerDataUnavailable,
    StrategyError,
    as_number,
    classify_empty,
    empty_reason_message,
    normalize_symbol,
    pick_value,
)

# 报告期口径与业绩快照共用 fin_snapshot 的同一份实现：季度末表不在两个模块各写一套。
from .fin_snapshot import (
    FIVE_DAY,
    HISTORY_LOOKBACK_DAYS,
    MAX_CANDIDATES,
    _Number as _SnapshotNumber,
    _Table as _SnapshotTable,
    _TradeDay as _ReportDay,
    fetch_five_day_return,
    fetch_fund_flow_snapshot,
    fetch_performance_snapshot,
)
from .industry_map_store import load_industry_map

logger = logging.getLogger(__name__)

#: 现价表缓存有效期（秒）；运行期以配置为准，这里只是读不到配置时的兜底。
SPOT_CACHE_TTL = 180.0

#: 单个来源连续失败（请求抛错）到这个次数即进入冷却，冷却期内不再向它发请求。
FAIL_THRESHOLD = 3

#: 单个来源连续拿到空表到这个次数才进入冷却：休市、停牌密集时段空表常见，阈值放宽一档。
EMPTY_THRESHOLD = 6

#: 熔断冷却时长（秒）；冷却到期放行一次试探，试探再失败则重新计时。
FAIL_COOLDOWN_SEC = 300.0

#: 试探在途的最长容忍时间（秒）：超过它仍没有结论，按试探丢失处理，允许下一轮重新放行。
PROBE_STALE_SEC = 900.0

SPOT_CACHE_TTL_KEY = "FUSION_SPOT_CACHE_TTL_SEC"
FETCH_TIMEOUT_KEY = "FUSION_FETCH_TIMEOUT_SEC"

#: 需要现价表之外取数才能判断的精算过滤键。前五项各拉一次全市场快照后按代码查，
#: 区间涨幅必须逐只取（受限在候选集内，见 ``FIVE_DAY_CONCURRENCY``）。
SNAPSHOT_REFINE_KEYS: Tuple[str, ...] = (
    "营收同比增长",
    "净利润同比增长",
    "主力净流入",
    "股息率",
    "资产负债率",
)
FIVE_DAY_REFINE_KEY = "区间涨幅"
REFINE_KEYS: Tuple[str, ...] = SNAPSHOT_REFINE_KEYS + (FIVE_DAY_REFINE_KEY,)

#: 行业过滤器键：值是行业名（字符串或序列），不是现价表列名，由行业成分股白名单承担判定。
INDUSTRY_FILTER_KEY = "industries"


#: 策略配置里的历史排序列名 → 兜底精算写入的规范列名。只在 sources 内部用于兜底排序；
#: 基础层仍按配置里的列名排，因为问财通道返回的就是历史列名。
ORDER_FIELD_ALIASES: Dict[str, str] = {
    "净利润增长率": "净利润同比增长",
    "净利润同比增长率": "净利润同比增长",
    "营业收入增长率": "营收同比增长",
    "营收增长率": "营收同比增长",
}

#: 五日涨幅的并发上限：逐只请求只发生在候选集内，并发收在这里避免把 200 只串成几分钟。
FIVE_DAY_CONCURRENCY = 8

#: 股息率取最近一个已结束的年度报告期：季度分红送配表覆盖面太窄，年度表才接近全市场。
DIVIDEND_CODE_COLUMN = "代码"
DIVIDEND_YIELD_COLUMN = "现金分红-股息率"
#: 资产负债率取最近一个已结束的季度末，与业绩快照同一报告期口径。
DEBT_CODE_COLUMN = "股票代码"
DEBT_RATIO_COLUMN = "资产负债率"
#: 分红送配表的股息率是小数（0.0213 表示 2.13%），对外统一折算成百分数。
DIVIDEND_YIELD_SCALE = 100.0


def _fetch_timeout(default: float) -> float:
    """统一取数超时：配置优先，读不到用各调用点自己的兜底值。"""
    return positive_float(FETCH_TIMEOUT_KEY, default)


def _spot_cache_ttl(default: float = SPOT_CACHE_TTL) -> float:
    """现价表缓存有效期：配置优先，读不到或取值非正时回落到默认值。"""
    return positive_float(SPOT_CACHE_TTL_KEY, default)


def _has_readings(snapshot: Mapping[str, Any], field: str = "") -> bool:
    """快照里是否至少有一条可用读数：``field`` 为空时看记录本身，否则看记录里的该字段。"""
    for value in snapshot.values():
        if not field:
            if value is not None:
                return True
        elif isinstance(value, Mapping) and value.get(field) is not None:
            return True
    return False


class WencaiSource:
    """问财自然语言查询通道：取数经 ``picker.candidate_pool`` 字段走统一链。

    通道名固定为 ``wencai``；链上没有这个源时由 :func:`build_default_sources` 不构造它。
    凭据未配置不是「不可用」而是运行期事实：本通道始终允许调用，由执行器在 attempts
    里记 ``unconfigured``，上层据此区分「没问过」与「市场为空」。
    """

    name = "wencai"

    def __init__(self, provider: Any = None) -> None:
        self._provider = provider
        slot = f"picker_wencai_{id(self)}"
        self._attempts: ContextVar[List[Dict[str, Any]]] = ContextVar(
            f"{slot}_attempts", default=[]
        )
        self._evaluated: ContextVar[int] = ContextVar(f"{slot}_evaluated", default=0)

    @property
    def provider(self) -> Any:
        if self._provider is None:
            from tradingagents.dataflows.providers.wencai_provider import WencaiProvider

            self._provider = WencaiProvider()
        return self._provider

    @property
    def available(self) -> bool:
        # 是否可用由字段执行器按链与凭据判定；这里不再做健康自检，避免把
        # 「凭据未配置」提前折成「通道未启用」而丢掉 attempts。
        return True

    @property
    def attempts(self) -> List[Dict[str, Any]]:
        return [dict(item) for item in self._attempts.get()]

    @property
    def evaluated(self) -> int:
        return int(self._evaluated.get())

    async def fetch(self, question: str, limit: int) -> List[Dict[str, Any]]:
        register_picker_fields()
        ctx: Dict[str, Any] = {"question": question, "limit": limit}
        if self._provider is not None:
            ctx["wencai_provider"] = self._provider
        from fusion.adapters.field_executor import fetch_field, run_sync

        outcome = await asyncio.to_thread(
            lambda: run_sync(
                fetch_field(get_field(FIELD_CANDIDATE_POOL), ctx),
                thread_name="picker-candidate-field",
            )
        )
        self._attempts.set([dict(item) for item in outcome.attempts])
        if outcome.ok:
            self._evaluated.set(len(outcome.rows))
            return list(outcome.rows)
        self._evaluated.set(0)
        reason = classify_empty(outcome.attempts, outcome.missing_columns, 0)
        if reason == "market_empty":
            return []
        raise PickerDataUnavailable(
            f"问财候选池取数失败：{empty_reason_message(reason)}",
            empty_reason=reason,
            attempts=outcome.attempts,
        )


class _RatioGateway:
    """股息率与资产负债率的 akshare 注入点：测试替换 ``_module`` 即可完全离线。"""

    _module: Any = None

    @classmethod
    def module(cls) -> Any:
        if cls._module is None:
            import akshare as ak

            cls._module = ak
        return cls._module

    @classmethod
    def dividend_table(cls, period: str) -> Any:
        return cls.module().stock_fhps_em(date=period)

    @classmethod
    def debt_table(cls, period: str) -> Any:
        return cls.module().stock_zcfz_em(date=period)


#: 只保护缓存的读写；网络取数在锁外做，慢上游不阻塞其他调用。
_RATIO_LOCK = threading.Lock()
#: 只保留最近两个交易日的两张表：跨日淘汰旧的，避免长进程里按天累积全市场字典。
_RATIO_CACHE: Dict[str, Dict[str, Dict[str, float]]] = {}


def _dividend_yields(period: str) -> Optional[Dict[str, float]]:
    """某个报告期的全市场股息率（已折算成百分数）。

    取数失败或整表缺列返回 ``None``（表示「没读到」，调用方不应据此退到更旧年度）；
    表正常但没有可用读数返回空字典。同一代码多行时取最大一条：年度表通常一只一行，
    多出来的计划/预披露行不能把先读到的有效值顶掉。
    """
    try:
        table = _RatioGateway.dividend_table(period)
    except Exception as exc:
        logger.warning("股息率取数失败（报告期 %s）：%s", period, exc)
        return None
    rows = _SnapshotTable.records(table)
    missing = [row for row in rows if DIVIDEND_YIELD_COLUMN not in row]
    if rows and len(missing) == len(rows):
        logger.warning("分红送配表缺少列 %s，股息率按取不到处理", DIVIDEND_YIELD_COLUMN)
        return None
    if missing:
        logger.warning(
            "分红送配表有 %d 行缺列 %s，按缺值丢该行", len(missing), DIVIDEND_YIELD_COLUMN
        )
    values: Dict[str, float] = {}
    for row in rows:
        # 两张表的代码列名不同；任一上游换列名时用另一张的列名兜一下，别整表静默丢光。
        code = normalize_symbol(row.get(DIVIDEND_CODE_COLUMN) or row.get(DEBT_CODE_COLUMN))
        raw = _SnapshotNumber.value(row.get(DIVIDEND_YIELD_COLUMN))
        if code and raw is not None:
            value = raw * DIVIDEND_YIELD_SCALE
            values[code] = max(values.get(code, value), value)
    if rows and not values:
        logger.warning("分红送配表 %d 行没有可用的代码或股息率读数", len(rows))
    return values


def _debt_ratios(period: str) -> Dict[str, float]:
    """某个报告期的全市场资产负债率（百分数）；取数失败或缺列返回空字典。"""
    try:
        table = _RatioGateway.debt_table(period)
    except Exception as exc:
        logger.warning("资产负债率取数失败（报告期 %s）：%s", period, exc)
        return {}
    rows = _SnapshotTable.records(table)
    missing = [row for row in rows if DEBT_RATIO_COLUMN not in row]
    if rows and len(missing) == len(rows):
        logger.warning("资产负债表缺少列 %s，资产负债率按取不到处理", DEBT_RATIO_COLUMN)
        return {}
    if missing:
        logger.warning("资产负债表有 %d 行缺列 %s，按缺值丢该行", len(missing), DEBT_RATIO_COLUMN)
    values: Dict[str, float] = {}
    for row in rows:
        code = normalize_symbol(row.get(DEBT_CODE_COLUMN) or row.get(DIVIDEND_CODE_COLUMN))
        raw = _SnapshotNumber.value(row.get(DEBT_RATIO_COLUMN))
        if code and raw is not None:
            values[code] = raw
    if rows and not values:
        logger.warning("资产负债表 %d 行没有可用的代码或资产负债率读数", len(rows))
    return values


def _latest_dividend_yields(day: date) -> Optional[Dict[str, float]]:
    """最近一个真能取到数据的年度分红送配表：先上一年年报，还是空表再退一年。

    每年 1~4 月上一年年报尚未披露时，年度表会是空表；这里退到再上一年，
    避免股息率条件在这种时段无条件把全部标的判掉。
    """
    for year in (day.year - 1, day.year - 2):
        values = _dividend_yields(f"{year}1231")
        if values is None:
            # 这一年的表没读到，不是「今年没分红」：本轮按缺值处理，下次重试，
            # 不拿更旧年度的股息率冒充。
            return None
        if values:
            return values
    logger.warning("股息率年度表连续两年没有可用数据，本轮股息率按缺值处理")
    return {}


def fetch_ratio_snapshot() -> Dict[str, Dict[str, Optional[float]]]:
    """全市场股息率与资产负债率：``{六位代码: {dividend: %, debt_ratio: %}}``。

    股息率取最近一个已结束且真有数据的年度报告期（上一年空表时退一年），资产负债率取
    最近一个已结束的季度末，两者都只拉一次全表。缓存保留最近两个交易日、按来源分开：
    一张表失败不会把另一张表的成功结果连同缺失一起钉住，失败的那张下次调用会重试。
    取数失败返回空字典，不抛异常，由筛选侧按「该标的缺值、判不通过」处理。
    """
    day = _ReportDay.today()
    key = _ReportDay.key(day)
    with _RATIO_LOCK:
        cached = dict(_RATIO_CACHE.get(key) or {})
    dividends = cached.get("dividend")
    debts = cached.get("debt_ratio")

    fetched_dividends = None
    if dividends is None:
        fetched_dividends = _latest_dividend_yields(day)
    fetched_debts = None
    if debts is None:
        fetched_debts = _debt_ratios(_ReportDay.report_period(day))

    with _RATIO_LOCK:
        current = dict(_RATIO_CACHE.get(key) or {})
        if "dividend" not in current:
            value = dividends if dividends is not None else fetched_dividends
            # None 表示取数失败、不缓存（下次重试）；空字典表示两年年报都正常但没数据，
            # 缓存它，避免 1~4 月每次选股都重拉两遍全市场分红表。
            if value is not None:
                current["dividend"] = value
        if "debt_ratio" not in current:
            value = debts if debts is not None else fetched_debts
            if value:
                current["debt_ratio"] = value
        if current:
            _RATIO_CACHE[key] = current
        others = [item for item in _RATIO_CACHE if item != key]
        for stale in others[:-1]:  # 当前日 + 前一日，最多两条
            _RATIO_CACHE.pop(stale, None)
        dividends = current.get("dividend") or {}
        debts = current.get("debt_ratio") or {}

    values: Dict[str, Dict[str, Optional[float]]] = {}
    for code, dividend in dividends.items():
        values.setdefault(code, {})["dividend"] = dividend
    for code, debt_ratio in debts.items():
        values.setdefault(code, {})["debt_ratio"] = debt_ratio
    return values


#: 行业映射表的来源名（数据由东财板块灌入本地表）；报错文案点名到具体管道。
INDUSTRY_BOARD_SOURCE = "东财行业板块"

#: 本地板块名的行业分级后缀：分类体系把子行业拆成 Ⅱ / Ⅲ 两级（银行Ⅱ、证券Ⅲ）。
INDUSTRY_LEVEL_SUFFIXES: Tuple[str, ...] = ("Ⅱ", "Ⅲ")

#: 行业简称 → 东财板块全名：口语常说简称，板块表只认全名。
#: 目标名必须是映射表里真实存在的板块名，否则归一后照样匹配不到（会再走包含匹配）。
INDUSTRY_ALIASES: Dict[str, str] = {
    "医药": "医药生物",
    "券商": "证券Ⅱ",
    "芯片": "半导体",
    "地产": "房地产",
    "保险": "保险Ⅱ",
    "食品": "食品饮料",
    "白酒": "白酒Ⅱ",
    "银行": "银行",
    "汽车": "汽车整车",
    "光伏": "光伏设备",
    "锂电": "电池",
    "军工": "国防军工",
}


@dataclass(frozen=True)
class IndustryMatch:
    """一个行业输入词的解析结果：输入词、实际板块、模糊匹配候选数与匹配方式。"""

    keyword: str
    board: str
    candidates: int
    fuzzy: bool = False

    def badge_text(self) -> str:
        """徽标文案：模糊匹配必须写出输入词、实际板块与候选数；别名写出实际板块。"""
        if self.fuzzy:
            return f"{self.keyword} → {self.board}（模糊匹配，候选 {self.candidates} 个）"
        if self.board != self.keyword and "、" not in self.board:
            return f"{self.keyword} → {self.board}"
        return self.keyword

    def to_dict(self) -> Dict[str, Any]:
        return {
            "input": self.keyword,
            "board": self.board,
            "candidates": self.candidates,
            "fuzzy": self.fuzzy,
        }


@dataclass(frozen=True)
class IndustryResolution:
    """一次行业条件解析的完整结果：成分股白名单 + 每个输入词的映射。"""

    whitelist: frozenset
    matches: Tuple[IndustryMatch, ...]


class IndustryWhitelist(frozenset):
    """成分股代码白名单，携带本次解析的 ``matches``。

    集合语义与原来的 ``set`` 返回值一致（``==`` / ``in`` / 并集都照旧），多带一份
    「输入词 → 实际板块 + 候选数」的映射，供徽标与接口回显。
    """

    matches: Tuple[IndustryMatch, ...] = ()

    def __new__(cls, codes: Iterable[str] = (), matches: Sequence[IndustryMatch] = ()):
        obj = super().__new__(cls, codes)
        obj.matches = tuple(matches)
        return obj


#: 本次任务里行业解析留下的映射：取数侧写入，同任务的徽标拼装读取。
#: 用 ContextVar 而不是模块全局变量：并发请求与连续调用之间不互相覆盖。
_CURRENT_INDUSTRY_MATCHES: ContextVar[Tuple[IndustryMatch, ...]] = ContextVar(
    "picker_industry_matches", default=()
)


def remember_industry_matches(matches: Sequence[IndustryMatch]) -> None:
    """记下本次取数解析出的行业映射（同一任务上下文内可见）。"""
    _CURRENT_INDUSTRY_MATCHES.set(tuple(matches))


def current_industry_matches() -> Tuple[IndustryMatch, ...]:
    """当前任务上一次取数解析出的行业映射；没有解析过时为空。"""
    return tuple(_CURRENT_INDUSTRY_MATCHES.get())


def clear_industry_matches() -> None:
    """清空当前任务的行业映射；每次运行开始时调用，避免沿用上一次调用的结果。"""
    _CURRENT_INDUSTRY_MATCHES.set(())


def normalize_industry_name(name: str) -> str:
    """把行业简称归一成东财板块全名；不在别名表里的原样返回。"""
    return INDUSTRY_ALIASES.get(str(name).strip(), str(name).strip())


#: 行业大类 → 子行业名：用户输入大类时展开为这些子行业，取成分股并集。
#: 子行业名按板块名精确匹配同名板块与 Ⅱ / Ⅲ 级板块（银行 → 银行 / 银行Ⅱ，
#: 证券 → 证券Ⅱ / 证券Ⅲ）；不按裸前缀匹配，避免把「证券投资咨询」「保险经纪」
#: 这类同前缀但不同语义的板块带进大类。
INDUSTRY_GROUPS: Dict[str, Tuple[str, ...]] = {
    "金融": ("银行", "证券", "保险", "多元金融"),
}


def industry_group_boards(name: str, mapping: Mapping[str, Set[str]]) -> List[str]:
    """把行业大类展开成本地表里存在的板块名；不是大类或表里没有对应板块时返回空列表。"""
    leaves = INDUSTRY_GROUPS.get(name)
    if not leaves:
        return []
    wanted = set(leaves) | {
        f"{leaf}{suffix}" for leaf in leaves for suffix in INDUSTRY_LEVEL_SUFFIXES
    }
    return [board for board in mapping if board in wanted]


def _industry_choices_text() -> str:
    """报错文案里点名可用值：常用简称与它们对应的板块、大类名与子行业。"""
    aliases = "、".join(f"{name}→{board}" for name, board in INDUSTRY_ALIASES.items())
    groups = "；".join(
        f"{name}（{'、'.join(leaves)}）" for name, leaves in INDUSTRY_GROUPS.items()
    )
    return f"可用简称：{aliases}；可用大类：{groups}，其余请填板块全名"


def industry_names(value: Any) -> List[str]:
    """行业过滤器值的归一：字符串当一个行业名，序列按项展开，缺值返回空列表。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, Mapping):
        value = list(value.values())
    if isinstance(value, (list, tuple, set, frozenset)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()]


def resolve_industries(industries: Sequence[str]) -> IndustryResolution:
    """把行业输入解析成成分股白名单与逐项映射（别名 → 精确 → 大类展开 → 包含匹配）。

    包含匹配只在前面都没命中时启用：零候选照旧抛 :class:`StrategyError`（文案不变）；
    唯一候选直接用；多候选取成分股数量最多的板块，并把候选数记进映射，不许静默。
    表整体为空或读表失败照旧报 :class:`PickerDataUnavailable`，不把「读不到」当成「没有」。
    """
    names = [str(item).strip() for item in industries if str(item).strip()]
    if not names:
        return IndustryResolution(frozenset(), ())
    try:
        mapping = load_industry_map()
    except Exception as exc:
        raise PickerDataUnavailable(
            f"{INDUSTRY_BOARD_SOURCE}成分股映射表读取失败：{type(exc).__name__}: {exc}"
        ) from exc
    if not mapping:
        raise PickerDataUnavailable(
            f"{INDUSTRY_BOARD_SOURCE}成分股映射表为空，尚未初始化"
            "（先跑 scripts/sync_industry_map.py），无法解析行业条件"
        )
    matches: List[IndustryMatch] = []
    boards: Set[str] = set()
    missing: List[str] = []
    for name in names:
        board = normalize_industry_name(name)
        if board in mapping:
            matches.append(IndustryMatch(name, board, 1))
            boards.add(board)
            continue
        expanded = industry_group_boards(board, mapping)
        if expanded:
            matches.append(IndustryMatch(name, "、".join(expanded), len(expanded)))
            boards.update(expanded)
            continue
        candidates = [item for item in mapping if name in item]
        if not candidates:
            missing.append(name)
            continue
        chosen = max(candidates, key=lambda item: (len(mapping[item]), item))
        matches.append(IndustryMatch(name, chosen, len(candidates), fuzzy=True))
        boards.add(chosen)
    if missing:
        raise StrategyError(
            f"行业「{'、'.join(missing)}」不在{INDUSTRY_BOARD_SOURCE}列表中，无法解析；"
            + _industry_choices_text()
        )
    whitelist: Set[str] = set()
    for board in boards:
        whitelist |= mapping[board]
    return IndustryResolution(frozenset(whitelist), tuple(matches))


def industry_code_whitelist(industries: Sequence[str]) -> IndustryWhitelist:
    """把行业名解析成成分股代码白名单：只读本地映射表，不调东财实时接口。

    判定顺序：表整体为空 → :class:`PickerDataUnavailable`（映射表未初始化，不是「没有
    这个行业」）；别名归一 → 精确命中 → 大类展开 → 板块名包含匹配；仍无候选 →
    :class:`StrategyError`（用户侧参数错，文案点名该行业与可用简称 / 大类）；命中 → 该行业
    代码集合。返回值携带本次的 :class:`IndustryMatch` 映射，供徽标与接口回显。
    读表失败（连接断、权限不足）报 :class:`PickerDataUnavailable` 并点名映射表，不把
    「读不到」当成「没有」。
    """
    resolution = resolve_industries(industries)
    return IndustryWhitelist(resolution.whitelist, resolution.matches)


#: 本地日线表：五日涨幅先从这里取，缺数或落后才走网络。
DAILY_KLINE_TABLE = "fusion_daily_kline"


def fetch_five_day_returns_local(
    codes: Sequence[str], trade_date: Any, engine: Any = None
) -> Dict[str, float]:
    """从本地日线批量算五日涨幅：``{六位代码: 百分比}``，本地不可用的代码不出现在结果里。

    ``trade_date`` 是最近已收盘交易日（``YYYY-MM-DD`` / ``YYYYMMDD`` / ``date``）。只有
    该代码本地最后一条记录正好落在这一天、且最近 ``FIVE_DAY`` 个交易日都有完整读数时才计算；
    落后、条数不够或 ``pct_chg`` 为空都按本地缺失处理，交由调用方走网络，绝不用陈旧数据
    或残缺窗口凑一个值。``pct_chg`` 本身是日收益率，5 条连乘就是 5 个交易日的区间涨幅，
    不需要像收盘价那样多取一条基准。

    区间涨幅用 ``pct_chg`` 连乘（与 ``fusion_daily_kline`` 写入侧的前复权涨跌幅同口径），
    不拿不复权收盘价反推。读库失败只记日志并返回空字典，本地层是加速层，不阻断网络降级。
    """
    symbols: List[str] = []
    for code in codes:
        digits = normalize_symbol(code)
        if digits and digits not in symbols:
            symbols.append(digits)
    end = normalize_trade_date(trade_date)
    if not symbols or not end:
        return {}

    start = (date.fromisoformat(end) - timedelta(days=HISTORY_LOOKBACK_DAYS)).isoformat()
    names = ", ".join(f":c{index}" for index in range(len(symbols)))
    params: Dict[str, Any] = {f"c{index}": code for index, code in enumerate(symbols)}
    params["start"] = start
    params["end"] = end
    try:
        rows = db.fetch_all(
            f"SELECT symbol, trade_date, pct_chg FROM {DAILY_KLINE_TABLE} "
            f"WHERE symbol IN ({names}) AND trade_date >= :start AND trade_date <= :end "
            "ORDER BY symbol, trade_date",
            params,
            engine=engine,
        )
    except Exception as exc:  # 读不到本地就全部回网络，日志保留真实原因
        logger.warning(
            "本地日线读取失败，五日涨幅全部转网络取数：%s: %s", type(exc).__name__, exc
        )
        return {}

    grouped: Dict[str, Dict[str, Optional[float]]] = {}
    for row in rows:
        code = normalize_symbol(row.get("symbol"))
        day = normalize_trade_date(row.get("trade_date"))
        if code and day:
            grouped.setdefault(code, {})[day] = db.finite_number(row.get("pct_chg"))

    output: Dict[str, float] = {}
    for code, by_day in grouped.items():
        days = sorted(by_day)
        if len(days) < FIVE_DAY or days[-1] != end:
            continue
        window = [by_day[day] for day in days[-FIVE_DAY:]]
        if any(value is None for value in window):
            continue
        factor = 1.0
        for pct in window:
            factor *= 1.0 + pct / 100.0
        output[code] = (factor - 1.0) * 100.0
    return output


class AkshareSource:
    """现价表兜底：先按现价表字段粗筛，再对候选补精算字段，做不到的项如实标为降级。"""

    name = "akshare"
    #: 配置读不到时生效的默认有效期；实例的实际取值见 ``_cache_ttl``。
    CACHE_TTL = SPOT_CACHE_TTL

    def __init__(self, loader: Optional[Callable[[], Any]] = None, cache_ttl: Optional[float] = None) -> None:
        self._loader = loader
        self._explicit_ttl = float(cache_ttl) if cache_ttl is not None else None
        self._cache: Optional[List[Dict[str, Any]]] = None
        self._cached_at = 0.0
        slot = f"picker_akshare_{id(self)}"
        self._attempts: ContextVar[List[Dict[str, Any]]] = ContextVar(
            f"{slot}_attempts", default=[]
        )
        self._missing_columns: ContextVar[Tuple[str, ...]] = ContextVar(
            f"{slot}_missing", default=()
        )
        self._evaluated: ContextVar[int] = ContextVar(f"{slot}_evaluated", default=0)
        self._degraded: ContextVar[Tuple[str, ...]] = ContextVar(
            f"{slot}_degraded", default=()
        )
        self._spot_attempts: List[Dict[str, Any]] = []

    @property
    def _cache_ttl(self) -> float:
        """当前生效的缓存有效期：显式传值优先，否则每次判定都读配置，配置页改完即生效。"""
        if self._explicit_ttl is not None:
            return self._explicit_ttl
        return _spot_cache_ttl(self.CACHE_TTL)

    @property
    def available(self) -> bool:
        return True

    @property
    def attempts(self) -> List[Dict[str, Any]]:
        return [dict(item) for item in self._attempts.get()]

    @property
    def missing_columns(self) -> Tuple[str, ...]:
        return tuple(self._missing_columns.get())

    @property
    def evaluated(self) -> int:
        return int(self._evaluated.get())

    @property
    def degraded(self) -> Tuple[str, ...]:
        return tuple(self._degraded.get())

    def _remember(self, attempts: Sequence[Mapping[str, Any]]) -> None:
        self._attempts.set([dict(item) for item in attempts])

    def _load(self) -> List[Dict[str, Any]]:
        loader = self._loader or _default_spot_loader
        frame = loader()
        if hasattr(frame, "to_dict"):
            return list(frame.to_dict(orient="records"))
        return [dict(item) for item in frame or []]

    async def spot_table(self) -> List[Dict[str, Any]]:
        fresh = time.monotonic() - self._cached_at < self._cache_ttl
        if self._cache is not None and fresh:
            self._remember(self._spot_attempts)
            return self._cache
        if self._loader is not None:
            rows = await asyncio.to_thread(self._load)
            self._spot_attempts = [
                {
                    "provider": "akshare",
                    "ok": bool(rows),
                    "reason": "ok" if rows else "empty",
                }
            ]
        else:
            register_spot_field()
            from fusion.adapters.field_executor import fetch_field, run_sync

            outcome = await asyncio.to_thread(
                lambda: run_sync(
                    fetch_field(get_field(FIELD_SPOT_TABLE), {}, breaker=_spot_breaker()),
                    thread_name="picker-spot-field",
                )
            )
            self._spot_attempts = [dict(item) for item in outcome.attempts]
            if outcome.ok:
                rows = list(outcome.rows)
            else:
                reason = classify_empty(outcome.attempts, outcome.missing_columns, 0)
                if reason == "market_empty":
                    rows = []
                else:
                    self._remember(self._spot_attempts)
                    raise FusionError(
                        FusionErrorCode.PROVIDER_UNAVAILABLE,
                        f"现价表全链不可用：{_attempts_text(outcome.attempts)}",
                        details={
                            "module": "picker",
                            "field": FIELD_SPOT_TABLE,
                            "attempts": outcome.attempts,
                        },
                    )
        self._cache, self._cached_at = rows, time.monotonic()
        self._remember(self._spot_attempts)
        return rows

    async def fetch(
        self,
        filters: Mapping[str, Any],
        limit: int,
        order_by: Optional[Mapping[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """两段式筛选：现价表字段粗筛 → 候选补精算字段 → 精算判据 → 排序截断。

        精算候选先按排序字段排一次再截到 ``MAX_CANDIDATES``，免得任意顺序取前 200 只；
        精算后的最终排序与 ``limit`` 截断仍在最后做。
        """
        # 本实例被多次 / 并发调用：行业映射按任务存放，每次取数先清掉上一次的。
        clear_industry_matches()
        rows = await self.spot_table()
        attempts: List[Dict[str, Any]] = [dict(item) for item in self._spot_attempts]
        self._evaluated.set(len(rows))
        refine: Dict[str, Any] = {}
        for key in REFINE_KEYS:
            value = filters.get(key)
            if value is None:
                continue
            if as_number(value) is None:
                logger.warning("精算条件 %s 的界限 %r 不是数值，按未配置处理", key, value)
                continue
            refine[key] = value
        industries = industry_names(filters.get(INDUSTRY_FILTER_KEY))
        coarse_filters = {
            key: value
            for key, value in filters.items()
            if key not in refine and key != INDUSTRY_FILTER_KEY
        }
        matched = [row for row in rows if _passes(row, coarse_filters)]
        if industries:
            # 行业条件是代码白名单，不是现价表列上的阈值：先解析成成分股代码集合，
            # 再对粗筛结果判一次；解析失败 / 名字匹配不到都在 industry_code_whitelist 里报错。
            whitelist = await asyncio.to_thread(industry_code_whitelist, industries)
            remember_industry_matches(getattr(whitelist, "matches", ()))
            matched = [
                row
                for row in matched
                if normalize_symbol(pick_value(row, ("代码", "股票代码"))) in whitelist
            ]
        fieldname = str((order_by or {}).get("field") or "")
        # 配置里的历史列名（净利润增长率等）在兜底行上不存在；查一次别名表，
        # 兜底排序按规范列名做，基础层仍按配置里的列名排问财结果。
        sort_field = ORDER_FIELD_ALIASES.get(fieldname, fieldname)
        desc = bool((order_by or {}).get("desc", True))

        # 全市场快照类条件对全部粗筛结果生效：它们各是一张全市场表，按代码查即可，
        # 不是「逐只请求」，所以不受候选集上限约束。先把它们判完，后面的 200 只上限
        # 只用来兜住必须逐只取数的五日涨幅；否则名额会被不满足快照条件的行占掉。
        snapshot_keys = [key for key in refine if key in SNAPSHOT_REFINE_KEYS]
        # 排序键是快照列但没被配置成过滤条件时，也要把它补上，否则兜底行没有这一列、
        # 排序退化成原表顺序。
        attach_keys = list(snapshot_keys)
        if sort_field in SNAPSHOT_REFINE_KEYS and sort_field not in attach_keys:
            attach_keys.append(sort_field)
        if attach_keys:
            matched, refine_attempts = await self._with_refine_fields(matched, attach_keys)
            attempts.extend(refine_attempts)
        if snapshot_keys:
            snapshot_filters = {key: refine[key] for key in snapshot_keys}
            matched = [
                row for row in matched if _passes(row, snapshot_filters, exclusions=False)
            ]
        truncated = 0
        if FIVE_DAY_REFINE_KEY in refine:
            # 先按排序字段排一次，决定哪些标的进入逐只取五日涨幅的 200 只名额；
            # 没有五日涨幅条件时不存在这层截断，排序只需最后做一次。
            if sort_field and sort_field != FIVE_DAY_REFINE_KEY:
                matched.sort(key=lambda row: _sort_pair(row, sort_field, desc))
            elif sort_field == FIVE_DAY_REFINE_KEY:
                # 五日涨幅逐只取，无法在截断前铺满全市场；候选只能按现价表顺序先截断。
                logger.warning(
                    "排序字段 %s 需逐只取数，候选按现价表顺序截断为 %d 只后再排序",
                    sort_field,
                    MAX_CANDIDATES,
                )
            truncated = len(matched) if len(matched) > MAX_CANDIDATES else 0
            if truncated:
                logger.warning(
                    "策略兜底候选命中 %d 只，逐只取五日涨幅前按上限 %d 只截断",
                    truncated,
                    MAX_CANDIDATES,
                )
                matched = matched[:MAX_CANDIDATES]
            matched, five_day_attempts = await self._with_five_day(matched)
            attempts.extend(five_day_attempts)
            matched = [
                row
                for row in matched
                if _passes(
                    row,
                    {FIVE_DAY_REFINE_KEY: refine[FIVE_DAY_REFINE_KEY]},
                    exclusions=False,
                )
            ]
            if truncated:
                marker = (
                    f"按上限截断：逐只取数的候选超过 {MAX_CANDIDATES} 只，"
                    f"仅前 {MAX_CANDIDATES} 只参与精算"
                )
                if matched:
                    matched = [_with_marker(row, marker) for row in matched]
                else:
                    logger.warning(
                        "候选按上限 %d 只截断后无标的通过五日涨幅判据（截断前 %d 只）",
                        MAX_CANDIDATES,
                        truncated,
                    )

        if sort_field:
            matched.sort(key=lambda row: _sort_pair(row, sort_field, desc))
        self._remember(attempts)
        self._missing_columns.set(())
        self._degraded.set(())
        return matched[: max(1, int(limit))]

    async def _with_refine_fields(
        self, rows: Sequence[Mapping[str, Any]], metrics: Sequence[str]
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """经 ``picker.refine`` 字段补齐精算列：业绩 / 资金流 / 比率按代码缝进候选行。

        精算源按本次需要的列收窄：只要业绩与比率时不问同花顺，只要资金流时不拉业绩表。
        取不到数、整表空、整列空都在这里明确报错，不把「数据管道断了」判成「没有标的」。
        """
        wanted = tuple(key for key in REFINE_COLUMNS if key in set(metrics))
        if not wanted:
            return list(rows), []
        codes = []
        for row in rows:
            code = normalize_symbol(pick_value(row, ("代码", "股票代码")))
            if code and code not in codes:
                codes.append(code)
        if not codes:
            return list(rows), []
        snapshot_needed = bool(set(wanted) & set(SNAPSHOT_REFINE_KEYS))
        fund_needed = "主力净流入" in wanted
        sources = tuple(
            source
            for source in REFINE_SOURCES
            if (snapshot_needed and source in _REFINE_SNAPSHOT_SOURCES)
            or (fund_needed and source in _REFINE_FUND_SOURCES)
        )
        register_picker_fields()
        spec = replace(get_field(FIELD_REFINE), columns=wanted, sources=sources)
        from fusion.adapters.chain import resolve_sources

        if not resolve_sources(spec):
            raise PickerDataUnavailable(
                f"{_labels_for(wanted)}取数失败：配置链里没有可用的精算源",
                empty_reason="sources_failed",
                attempts=self.attempts,
            )
        ctx: Dict[str, Any] = {
            "codes": codes,
            "metrics": wanted,
            "failures": {},
            "empty_labels": [],
        }
        from fusion.adapters.field_executor import fetch_field, run_sync

        outcome = await asyncio.to_thread(
            lambda: run_sync(
                fetch_field(spec, ctx),
                thread_name="picker-refine-field",
            )
        )
        attempts = [dict(item) for item in outcome.attempts]
        if not outcome.ok:
            failures = [str(item) for item in (ctx.get("failures") or {}).values()]
            empty_labels = [str(item) for item in (ctx.get("empty_labels") or ())]
            if failures:
                message = "；".join(dict.fromkeys(failures))
                reason = "sources_failed"
            elif empty_labels:
                message = (
                    f"{'、'.join(dict.fromkeys(empty_labels))}取数失败：返回空表，"
                    "无法区分「没有符合条件的标的」与「数据管道中断」"
                )
                reason = "sources_failed"
            else:
                reason = classify_empty(outcome.attempts, outcome.missing_columns, 0)
                if reason == "market_empty":
                    reason = "sources_failed"
                message = f"{_labels_for(wanted)}取数失败：{empty_reason_message(reason)}"
            combined = [*self._spot_attempts, *attempts]
            self._remember(combined)
            raise PickerDataUnavailable(message, empty_reason=reason, attempts=combined)
        globally_empty = set(ctx.get("empty_columns") or ())
        missing = [column for column in outcome.missing_columns if column in globally_empty]
        if missing:
            # 只把「整张表都没有这一列」判成缺列；源有该列、只是某些候选没读数时，
            # 缺值由判据判不通过，不能把整次取数判成失败。
            parts = [
                f"{REFINE_LABELS.get(column, '精算快照')}取数失败：{column}整表无可用读数"
                for column in missing
            ]
            message = "；".join(parts)
            combined = [*self._spot_attempts, *attempts]
            self._remember(combined)
            raise PickerDataUnavailable(
                message, empty_reason="columns_missing", attempts=combined
            )
        by_code = {
            normalize_symbol(row.get("代码")): row
            for row in outcome.rows
            if normalize_symbol(row.get("代码"))
        }
        merged: List[Dict[str, Any]] = []
        for row in rows:
            code = normalize_symbol(pick_value(row, ("代码", "股票代码")))
            record = dict(row)
            data = by_code.get(code) or {}
            for column in wanted:
                record[column] = data.get(column)
            merged.append(record)
        return merged, attempts

    async def _with_five_day(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """经 ``picker.five_day`` 字段补五日涨幅：本地日线优先，缺失再逐只走网络。

        单只取不到数仍写 ``None``，由判据判不通过；不造零值、不拿旧数据冒充最近五日。
        """
        codes = []
        for row in rows:
            code = normalize_symbol(pick_value(row, ("代码", "股票代码")))
            if code and code not in codes:
                codes.append(code)
        if not codes:
            return list(rows), []
        register_picker_fields()
        ctx: Dict[str, Any] = {"codes": codes}
        from fusion.adapters.field_executor import fetch_field, run_sync

        outcome = await asyncio.to_thread(
            lambda: run_sync(
                fetch_field(get_field(FIELD_FIVE_DAY), ctx),
                thread_name="picker-five-day-field",
            )
        )
        attempts = [dict(item) for item in outcome.attempts]
        values = {
            normalize_symbol(row.get("代码")): row.get(FIVE_DAY_REFINE_KEY)
            for row in outcome.rows
            if normalize_symbol(row.get("代码"))
        }
        merged: List[Dict[str, Any]] = []
        for row in rows:
            code = normalize_symbol(pick_value(row, ("代码", "股票代码")))
            record = dict(row)
            record[FIVE_DAY_REFINE_KEY] = values.get(code)
            merged.append(record)
        return merged, attempts


def _load_eastmoney_spot() -> Any:
    """东财 push2 全市场现价：保留适配器，但实测对端掐断，不参与现价表轮转。

    2026-12-02 容器内实测：``ak.stock_zh_a_spot_em()`` 走 ``push2.eastmoney.com``，
    直连与经代理都返回 ``RemoteDisconnected``（对端关闭连接）。同一天 ``qt.gtimg.cn``
    与 ``datacenter-web.eastmoney.com`` 均正常，故现价表把腾讯提到首位、不再把本函数
    列入可用源；函数本身不删，便于出口恢复后重新启用。
    """
    import akshare as ak

    return ak.stock_zh_a_spot_em()


TENCENT_URL = "https://qt.gtimg.cn/q="
TENCENT_BATCH_SIZE = 800
TENCENT_TIMEOUT = 20.0
TENCENT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
}

#: 腾讯单条行情里各列所在的下标与单位换算系数（成交额单位万元、总市值单位亿元）。
TENCENT_FIELDS = (
    ("代码", 2, 1.0),
    ("名称", 1, 1.0),
    ("最新价", 3, 1.0),
    ("昨收", 4, 1.0),
    ("今开", 5, 1.0),
    ("成交额", 37, 10000.0),
    ("换手率", 38, 1.0),
    ("市盈率-动态", 39, 1.0),
    ("总市值", 45, 1e8),
    ("市净率", 46, 1.0),
)


def _spot_number(value: Any, scale: float = 1.0) -> Optional[float]:
    """文本数值转 float 并乘单位系数；转不了返回 None，由筛选逻辑当作缺值跳过。"""
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return number * scale


#: 交易所前缀：东财与腾讯给的是纯六位，新浪给的是 ``sh`` / ``sz`` / ``bj`` + 六位。
_EXCHANGE_PREFIXES: Tuple[str, ...] = ("sh", "sz", "bj")


def normalize_code(raw: Any) -> str:
    """把各源返回的代码统一成纯六位数字；归一不了返回空串。

    归一化只做「剥前缀 + 校验六位」，**不补零**：补零会把 ``'5'`` 猜成 ``'000005'``，
    那是另一只票，宁可返回空串让调用方跳过。

    与 :func:`fusion.picker.base.normalize_symbol` 不是同一把尺子：那一个在整串里**搜**六位数字
    （``'600519.5'`` 会被它取成 ``'600519'``），用在「用户输入的写法五花八门、能认就认」的解析口。
    这一个只认**整串恰好六位**：多一位、带小数点、带后缀一律判空。因为它的下游是「按代码前缀判
    交易所」（科创板 / 北交所），猜错等于把别所的票当成目标所，所以只做证明得了的归一。
    """
    text = str("" if raw is None else raw).strip().lower()
    for prefix in _EXCHANGE_PREFIXES:
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    return text if len(text) == 6 and text.isdigit() else ""


#: 六位代码「属于哪个所」的分段表 —— 这是**全仓唯一一份**口径，换手率链的
#: ``fusion.activity.snapshot._exchange_symbol`` 引用的是同一个常量与同一个函数，不许两处各写一套。
#:
#: 它只占**兜底位**：用在「必须拼出一个交易所前缀、而手上既没有交易所标记也没有中文名依据」
#: 的场合（腾讯报价串的 ``sh`` / ``sz`` / ``bj`` 前缀）。标的身份不从这里取依据 —— 换手率的
#: 身份键是「六位代码 + 中文名」（``fusion.activity.snapshot._rate_key``），同号不同所由名称
#: 分开，不靠首位数字猜。段位不因身份重构而增加：表里这 16 条已是实测的真实段位，不再增段。
#: 按 ``(段前缀, 交易所)`` 顺序判，命中即止；前缀长度不齐，所以 ``920`` 这类三位段必须排在
#: 同首位的一位段前面。
#:
#: 依据是实测的真实代码段（逐段向 ``qt.gtimg.cn`` 求证，括号里是实测样本）：
#:
#: - ``920`` 北交所现段：北交所名单 353 只**全部**是 920xxx（920000 安徽凤凰）；
#: - ``8`` / ``4`` 北交所与股转系统：43/83/87 开头的存量代码仍在报价（430047 诺思兰德、
#:   830799 艾融软件、870199 倍益康），而这两个首位在沪深两市没有别的用途；
#: - ``5`` / ``6`` / ``9`` 沪市：5 基金（510300 / 563300）、6 主板与科创板（600000 / 688111）、
#:   9 沪 B（900901）；
#: - ``0`` / ``3`` 深市：0 主板（000001 / 002050 / 003816）、3 创业板（300750 / 301001）；
#: - ``200`` 深 B（200011 深物业B）与 ``204`` 沪市质押式回购（204001）都以 2 开头，只能按
#:   三位段分，不能按首位一刀切；
#: - ``11`` 沪市可转债（110043 / 111000 / 113050）、``12`` 深市可转债（123001 / 127045 / 128036）；
#: - ``15`` / ``16`` / ``18`` 深市基金、LOF 与 REIT（159915 / 160106 / 180101）；
#: - ``13`` 深市质押式回购（131810）。
#:
#: 表外的首位数字（7 开头的申购配号段、14/17/19、201/21x 等）在三个所都取不到报价：
#: 判不出来就返回 ``None``，由调用方按「报错交给降级链、不猜交易所」处理，不在这里挑一个。
TENCENT_EXCHANGE_SEGMENTS: Sequence[Tuple[str, str]] = (
    ("920", "bj"),
    ("8", "bj"),
    ("4", "bj"),
    ("5", "sh"),
    ("6", "sh"),
    ("9", "sh"),
    ("0", "sz"),
    ("3", "sz"),
    ("200", "sz"),
    ("204", "sh"),
    ("11", "sh"),
    ("12", "sz"),
    ("13", "sz"),
    ("15", "sz"),
    ("16", "sz"),
    ("18", "sz"),
)


def exchange_marker_for(digits: Any) -> Optional[str]:
    """六位代码属于哪个所（``sh`` / ``sz`` / ``bj``）；判不出来返回 ``None``。

    口径只有一份：:data:`TENCENT_EXCHANGE_SEGMENTS`。它是**兜底**：只给「必须拼交易所前缀、
    又没有标记与中文名可用」的调用方（``_tencent_symbol`` 与换手率链拼报价串的那一处）。
    判身份别用它 —— 同一个六位代码在沪市是指数、在深市是个股，段位表按首位只能判个股口径。
    """
    code = str(digits or "").strip()
    for prefix, marker in TENCENT_EXCHANGE_SEGMENTS:
        if code.startswith(prefix):
            return marker
    return None


def _tencent_symbol(code: Any) -> Optional[str]:
    """六位代码加上交易所前缀；不足六位或判不出交易所的代码返回 None。

    只服务「拼报价串」这一个用途：入参是代码表里的六位数字，既没有标记也没有中文名，
    所以走兜底分段。分段口径不在这里定，见 :data:`TENCENT_EXCHANGE_SEGMENTS`；判不出来就回
    ``None``，调用方在拼请求时把这只票排除掉（``_load_tencent_spot`` 按真值过滤），不猜一个交易所。

    不足六位一律拒绝，**不补零**：``'5'`` 补零成 ``'000005'`` 是另一只票（世纪星源），
    补出来的报价串会把别人的价格记到这一只头上。
    """
    digits = normalize_code(code)
    if not digits:
        return None
    marker = exchange_marker_for(digits)
    return f"{marker}{digits}" if marker else None


def _parse_tencent_payload(text: str) -> List[Dict[str, Any]]:
    """解析 qt.gtimg.cn 的响应体，输出中文列名的行情记录。"""
    rows: List[Dict[str, Any]] = []
    for chunk in str(text or "").split(";"):
        if '="' not in chunk:
            continue
        body = chunk.split('="', 1)[1]
        if body.endswith('"'):
            body = body[:-1]
        fields = body.split("~")
        if len(fields) < 46:
            continue
        record: Dict[str, Any] = {}
        for column, index, scale in TENCENT_FIELDS:
            raw = fields[index]
            record[column] = str(raw).strip() if column in ("代码", "名称") else _spot_number(raw, scale)
        if not record.get("代码"):
            continue
        rows.append(record)
    return rows


def _load_tencent_spot() -> Any:
    """腾讯批量行情：先用 akshare 取代码表，再分批向 qt.gtimg.cn 取价。"""
    import akshare as ak
    import pandas as pd
    import requests

    listing = ak.stock_info_a_code_name()
    columns = list(getattr(listing, "columns", []))
    codes = list(listing["code"]) if "code" in columns else []
    symbols = [item for item in (_tencent_symbol(code) for code in codes) if item]
    if not symbols:
        raise RuntimeError("腾讯行情取不到 A 股代码表")

    records: List[Dict[str, Any]] = []
    batches = 0
    timeout = _fetch_timeout(TENCENT_TIMEOUT)
    for start in range(0, len(symbols), TENCENT_BATCH_SIZE):
        batch = symbols[start : start + TENCENT_BATCH_SIZE]
        batches += 1
        try:
            response = requests.get(
                TENCENT_URL + ",".join(batch),
                headers=TENCENT_HEADERS,
                timeout=timeout,
            )
            response.raise_for_status()
            text = response.content.decode("gbk", errors="replace")
        except Exception as exc:
            logger.warning("腾讯行情第 %d 批请求失败，跳过该批：%s: %s", batches, type(exc).__name__, exc)
            continue
        parsed = _parse_tencent_payload(text)
        if not parsed:
            logger.warning("腾讯行情第 %d 批无可解析条目，跳过该批", batches)
            continue
        records.extend(parsed)

    if not records:
        raise RuntimeError(f"腾讯行情 {batches} 批均无可解析条目")
    return pd.DataFrame(records)


def _load_sina_spot() -> Any:
    """新浪全市场现价：实测 403，只作为腾讯之后的末位兜底，不参与首轮尝试。"""
    import akshare as ak

    return ak.stock_zh_a_spot()


#: 现价表实际可用的两个源，直接复用全局链里已有的「选股与通用行情源」条目：
#: 腾讯 → 新浪。2026-12-02 容器内实测：``qt.gtimg.cn`` 正常返回茅台报价；东财
#: ``push2.eastmoney.com`` 被对端掐断；新浪实测 403，只能排在腾讯之后、不参与首轮尝试。
#: 东财的适配器保留在 ``_SPOT_LOADERS`` 里（见 :func:`_load_eastmoney_spot`），但不列入
#: 本元组，执行器不会把它当可用源轮转。同花顺无全市场现价接口（akshare 里没有
#: ``stock_zh_a_spot_ths``），补不出「全 A 股现价表」这一级，故可用源只有两个。
SPOT_SOURCE_EASTMONEY = "eastmoney"
SPOT_SOURCE_TENCENT = "tencent"
SPOT_SOURCE_SINA = "sina"
SPOT_SOURCES: Tuple[str, ...] = (
    SPOT_SOURCE_TENCENT,
    SPOT_SOURCE_SINA,
)

#: 字段组名：现价表是宽表，整表注册一个字段、由执行器一次调度；按列拆几十个 spec
#: 只会让同一张表被请求几十次。
FIELD_SPOT_TABLE = "picker.spot_table"

#: 源名 → 现有 loader。loader 的内部取数实现原样不动，这里只换调度层。
_SPOT_LOADERS: Dict[str, Callable[[], Any]] = {
    SPOT_SOURCE_EASTMONEY: _load_eastmoney_spot,
    SPOT_SOURCE_TENCENT: _load_tencent_spot,
    SPOT_SOURCE_SINA: _load_sina_spot,
}


def _spot_rows(frame: Any) -> List[Dict[str, Any]]:
    """loader 的返回值转成行字典列表；空表返回空列表，由执行器按本级失败降级。"""
    if hasattr(frame, "to_dict"):
        return list(frame.to_dict(orient="records"))
    if isinstance(frame, (list, tuple)):
        return [dict(item) for item in frame]
    raise RuntimeError(f"现价表返回值不可判定（{type(frame).__name__}）")


class _SpotSourceAdapter:
    """字段执行器认的最小适配器：把同步 loader 的宽表转成行字典列表。"""

    def __init__(self, source: str, loader: Callable[[], Any]) -> None:
        self.name = source
        self._loader = loader

    def fetch(self, ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
        rows = _spot_rows(self._loader())
        # 行键跨源对齐：东财/腾讯给纯六位，新浪给 ``sh`` / ``sz`` / ``bj`` + 六位。
        # 只归一行键列的值（列名不变），否则同一只票会被缝成两行。
        for row in rows:
            code = normalize_code(row.get("代码") or row.get("股票代码"))
            if code:
                row["代码"] = code
        return rows


def _make_spot_adapter(source: str) -> Optional[_SpotSourceAdapter]:
    """按源名造适配器；不支持这一源返回 None，由执行器记 unsupported 并换下一级。"""
    loader = _SPOT_LOADERS.get(source)
    if loader is None:
        return None
    return _SpotSourceAdapter(source, loader)


#: 现价表关心的列：全部取自源实际返回的中文列名（腾讯 ``TENCENT_FIELDS``、
#: 新浪 ``stock_zh_a_spot``），不为凑缝合新造列。腾讯缺 ``涨跌幅`` / ``量比``，
#: 由新浪按列补；东财适配器虽保留，但不参与轮转，不再作为补列来源。
SPOT_COLUMNS: Tuple[str, ...] = (
    "最新价",
    "涨跌幅",
    "换手率",
    "量比",
    "市盈率-动态",
    "市净率",
    "总市值",
    "成交额",
)

#: 现价表字段组的唯一一份声明：注册按对象幂等，重建新对象会被注册表判成覆盖。
#: 行键是股票代码（三源都返回 ``代码``，东财/腾讯为纯六位、新浪带交易所前缀），
#: 列集是现价表关心的数据列；缺列由执行器 ``_stitch`` 按列向下一源补。
_SPOT_FIELD_SPEC = FieldSpec(
    name=FIELD_SPOT_TABLE,
    module="picker",
    sources=SPOT_SOURCES,
    make_adapter=_make_spot_adapter,
    # 既有裁定（2026-11-29）：现价表不建本地层，请求直达网络链。
    local_tier=None,
    key=("代码",),
    columns=SPOT_COLUMNS,
)


def register_spot_field() -> None:
    """登记现价表字段组；导入时执行一次，注册表被清空（测试）后可重入，幂等。"""
    register_field(_SPOT_FIELD_SPEC)


register_spot_field()


# ---------------------------------------------------------------------------
# 选股三字段：候选池（问财查询）、逐只精算、五日涨幅
# ---------------------------------------------------------------------------

#: 候选池字段：问财查询返回的候选行。列集与行键不声明 —— 问财的列由请求串决定，
#: 是「整行候选」而不是可逐列缝合的宽表；执行器按首源成功整表返回。
FIELD_CANDIDATE_POOL = "picker.candidate_pool"

#: 逐只精算字段：业绩 / 资金流 / 比率三路快照按代码缝进同一行。
FIELD_REFINE = "picker.refine"

#: 五日涨幅字段：本地日线优先，缺失再逐只网络取数。
FIELD_FIVE_DAY = "picker.five_day"

#: 精算字段的列集：全部取自 ``fin_snapshot`` 与现价表既有中文列名，不新造列。
REFINE_COLUMNS: Tuple[str, ...] = (
    "营收同比增长",
    "净利润同比增长",
    "主力净流入",
    "股息率",
    "资产负债率",
)

#: 各精算列由哪条管道供数：报错文案与「返回空表」判定都按这张表点名。
REFINE_LABELS: Dict[str, str] = {
    "营收同比增长": "业绩快照",
    "净利润同比增长": "业绩快照",
    "主力净流入": "资金流快照",
    "股息率": "比率快照",
    "资产负债率": "比率快照",
}

#: 精算字段支持的精算源：东财/akshare 供业绩与比率，同花顺两路供个股资金流。
REFINE_SOURCES: Tuple[str, ...] = ("eastmoney", "akshare", "ths_flow", "ths")
_REFINE_SNAPSHOT_SOURCES: Tuple[str, ...] = ("eastmoney", "akshare")
_REFINE_FUND_SOURCES: Tuple[str, ...] = ("ths_flow", "ths")


def _requested_codes(ctx: Mapping[str, Any]) -> List[str]:
    """本次要精算的六位代码（去重保序）；调用方通过 ``ctx["codes"]`` 钉住候选集。"""
    codes: List[str] = []
    for raw in ctx.get("codes") or ():
        code = normalize_symbol(raw)
        if code and code not in codes:
            codes.append(code)
    return codes


def _record_failure(ctx: Mapping[str, Any], provider: str, message: str) -> None:
    """把逐源原始错误按源名捎回编排层：执行器 attempts 只留异常类型名。"""
    failures = ctx.get("failures")
    if isinstance(failures, dict):
        failures[provider] = message


#: 财务数据中心兜底的三列：快照字典（业绩 / 比率）与字段名。
#: 股息率不在其中 —— 它取年度分红送配表，数据中心这三张报表不供该口径。
DATACENTER_FINANCIAL_FIELDS: Dict[str, Tuple[str, str]] = {
    "营收同比增长": ("performance", "revenue_yoy"),
    "净利润同比增长": ("performance", "profit_yoy"),
    "资产负债率": ("ratio", "debt_ratio"),
}


def _financial_gaps(
    codes: Sequence[str],
    needed: Set[str],
    performance: Mapping[str, Mapping[str, Any]],
    ratio: Mapping[str, Mapping[str, Any]],
) -> Dict[str, List[str]]:
    """本次要用的财务列里，现有快照缺读数的代码：``{列: [代码...]}``。"""
    gaps: Dict[str, List[str]] = {}
    for metric, (group, field) in DATACENTER_FINANCIAL_FIELDS.items():
        if metric not in needed:
            continue
        snapshot = performance if group == "performance" else ratio
        missing = [code for code in codes if (snapshot.get(code) or {}).get(field) is None]
        if missing:
            gaps[metric] = missing
    return gaps


class _WencaiCandidateAdapter:
    """候选池字段的问财适配器：一次查询一行候选。"""

    name = "wencai"

    def fetch(self, ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
        question = str(ctx.get("question") or "").strip()
        limit = int(ctx.get("limit") or 50)
        provider = ctx.get("wencai_provider")
        if provider is None:
            from tradingagents.dataflows.providers.wencai_provider import WencaiProvider

            provider = WencaiProvider()
        return list(provider.query_rows(question, limit) or [])


class _RefineSnapshotAdapter:
    """业绩 / 比率快照适配器：只拉本次需要的表，按候选代码铺成行。"""

    def __init__(self, source: str) -> None:
        self.name = source

    def fetch(self, ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
        metrics = tuple(str(item) for item in (ctx.get("metrics") or REFINE_COLUMNS))
        codes = _requested_codes(ctx)
        if not codes:
            return []
        needed = set(metrics)
        need_performance = bool(needed & {"营收同比增长", "净利润同比增长"})
        need_ratio = bool(needed & {"股息率", "资产负债率"})
        performance: Dict[str, Dict[str, Optional[float]]] = {}
        ratio: Dict[str, Dict[str, Optional[float]]] = {}
        snapshot_error: Optional[BaseException] = None
        snapshot_message = ""
        try:
            if need_performance:
                performance = fetch_performance_snapshot()
            if need_ratio:
                ratio = fetch_ratio_snapshot()
        except Exception as exc:  # noqa: BLE001 - 东财源还可由数据中心兜底
            snapshot_error = exc
            snapshot_message = f"{_labels_for(metrics)}取数失败：{type(exc).__name__}: {exc}"
            _record_failure(ctx, self.name, snapshot_message)
            if self.name != "eastmoney":
                raise
        if self.name == "eastmoney":
            # 本地快照（fin_snapshot 的按交易日缓存 / 比率快照）缺该股或该列时，
            # 才按代码向财务数据中心要这三列；快照齐全时一个请求也不发。
            gaps = _financial_gaps(codes, needed, performance, ratio)
            if gaps:
                from fusion.adapters.eastmoney import fetch_financial_metrics

                metrics_to_fill = tuple(DATACENTER_FINANCIAL_FIELDS[key][1] for key in gaps)
                gap_codes = [
                    code
                    for code in codes
                    if any(code in missing for missing in gaps.values())
                ]
                period = _ReportDay.report_period(_ReportDay.today())
                try:
                    extra = fetch_financial_metrics(gap_codes, metrics_to_fill, period)
                except Exception as exc:  # noqa: BLE001 - 数据中心这一源失败，换下一源
                    message = (
                        f"{_labels_for(tuple(gaps))}取数失败（东财数据中心）："
                        f"{type(exc).__name__}: {exc}"
                    )
                    if snapshot_error is not None:
                        message = f"{snapshot_message}；{message}"
                    _record_failure(ctx, self.name, message)
                    raise
                if not extra:
                    message = f"{_labels_for(tuple(gaps))}取数失败（东财数据中心）：返回空表"
                    if snapshot_error is not None:
                        message = f"{snapshot_message}；{message}"
                    _record_failure(ctx, self.name, message)
                    raise RuntimeError(message)
                for metric, (group, field) in DATACENTER_FINANCIAL_FIELDS.items():
                    target = performance if group == "performance" else ratio
                    missing_codes = set(gaps.get(metric) or ())
                    for code, values in extra.items():
                        if code not in missing_codes:
                            continue
                        value = values.get(field)
                        if value is not None:
                            target.setdefault(code, {})[field] = value
            elif snapshot_error is not None:
                # 快照失败、又没有可由数据中心补的列（例如只缺股息率）：原样上抛。
                raise snapshot_error
        empty_labels: List[str] = ctx.setdefault("empty_labels", [])  # type: ignore[attr-defined]
        empty_columns: List[str] = ctx.setdefault("empty_columns", [])  # type: ignore[attr-defined]
        if need_performance and not performance:
            empty_labels.append("业绩快照")
        if need_ratio and not ratio:
            empty_labels.append("比率快照")
        # 整表有数据、但本次要用的那一列全市场都没有读数：同样是数据没取到。
        if "营收同比增长" in needed and not _has_readings(performance, "revenue_yoy"):
            empty_columns.append("营收同比增长")
        if "净利润同比增长" in needed and not _has_readings(performance, "profit_yoy"):
            empty_columns.append("净利润同比增长")
        if "股息率" in needed and not _has_readings(ratio, "dividend"):
            empty_columns.append("股息率")
        if "资产负债率" in needed and not _has_readings(ratio, "debt_ratio"):
            empty_columns.append("资产负债率")
        if not performance and not ratio:
            # 本次需要的两张表都没取到：返回空表，由执行器记 empty 并换下一源。
            return []
        rows: List[Dict[str, Any]] = []
        for code in codes:
            record: Dict[str, Any] = {"代码": code}
            perf = performance.get(code) or {}
            rat = ratio.get(code) or {}
            if "营收同比增长" in needed:
                record["营收同比增长"] = perf.get("revenue_yoy")
            if "净利润同比增长" in needed:
                record["净利润同比增长"] = perf.get("profit_yoy")
            if "股息率" in needed:
                record["股息率"] = rat.get("dividend")
            if "资产负债率" in needed:
                record["资产负债率"] = rat.get("debt_ratio")
            rows.append(record)
        return rows


class _RefineFundAdapter:
    """个股资金流适配器：同花顺全市场快照按候选代码铺行。"""

    def __init__(self, source: str) -> None:
        self.name = source

    def fetch(self, ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
        codes = _requested_codes(ctx)
        if not codes:
            return []
        try:
            snapshot = fetch_fund_flow_snapshot()
        except Exception as exc:  # noqa: BLE001 - 原样抛给执行器降级，原文另存给编排层
            message = f"资金流快照取数失败：{type(exc).__name__}: {exc}"
            _record_failure(ctx, self.name, message)
            raise
        if not snapshot:
            return []
        return [
            {"代码": code, "主力净流入": snapshot.get(code)}
            for code in codes
        ]


class _FiveDayAdapter:
    """五日涨幅网络级：候选集内逐只取数，单只失败按缺值处理。"""

    name = "akshare"

    def fetch(self, ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
        codes = _requested_codes(ctx)
        if not codes:
            return []
        results: Dict[str, float] = {}
        with ThreadPoolExecutor(max_workers=FIVE_DAY_CONCURRENCY) as pool:
            futures = {pool.submit(fetch_five_day_return, code): code for code in codes}
            for future, code in futures.items():
                try:
                    value = future.result()
                except Exception as exc:  # noqa: BLE001 - 单只失败按缺值处理
                    logger.warning("五日涨幅取数失败（%s），按缺值处理：%s", code, exc)
                    continue
                if value is not None:
                    results[code] = float(value)
        return [{"代码": code, "区间涨幅": value} for code, value in results.items()]


def _labels_for(metrics: Sequence[str]) -> str:
    """本次精算列对应的管道名（去重保序）。"""
    labels: List[str] = []
    for metric in metrics:
        label = REFINE_LABELS.get(str(metric))
        if label and label not in labels:
            labels.append(label)
    return "、".join(labels) or "精算快照"


def _make_candidate_adapter(source: str) -> Optional[_WencaiCandidateAdapter]:
    return _WencaiCandidateAdapter() if source == "wencai" else None


def _make_refine_adapter(source: str) -> Optional[Any]:
    if source in _REFINE_SNAPSHOT_SOURCES:
        return _RefineSnapshotAdapter(source)
    if source in _REFINE_FUND_SOURCES:
        return _RefineFundAdapter(source)
    return None


def _make_five_day_adapter(source: str) -> Optional[_FiveDayAdapter]:
    return _FiveDayAdapter() if source == "akshare" else None


def _latest_daily_date() -> Optional[str]:
    """本地日线表最近一个交易日；表不存在等读库失败原样抛给执行器记本级失败。"""
    row = db.fetch_one(
        f"SELECT MAX(trade_date) AS latest FROM {DAILY_KLINE_TABLE}"
    )
    value = (row or {}).get("latest")
    return str(value) if value else None


def _backfill_daily(start: str, end: str) -> int:
    """本地日线落后时的后台补数：只补本地最新到应有交易日之间的缺口。"""
    from fusion.market.backfill import BackfillService

    return int(BackfillService().increment(start, end))


def _read_local_five_day(ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """第 0 级读本地：全部候选都命中才返回；部分命中时退回网络整批重算。

    字段执行器的本地层是「整级命中即返回」，不能把半张表当最终结果；部分命中时
    返回空表让它继续走网络，保证没有候选拿着缺值进入判据。
    """
    codes = _requested_codes(ctx)
    if not codes:
        return []
    try:
        trade_date = resolve_trade_date(None)
    except Exception as exc:  # noqa: BLE001 - 交易日不可判定只影响本地层
        logger.warning("最近已收盘交易日不可判定，五日涨幅直接走网络：%s", exc)
        return []
    if not trade_date:
        return []
    local = fetch_five_day_returns_local(codes, trade_date, engine=ctx.get("engine"))
    if not local:
        return []
    if len(set(local) & set(codes)) < len(set(codes)):
        return []
    return [
        {"代码": code, "区间涨幅": local[code]}
        for code in codes
        if code in local
    ]


def _five_day_local_tier() -> LocalTier:
    """五日涨幅的本地层：``fusion_daily_kline`` 最后交易日与最近已收盘交易日一致即新鲜。"""
    from fusion.adapters.local_tier import LocalTier

    return LocalTier(
        field=FIELD_FIVE_DAY,
        table=DAILY_KLINE_TABLE,
        expected_key=lambda: str(resolve_trade_date(None) or ""),
        latest_key=_latest_daily_date,
        backfill=_backfill_daily,
    )


_CANDIDATE_POOL_SPEC = FieldSpec(
    name=FIELD_CANDIDATE_POOL,
    module="picker",
    sources=("wencai",),
    make_adapter=_make_candidate_adapter,
    local_tier=None,
)

_REFINE_SPEC = FieldSpec(
    name=FIELD_REFINE,
    module="picker",
    sources=REFINE_SOURCES,
    make_adapter=_make_refine_adapter,
    local_tier=None,
    key=("代码",),
    columns=REFINE_COLUMNS,
)

_FIVE_DAY_SPEC = FieldSpec(
    name=FIELD_FIVE_DAY,
    module="picker",
    sources=("akshare",),
    make_adapter=_make_five_day_adapter,
    local_tier=_five_day_local_tier(),
    key=("代码",),
    columns=("区间涨幅",),
)


def register_picker_fields() -> None:
    """登记候选池 / 精算 / 五日涨幅三字段；注册表被清空后可重入，幂等。"""
    register_field(_CANDIDATE_POOL_SPEC)
    register_field(_REFINE_SPEC)
    register_field(_FIVE_DAY_SPEC)


register_picker_fields()


#: 现价表字段组共用的熔断状态：现价表有缓存，同一个源的多轮失败必须能累计到阈值；
#: 每次取数新建一份熔断状态等于把熔断关掉。
_SPOT_BREAKER: Any = None


def _spot_breaker() -> Any:
    """取现价表字段组共用的熔断状态；首次取数时按出厂熔断参数建一份。

    熔断器在运行期才导入：``adapters.breaker`` 反向依赖本模块的熔断常量，
    模块导入期不能形成双向 import。
    """
    global _SPOT_BREAKER
    if _SPOT_BREAKER is None:
        from fusion.adapters.breaker import Breaker, BreakerPolicy

        _SPOT_BREAKER = Breaker(BreakerPolicy())
    return _SPOT_BREAKER


def _attempts_text(attempts: Sequence[Mapping[str, Any]]) -> str:
    """执行器里没取到数的源 → 一行清单；只写来源、结论与熔断说明，不带异常原文。"""
    parts: List[str] = []
    for item in attempts:
        if item.get("ok"):
            continue
        name = str(item.get("provider") or "")
        reason = str(item.get("reason") or "")
        detail = str(item.get("detail") or "")
        parts.append(f"{name}: {reason}" + (f"（{detail}）" if detail else ""))
    return "；".join(parts) or "无可尝试的来源"


def _default_spot_loader() -> Any:
    """现价表唯一入口：由字段执行器按全局链降级，全链失败抛 ``FusionError``。

    返回类型保持 DataFrame，上层 ``AkshareSource._load`` 与既有调用方不感知调度层改动。
    空表由执行器按本级失败降级；三级全空时抛 ``FUSION_PROVIDER_UNAVAILABLE``。
    """
    from fusion.adapters.field_executor import fetch_field, run_sync

    register_spot_field()
    outcome = run_sync(
        fetch_field(get_field(FIELD_SPOT_TABLE), {}, breaker=_spot_breaker()),
        thread_name="picker-spot-field",
    )
    if not outcome.ok:
        raise FusionError(
            FusionErrorCode.PROVIDER_UNAVAILABLE,
            f"现价表全链不可用：{_attempts_text(outcome.attempts)}",
            details={
                "module": "picker",
                "field": FIELD_SPOT_TABLE,
                "attempts": outcome.attempts,
            },
        )
    if outcome.degraded:
        logger.warning(
            "现价表降级到 %s，未取到数的源：%s",
            outcome.source,
            _attempts_text(outcome.attempts),
        )
    else:
        logger.info("现价表来源命中：%s（%d 行）", outcome.source, len(outcome.rows))
    import pandas as pd

    return pd.DataFrame(outcome.rows)


def _sort_pair(row: Mapping[str, Any], fieldname: str, desc: bool):
    value = as_number(pick_value(row, (fieldname,)))
    if value is None:
        return (1, 0.0)
    return (0, -value if desc else value)


def _with_marker(row: Mapping[str, Any], marker: str) -> Dict[str, Any]:
    """把截断说明放在行首：出结果时列裁剪先保留筛选列，再按行顺序补，行首字段不会被挤掉。"""
    record = {"候选截断": marker}
    record.update(row)
    return record


#: 科创板代码段：688xxx（不分源，东财与腾讯给的都是纯六位）。
_STAR_PREFIXES: Tuple[str, ...] = ("688",)

#: 北交所代码段，三段各有来历，缺一段就漏一批票：
#: - ``4`` 开头：老三板转板过来的存量代码（430047 诺思兰德、400001 等仍在报价）；
#: - ``8`` 开头：原精选层代码（830799 艾融软件、870199 倍益康），这两个首位在沪深没有别的用途；
#: - ``920`` 开头：2023 年起北交所启用的新段（920000 安徽凤凰），**不在这两个首位里**，
#:   只判 8/4 会把它整段漏掉，且与走哪个源无关 —— 主源（东财纯六位）一样漏。
_BSE_PREFIXES: Tuple[str, ...] = ("4", "8", "920")


def _passes(
    row: Mapping[str, Any], filters: Mapping[str, Any], *, exclusions: bool = True
) -> bool:
    if not filters:
        return True
    # 判交易所前先归一化：新浪源 ``ak.stock_zh_a_spot()`` 的代码列全部带交易所前缀
    # （``sh600519`` / ``bj920000``），不剥前缀就会让下面两条排除判据对整段票失效。
    # 这里的尺子与快照查表不同是有意的：判交易所用严格的 ``normalize_code``（不猜六位），
    # 查快照用 ``normalize_symbol``（与 fin_snapshot 生成键的尺子一致）。现价表三种源的
    # 代码格式（纯六位 / sh、sz、bj 前缀）在两把尺子下都得到同一组六位数字。
    code = normalize_code(pick_value(row, ("代码", "股票代码")))
    name = str(pick_value(row, ("名称", "股票简称")) or "")
    price = as_number(pick_value(row, ("最新价", "现价")))
    pe = as_number(pick_value(row, ("市盈率-动态", "市盈率")))
    pb = as_number(pick_value(row, ("市净率",)))
    cap = as_number(pick_value(row, ("总市值",)))
    amount = as_number(pick_value(row, ("成交额",)))
    # 精算键由本模块按规范列名写入，按同名列读：前缀匹配会误收
    # ``主力净流入[今日]`` 这类带日期后缀的另一种口径。
    rev_yoy = as_number(row.get("营收同比增长"))
    profit_yoy = as_number(row.get("净利润同比增长"))
    net_inflow = as_number(row.get("主力净流入"))
    five_day = as_number(row.get("区间涨幅"))
    dividend = as_number(row.get("股息率"))
    debt_ratio = as_number(row.get("资产负债率"))

    # 排除项只在粗筛阶段判一次：精算阶段拿到的是只含精算键的子集，重复判会因
    # ``exclude_st`` 的默认 True 把配置里明确放行的 ST 又剔掉。
    if exclusions:
        if filters.get("exclude_st", True) and ("ST" in name.upper() or "退" in name):
            return False
        if filters.get("exclude_star", False) and code.startswith(_STAR_PREFIXES):
            return False
        if filters.get("exclude_bse", False) and code.startswith(_BSE_PREFIXES):
            return False

    # 负 PE（亏损）一律不合格：-595.7 < 30 这类读数不能被上限判据当成通过。
    if pe is not None and pe <= 0:
        return False

    # 方向逐条固定：上限类要求实值不大于界限，下限类要求实值不小于界限。
    for key, value, actual, upper in (
        ("max_price", filters.get("max_price"), price, True),
        ("min_price", filters.get("min_price"), price, False),
        ("max_pe", filters.get("max_pe"), pe, True),
        ("max_pb", filters.get("max_pb"), pb, True),
        ("max_market_cap", filters.get("max_market_cap"), cap, True),
        ("min_market_cap", filters.get("min_market_cap"), cap, False),
        ("min_amount", filters.get("min_amount"), amount, False),
        ("营收同比增长", filters.get("营收同比增长"), rev_yoy, False),
        ("净利润同比增长", filters.get("净利润同比增长"), profit_yoy, False),
        ("主力净流入", filters.get("主力净流入"), net_inflow, False),
        ("区间涨幅", filters.get("区间涨幅"), five_day, True),
        ("股息率", filters.get("股息率"), dividend, False),
        ("资产负债率", filters.get("资产负债率"), debt_ratio, True),
    ):
        if value is None:
            continue
        bound = as_number(value)
        if bound is None:
            continue
        # 判据的实值取不到时判不通过，不跳过：跳过等于把缺数据当成达标。
        if actual is None:
            return False
        if upper and actual > bound:
            return False
        if not upper and actual < bound:
            return False
    return True


def build_default_sources() -> Dict[str, Any]:
    """默认通道对：按字段声明 + 全局链解析结果构造，服务层不再写死具体来源。

    - 候选池字段解析到问财时构造问财通道；链上把它去掉就返回 ``None``，由兜底通道单独跑。
    - 现价表字段解析到任一现价源时构造兜底通道；三源都不在链上时返回 ``None``。
    """
    from fusion.adapters.chain import resolve_sources

    register_picker_fields()
    candidate = resolve_sources(get_field(FIELD_CANDIDATE_POOL))
    spot = resolve_sources(get_field(FIELD_SPOT_TABLE))
    return {
        "source": WencaiSource() if candidate else None,
        "fallback": AkshareSource() if spot else None,
    }
