"""F9（任务 I-6）：未捕获的 FusionError 在 ASGI 出口映射为统一错误响应体。

三条口径：

- ``FusionError`` 冒到出口 → 响应体是 ``FusionError.to_dict()``，HTTP 状态码取 ``http_status``；
- 既有 ``HTTPException`` 的 ``{"detail": ...}`` 形态与正常响应一概不变（本改动只在未捕获的
  ``FusionError`` 走到出口时生效）；
- ``api/main.py`` 的真身应用确实注册了该处理器。

本文件不碰数据库：覆盖 conftest 里三个连真 MySQL 的 autouse 夹具，避免无 ``MYSQL_TEST_URL``
时整文件被 ``pytest.skip`` 跳过（做法同 ``tests/fusion/test_f16_error_text.py``）。
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from fusion.adapters import FusionError, FusionErrorCode


# 不碰库：覆盖 conftest 的三个 MySQL autouse 夹具。
@pytest.fixture(autouse=True)
def isolated_pool_engine():
    yield None


@pytest.fixture(autouse=True)
def isolated_longhubang_engine():
    yield None


@pytest.fixture(autouse=True)
def isolated_news_engine():
    yield None


def _probe_app() -> FastAPI:
    """最小应用：注册处理器 + 两个探针端点（一个抛 FusionError，一个抛 HTTPException）。"""
    from api.fusion.error_envelope import register_fusion_error_handler

    app = FastAPI()
    register_fusion_error_handler(app)

    @app.get("/fusion-boom")
    async def _fusion_boom():
        raise FusionError(FusionErrorCode.NOT_FOUND, "找不到该资源", provider="wencai")

    @app.get("/fusion-timeout")
    def _fusion_timeout():
        # 同步端点走线程池，顺带覆盖非协程路径下异常同样被兜住。
        raise FusionError(FusionErrorCode.TIMEOUT)

    @app.get("/http-boom")
    def _http_boom():
        raise HTTPException(status_code=409, detail="冲突")

    return app


def test_fusion_error_becomes_unified_envelope_with_mapped_status():
    response = TestClient(_probe_app()).get("/fusion-boom")
    assert response.status_code == 404  # = FusionErrorCode.NOT_FOUND.http_status
    assert response.json() == {
        "error": {
            "code": "FUSION_NOT_FOUND",
            "message": "找不到该资源",
            "provider": "wencai",
            "retryable": False,
        }
    }


def test_unified_envelope_status_follows_http_status():
    response = TestClient(_probe_app()).get("/fusion-timeout")
    assert response.status_code == 504  # = FusionErrorCode.TIMEOUT.http_status
    assert response.json() == {
        "error": {"code": "FUSION_TIMEOUT", "message": "数据源请求超时", "retryable": True}
    }


def test_http_exception_response_shape_is_untouched():
    """回归：既有 ``HTTPException`` 仍是 ``{"detail": ...}``，不受新处理器影响。"""
    response = TestClient(_probe_app()).get("/http-boom")
    assert response.status_code == 409
    assert response.json() == {"detail": "冲突"}


def test_handler_is_registered_on_the_real_app():
    """生产接线：``api/main.py`` 的真身应用确实为 ``FusionError`` 注册了出口处理器。"""
    import api.main as api_main

    assert api_main.app.exception_handlers.get(FusionError) is not None


def test_existing_endpoints_keep_their_response_shape():
    """真身应用回归：既有端点的 JSON 形态未变（健康检查 + 未命中路径的默认 404）。"""
    import api.main as api_main

    client = TestClient(api_main.app)

    health = client.get("/healthz")
    assert health.status_code in (200, 503)
    assert "status" in health.json()

    missing = client.get("/v1/__no_such_route__")
    assert missing.status_code == 404
    assert isinstance(missing.json().get("detail"), str)
