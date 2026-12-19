"""东方财富通道：同一来源串行 + 最小间隔，防 IP 级风控。

东财系接口（datacenter / push2 / reportapi）共用同一套风控面，命中限流会成片失联，
且官方没有配额接口，只能靠「自限速」保证不越线。本通道只做三件事：

1. **串行**：一把进程级串行锁把请求排成单队列，并发调用会排队而不是并发发出；
2. **间隔**：相邻两次请求的起点至少间隔 ``FUSION_EASTMONEY_MIN_INTERVAL_SEC``
   再加 ``FUSION_EASTMONEY_JITTER_SEC`` 的随机抖动，避免固定节拍被识别；
3. **留痕**：记录每次请求的起始时刻，``stats()`` 可读出实测最小间隔与累计调用数，
   限流参数据此实测校准，不拍脑袋定。

线程契约（**只允许在工作线程内调用**）：``get`` 是阻塞调用，串行锁覆盖「等间隔 + 发请求」，
上游挂死时最坏要等一个 ``timeout``（默认 15 秒）再加间隔。放进 asyncio 事件循环线程
就会把整个循环卡住，因此本通道在事件循环线程里直接拒绝执行（:func:`_in_event_loop_thread`），
调用方请放到 ``run_in_executor`` / 工作线程里跑。

东财只用于它的独有数据；有官方或腾讯口径的数据一律走那些源（见各模块的链声明）。
"""

from __future__ import annotations

import json
import logging
import math
import random
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .errors import FusionError, FusionErrorCode

logger = logging.getLogger(__name__)

SOURCE = "eastmoney"

#: 出厂间隔与抖动（秒）：1 秒串行下 1 小时上限约 3000 次，低于实测会被风控的量级。
DEFAULT_MIN_INTERVAL_SEC = 1.0
DEFAULT_JITTER_SEC = 0.3

#: 实测读数保留的最大条数（只留最近若干次，避免长期运行占内存）。
MAX_SAMPLES = 64

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
    " (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def min_interval_sec() -> float:
    """生效的最小间隔：配置优先，读不到或非法用出厂值。"""
    from fusion.config import get_config

    value = get_config().get_float("FUSION_EASTMONEY_MIN_INTERVAL_SEC", DEFAULT_MIN_INTERVAL_SEC)
    return value if value > 0 else DEFAULT_MIN_INTERVAL_SEC


def jitter_sec() -> float:
    """生效的随机抖动上限；0 表示不抖动（间隔仍然生效）。"""
    from fusion.config import get_config

    value = get_config().get_float("FUSION_EASTMONEY_JITTER_SEC", DEFAULT_JITTER_SEC)
    return value if value > 0 else 0.0


