"""TDX 本地行情 provider：只承载实时快照，历史与基本面交给 vendor 链下一源。

落点：补强源自建的 ``DataSourceManager``（479 行 if-else 降级骨架）**不迁入**；
这里只把「TDX 本地行情接入 + 请求补丁 + 退避重试」做成本 provider 的内部实现，
再注册进底座 :class:`DataProviderRegistry`，降级仍由 ``route_to_vendor()``
的声明式 vendor 链驱动（不在 provider 之外再造一层降级）。

配置（由运营端配置中心启动时注入；默认空 = 未启用，进程内不发任何网络请求）：

- ``FUSION_TDX_ENDPOINT``：本地行情服务地址，如 ``http://127.0.0.1:8181``

报价契约（与补强源 ``smart_monitor_tdx_data.py`` 一致）：
``GET {endpoint}/api/quote?code=<6 位代码>`` 返回
``{"code": 0, "data": [{"K": {"Close": .., "Last": .., "Open": .., "High": .., "Low": ..},
"TotalHand": .., "Amount": ..}], "message": ""}``。
价格与成交额单位为厘（``/1000`` 转元），成交量为手（``*100`` 转股，
与底座 ``cn_akshare`` 实时行情的 ``volume`` 口径对齐）。

本模块同时承载 W1 迁入的两个稳定性 helper（按任务书要求不另建文件）：
:func:`patch_requests` 请求层补丁与 :func:`retry_on_failure` 退避重试装饰器。
二者是「单个 provider 怎么把请求发稳」的内部实现，不是新的一层降级。
"""

from __future__ import annotations

import functools
import json
import logging
import random
import re
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

import requests

from .base import BaseMarketDataProvider

logger = logging.getLogger(__name__)

#: 默认请求头（来自补强源 ``utils/akshare_helper.py``）。
DEFAULT_HEADERS: Dict[str, str] = {
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Connection": "keep-alive",
}

#: User-Agent 轮换池（来自补强源 ``utils/akshare_helper.py``）。
USER_AGENTS: List[str] = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:120.0) Gecko/20100101 Firefox/120.0",
]

#: 请求层补丁的默认超时（秒）。
DEFAULT_TIMEOUT_SEC = 30.0


def _env_str(name: str, default: str = "") -> str:
    """历史名字保留：现在只读上层注入的凭据，不再读环境变量。"""
    from .registry import read_credential

    return read_credential(name, default)


def patch_requests(
    session: requests.Session,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    *,
    use_proxy: bool = False,
    source: str = "",
) -> requests.Session:
    """给 provider 自有 ``Session`` 打请求补丁（默认头 + UA 轮换 + 默认超时）。

    幂等：同一 Session 只补一次，重复调用直接返回（落在 Session 上的
    ``_fusion_patched`` 标志保证）。补丁只作用于传入的 Session，
    不改全局 ``requests``，避免影响底座既有 provider 的请求行为。

    ``use_proxy=True`` 时每次请求前从代理池取一个地址注入 ``proxies``（逐次随机、不粘性）；
    调用方显式传了 ``proxies`` 就不覆盖。代理池开关关闭 / 池为空时照常直连。
    """
    if getattr(session, "_fusion_patched", False):
        return session

    original_request = session.request

    @functools.wraps(original_request)
    def _request(method: str, url: str, **kwargs: Any) -> requests.Response:
        headers = dict(DEFAULT_HEADERS)
        headers["User-Agent"] = random.choice(USER_AGENTS)
        user_headers = kwargs.pop("headers", None)
        if user_headers:
            headers.update(user_headers)
        kwargs["headers"] = headers
        if not kwargs.get("timeout"):
            kwargs["timeout"] = timeout
        proxy = None
        if use_proxy:
            from ..proxy_pool import ProxyRequestError, log_proxy_failure, mask_proxy, mask_text
            from ..proxy_pool import proxy_for_request

            proxy = proxy_for_request(source)
            if proxy is not None and "proxies" not in kwargs:
                kwargs["proxies"] = proxy
        try:
            return original_request(method, url, **kwargs)
        except Exception as exc:
            if proxy is None:
                raise
            # 与东财同一口径：留一条可归因日志，再抛只含打码地址的归因错误，
            # 不让原始异常文案把代理密码带到上层日志。
            address = str(proxy.get("http") or proxy.get("https") or "")
            log_proxy_failure(source, proxy, exc)
            raise ProxyRequestError(
                f"{source or '外部'} 请求经代理 {mask_proxy(address)} 失败：{mask_text(exc, address)}"
            ) from exc

    session.request = _request  # type: ignore[method-assign]
    session._fusion_patched = True  # type: ignore[attr-defined]
    return session


