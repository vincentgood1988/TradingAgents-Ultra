"""复盘五个端点：路由清单、区间校验与端到端读写契约。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.fusion import deps
from api.fusion.review import ReviewService, get_review_service
from api.fusion.router import router as fusion_router
from fusion.review import snapshot as review_snapshot

import review_data


def _client(engine):
    app = FastAPI()
    app.include_router(fusion_router)
    app.dependency_overrides[get_review_service] = lambda: ReviewService(engine=engine)
    app.dependency_overrides[deps.require_user] = lambda: SimpleNamespace(id="u1")
    return TestClient(app)


def test_review_exposes_exactly_five_endpoints(endpoint_pairs):
    assert endpoint_pairs("/review/") == {
        ("/v1/fusion/review/run", "POST"),
        ("/v1/fusion/review/summary", "GET"),
        ("/v1/fusion/review/attribution", "GET"),
        ("/v1/fusion/review/trades", "GET"),
        ("/v1/fusion/review/feedback", "POST"),
    }


def test_summary_before_any_run(review_engine):
    body = _client(review_engine).get(
        "/v1/fusion/review/summary", params={"start": "2026-09-01", "end": "2026-09-30"}
    ).json()
    assert body["persisted"] is False
    assert body["metrics"]["trade_count"] == 0
    assert body["groups"]["strategy"] == []


def test_run_then_read_all_four_views(review_engine):
    review_data.seed_script(review_engine)
    client = _client(review_engine)
    run = client.post(
        "/v1/fusion/review/run", json={"start": "2026-09-01", "end": "2026-09-30"}
    )
    assert run.status_code == 200
    snapshot_id = run.json()["snapshot_id"]

    summary = client.get(
        "/v1/fusion/review/summary", params={"start": "2026-09-01", "end": "2026-09-30"}
    ).json()
    assert summary["persisted"] is True
    assert summary["snapshot_id"] == snapshot_id
    assert summary["metrics"]["win_rate"] == 60.0
    assert summary["accounts"] == {"sim": 5, "live": 0}

    attribution = client.get(
        "/v1/fusion/review/attribution", params={"snapshot_id": snapshot_id}
    ).json()
    assert attribution["count"] == 6
    assert attribution["items"][0]["verdict_label"]

    trades = client.get(
        "/v1/fusion/review/trades",
        params={"start": "2026-09-01", "end": "2026-09-30", "limit": 3},
    ).json()
    assert trades["count"] == 3
    assert trades["total"] == 11

    feedback = client.post(
        "/v1/fusion/review/feedback", json={"start": "2026-09-01", "end": "2026-09-30"}
    ).json()
    assert feedback["applied"] is False


def test_attribution_is_empty_before_any_snapshot(review_engine):
    body = _client(review_engine).get("/v1/fusion/review/attribution").json()
    assert body["status"] == "empty"
    assert body["items"] == []


def test_reversed_range_returns_400(review_engine):
    response = _client(review_engine).post(
        "/v1/fusion/review/run", json={"start": "2026-09-30", "end": "2026-09-01"}
    )
    assert response.status_code == 400
    assert "区间" in response.json()["detail"]


def test_feedback_accepts_missing_body(review_engine):
    response = _client(review_engine).post("/v1/fusion/review/feedback")
    assert response.status_code == 200
    assert response.json()["status"] == "empty"


def test_scoped_run_writes_one_dimension(review_engine):
    review_data.seed_script(review_engine)
    body = _client(review_engine).post(
        "/v1/fusion/review/run",
        json={"start": "2026-09-01", "end": "2026-09-30", "scope": "market_phase"},
    ).json()
    assert body["scope"] == "market_phase"
    rows = review_snapshot.db.fetch_all(
        "SELECT scope, COUNT(*) AS total FROM fusion_review_snapshot GROUP BY scope",
        engine=review_engine,
    )
    counts = {row["scope"]: row["total"] for row in rows}
    assert counts == {"all": 1, "market_phase": 1}


def test_trades_can_exclude_open_buys(review_engine):
    review_data.seed_script(review_engine)
    body = _client(review_engine).get(
        "/v1/fusion/review/trades",
        params={"start": "2026-09-01", "end": "2026-09-30", "include_open": "false"},
    ).json()
    assert body["total"] == 6
    assert all(item["side"] == "sell" for item in body["items"])
