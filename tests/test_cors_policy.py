"""CORS 预检收紧（T-07 / SEC-06）：方法与头只列实际在用的，预检不再回显请求头。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from api.main import app

ALLOWED_ORIGIN = "http://localhost:5173"
#: 路由表实测在用的方法（HEAD 只出现在 /docs 一类路由，前端不发；OPTIONS 由预检使用）。
EXPECTED_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}


def _preflight(method: str, request_headers: str = "authorization,content-type"):
    headers = {
        "Origin": ALLOWED_ORIGIN,
        "Access-Control-Request-Method": method,
    }
    if request_headers:
        headers["Access-Control-Request-Headers"] = request_headers
    return TestClient(app).options("/v1/config", headers=headers)


def test_preflight_lists_only_methods_in_use():
    response = _preflight("PATCH")
    assert response.status_code == 200
    raw = response.headers["access-control-allow-methods"]
    assert "*" not in raw
    assert {item.strip() for item in raw.split(",")} == EXPECTED_METHODS


def test_preflight_headers_are_the_used_ones_only():
    response = _preflight("POST")
    assert response.status_code == 200
    raw = response.headers["access-control-allow-headers"]
    assert "*" not in raw
    assert {"authorization", "content-type"} <= {item.strip().lower() for item in raw.split(",")}


def test_preflight_rejects_unlisted_header_instead_of_echoing_it():
    response = _preflight("POST", "authorization,content-type,x-evil")
    assert response.status_code == 400
    echoed = (response.headers.get("access-control-allow-headers") or "").lower()
    assert "x-evil" not in echoed


@pytest.mark.parametrize("method", sorted(EXPECTED_METHODS - {"OPTIONS"}))
def test_every_used_method_passes_preflight(method):
    assert _preflight(method).status_code == 200


def test_real_cross_origin_get_still_gets_allow_origin():
    response = TestClient(app).get("/healthz", headers={"Origin": ALLOWED_ORIGIN})
    assert response.headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
