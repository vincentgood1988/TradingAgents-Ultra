"""F9（任务 I-6）：未捕获的融合层异常统一响应体出口。

``fusion/`` 在最外层未被捕获的 :class:`FusionError` 会一路冒到 ASGI 出口；本模块把它映射成
统一响应体 ``FusionError.to_dict()``（形如 ``{"error": {"code": ..., "message": ...}}``），
HTTP 状态码取 :attr:`FusionError.http_status`。

放在 ``api/fusion/`` 下、由 ``api/main.py`` 注册，是为了让底座不必直接引用 ``fusion``
（架构门禁 ``test_base_does_not_import_fusion`` 只扫 ``api/`` 且排除 ``api/fusion/``）。

只兜「未捕获的 FusionError」这一档：既有 ``raise HTTPException`` 的响应体与任何正常
响应一概不经这里，因此不影响既有端点契约。
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from fusion.adapters.errors import FusionError


async def handle_fusion_error(request: Request, exc: FusionError) -> JSONResponse:
    """把冒到 ASGI 出口的 ``FusionError`` 转成统一错误响应体。

    响应体在 :meth:`FusionError.to_dict` 的基础上补一个 ``retryable``：裁定给的统一体是
    ``{error: {code, message, retryable}}``（I-6 / F9），而 ``to_dict()`` 只输出
    ``code/message[/provider][/details]``。在此处补而非改 ``to_dict()``，避免影响
    其它已消费 ``to_dict()`` 的路径（``run_chain`` 的逐条尝试记录等）。
    """
    body = exc.to_dict()
    body["error"]["retryable"] = exc.retryable
    return JSONResponse(status_code=exc.http_status, content=body)


def register_fusion_error_handler(app: FastAPI) -> None:
    """在 ``app`` 上注册 ``FusionError`` 异常处理器（同一类型重复注册为覆盖）。"""
    app.add_exception_handler(FusionError, handle_fusion_error)
