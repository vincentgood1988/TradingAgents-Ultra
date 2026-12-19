"""资金活跃度端点：路由唯一、演示 / 空库 / 实采关闭 / 实采成功 / 实采失败回落。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.fusion import activity as activity_api
from api.fusion import deps
from api.fusion.router import router as fusion_router
from fusion.activity import snapshot


def _client(engine, fetchers=None):
    app = FastAPI()
    app.include_router(fusion_router)
    app.dependency_overrides[activity_api.get_activity_service] = lambda: activity_api.ActivityService(
        engine=engine, fetchers=fetchers
    )
    app.dependency_overrides[deps.require_user] = lambda: SimpleNamespace(id="u1")
    return TestClient(app)


def _ok_fetchers():
    return {
        "limit_up_down": lambda day, **_: {"limit_up_count": 42, "limit_down_count": 6, "lianban_dist": {"1": 30}},
        "margin": lambda day, **_: {"margin_balance": 1.7e12, "short_balance": 8.2e10, "margin_change_pct": 0.31},
        "turnover": lambda day, **_: {"turnover_rate": 2.05},
    }


def _boom_fetchers():
    def _boom(day, **_):
        raise snapshot.DataUnavailable("数据源不可用")

    return {"limit_up_down": _boom, "margin": _boom, "turnover": _boom}


def test_only_one_activity_endpoint(endpoint_pairs):
    assert activity_api.router.prefix == "/activity"
    assert [route.path for route in activity_api.router.routes] == ["/activity/snapshot"]
    assert endpoint_pairs("/activity/") == {("/v1/fusion/activity/snapshot", "GET")}


def test_snapshot_requires_authentication(activity_engine):
    app = FastAPI()
    app.include_router(fusion_router)
    response = TestClient(app).get("/v1/fusion/activity/snapshot")
    assert response.status_code in (401, 403)


def test_no_snapshot_message_points_at_the_scheduled_sync():
    """空库的说明不许叫用户手动同步：用户端没有同步入口，定时任务才是取数的那条路。"""
    assert "请先同步" not in snapshot.NO_SNAPSHOT
    assert "16:30" in snapshot.NO_SNAPSHOT
    assert "定时同步" in snapshot.NO_SNAPSHOT


def test_empty_database_returns_empty_without_numbers(activity_engine, monkeypatch):
    monkeypatch.setattr(snapshot, "resolve_trade_date", lambda value=None: "2026-10-16")
    body = _client(activity_engine).get("/v1/fusion/activity/snapshot").json()
    assert body["status"] == "empty"
    assert body["stale"] is False
    assert body["limit_up"]["count"] is None
    assert body["limit_down"]["count"] is None
    assert body["margin"]["balance"] is None
    assert body["turnover"]["current"] is None
    assert body["message"] == snapshot.NO_SNAPSHOT
    assert body["sync"]["live"] is False


def test_demo_mode_returns_console_card_readings(activity_engine, monkeypatch):
    monkeypatch.setattr(snapshot, "resolve_trade_date", lambda value=None: "2026-10-16")
    body = _client(activity_engine).get("/v1/fusion/activity/snapshot", params={"demo": True}).json()
    assert body["status"] == "ok"
    assert body["demo"] is True
    assert body["stale"] is False
    assert body["limit_up"]["count"] == 42
    assert body["limit_down"]["count"] == 6
    assert body["margin"]["balance"] == snapshot.DEMO_READINGS["margin_balance"]
    assert body["turnover"]["ma5"] == 1.97


def test_demo_mode_force_fail_is_stale():
    body = snapshot.build(demo=True, force_fail=True)
    assert body["stale"] is True
    assert body["status"] == "ok"


def test_sync_with_live_switch_off_sends_no_request(activity_engine, monkeypatch):
    monkeypatch.setattr(snapshot, "resolve_trade_date", lambda value=None: "2026-10-16")
    monkeypatch.setattr(activity_api, "live_enabled", lambda: False)

    def _must_not_be_called(day, **_):
        raise AssertionError("实采开关关闭时不得发起取数")

    client = _client(
        activity_engine,
        fetchers={"limit_up_down": _must_not_be_called, "margin": _must_not_be_called, "turnover": _must_not_be_called},
    )
    body = client.get("/v1/fusion/activity/snapshot", params={"sync": True}).json()
    assert body["sync"] == {"requested": True, "live": False, "fetched": 0, "errors": 0}
    assert body["message"] == snapshot.LIVE_OFF
    assert snapshot.load_latest(engine=activity_engine) is None


def test_sync_with_live_switch_on_persists_snapshot(activity_engine, monkeypatch):
    monkeypatch.setattr(activity_api, "live_enabled", lambda: True)
    body = _client(activity_engine, fetchers=_ok_fetchers()).get(
        "/v1/fusion/activity/snapshot",
        params={"sync": True, "trade_date": "2026-10-16"},
    ).json()
    assert body["status"] == "ok"
    assert body["stale"] is False
    assert body["trade_date"] == "2026-10-16"
    assert body["sync"] == {"requested": True, "live": True, "fetched": 3, "errors": 0}
    stored = snapshot.load("2026-10-16", engine=activity_engine)
    assert stored["limit_up_count"] == 42
    assert stored["margin_balance"] == 1.7e12


def test_sync_failure_falls_back_to_previous_snapshot(activity_engine, monkeypatch):
    monkeypatch.setattr(activity_api, "live_enabled", lambda: True)
    snapshot.save(
        {
            "trade_date": "2026-10-15",
            "limit_up_count": 33,
            "limit_down_count": 11,
            "lianban_dist": {"1": 20},
            "margin_balance": 1.6e12,
            "short_balance": 7.9e10,
            "margin_change_pct": 0.12,
            "turnover_rate": 1.88,
            "turnover_ma5": 1.9,
        },
        engine=activity_engine,
    )
    body = _client(activity_engine, fetchers=_boom_fetchers()).get(
        "/v1/fusion/activity/snapshot",
        params={"sync": True, "trade_date": "2026-10-16"},
    ).json()
    assert body["stale"] is True
    assert body["status"] == "ok"
    assert body["trade_date"] == "2026-10-15"
    assert body["limit_up"]["count"] == 33
    assert body["margin"]["balance"] == 1.6e12
    assert body["sync"]["errors"] == 3
    assert body["sync"]["fetched"] == 0
    assert body["message"]


def _seed_previous(engine, day="2026-10-15", count=33):
    snapshot.save(
        {
            "trade_date": day,
            "limit_up_count": count,
            "limit_down_count": 11,
            "lianban_dist": {"1": 20},
            "margin_balance": 1.6e12,
            "short_balance": 7.9e10,
            "margin_change_pct": 0.12,
            "turnover_rate": 1.88,
            "turnover_ma5": 1.9,
        },
        engine=engine,
    )


def _activity_rows(engine):
    return snapshot.db.fetch_all(
        "SELECT trade_date, scope, limit_up_count FROM fusion_activity_snapshot ORDER BY trade_date",
        engine=engine,
    )


def test_sync_failure_keeps_the_previous_row_and_never_asks_to_sync_first(activity_engine, monkeypatch):
    """三路全失败：上一份原样保留、响应标 stale 并带数据日期，绝不回「请先同步一次」。"""
    monkeypatch.setattr(activity_api, "live_enabled", lambda: True)
    monkeypatch.setattr(snapshot, "resolve_trade_date", lambda value=None: "2026-10-16")
    _seed_previous(activity_engine)
    client = _client(activity_engine, fetchers=_boom_fetchers())

    body = client.get(
        "/v1/fusion/activity/snapshot", params={"sync": True, "trade_date": "2026-10-16"}
    ).json()
    assert body["stale"] is True
    assert body["trade_date"] == "2026-10-15"
    assert body["limit_up"]["count"] == 33
    assert body["message"] and snapshot.NO_SNAPSHOT not in body["message"]
    # 失败不写新行、也不动上一份：库里还是那一行
    assert snapshot.load("2026-10-16", engine=activity_engine) is None
    assert snapshot.load("2026-10-15", engine=activity_engine)["limit_up_count"] == 33
    assert _activity_rows(activity_engine) == [
        {"trade_date": "2026-10-15", "scope": "market", "limit_up_count": 33}
    ]

    # 连失败两轮：读到的还是同一份，不会被后来的空结果覆盖成空
    again = client.get(
        "/v1/fusion/activity/snapshot", params={"sync": True, "trade_date": "2026-10-16"}
    ).json()
    assert again["trade_date"] == "2026-10-15"
    assert again["limit_up"]["count"] == 33
    assert len(_activity_rows(activity_engine)) == 1


def test_read_path_after_a_failed_sync_shows_the_previous_data_date(activity_engine, monkeypatch):
    """失败之后的普通读：标 stale、带上一份的数据日期，界面据此显示「数据日期」。"""
    monkeypatch.setattr(activity_api, "live_enabled", lambda: True)
    monkeypatch.setattr(snapshot, "resolve_trade_date", lambda value=None: "2026-10-16")
    _seed_previous(activity_engine)
    client = _client(activity_engine, fetchers=_boom_fetchers())
    client.get("/v1/fusion/activity/snapshot", params={"sync": True, "trade_date": "2026-10-16"})

    body = client.get("/v1/fusion/activity/snapshot").json()
    assert body["stale"] is True
    assert body["status"] == "ok"
    assert body["trade_date"] == "2026-10-15"
    assert body["limit_up"]["count"] == 33
    assert snapshot.NO_SNAPSHOT not in body["message"]


def test_sync_failure_without_history_returns_empty_not_zero(activity_engine, monkeypatch):
    monkeypatch.setattr(activity_api, "live_enabled", lambda: True)
    body = _client(activity_engine, fetchers=_boom_fetchers()).get(
        "/v1/fusion/activity/snapshot",
        params={"sync": True, "trade_date": "2026-10-16"},
    ).json()
    assert body["status"] == "empty"
    assert body["stale"] is True
    assert body["limit_up"]["count"] is None
    assert body["turnover"]["ma5"] is None


def test_read_path_marks_older_snapshot_stale(activity_engine, monkeypatch):
    monkeypatch.setattr(snapshot, "resolve_trade_date", lambda value=None: "2026-10-16")
    snapshot.save(
        {"trade_date": "2026-10-15", "limit_up_count": 20, "lianban_dist": {}},
        engine=activity_engine,
    )
    body = _client(activity_engine).get("/v1/fusion/activity/snapshot").json()
    assert body["trade_date"] == "2026-10-15"
    assert body["stale"] is True
    assert "资金数据源不可用" in body["message"]
    assert "stale=true" not in body["message"]


def test_read_path_after_successful_sync_is_not_stale(activity_engine, monkeypatch):
    monkeypatch.setattr(activity_api, "live_enabled", lambda: True)
    monkeypatch.setattr(snapshot, "resolve_trade_date", lambda value=None: "2026-10-16")
    client = _client(activity_engine, fetchers=_ok_fetchers())
    client.get("/v1/fusion/activity/snapshot", params={"sync": True, "trade_date": "2026-10-16"})
    body = client.get("/v1/fusion/activity/snapshot").json()
    assert body["stale"] is False
    assert body["turnover"]["current"] == 2.05
