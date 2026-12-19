"""融合适配层基类：统一 fetch / 重试 / 限流 / 错误码。

子类只实现 ``_fetch``（真正取数）。开关判定（``FUSION_ENABLE_*``，默认关闭）、
令牌桶限流、指数退避重试、异常到 :class:`FusionError` 的归一化都在基类完成，
后续各业务模块不再重复实现这几件事。
"""

from __future__ import annotations

import logging
import threading
import time
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Dict, Optional

from .errors import FusionError, FusionErrorCode

if TYPE_CHECKING:  # 仅类型标注使用，避免运行期循环导入
    from fusion.config import FusionConfig

logger = logging.getLogger(__name__)


class RateLimiter:
    """线程安全令牌桶限流器（仅标准库）。"""

    def __init__(self, rate_per_sec: float, burst: Optional[int] = None) -> None:
        if rate_per_sec <= 0:
            raise FusionError(FusionErrorCode.INVALID_PARAM, "rate_per_sec 必须为正数")
        self.rate_per_sec = float(rate_per_sec)
        capacity = int(burst) if burst else int(rate_per_sec) or 1
        self.capacity = float(max(1, capacity))
        self._tokens = self.capacity
        self._updated_at = time.monotonic()
        self._lock = threading.Lock()

    def acquire(self, tokens: float = 1.0) -> float:
        """取 ``tokens`` 个令牌，不足则阻塞等待；返回实际等待秒数。"""
        if tokens <= 0 or tokens > self.capacity:
            raise FusionError(
                FusionErrorCode.INVALID_PARAM,
                f"tokens 必须在 (0, {self.capacity}] 范围内",
            )
        waited = 0.0
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self._updated_at
                self._tokens = min(self.capacity, self._tokens + elapsed * self.rate_per_sec)
                self._updated_at = now
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return waited
                delay = (tokens - self._tokens) / self.rate_per_sec
            time.sleep(delay)
            waited += delay


class FusionAdapter(ABC):
    """融合数据源适配器基类。

    子类至少声明 ``name``（provider 标识）与 ``module``（所属融合模块，
    对应 ``FUSION_ENABLE_<MODULE>`` 开关），并实现 ``_fetch``。
    """

    name: str = ""
    module: str = ""

    def __init__(
        self,
        config: Optional["FusionConfig"] = None,
        *,
        rate_limit_per_sec: float = 2.0,
        max_retries: int = 2,
        backoff_base: float = 0.2,
        backoff_max: float = 2.0,
    ) -> None:
        self._config = config
        self.max_retries = max(0, int(max_retries))
        self.backoff_base = max(0.0, float(backoff_base))
        self.backoff_max = max(self.backoff_base, float(backoff_max))
        self.limiter = RateLimiter(rate_limit_per_sec)

    @property
    def config(self) -> "FusionConfig":
        """惰性取全局融合配置，避免 import 期副作用。"""
        if self._config is None:
            from fusion.config import get_config

            self._config = get_config()
        return self._config

    def enabled(self) -> bool:
        """所属模块开关；未声明 module 的适配器由调用方自行判定。"""
        if not self.module:
            return True
        return self.config.enabled(self.module)

    def fetch(self, *args: Any, **kwargs: Any) -> Any:
        """带开关判定、限流、重试的统一取数入口。"""
        if not self.enabled():
            raise FusionError(
                FusionErrorCode.DISABLED,
                f"融合模块 {self.module} 未启用（{self.config.switch_key(self.module)}）",
                provider=self.name,
            )
        attempts = self.max_retries + 1
        last_error: Optional[FusionError] = None
        for attempt in range(attempts):
            if attempt:
                delay = min(self.backoff_max, self.backoff_base * (2 ** (attempt - 1)))
                if delay > 0:
                    time.sleep(delay)
            self.limiter.acquire()
            try:
                return self._fetch(*args, **kwargs)
            except FusionError as exc:
                last_error = exc
                if not exc.retryable:
                    raise
            except TimeoutError as exc:
                last_error = FusionError.wrap(exc, FusionErrorCode.TIMEOUT, provider=self.name)
            except Exception as exc:  # 上游库异常种类不可控，统一归一化
                last_error = FusionError.wrap(
                    exc, FusionErrorCode.UPSTREAM_ERROR, provider=self.name
                )
            logger.warning(
                "fusion adapter %s 第 %s/%s 次取数失败: %s",
                self.name or type(self).__name__,
                attempt + 1,
                attempts,
                last_error.code,
            )
        assert last_error is not None
        raise last_error

    @abstractmethod
    def _fetch(self, *args: Any, **kwargs: Any) -> Any:
        """真正取数；失败时抛出任意异常，由基类归一化。"""
        raise NotImplementedError

    def health(self) -> Dict[str, Any]:
        """适配器级健康信息（不做主动探测，避免健康检查打真实请求）。"""
        return {
            "provider": self.name,
            "module": self.module,
            "enabled": self.enabled(),
        }
