"""选股基本面数据层：业绩报表、个股资金流与单只五日涨幅。

本模块只把数据取到手并可查，**不参与任何筛选判断**：调用方拿到字典或数值后自行决定
怎么用。四条硬约束：

1. **字段名照抄 akshare 真实列名**：业绩报表取 ``营业总收入-同比增长`` 与
   ``净利润-同比增长``；列不存在时该字段是 ``None``，不做别名猜测。
2. **异常收敛**：外部取数失败收敛成空字典，单行转换失败只丢这一行；本模块不向调用方
   抛异常。
3. **按交易日缓存**：同一个交易日内的成功结果只请求一次；失败或空结果不写缓存，
   下一次调用会重试，避免一次网络抖动把整天数据钉成空。
4. **失败不牵连整表**：逐行归一，坏行跳过，其余行照常返回。

个股资金流取同花顺「即时」全表，交给 :mod:`fusion.picker.ths_fund_flow` 自建分页取数
（不再经过 akshare 那份遇结构异常页就整表崩的实现）：净额列是带「万 / 亿」单位的
字符串，解析成元后入快照；空值、``--`` 与读不出的字符串跳过该行。

返回形状：

- :func:`fetch_performance_snapshot`：``{六位代码: {"revenue_yoy": float | None,
  "profit_yoy": float | None}}``；
- :func:`fetch_fund_flow_snapshot`：``{六位代码: 当日净额（元）}``；
- :func:`fetch_five_day_return`：百分比数值，``7.3`` 表示涨 7.3 个百分点，取不到为 ``None``；
- :func:`fetch_five_day_returns_tencent`：``{六位代码: 百分比}``，按标的批量补五日涨幅。

业绩报表取「最近一个已结束的季度末」作为报告期。接口在该期尚未披露时返回空表，按
空快照处理，不影响资金流与五日涨幅两条通道。

五日涨幅有两条网络通道：单只查询走 akshare 历史日线；快照同步在本地日线覆盖不到时
按标的批量走腾讯日K，只取最近 6 个前复权收盘价。最新一根 K 线不落在目标交易日的
（停牌或数据未更新）与不足 6 根的代码都不出现在结果里，由调用方按缺值落 ``NULL``。
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ..trading_days import normalize_trade_date
from .base import as_number, normalize_symbol

logger = logging.getLogger(__name__)

#: 候选集上限：粗筛后进入精算阶段的标的上限，由本卡拍板，供后续接线使用。
MAX_CANDIDATES = 200

#: 五日涨幅的交易日跨度：最近 5 个交易日的累计涨跌幅。
FIVE_DAY = 5

#: 历史日线回看窗口（自然日）：要拿到 6 个收盘价才能算 5 个交易日区间。
HISTORY_LOOKBACK_DAYS = 40

#: akshare 业绩报表的真实列名（见 stock_yjbb_em）；取不到就置 None，不许猜别名。
PERF_CODE_COLUMN = "股票代码"
PERF_REVENUE_COLUMN = "营业总收入-同比增长"
PERF_PROFIT_COLUMN = "净利润-同比增长"

#: akshare 同花顺个股资金流的真实列名（symbol="即时"）：净额是带「万 / 亿」单位的字符串。
FUND_CODE_COLUMN = "股票代码"
FUND_AMOUNT_COLUMN = "净额"

#: akshare 历史日线的真实列名。
HISTORY_DATE_COLUMN = "日期"
HISTORY_CLOSE_COLUMN = "收盘"

#: 业绩快照里两个字段的键名。
REVENUE_FIELD = "revenue_yoy"
PROFIT_FIELD = "profit_yoy"

#: 缓存键。
PERFORMANCE_KEY = "performance"
FUND_FLOW_KEY = "fund_flow"
VALUATION_KEY = "valuation"
FIVE_DAY_NETWORK_KEY = "five_day_network"

#: 东财数据中心估值快照的真实列名（RPT_VALUEANALYSIS_DET，见 akshare ``stock_value_em``）。
VALUATION_CODE_COLUMN = "SECURITY_CODE"
VALUATION_PE_COLUMN = "PE_TTM"
VALUATION_PB_COLUMN = "PB_MRQ"
VALUATION_MARKET_CAP_COLUMN = "TOTAL_MARKET_CAP"
VALUATION_REPORT = "RPT_VALUEANALYSIS_DET"
VALUATION_PAGE_SIZE = 500
VALUATION_COLUMNS = (
    VALUATION_CODE_COLUMN,
    VALUATION_PE_COLUMN,
    VALUATION_PB_COLUMN,
    VALUATION_MARKET_CAP_COLUMN,
)

#: akshare 全市场五日涨幅的真实列名（``stock_individual_fund_flow_rank`` 的 5 日榜）。
FIVE_DAY_NETWORK_CODE_COLUMN = "代码"
FIVE_DAY_NETWORK_VALUE_COLUMN = "5日涨跌幅"

#: 北京时间固定 UTC+8，避免容器 UTC 时区把凌晨的调用算到前一个交易日。
_CST = timezone(timedelta(hours=8))

#: 腾讯日K接口：单只一次请求，返回最近 6 个交易日的前复权 K 线。
#: 真实列顺序是「日期、开、收、高、低、量」，收盘价下标为 2。
#: 域名必须带 ``web.`` 前缀；路径用 ``newfqkline``：部署出口对旧 ``fqkline`` 返回 501
#: （响应体是 waf.tencent.com 跳转页），同域名同参数的 ``newfqkline`` 实测 200、同样 6 根。
TENCENT_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get"
TENCENT_KLINE_CLOSE_INDEX = 2
TENCENT_KLINE_TIMEOUT = 10.0
#: 请求头：该接口对没有 UA 的请求会间歇性返回 501，统一带浏览器 UA。
TENCENT_KLINE_HEADERS: Mapping[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}
#: 单只一次 HTTP，批量靠线程池并发；param 里的逗号原样拼进地址，不做 percent-encode。
TENCENT_KLINE_WORKERS = 4
#: 全局最小请求间隔（秒）：所有线程共用同一个节流器，不是每个线程各自 sleep。
TENCENT_KLINE_MIN_INTERVAL = 0.2
TENCENT_KLINE_RETRIES = 1
TENCENT_KLINE_BACKOFF = 0.2


class _TradeDay:
    """交易日口径：今天、业绩报告期与历史日线的取数区间。"""

    #: 四张季报的报告期（月, 日），升序。
    QUARTER_ENDS: Tuple[Tuple[int, int], ...] = ((3, 31), (6, 30), (9, 30), (12, 31))

    @classmethod
    def today(cls) -> date:
        """北京时间当天；缓存键与取数区间都以它为准。"""
        return datetime.now(_CST).date()

    @classmethod
    def key(cls, day: Optional[date] = None) -> str:
        """缓存键里的交易日：``YYYY-MM-DD``。"""
        return (day or cls.today()).isoformat()

    @classmethod
    def report_period(cls, day: date) -> str:
        """最近一个已结束的季度末，``YYYYMMDD``；3 月 31 日之前回落到上一年年报。"""
        for month, day_of_month in reversed(cls.QUARTER_ENDS):
            candidate = date(day.year, month, day_of_month)
            if candidate <= day:
                return candidate.strftime("%Y%m%d")
        return date(day.year - 1, 12, 31).strftime("%Y%m%d")

    @classmethod
    def history_range(cls, day: date) -> Tuple[str, str]:
        """历史日线的 ``(start_date, end_date)``，回看窗口足够覆盖 6 个交易日。"""
        return (
            (day - timedelta(days=HISTORY_LOOKBACK_DAYS)).strftime("%Y%m%d"),
            day.strftime("%Y%m%d"),
        )


class _Cache:
    """进程内按交易日缓存：命中返回旧值，未命中调用 loader 并写入。

    ``None`` 与空字典视为「没取到」，不写缓存：否则一次瞬时失败会让当天后续调用
    全部拿到空表，等于把一次抖动放大成整天的缺口。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: Dict[str, Tuple[str, Any]] = {}

    def get_or_fetch(self, key: str, day: str, loader: Callable[[], Any]) -> Any:
        with self._lock:
            hit = self._entries.get(key)
            if hit is not None and hit[0] == day:
                return hit[1]
        value = loader()
        if self._storable(value):
            with self._lock:
                self._entries[key] = (day, value)
        return value

    @staticmethod
    def _storable(value: Any) -> bool:
        if value is None:
            return False
        if isinstance(value, Mapping):
            return bool(value)
        return True

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


