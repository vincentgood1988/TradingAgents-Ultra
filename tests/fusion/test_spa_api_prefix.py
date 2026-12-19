"""SPA 兜底的路径分流：API 前缀未命中回 404 JSON，其余路径仍回落 index.html。"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fusion.config import registry

INDEX_HTML = "<!doctype html><html><body><div id=\"app\"></div></body></html>"
ASSET_BODY = "console.log('spa asset');"


@pytest.fixture(autouse=True)
def clean_admin_path():
    registry.clear_overrides()
    yield
    registry.clear_overrides()


@pytest.fixture
def spa_client(tmp_path, monkeypatch):
    import api.main as api_main

    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(INDEX_HTML, encoding="utf-8")
    (dist / "assets" / "index-abc123.js").write_text(ASSET_BODY, encoding="utf-8")

    monkeypatch.setattr(api_main, "dist_path", str(dist))
    app = FastAPI()
    app.get("/{full_path:path}")(api_main.serve_frontend)
    with TestClient(app) as client:
        yield client


def _assert_json_404(response):
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert isinstance(response.json().get("detail"), str)


def test_unknown_v1_path_returns_json_404(spa_client):
    _assert_json_404(spa_client.get("/v1/fusion/nonexistent-zzz"))
    _assert_json_404(spa_client.get("/v1/nope"))


def test_unknown_admin_api_path_returns_json_404(spa_client):
    _assert_json_404(spa_client.get("/admin/api/nope"))


def test_admin_api_prefix_follows_config(spa_client):
    registry.save_overrides({"TA_ADMIN_PATH": "ops999"})
    _assert_json_404(spa_client.get("/ops999/api/nope"))
    assert spa_client.get("/reports").status_code == 200


def test_frontend_route_still_serves_index_html(spa_client):
    for path in ("/reports", "/reports/abc/def", "/fusion/sector"):
        response = spa_client.get(path)
        assert response.status_code == 200
        assert response.text == INDEX_HTML


def test_existing_file_under_dist_is_still_served(spa_client):
    response = spa_client.get("/assets/index-abc123.js")
    assert response.status_code == 200
    assert response.text == ASSET_BODY
