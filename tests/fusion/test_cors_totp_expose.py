"""运营端动态码响应头必须对跨源前端可见。

口径：allow_headers 管请求头，allow_methods 管方法；响应头要让浏览器里的 JS 读到，必须配 expose_headers。
生产与开发都是同源（前端由同一个服务提供、开发期由 vite 代理），所以缺这一项目前不改变行为；
前端一旦单独托管到别的源，缺它就是静默失效：登录页不展开动态码输入，也不报错。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient

from api.admin.auth import TOTP_REQUIRED_HEADER

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FRONTEND_ADMIN_API = PROJECT_ROOT / "frontend" / "src" / "services" / "adminApi.ts"
DEV_ORIGIN = "http://localhost:5173"


@pytest.fixture(scope="module")
def api_app():
    import api.main as api_main

    return api_main.app


def _cors_kwargs(app):
    entries = [item for item in app.user_middleware if getattr(item, "cls", None) is CORSMiddleware]
    assert len(entries) == 1, "运营端与用户端共用一个 CORS 中间件，多出来的那一个没人维护"
    return entries[0].kwargs


def _header_names(raw):
    return [item.strip().lower() for item in str(raw or "").split(",") if item.strip()]


def test_cors_configuration_exposes_the_totp_header(api_app):
    exposed = _header_names(",".join(_cors_kwargs(api_app).get("expose_headers") or []))
    assert TOTP_REQUIRED_HEADER.lower() in exposed


def test_cross_origin_response_tells_the_browser_the_header_is_readable(api_app):
    response = TestClient(api_app).get("/healthz", headers={"Origin": DEV_ORIGIN})
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == DEV_ORIGIN
    assert TOTP_REQUIRED_HEADER.lower() in _header_names(response.headers.get("access-control-expose-headers"))


def test_frontend_reads_the_header_name_the_backend_writes():
    source = FRONTEND_ADMIN_API.read_text(encoding="utf-8")
    found = re.search(r"ADMIN_TOTP_HEADER\s*=\s*'([^']+)'", source)
    assert found, "运营端客户端没有声明动态码响应头常量"
    assert found.group(1).strip().lower() == TOTP_REQUIRED_HEADER.lower()