#: 模块级唯一缓存。
_CACHE = _Cache()


class _Gateway:
    """akshare 的唯一注入点：测试替换 ``_Gateway._module`` 即可完全离线。"""

    _module: Any = None

    @classmethod
    def module(cls) -> Any:
        if cls._module is None:
            import akshare as ak

            cls._module = ak
        return cls._module

    @classmethod
    def performance_table(cls, period: str) -> Any:
        return cls.module().stock_yjbb_em(date=period)

    @classmethod
    def fund_flow_table(cls) -> Any:
        # 取数层自建：akshare 的分页实现把每页直接 concat 再硬写列名，一页结构异常就整表崩。
        from . import ths_fund_flow

        return ths_fund_flow.fetch_fund_flow_table()

    @classmethod
    def history_table(cls, code: str, start: str, end: str) -> Any:
        return cls.module().stock_zh_a_hist(
            symbol=code,
            period="daily",
            start_date=start,
            end_date=end,
            adjust="qfq",
        )

    @classmethod
    def five_day_network_table(cls) -> Any:
        """akshare 全市场五日涨幅榜；缺这一个源时整列为空，由调用方点名。"""
        return cls.module().stock_individual_fund_flow_rank(indicator="5日")


def _tencent_symbol(code: str) -> str:
    """六位代码 → 腾讯行情前缀；北交所 920 段先判，避免被 9 开头的沪市规则吃掉。"""
    if not code:
        return ""
    if code.startswith(("4", "8", "920")):
        return f"bj{code}"
    if code.startswith(("6", "9")):
        return f"sh{code}"
    return f"sz{code}"


