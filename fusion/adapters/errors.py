"""融合层统一错误码。

约定：``fusion/`` 下所有对外抛出的异常都必须是 :class:`FusionError` 的实例，
携带稳定字符串错误码与 HTTP 状态映射；``api/fusion/`` 层只需 ``to_dict()``
即可生成统一响应体，不需要逐端点写 if-else。
"""

from __future__ import annotations

import contextvars
import json
import secrets
from contextlib import contextmanager
from typing import Any, Dict, Iterator, Mapping, NamedTuple, Optional


#: 「对端正文坏了」这一类异常的类别：解析失败（``json.JSONDecodeError``）与解码失败那一族
#: ``UnicodeError``（``UnicodeDecodeError`` / ``UnicodeEncodeError`` / ``UnicodeTranslateError``）。
#: 全是 ``ValueError`` 的子类，不与真正的入参错误混成一档。
UPSTREAM_BODY_ERRORS: tuple[type, ...] = (json.JSONDecodeError, UnicodeError)


class ErrorSpec(NamedTuple):
    """单个错误码的完整定义。"""

    code: str
    http_status: int
    retryable: bool
    message: str


class FusionErrorCode:
    """错误码常量表；新增错误码在此登记，业务代码不写裸字符串。"""

    INVALID_PARAM = ErrorSpec("FUSION_INVALID_PARAM", 400, False, "请求参数不合法")
    NOT_FOUND = ErrorSpec("FUSION_NOT_FOUND", 404, False, "资源不存在")
    DISABLED = ErrorSpec("FUSION_DISABLED", 403, False, "融合模块未启用")
    NOT_CONFIGURED = ErrorSpec("FUSION_NOT_CONFIGURED", 503, False, "融合能力缺少必要配置")
    RATE_LIMITED = ErrorSpec("FUSION_RATE_LIMITED", 429, True, "触发限流，请稍后重试")
    PROVIDER_UNAVAILABLE = ErrorSpec(
        "FUSION_PROVIDER_UNAVAILABLE", 503, True, "数据源全部不可用"
    )
    TIMEOUT = ErrorSpec("FUSION_TIMEOUT", 504, True, "数据源请求超时")
    UPSTREAM_ERROR = ErrorSpec("FUSION_UPSTREAM_ERROR", 502, True, "上游数据源返回异常")
    INTERNAL = ErrorSpec("FUSION_INTERNAL", 500, False, "融合层内部错误")

    @classmethod
    def all_specs(cls) -> tuple[ErrorSpec, ...]:
        """返回全部已登记错误码，供自检与文档使用。"""
        return tuple(v for v in vars(cls).values() if isinstance(v, ErrorSpec))


