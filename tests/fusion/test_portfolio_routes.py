"""持仓五个端点：路由清单、任务增删改查、手动触发的提交器注入与错误码。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.fusion import deps
from api.fusion.portfolio import PortfolioService, get_portfolio_service
from api.fusion.router import router as fusion_router


def _recording_submit(user_id, symbols, trade_date=None):
    return {symbol: {"job_id": f"base-{symbol}", "status": "submitted"} for symbol in symbols}


def _portfolio_client(engine, submitter=None):
    service = PortfolioService(engine=engine, submitter=submitter)
    app = FastAPI()
    app.include_router(fusion_router)
    app.dependency_overrides[get_portfolio_service] = lambda: service
    app.dependency_overrides[deps.require_user] = lambda: SimpleNamespace(id="u1")
    return TestClient(app)


def test_only_five_portfolio_endpoints(endpoint_pairs):
    assert endpoint_pairs("/portfolio/") == {
        ("/v1/fusion/portfolio/jobs", "GET"),
        ("/v1/fusion/portfolio/jobs", "POST"),
        ("/v1/fusion/portfolio/jobs/{id}", "PATCH"),
        ("/v1/fusion/portfolio/jobs/{id}", "DELETE"),
        ("/v1/fusion/portfolio/jobs/{id}/trigger", "POST"),
    }


def test_jobs_overview_is_empty_for_new_user(portfolio_engine):
    body = _portfolio_client(portfolio_engine).get("/v1/fusion/portfolio/jobs").json()
    assert body["status"] == "success"
    assert body["jobs"] == [] and body["count"] == 0
    assert body["default_cron"] == "30 15 * * 1-5"
    assert body["holdings"] == {"count": 0, "market_value": 0.0, "symbols": []}
    assert body["positions"] == []


def test_create_patch_delete_job(portfolio_engine):
    client = _portfolio_client(portfolio_engine)
    created = client.post("/v1/fusion/portfolio/jobs", json={"schedule_cron": "0 16 * * 1-5", "enabled": True})
    assert created.status_code == 201
    job = created.json()["job"]
    assert job["enabled"] is True

    patched = client.patch(f"/v1/fusion/portfolio/jobs/{job['id']}", json={"enabled": False})
    assert patched.status_code == 200
    assert patched.json()["job"]["enabled"] is False

    removed = client.delete(f"/v1/fusion/portfolio/jobs/{job['id']}")
    assert removed.status_code == 200
    assert client.delete(f"/v1/fusion/portfolio/jobs/{job['id']}").status_code == 404


def test_create_job_rejects_bad_cron(portfolio_engine):
    response = _portfolio_client(portfolio_engine).post(
        "/v1/fusion/portfolio/jobs", json={"schedule_cron": "30 15 * *"}
    )
    assert response.status_code == 400
    assert "cron" in response.json()["detail"]


def test_patch_missing_job_returns_404(portfolio_engine):
    response = _portfolio_client(portfolio_engine).patch("/v1/fusion/portfolio/jobs/999", json={"enabled": True})
    assert response.status_code == 404


def test_trigger_runs_once_with_injected_submitter(portfolio_engine, monkeypatch):
    from fusion.portfolio import job as job_module

    client = _portfolio_client(portfolio_engine, submitter=_recording_submit)
    job_id = client.post("/v1/fusion/portfolio/jobs", json={"enabled": True}).json()["job"]["id"]
    monkeypatch.setattr(job_module, "holdings", lambda user_id, engine=None: [{"symbol": "600519.SH"}])
    triggered = client.post(f"/v1/fusion/portfolio/jobs/{job_id}/trigger")
    assert triggered.status_code == 200
    run = triggered.json()["run"]
    assert run["status"] == "success"
    assert run["submitted"]["600519"]["job_id"] == "base-600519"
    listed = client.get("/v1/fusion/portfolio/jobs").json()["jobs"][0]
    assert listed["last_status"] == "success"


def test_trigger_missing_job_returns_404(portfolio_engine):
    assert _portfolio_client(portfolio_engine).post("/v1/fusion/portfolio/jobs/999/trigger").status_code == 404


def test_overview_shows_fusion_positions(portfolio_engine):
    from fusion.portfolio import job as job_module

    job_module.upsert_position("u1", {"symbol": "600519", "quantity": 100, "price": 1800.0}, engine=portfolio_engine)
    body = _portfolio_client(portfolio_engine).get("/v1/fusion/portfolio/jobs").json()
    assert [item["symbol"] for item in body["positions"]] == ["600519"]
    assert body["positions"][0]["status"] == "holding"