def _tencent_kline_url(symbol: str) -> str:
    """腾讯日K请求地址；``param`` 里的逗号必须原样发出，编码成 ``%2C`` 会被拒。"""
    return f"{TENCENT_KLINE_URL}?param={symbol},day,,,{FIVE_DAY + 1},qfq"


class _RequestThrottle:
    """全局限速：所有线程排队共用一个最小请求间隔。

    每次调用先占一个发送时刻，再睡到该时刻；相邻时刻至少相隔 ``interval`` 秒，
    因此并发数只影响排队深度，不会放大对同一域名的瞬时请求量。
    """

    def __init__(self, interval: float) -> None:
        self._interval = max(0.0, float(interval))
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        with self._lock:
            start = max(time.monotonic(), self._next)
            self._next = start + self._interval
        delay = start - time.monotonic()
        if delay > 0:
            time.sleep(delay)


#: 腾讯日K全局限速器：批处理里的所有线程共用这一个实例。
_TENCENT_THROTTLE = _RequestThrottle(TENCENT_KLINE_MIN_INTERVAL)


class _TencentGateway:
    """腾讯日K的唯一注入点：测试替换 ``rows`` 即可完全离线。"""

    #: 线程池里每个线程各持一个 Session：requests.Session 不保证跨线程安全。
    _local = threading.local()

    @classmethod
    def session(cls) -> Any:
        session = getattr(cls._local, "session", None)
        if session is None:
            import requests

            session = requests.Session()
            session.headers.update(TENCENT_KLINE_HEADERS)
            cls._local.session = session
        return session

    @classmethod
    def rows(cls, code: str) -> List[Any]:
        symbol = _tencent_symbol(code)
        if not symbol:
            return []
        # 每次请求（含重试）前先过全局节流，所有线程共享同一个最小间隔。
        _TENCENT_THROTTLE.wait()
        response = cls.session().get(
            _tencent_kline_url(symbol),
            timeout=TENCENT_KLINE_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, Mapping):
            return []
        data = payload.get("data")
        if not isinstance(data, Mapping):
            return []
        item = data.get(symbol)
        if not isinstance(item, Mapping):
            return []
        rows = item.get("qfqday") or []
        return list(rows) if isinstance(rows, (list, tuple)) else []