class FusionError(Exception):
    """融合层唯一异常类型。"""

    def __init__(
        self,
        spec: ErrorSpec = FusionErrorCode.INTERNAL,
        message: Optional[str] = None,
        *,
        details: Optional[Mapping[str, Any]] = None,
        provider: Optional[str] = None,
        retryable: Optional[bool] = None,
        cause: Optional[BaseException] = None,
    ) -> None:
        self.spec = spec if isinstance(spec, ErrorSpec) else FusionErrorCode.INTERNAL
        self.message = message or self.spec.message
        self.details = dict(details) if details else None
        self.provider = provider
        self._retryable = self.spec.retryable if retryable is None else bool(retryable)
        self.cause = cause
        super().__init__(self.message)

    @property
    def code(self) -> str:
        return self.spec.code

    @property
    def http_status(self) -> int:
        return self.spec.http_status

    @property
    def retryable(self) -> bool:
        return self._retryable

    def to_dict(self) -> Dict[str, Any]:
        """生成统一错误响应体，None 字段不输出。"""
        payload: Dict[str, Any] = {"code": self.code, "message": self.message}
        if self.provider:
            payload["provider"] = self.provider
        if self.details:
            payload["details"] = self.details
        return {"error": payload}

    def __str__(self) -> str:  # pragma: no cover - 便于日志阅读
        return f"[{self.code}] {self.message}"

    @classmethod
    def wrap(
        cls,
        exc: BaseException,
        spec: ErrorSpec = FusionErrorCode.INTERNAL,
        *,
        provider: Optional[str] = None,
        details: Optional[Mapping[str, Any]] = None,
    ) -> "FusionError":
        """把非融合异常归一化为 :class:`FusionError`（保留原始 cause）。"""
        if isinstance(exc, FusionError):
            return exc
        if isinstance(exc, TimeoutError):
            spec = FusionErrorCode.TIMEOUT
        elif isinstance(exc, UPSTREAM_BODY_ERRORS):
            # 「对端给的正文坏了」不是调用方的参数不对：``json.JSONDecodeError`` 是
            # ``ValueError`` 的子类，``UnicodeDecodeError`` 也是，两条都会落进下面那一档，
            # 于是上游的一次坏正文被记成 400 ``INVALID_PARAM`` —— 不可重试、也不走「上游抖动」
            # 那套处置，后面的重试与降级判断全跟着错。坏正文归 ``UPSTREAM_ERROR``。
            spec = FusionErrorCode.UPSTREAM_ERROR
        elif isinstance(exc, (ValueError, KeyError, TypeError)):
            spec = FusionErrorCode.INVALID_PARAM
        merged = dict(details or {})
        merged.setdefault("cause", type(exc).__name__)
        return cls(spec, str(exc) or spec.message, details=merged, provider=provider, cause=exc)


# ---------------------------------------------------------------------------
# 错误文本分级（裁定表第 22 行 / 任务 I-7）：运营端读原文，用户端读摘要
# ---------------------------------------------------------------------------

#: 错误文案的两种出口：运营端读原文便于排障，用户端读摘要不泄露内部异常。
OPERATIONAL = "operational"
USER = "user"

#: 用户在页面上看到的那一句：中性、可读，不含内部异常类名与原文。
USER_FACING_ERROR_TEXT = "取数失败，请稍后重试；若持续出现请联系管理员"

#: 当前调用链的错误文案出口。取数层横跨协程与工作线程，用 contextvar 随上下文传播
#: （``asyncio.to_thread`` 会复制当前上下文），默认运营端，与既有「原文照抄便于排障」口径一致。
_error_audience: contextvars.ContextVar[str] = contextvars.ContextVar(
    "fusion_error_audience", default=OPERATIONAL
)


def error_audience() -> str:
    """当前调用链的错误文案出口类型；未显式设置时为运营端。"""
    return _error_audience.get()


@contextmanager
def user_error_audience() -> Iterator[None]:
    """把出口切成用户端：范围内的错误文案换成「摘要 + request_id」。"""
    token = _error_audience.set(USER)
    try:
        yield
    finally:
        _error_audience.reset(token)


def new_request_id() -> str:
    """短路生成一个请求标识：用户端摘要带上它，排障时按它对日志。"""
    return secrets.token_hex(4)


def error_text(
    exc: BaseException,
    *,
    raw: Optional[str] = None,
    audience: Optional[str] = None,
    request_id: Optional[str] = None,
) -> str:
    """按出口类型选文案：运营端返回原文，用户端返回「摘要 + request_id」。

    四处错误拼装点（``longhubang/exchange.py``、``adapters/chain.py``、
    ``picker/base.py``、``picker/sources.py``）只调本函数，错误码与日志都不动：
    运营端（默认）保持原文，排障信息一字不减；用户端换成中性摘要并附 ``request_id``，
    内部异常类名与原文一个字符都不出网。

    ``raw`` 是调用方原本拼好的原文（如 ``"ValueError: boom"``）；不给时回落到
    ``str(exc) or type(exc).__name__``。``audience`` 不给时读当前上下文
    （见 :func:`error_audience`）；``request_id`` 不给时短路生成一个。
    """
    if (audience or error_audience()) == USER:
        token = request_id or new_request_id()
        return f"{USER_FACING_ERROR_TEXT}（request_id={token}）"
    return raw if raw is not None else (str(exc) or type(exc).__name__)
