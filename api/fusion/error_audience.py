"""用户端取数错误文案出口：``/v1/**`` 出摘要，运营端出原文（裁定表第 22 行 / I-7）。

四处错误拼装点（``fusion/longhubang/exchange.py``、``fusion/adapters/chain.py``、
``fusion/picker/base.py``、``fusion/picker/sources.py``）经 ``error_text()`` 读这个出口：
默认运营端（原文，便于排障），只有用户端 API 命名空间下的调用链切成「摘要 + request_id」。

放在独立模块里、由 ``api/main.py`` 以中间件注册，是为了对齐既有 ``admin/maintenance_guard``
的形态，也让 ``api/main.py`` 不必直接 import ``fusion``（架构门禁）。
"""

from __future__ import annotations

from typing import Awaitable, Callable

from starlette.requests import Request
from starlette.responses import Response

from fusion.adapters.errors import user_error_audience

#: 用户端 API 的命名空间前缀：只有它下面的响应才做文案分级。
_USER_API_PREFIX = "/v1/"


async def fusion_error_audience(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """ASGI 中间件：``/v1/**`` 的调用链按用户端出文案，其余按运营端出原文。"""
    if request.url.path.startswith(_USER_API_PREFIX):
        with user_error_audience():
            return await call_next(request)
    return await call_next(request)