def _five_day_from_tencent_rows(rows: Sequence[Any], trade_date: str) -> Optional[float]:
    """6 根日K → 五日涨幅百分比；不足 6 根或最后一根不落在 ``trade_date`` 返回 ``None``。

    ``trade_date`` 是目标交易日（``YYYY-MM-DD``）。停牌股的最后一根 K 线早于该日，
    按缺值处理，不拿停牌前的旧区间冒充当日五日涨幅。收盘价按日期排序后取
    「最新收盘 ÷ 5 个交易日前收盘 − 1」。
    """
    closes: List[Tuple[str, float]] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) <= TENCENT_KLINE_CLOSE_INDEX:
            continue
        close = _Number.value(row[TENCENT_KLINE_CLOSE_INDEX])
        if close is not None and close > 0:
            closes.append((str(row[0])[:10], close))
    closes.sort(key=lambda item: item[0])
    if len(closes) < FIVE_DAY + 1:
        return None
    if trade_date and closes[-1][0] != trade_date:
        return None
    base = closes[-(FIVE_DAY + 1)][1]
    return (closes[-1][1] / base - 1.0) * 100.0


class _ValuationGateway:
    """东财数据中心估值快照的唯一注入点：测试替换 ``rows`` 即可完全离线。

    现价表降级到新浪后没有市盈率 / 市净率 / 总市值三列；估值快照按交易日整表补齐，
    数据源是东财数据中心 ``RPT_VALUEANALYSIS_DET``（akshare ``stock_value_em`` 同源）。
    """

    @classmethod
    def rows(cls, day: str) -> List[Mapping[str, Any]]:
        from fusion.adapters.eastmoney import DATACENTER_TIMEOUT, DATACENTER_URL, get_channel

        channel = get_channel()
        collected: List[Mapping[str, Any]] = []
        page = 1
        while True:
            response = channel.get(
                DATACENTER_URL,
                params={
                    "reportName": VALUATION_REPORT,
                    "columns": ",".join(VALUATION_COLUMNS),
                    "filter": f"(TRADE_DATE='{day}')",
                    "pageNumber": page,
                    "pageSize": VALUATION_PAGE_SIZE,
                    "sortColumns": VALUATION_CODE_COLUMN,
                    "sortTypes": "1",
                },
                timeout=DATACENTER_TIMEOUT,
            )
            response.raise_for_status()
            try:
                payload = response.json()
            except ValueError as exc:
                raise RuntimeError(f"估值快照返回结构不符：{type(exc).__name__}: {exc}") from exc
            if not isinstance(payload, Mapping) or payload.get("success") is not True:
                raise RuntimeError("估值快照返回失败：正文不是成功回执")
            result = payload.get("result")
            if result is None:
                break
            if not isinstance(result, Mapping):
                raise RuntimeError("估值快照返回结构不符：result 不是对象")
            data = result.get("data") or []
            if not isinstance(data, list):
                raise RuntimeError("估值快照返回结构不符：result.data 不是列表")
            collected.extend(row for row in data if isinstance(row, Mapping))
            pages = int(result.get("pages") or 0)
            if page >= pages or not data:
                break
            page += 1
        return collected


class _Table:
    """把 DataFrame / 行字典列表统一成列名集合与行字典列表。"""

    @staticmethod
    def columns(table: Any) -> Set[str]:
        if table is None:
            return set()
        columns = getattr(table, "columns", None)
        if columns is not None:
            try:
                return {str(column) for column in columns}
            except TypeError:
                pass
        rows = _Table.records(table)
        return {str(key) for row in rows for key in row}

    @staticmethod
    def records(table: Any) -> list:
        if table is None:
            return []
        to_dict = getattr(table, "to_dict", None)
        if callable(to_dict):
            try:
                rows = to_dict("records")
            except Exception:
                return []
            if isinstance(rows, list):
                return [dict(row) for row in rows if isinstance(row, Mapping)]
        if isinstance(table, Mapping):
            return [dict(table)]
        if isinstance(table, (list, tuple)):
            return [dict(row) for row in table if isinstance(row, Mapping)]
        return []