def _in_event_loop_thread() -> bool:
    """当前线程上是否有一个正在跑的事件循环（在它里面阻塞会卡住整个循环）。"""
    import asyncio

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class EastmoneyChannel:
    """串行限流通道：``get`` 先睡够间隔再发请求，两件事在同一把串行锁里完成。

    **只允许在工作线程内调用**：``get`` 阻塞（等待 + 网络请求都在串行锁里），
    事件循环线程里调用会冻结整个循环，本类对此直接拒绝执行。

    两把锁各管一件事，互不嵌套：

    - :attr:`_pace_lock` 是串行锁，覆盖「等间隔 + 发请求」，保证任意时刻只有一个请求在途。
      它按设计要跨网络调用，所以谁都不许在里面做别的记账。
    - :attr:`_book_lock` 是记账锁，只护计数器与不可变快照，用时不跨网络。
      读侧（:meth:`stats` / :meth:`wait_seconds`）只读 ``_view``，不拿这把锁。
    """

    def __init__(
        self,
        http: Any = None,
        *,
        interval: Optional[float] = None,
        jitter: Optional[float] = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = http
        self._interval = interval
        self._jitter = jitter
        self._sleep = sleep
        self._clock = clock
        #: 串行锁：覆盖「等间隔 + 发请求」，按设计跨网络调用。
        self._pace_lock = threading.Lock()
        #: 记账锁：只护计数器与不可变快照，任何一刻都不跨网络。
        self._book_lock = threading.Lock()
        self.calls = 0
        self.starts: List[float] = []
        #: 只读快照 ``(累计调用数, 起止时刻表)``：``stats()`` 只读这一个元组。
        #: 两个字段在同一把锁里成批换上（整元组重新绑定是原子的），既不会迭代到在中途被
        #: 删元素而 IndexError，也不会读到「计数已加一、时刻表还没跟上」的半更新状态。
        self._view: Tuple[int, Tuple[float, ...]] = (0, ())

    @property
    def http(self) -> Any:
        if self._http is None:
            import requests

            self._http = requests
        return self._http

    @property
    def interval(self) -> float:
        if self._interval is not None:
            return float(self._interval)
        return min_interval_sec()

    @property
    def jitter(self) -> float:
        if self._jitter is not None:
            return float(self._jitter)
        return jitter_sec()

    def wait_seconds(self) -> float:
        """下一次请求前要等的秒数：距上次起点不足间隔时补足，再加抖动。

        起点取自已发布的快照 ``_view``，与 :meth:`stats` 读同一份数据：两处都按
        「同一次请求」算间隔，不出现「读数里已经算过这一笔、等待却按上一笔算」。
        """
        starts = self._view[1]
        if not starts:
            return 0.0
        elapsed = self._clock() - starts[-1]
        gap = max(0.0, self.interval - elapsed)
        return gap + random.uniform(0.0, self.jitter) if self.jitter else gap

    def _book(self, started_at: float) -> None:
        """记一笔请求起点：只动计数器与快照，用时落在网络请求之前、之间不放大。"""
        with self._book_lock:
            self.calls += 1
            self.starts.append(started_at)
            if len(self.starts) > MAX_SAMPLES:
                del self.starts[: len(self.starts) - MAX_SAMPLES]
            self._view = (self.calls, tuple(self.starts))

    def get(
        self,
        url: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
        timeout: float = 15.0,
        **kwargs: Any,
    ) -> Any:
        """串行发一次 GET；串行锁覆盖「等待 + 请求」，保证任意时刻只有一个请求在途。

        只能在**工作线程**里调用：这里会睡够间隔再阻塞发请求，事件循环线程里调用
        会卡住整个循环（上游挂死时最坏等一个 ``timeout`` + 间隔）。事件循环线程调用
        一律抛 ``FUSION_INVALID_PARAM``，不给「先把循环卡住再看日志」的机会。
        """
        if _in_event_loop_thread():
            raise FusionError(
                FusionErrorCode.INVALID_PARAM,
                "东财通道是串行阻塞通道，禁止在事件循环线程内调用（会卡住整个循环），请放到工作线程",
                provider=SOURCE,
            )
        with self._pace_lock:
            delay = self.wait_seconds()
            if delay > 0:
                self._sleep(delay)
            self._book(self._clock())
            merged = {"User-Agent": USER_AGENT, "Referer": "https://data.eastmoney.com/"}
            merged.update({str(k): str(v) for k, v in (headers or {}).items()})
            # 代理池与问财共用同一份取代理逻辑：每次请求前取一个，开关关闭 / 池空时直连。
            from tradingagents.dataflows.proxy_pool import (
                ProxyRequestError,
                log_proxy_failure,
                mask_proxy,
                mask_text,
                proxy_for_request,
            )

            proxy = proxy_for_request(SOURCE)
            request_kwargs = dict(kwargs)
            if proxy is not None and "proxies" not in request_kwargs:
                request_kwargs["proxies"] = proxy
            try:
                return self.http.get(
                    url,
                    params=dict(params or {}),
                    headers=merged,
                    timeout=timeout,
                    **request_kwargs,
                )
            except Exception as exc:
                if proxy is None:
                    raise
                # 代理不可达按现有取数失败口径归因（哪一源、哪一代理、什么错误），
                # 不换代理静默重试；异常文案里只出现打码后的地址。
                address = str(proxy.get("http") or proxy.get("https") or "")
                log_proxy_failure(SOURCE, proxy, exc)
                raise ProxyRequestError(
                    f"{SOURCE} 请求经代理 {mask_proxy(address)} 失败：{mask_text(exc, address)}"
                ) from exc
            finally:
                logger.debug("东财通道调用第 %s 次", self.calls)

    def stats(self) -> Dict[str, Any]:
        """实测读数：累计调用数、配置间隔、实测最小间隔与最近若干次间隔。

        只读 ``get`` 在记账锁内成批发布的不可变快照，不拿锁、也不读会变的计数器：
        健康检查不该被在途请求挡住，读到的几个数还必须是同一时刻的。记账锁不跨网络，
        所以这个读数连「等一个在途请求」都不会碰上。
        """
        calls, starts = self._view
        gaps = [
            round(starts[index + 1] - starts[index], 4)
            for index in range(len(starts) - 1)
        ]
        return {
            "source": SOURCE,
            "calls": calls,
            "min_interval_sec": round(self.interval, 4),
            "jitter_sec": round(self.jitter, 4),
            "serial": True,
            "samples": len(gaps),
            "observed_min_gap_sec": min(gaps) if gaps else None,
            "observed_gaps_sec": gaps[-8:],
        }


_DEFAULT_CHANNEL = EastmoneyChannel()


def get_channel() -> EastmoneyChannel:
    """进程级共享通道：同一来源的串行限流在整进程内生效，不按调用点各开一份。"""
    return _DEFAULT_CHANNEL


def channel_stats() -> Dict[str, Any]:
    return get_channel().stats()


#: 财务数据中心（datacenter-web）按报告期取数：报表名、日期列与数值列。
#: 业绩报表供营收同比 / 净利润同比，资产负债表供资产负债率；三列与
#: ``fusion.picker.sources.REFINE_COLUMNS`` 里走这张表的列一一对应。
DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
DATACENTER_REPORTS: Dict[str, Tuple[str, str, str]] = {
    "revenue_yoy": ("RPT_LICO_FN_CPD", "REPORTDATE", "YSTZ"),
    "profit_yoy": ("RPT_LICO_FN_CPD", "REPORTDATE", "SJLTZ"),
    "debt_ratio": ("RPT_DMSK_FN_BALANCE", "REPORT_DATE", "DEBT_ASSET_RATIO"),
}

#: 单次请求的代码批大小：候选集上限 200 只，分批后 URL 长度与单页体积都可控。
DATACENTER_BATCH_SIZE = 100
DATACENTER_TIMEOUT = 15.0


def _datacenter_number(raw: Any) -> Optional[float]:
    """数据中心的一格转有限数；空值、``--``、非数与非有限值一律 None。"""
    if raw is None:
        return None
    try:
        number = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _report_day(report_period: str) -> str:
    """报告期转接口的 ``YYYY-MM-DD``；接受 ``YYYYMMDD`` 与 ``YYYY-MM-DD`` 两种写法。

    两种写法都先去掉连字符再按位切分：混着切会把 ``2026-09-30`` 拼成
    ``2026--0-9-30``，服务端 ANTLR 解析器随即抛 InputMismatchException。
    """
    raw = str(report_period).strip().replace("-", "")
    if len(raw) != 8 or not raw.isdigit():
        raise FusionError(
            FusionErrorCode.INVALID_PARAM,
            f"报告期格式不合法：{report_period!r}（应为 YYYYMMDD 或 YYYY-MM-DD）",
            provider=SOURCE,
        )
    return f"{raw[:4]}-{raw[4:6]}-{raw[6:]}"


def _datacenter_filter(codes: Sequence[str], date_column: str, report_period: str) -> str:
    """按代码集合与报告期拼东财筛选串。

    东财数据中心接受的语法（实测）：每个条件单独用圆括号包住，条件相邻即「且」，
    不需要连接词；代码集合写成 ``SECURITY_CODE in ("600519","000001")``，
    日期值用单引号。
    """
    quoted = ",".join(json.dumps(str(code)) for code in codes)
    day = _report_day(report_period)
    return f"(SECURITY_CODE in ({quoted}))({date_column}='{day}')"


def _datacenter_payload(response: Any) -> List[Mapping[str, Any]]:
    """校验并拆出 ``result.data``；连接失败由 ``raise_for_status`` 原样上抛。"""
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(f"东财数据中心返回结构不符：{type(exc).__name__}: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise RuntimeError("东财数据中心返回结构不符：正文不是对象")
    if payload.get("success") is not True:
        raise RuntimeError(
            f"东财数据中心返回失败：{payload.get('message') or '未知原因'}"
        )
    result = payload.get("result")
    if result is None:
        return []
    if not isinstance(result, Mapping):
        raise RuntimeError("东财数据中心返回结构不符：result 不是对象")
    rows = result.get("data")
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise RuntimeError("东财数据中心返回结构不符：result.data 不是列表")
    return [row for row in rows if isinstance(row, Mapping)]


def fetch_financial_metrics(
    codes: Sequence[str],
    metrics: Sequence[str],
    report_period: str,
    *,
    channel: Any = None,
) -> Dict[str, Dict[str, Optional[float]]]:
    """按股票代码从东财数据中心取财务三列。

    ``metrics`` 只接受 :data:`DATACENTER_REPORTS` 里的键（``revenue_yoy`` /
    ``profit_yoy`` / ``debt_ratio``），其余键忽略。``report_period`` 接受
    ``YYYYMMDD`` 与 ``YYYY-MM-DD`` 两种写法。返回
    ``{六位代码: {指标: 数值 | None}}``。连接失败、HTTP 错误、结构不符、返回空表
    与整列缺失都抛异常，交给字段执行器记本级失败并换下一源。

    请求走 :func:`get_channel` 的串行限流通道：UA / Referer 与东财其它通道同一份，
    并且只在工作线程里调用（通道本身会拒绝事件循环线程）。
    """
    wanted = tuple(metric for metric in metrics if metric in DATACENTER_REPORTS)
    digits = [str(code).strip() for code in codes if str(code).strip()]
    if not wanted or not digits:
        return {}
    target = channel if channel is not None else get_channel()

    grouped: Dict[Tuple[str, str], Dict[str, str]] = {}
    for metric in wanted:
        report_name, date_column, field = DATACENTER_REPORTS[metric]
        grouped.setdefault((report_name, date_column), {})[metric] = field

    snapshot: Dict[str, Dict[str, Optional[float]]] = {}
    for (report_name, date_column), fields in grouped.items():
        seen_fields = set()
        seen_rows = 0
        for start in range(0, len(digits), DATACENTER_BATCH_SIZE):
            batch = digits[start : start + DATACENTER_BATCH_SIZE]
            response = target.get(
                DATACENTER_URL,
                params={
                    "reportName": report_name,
                    "columns": ",".join(("SECURITY_CODE", *fields.values())),
                    "filter": _datacenter_filter(batch, date_column, report_period),
                    "pageNumber": 1,
                    "pageSize": len(batch),
                    "sortColumns": "SECURITY_CODE",
                    "sortTypes": "1",
                },
                timeout=DATACENTER_TIMEOUT,
            )
            for row in _datacenter_payload(response):
                code = str(row.get("SECURITY_CODE") or "").strip()
                if not code:
                    continue
                seen_rows += 1
                record = snapshot.setdefault(code, {})
                for metric, field in fields.items():
                    if field not in row:
                        continue
                    seen_fields.add(field)
                    record[metric] = _datacenter_number(row.get(field))
        if not seen_rows:
            raise RuntimeError(f"东财数据中心返回空表（{report_name}）")
        missing = [field for field in fields.values() if field not in seen_fields]
        if missing:
            raise RuntimeError(
                f"东财数据中心返回缺少列 {'、'.join(missing)}（{report_name}）"
            )
    return snapshot


__all__ = [
    "DATACENTER_BATCH_SIZE",
    "DATACENTER_REPORTS",
    "DATACENTER_TIMEOUT",
    "DATACENTER_URL",
    "DEFAULT_JITTER_SEC",
    "DEFAULT_MIN_INTERVAL_SEC",
    "SOURCE",
    "EastmoneyChannel",
    "channel_stats",
    "fetch_financial_metrics",
    "get_channel",
    "jitter_sec",
    "min_interval_sec",
]
