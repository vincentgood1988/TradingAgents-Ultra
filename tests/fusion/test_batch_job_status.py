"""批量分析进度查询：鉴权、归属隔离与终态读数。"""

from __future__ import annotations

import asyncio

import pytest

from api.fusion import batch as batch_module
from conftest import authed_fusion_client
from fusion.batch.runner import BatchAnalysisRunner

OWNER = "u-fusion-read"
OTHER = "u-fusion-other"


@pytest.fixture(autouse=True)
def clean_job_store():
    batch_module._job_store().clear()
    yield
    batch_module._job_store().clear()


def _seed(batch_job_id: str, user_id: str, **fields) -> None:
    job = {
        "batch_job_id": batch_job_id,
        "user_id": user_id,
        "status": "running",
        "total": 3,
        "done": 0,
        "success": 0,
        "failed": 0,
        "error": None,
        "result": None,
        "symbols": [],
    }
    job.update(fields)
    batch_module._job_store().set_job(batch_job_id, **job)


def test_status_endpoint_requires_login():
    from fastapi.testclient import TestClient

    from api.main import app

    client = TestClient(app)
    assert client.get("/v1/fusion/batch/abc123").status_code == 401


def test_other_users_batch_is_404_not_403():
    _seed("batch-other", OTHER)
    client = authed_fusion_client()
    response = client.get("/v1/fusion/batch/batch-other")
    assert response.status_code == 404


def test_own_running_batch_returns_progress():
    _seed("batch-mine", OWNER, total=3, done=1, success=1, failed=0)
    client = authed_fusion_client()
    response = client.get("/v1/fusion/batch/batch-mine")
    assert response.status_code == 200
    body = response.json()
    assert body["batch_job_id"] == "batch-mine"
    assert body["status"] == "running"
    assert body["total"] == 3
    assert body["done"] == 1
    assert body["success"] == 1
    assert body["failed"] == 0
    assert body["error"] is None


def test_unknown_batch_id_is_404():
    client = authed_fusion_client()
    response = client.get("/v1/fusion/batch/does-not-exist")
    assert response.status_code == 404


def test_completed_batch_reports_result_and_full_done_count():
    _seed(
        "batch-done",
        OWNER,
        status="completed",
        total=2,
        done=2,
        success=1,
        failed=1,
        result={
            "total": 2,
            "success": 1,
            "failed": 1,
            "results": [
                {"symbol": "600519", "status": "completed", "error": None},
                {"symbol": "000001", "status": "failed", "error": "分析超时"},
            ],
            "failed_stocks": ["000001"],
        },
    )
    client = authed_fusion_client()
    body = client.get("/v1/fusion/batch/batch-done").json()
    assert body["status"] == "completed"
    assert body["done"] == 2
    assert body["success"] == 1
    assert body["failed"] == 1
    assert body["result"]["failed_stocks"] == ["000001"]
    assert {item["symbol"] for item in body["result"]["results"]} == {"600519", "000001"}


def test_late_progress_after_cleanup_does_not_resurrect_job():
    store = batch_module._job_store()
    _seed("batch-gone", OWNER, total=2)
    store.delete_job("batch-gone")

    batch_module._emit_progress(
        "batch-gone",
        {"done": 1, "total": 2, "failed": 0, "symbol": "600519", "status": "completed"},
    )

    assert store.get_job("batch-gone") == {}


def test_analyze_still_creates_a_complete_job(monkeypatch):
    async def no_drive(*args, **kwargs):
        return None

    monkeypatch.setattr(batch_module, "_drive_batch", no_drive)
    response = authed_fusion_client().post(
        "/v1/fusion/batch/analyze", json={"symbols": ["600519", "000001"]}
    )
    assert response.status_code == 200
    batch_job_id = response.json()["batch_job_id"]

    job = batch_module._job_store().get_job(batch_job_id)
    assert job.get("batch_job_id") == batch_job_id
    assert job.get("status") == "running"
    assert job.get("total") == 2
    assert job.get("user_id") == OWNER
    assert job.get("created_at")


def test_failed_symbol_reason_reaches_the_snapshot():
    _seed("batch-reason", OWNER, total=1)

    async def submit(symbol, trade_date):
        raise RuntimeError("作业提交被拒")

    runner = BatchAnalysisRunner(
        submit=submit,
        job_lookup=lambda job_id: {},
        on_progress=lambda payload: batch_module._emit_progress("batch-reason", payload),
        max_concurrent=1,
        per_symbol_timeout=1.0,
        poll_interval=0.01,
    )
    asyncio.run(runner.run(["000001"]))

    body = authed_fusion_client().get("/v1/fusion/batch/batch-reason").json()
    assert body["symbols"][0]["symbol"] == "000001"
    assert body["symbols"][0]["status"] == "failed"
    assert body["symbols"][0]["error"]
    assert "作业提交被拒" in body["symbols"][0]["error"]


def test_progress_events_advance_the_owner_visible_counter():
    _seed("batch-live", OWNER, total=2)
    batch_module._emit_progress("batch-live", {"done": 1, "total": 2, "failed": 0, "symbol": "600519", "status": "completed"})
    batch_module._emit_progress("batch-live", {"done": 2, "total": 2, "failed": 1, "symbol": "000001", "status": "failed"})
    client = authed_fusion_client()
    body = client.get("/v1/fusion/batch/batch-live").json()
    assert body["done"] == 2
    assert body["failed"] == 1
    assert [item["symbol"] for item in body["symbols"]] == ["600519", "000001"]