class _Number:
    """数值归一：转不了、NaN、无穷一律 None，由调用方按缺值处理。"""

    @staticmethod
    def value(raw: Any) -> Optional[float]:
        if raw is None:
            return None
        try:
            number = float(raw)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None


class _Snapshots:
    """三条取数通道的真实逻辑；公开函数只负责按交易日缓存后转发。"""

    @classmethod
    def performance(cls, day: date) -> Dict[str, Dict[str, Optional[float]]]:
        period = _TradeDay.report_period(day)
        try:
            table = _Gateway.performance_table(period)
        except Exception as exc:
            logger.warning("业绩报表取数失败（报告期 %s）：%s", period, exc)
            return {}

        columns = _Table.columns(table)
        revenue_column = PERF_REVENUE_COLUMN if PERF_REVENUE_COLUMN in columns else ""
        profit_column = PERF_PROFIT_COLUMN if PERF_PROFIT_COLUMN in columns else ""
        if not revenue_column:
            logger.warning("业绩报表缺少列 %s，营收同比记为 None", PERF_REVENUE_COLUMN)
        if not profit_column:
            logger.warning("业绩报表缺少列 %s，净利润同比记为 None", PERF_PROFIT_COLUMN)

        snapshot: Dict[str, Dict[str, Optional[float]]] = {}
        for row in _Table.records(table):
            try:
                code = normalize_symbol(row.get(PERF_CODE_COLUMN))
                if not code:
                    continue
                snapshot[code] = {
                    REVENUE_FIELD: _Number.value(row.get(revenue_column))
                    if revenue_column
                    else None,
                    PROFIT_FIELD: _Number.value(row.get(profit_column))
                    if profit_column
                    else None,
                }
            except Exception:
                logger.debug("业绩报表跳过异常行：%r", row, exc_info=True)
        return snapshot

    @classmethod
    def fund_flow(cls) -> Dict[str, float]:
        try:
            table = _Gateway.fund_flow_table()
        except Exception as exc:
            logger.warning("个股资金流取数失败：%s", exc)
            return {}

        columns = _Table.columns(table)
        if FUND_AMOUNT_COLUMN not in columns:
            logger.warning("资金流表缺少列 %s，整张表按空处理", FUND_AMOUNT_COLUMN)
            return {}

        snapshot: Dict[str, float] = {}
        for row in _Table.records(table):
            try:
                code = normalize_symbol(row.get(FUND_CODE_COLUMN))
                # 净额是带万/亿单位的字符串，换算成元；读不出的行跳过，其余行照常返回。
                amount = as_number(row.get(FUND_AMOUNT_COLUMN))
                if code and amount is not None:
                    snapshot[code] = amount
            except Exception:
                logger.debug("资金流表跳过异常行：%r", row, exc_info=True)
        return snapshot

    @classmethod
    def five_day(cls, day: date, code: str) -> Optional[float]:
        start, end = _TradeDay.history_range(day)
        try:
            table = _Gateway.history_table(code, start, end)
        except Exception as exc:
            logger.warning("五日涨幅取数失败（%s）：%s", code, exc)
            return None

        columns = _Table.columns(table)
        if HISTORY_CLOSE_COLUMN not in columns:
            logger.warning("历史日线缺少列 %s，%s 的五日涨幅记为 None", HISTORY_CLOSE_COLUMN, code)
            return None

        rows = _Table.records(table)
        if HISTORY_DATE_COLUMN in columns:
            rows.sort(key=lambda row: str(row.get(HISTORY_DATE_COLUMN) or ""))

        closes = []
        for row in rows:
            close = _Number.value(row.get(HISTORY_CLOSE_COLUMN))
            if close is not None and close > 0:
                closes.append(close)
        if len(closes) < FIVE_DAY + 1:
            return None
        base = closes[-(FIVE_DAY + 1)]
        return (closes[-1] / base - 1.0) * 100.0

    @classmethod
    def valuation(cls, day: str) -> Dict[str, Dict[str, Optional[float]]]:
        try:
            rows = _ValuationGateway.rows(day)
        except Exception as exc:
            logger.warning("估值快照取数失败（%s）：%s", day, exc)
            return {}

        snapshot: Dict[str, Dict[str, Optional[float]]] = {}
        for row in rows:
            try:
                code = normalize_symbol(row.get(VALUATION_CODE_COLUMN))
                if not code:
                    continue
                snapshot[code] = {
                    "pe": _Number.value(row.get(VALUATION_PE_COLUMN)),
                    "pb": _Number.value(row.get(VALUATION_PB_COLUMN)),
                    "market_cap": _Number.value(row.get(VALUATION_MARKET_CAP_COLUMN)),
                }
            except Exception:
                logger.debug("估值快照跳过异常行：%r", row, exc_info=True)
        return snapshot

    @classmethod
    def five_day_network(cls) -> Dict[str, float]:
        try:
            table = _Gateway.five_day_network_table()
        except Exception as exc:
            logger.warning("全市场五日涨幅取数失败：%s", exc)
            return {}

        columns = _Table.columns(table)
        if (
            FIVE_DAY_NETWORK_CODE_COLUMN not in columns
            or FIVE_DAY_NETWORK_VALUE_COLUMN not in columns
        ):
            logger.warning(
                "全市场五日涨幅缺少列 %s 或 %s，整表按空处理",
                FIVE_DAY_NETWORK_CODE_COLUMN,
                FIVE_DAY_NETWORK_VALUE_COLUMN,
            )
            return {}

        snapshot: Dict[str, float] = {}
        for row in _Table.records(table):
            try:
                code = normalize_symbol(row.get(FIVE_DAY_NETWORK_CODE_COLUMN))
                value = _Number.value(row.get(FIVE_DAY_NETWORK_VALUE_COLUMN))
                if code and value is not None:
                    snapshot[code] = value
            except Exception:
                logger.debug("全市场五日涨幅跳过异常行：%r", row, exc_info=True)
        return snapshot