def retry_on_failure(
    max_retries: int = 3,
    base_delay: float = 1.0,
    backoff: float = 2.0,
    exceptions: Sequence[type[BaseException]] = (Exception,),
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """指数退避 + 抖动重试装饰器（来自补强源 ``utils/akshare_helper.py``）。

    第 ``attempt`` 次失败后等待 ``base_delay * backoff ** attempt + random(0, 0.5)`` 秒。
    ``max_retries`` 为总尝试次数，与补强源保持一致。
    """

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            last_exc: Optional[BaseException] = None
            for attempt in range(max(1, int(max_retries))):
                try:
                    return func(*args, **kwargs)
                except NotImplementedError:
                    raise  # 能力缺失不是瞬时故障，重试只会拖慢降级
                except exceptions as exc:  # type: ignore[misc]
                    last_exc = exc
                    if attempt >= max(1, int(max_retries)) - 1:
                        break
                    delay = base_delay * (backoff ** attempt) + random.uniform(0, 0.5)
                    logger.warning(
                        "%s 第 %s/%s 次失败（%s），%.1fs 后重试",
                        getattr(func, "__name__", "fetch"),
                        attempt + 1,
                        max_retries,
                        type(exc).__name__,
                        delay,
                    )
                    time.sleep(delay)
            assert last_exc is not None
            raise last_exc

        return wrapper

    return decorator


class TdxProvider(BaseMarketDataProvider):
    """TDX 本地行情源（实时快照类目）。

    只承载实时行情：历史 K 线 / 基本面 / 新闻在本 provider 内一律
    ``NotImplementedError``，让 ``route_to_vendor()`` 立刻落到链上的下一个源，
    避免把本地服务缺失的能力当成「重试」去等超时。
    """

    #: 自检（``/v1/fusion/health``）与日志展示用；真正的降级顺序由 ``data_vendors`` 决定。
    PRIORITY = 10
    #: 健康探测超时（秒）；探测结果缓存 TTL（秒），避免每次请求都探。
    HEALTH_TIMEOUT_SEC = 2.0
    HEALTH_TTL_SEC = 30.0

    def __init__(
        self,
        endpoint: Optional[str] = None,
        timeout: float = 10.0,
        max_retries: int = 3,
    ) -> None:
        self._endpoint_override = endpoint
        self.timeout = timeout
        self.max_retries = max(1, int(max_retries))
        self._session = patch_requests(requests.Session())
        self._health_at: Optional[float] = None
        self._health_ok = False

    # ── 基础属性 ──

    @property
    def name(self) -> str:
        return "tdx"

    @property
    def priority(self) -> int:
        return self.PRIORITY

    @property
    def endpoint(self) -> str:
        raw = self._endpoint_override
        if raw is None:
            raw = _env_str("FUSION_TDX_ENDPOINT")
        return (raw or "").strip().rstrip("/")

    @property
    def configured(self) -> bool:
        return bool(self.endpoint)

    # ── 自检 ──

    def health_check(self) -> bool:
        """探测本地行情服务是否存活；未配置直接返回 False（不发请求）。"""
        if not self.configured:
            return False
        now = time.monotonic()
        if self._health_at is not None and (now - self._health_at) < self.HEALTH_TTL_SEC:
            return self._health_ok
        ok = False
        try:
            response = self._session.get(f"{self.endpoint}/", timeout=self.HEALTH_TIMEOUT_SEC)
            ok = response.status_code < 500
        except Exception as exc:
            logger.debug("tdx 健康探测失败：%s", type(exc).__name__)
        self._health_at = now
        self._health_ok = ok
        return ok

    # ── 内部工具 ──

    @staticmethod
    def _normalize_symbol(symbol: str) -> str:
        match = re.search(r"(\d{6})", str(symbol or ""))
        if not match:
            raise NotImplementedError(f"tdx 仅支持 A 股 6 位代码，收到：{symbol}")
        return match.group(1)

    def _require_endpoint(self) -> str:
        endpoint = self.endpoint
        if not endpoint:
            raise NotImplementedError("tdx 未配置 FUSION_TDX_ENDPOINT，本 provider 不参与取数")
        return endpoint

    def _fetch_quote(self, code: str) -> Dict[str, Any]:
        endpoint = self._require_endpoint()
        response = self._session.get(
            f"{endpoint}/api/quote", params={"code": code}, timeout=self.timeout
        )
        response.raise_for_status()
        payload = response.json()
        if int(payload.get("code", -1)) != 0:
            raise RuntimeError(f"tdx 返回失败：{payload.get('message') or '未知错误'}")
        rows = payload.get("data") or []
        if not rows:
            raise RuntimeError(f"tdx 未返回 {code} 的行情")
        row = rows[0]
        tick = row.get("K") or {}
        price = self._milli_to_yuan(tick.get("Close"))
        previous_close = self._milli_to_yuan(tick.get("Last"))
        change = None
        change_pct = None
        if price is not None and previous_close:
            change = round(price - previous_close, 4)
            change_pct = round(change / previous_close * 100, 4)
        return {
            "price": price,
            "open": self._milli_to_yuan(tick.get("Open")),
            "high": self._milli_to_yuan(tick.get("High")),
            "low": self._milli_to_yuan(tick.get("Low")),
            "previous_close": previous_close,
            "change": change,
            "change_pct": change_pct,
            "volume": self._lots_to_shares(row.get("TotalHand")),
            "amount": self._milli_to_yuan(row.get("Amount")),
        }

    @staticmethod
    def _milli_to_yuan(value: Any) -> Optional[float]:
        try:
            return round(float(value) / 1000, 4)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _lots_to_shares(value: Any) -> Optional[float]:
        try:
            return round(float(value) * 100, 4)
        except (TypeError, ValueError):
            return None

    # ── 实时行情 ──

    def get_realtime_quotes(self, symbols: List[str]) -> str:
        self._require_endpoint()
        code_to_original: Dict[str, str] = {}
        for symbol in symbols or []:
            try:
                code = self._normalize_symbol(symbol)
            except NotImplementedError:
                continue
            code_to_original.setdefault(code, str(symbol).strip().upper())
        if not code_to_original:
            return json.dumps({})

        result: Dict[str, Dict[str, Any]] = {}
        errors: List[str] = []
        retrying = retry_on_failure(max_retries=self.max_retries, base_delay=0.2)(self._fetch_quote)
        for code, original in code_to_original.items():
            try:
                result[original] = retrying(code)
            except Exception as exc:
                errors.append(f"{code}:{type(exc).__name__}")
                logger.debug("tdx 取 %s 行情失败：%s", code, type(exc).__name__)
        if not result:
            raise RuntimeError(f"tdx 全部标的取数失败（{','.join(errors) or '未配置'}）")
        return json.dumps(result, ensure_ascii=False)

    # ── 底座抽象方法：本地行情不承载的部分一律快速失败，交给 vendor 链下一源 ──

    def get_stock_data(self, symbol: str, start_date: str, end_date: str) -> str:
        self._require_endpoint()
        raise NotImplementedError(
            "tdx 本地行情只提供实时快照，历史 K 线由 vendor 链下一源承接"
        )

    def get_indicators(
        self, symbol: str, indicator: str, curr_date: str, look_back_days: int
    ) -> str:
        self._require_endpoint()
        raise NotImplementedError("tdx 不计算技术指标，由 vendor 链下一源承接")

    def get_fundamentals(self, ticker: str, curr_date: str = None) -> str:
        self._require_endpoint()
        raise NotImplementedError("tdx 不提供基本面数据，由 vendor 链下一源承接")

    def get_balance_sheet(
        self, ticker: str, freq: str = "quarterly", curr_date: str = None
    ) -> str:
        self._require_endpoint()
        raise NotImplementedError("tdx 不提供资产负债表，由 vendor 链下一源承接")

    def get_cashflow(self, ticker: str, freq: str = "quarterly", curr_date: str = None) -> str:
        self._require_endpoint()
        raise NotImplementedError("tdx 不提供现金流量表，由 vendor 链下一源承接")

    def get_income_statement(
        self, ticker: str, freq: str = "quarterly", curr_date: str = None
    ) -> str:
        self._require_endpoint()
        raise NotImplementedError("tdx 不提供利润表，由 vendor 链下一源承接")

    def get_news(self, ticker: str, start_date: str, end_date: str) -> str:
        self._require_endpoint()
        raise NotImplementedError("tdx 不提供新闻数据，由 vendor 链下一源承接")

    def get_global_news(self, curr_date: str, look_back_days: int = 7, limit: int = 50) -> str:
        self._require_endpoint()
        raise NotImplementedError("tdx 不提供全球新闻，由 vendor 链下一源承接")

    def get_insider_transactions(self, symbol: str, curr_date: str = None) -> str:
        self._require_endpoint()
        raise NotImplementedError("tdx 不提供内部人交易数据，由 vendor 链下一源承接")