class _TencentSnapshots:
    """腾讯日K批量取数：单只失败只丢这一只，停牌与不足 6 根按缺值处理。"""

    @classmethod
    def one(cls, code: str, trade_date: str) -> Optional[float]:
        for attempt in range(TENCENT_KLINE_RETRIES + 1):
            try:
                return _five_day_from_tencent_rows(
                    _TencentGateway.rows(code), trade_date
                )
            except Exception as exc:  # noqa: BLE001 - 单只失败不拖垮整批
                if attempt < TENCENT_KLINE_RETRIES:
                    time.sleep(TENCENT_KLINE_BACKOFF * (attempt + 1))
                    continue
                logger.debug(
                    "腾讯日K取数失败（%s）：%s: %s", code, type(exc).__name__, exc
                )
        return None

    @classmethod
    def batch(cls, codes: Sequence[str], trade_date: str) -> Dict[str, float]:
        wanted: List[str] = []
        for code in codes:
            digits = normalize_symbol(code)
            if digits and digits not in wanted:
                wanted.append(digits)
        if not wanted:
            return {}

        snapshot: Dict[str, float] = {}
        failures = 0
        workers = min(TENCENT_KLINE_WORKERS, len(wanted))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(cls.one, code, trade_date): code for code in wanted
            }
            for future in as_completed(futures):
                code = futures[future]
                try:
                    value = future.result()
                except Exception as exc:  # noqa: BLE001 - 单只线程异常只丢这一只
                    failures += 1
                    logger.debug(
                        "腾讯日K线程失败（%s）：%s: %s", code, type(exc).__name__, exc
                    )
                    continue
                if value is not None:
                    snapshot[code] = value
        if failures:
            logger.warning("腾讯日K有 %d 只取数异常，其余照常返回", failures)
        return snapshot


def fetch_five_day_returns_tencent(
    codes: Sequence[str], trade_date: Any
) -> Dict[str, float]:
    """腾讯日K批量补五日涨幅：``{六位代码: 百分比}``。

    只用于本地 ``fusion_daily_kline`` 覆盖不到的代码。收盘价取最近 6 个交易日的
    前复权值；不足 6 根或最后一根不落在 ``trade_date``（停牌 / 数据未更新）的代码
    不出现在结果里。单只失败只丢这一只，不中断整批；整批失败返回空字典，不抛异常。
    """
    day = normalize_trade_date(trade_date)
    if not day:
        return {}
    return _TencentSnapshots.batch(codes, day)


def fetch_performance_snapshot() -> Dict[str, Dict[str, Optional[float]]]:
    """全市场业绩快照：``{六位代码: {revenue_yoy, profit_yoy}}``，按交易日缓存。

    报告期取最近一个已结束的季度末；某列取不到时对应字段为 ``None``。取数失败返回
    空字典，不抛异常。
    """
    day = _TradeDay.today()
    value = _CACHE.get_or_fetch(
        PERFORMANCE_KEY, _TradeDay.key(day), lambda: _Snapshots.performance(day)
    )
    return value or {}


def fetch_fund_flow_snapshot() -> Dict[str, float]:
    """全市场个股资金流快照：``{六位代码: 当日净额（流入-流出，元）}``，按交易日缓存。

    取数失败或缺列返回空字典，不抛异常。
    """
    day = _TradeDay.today()
    value = _CACHE.get_or_fetch(
        FUND_FLOW_KEY, _TradeDay.key(day), _Snapshots.fund_flow
    )
    return value or {}


def fetch_five_day_return(code: str) -> Optional[float]:
    """单只股票最近 5 个交易日的累计涨跌幅（百分比，``7.3`` 表示涨 7.3 个百分点）。

    代码先归一成六位；归一失败、取数失败或不足 6 个收盘价都返回 ``None``。结果按
    ``(代码, 交易日)`` 缓存。
    """
    digits = normalize_symbol(code)
    if not digits:
        return None
    day = _TradeDay.today()
    return _CACHE.get_or_fetch(
        f"five_day:{digits}",
        _TradeDay.key(day),
        lambda: _Snapshots.five_day(day, digits),
    )


def fetch_valuation_snapshot(
    trade_date: Any = None,
) -> Dict[str, Dict[str, Optional[float]]]:
    """某个交易日的全市场估值快照：``{六位代码: {pe, pb, market_cap}}``。

    现价表降级到新浪后没有这三列，本函数按交易日从东财数据中心整表补齐。某只股票
    缺该字段时对应值为 ``None``；取数失败返回空字典，不抛异常。结果按交易日缓存。
    """
    day = normalize_trade_date(trade_date) or _TradeDay.today().isoformat()
    value = _CACHE.get_or_fetch(
        VALUATION_KEY,
        day,
        lambda: _Snapshots.valuation(day),
    )
    return value or {}


def fetch_five_day_returns_network(
    codes: Optional[Sequence[str]] = None,
) -> Dict[str, float]:
    """akshare 全市场五日涨幅（当日榜）：``{六位代码: 百分比}``，按交易日缓存。

    本地 ``fusion_daily_kline`` 取不到时用它补；``codes`` 为空表示要全市场。该榜只
    提供调用当日的数据，历史日不回填。取数失败、缺列或没有可用读数都返回空字典。
    """
    day = _TradeDay.key()
    value = _CACHE.get_or_fetch(
        FIVE_DAY_NETWORK_KEY,
        day,
        _Snapshots.five_day_network,
    )
    snapshot = value or {}
    if codes is None:
        return dict(snapshot)
    wanted = {normalize_symbol(code) for code in codes}
    return {code: item for code, item in snapshot.items() if code in wanted}
