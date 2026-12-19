"""盯盘三个端点：路由清单、配置写入、时间线返回与删除口径。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.fusion import deps
from api.fusion.monitor import MonitorService, get_monitor_service
from api.fusion.router import router as fusion_router


def _monitor_client(engine):
    app = FastAPI()
    app.include_router(fusion_router)
    app.dependency_overrides[get_monitor_service] = lambda: MonitorService(engine=engine)
    app.dependency_overrides[deps.require_user] = lambda: SimpleNamespace(id="u1")
    return TestClient(app)


def test_only_three_monitor_endpoints(endpoint_pairs):
    assert endpoint_pairs("/monitor/") == {
        ("/v1/fusion/monitor/watch", "POST"),
        ("/v1/fusion/monitor/events", "GET"),
        ("/v1/fusion/monitor/watch/{id}", "DELETE"),
    }


def test_add_watch_then_read_events(monitor_engine):
    client = _monitor_client(monitor_engine)
    created = client.post(
        "/v1/fusion/monitor/watch",
        json={
            "symbol": "600519.SH",
            "entry_low": 1880,
            "entry_high": 1920,
            "take_profit": 2080,
            "stop_loss": 1860,
            "conditions": {"change_up": 4.0},
        },
    )
    assert created.status_code == 200
    body = created.json()
    assert body["status"] == "success"
    assert body["watch"]["symbol"] == "600519"
    assert body["watch"]["auto_execute"] is False
    assert body["watch"]["conditions"]["change_up"] == 4.0

    timeline = client.get("/v1/fusion/monitor/events").json()
    assert timeline["status"] == "success"
    assert timeline["count"] == 0 and timeline["events"] == []
    assert timeline["auto_execute"] is False  # 自动执行是高危项，出厂关闭（§13.2）
    assert len(timeline["conditions"]) == 15
    assert [item["label"] for item in timeline["conditions"]][8:11] == [
        "自定义价格1",
        "自定义价格2",
        "自定义价格3",
    ]
    assert [item["symbol"] for item in timeline["watches"]] == ["600519"]
    assert timeline["watches"][0]["condition_text"].startswith("涨幅")


def test_add_watch_rejects_bad_range(monitor_engine):
    client = _monitor_client(monitor_engine)
    response = client.post(
        "/v1/fusion/monitor/watch",
        json={"symbol": "600519", "entry_low": 1950, "entry_high": 1900},
    )
    assert response.status_code == 400
    assert "进场区间" in response.json()["detail"]


def test_delete_watch_removes_and_reports_missing(monitor_engine):
    client = _monitor_client(monitor_engine)
    watch_id = client.post("/v1/fusion/monitor/watch", json={"symbol": "600519"}).json()["watch"]["id"]
    removed = client.delete(f"/v1/fusion/monitor/watch/{watch_id}")
    assert removed.status_code == 200
    assert removed.json()["deleted"] is True
    assert client.delete(f"/v1/fusion/monitor/watch/{watch_id}").status_code == 404


def test_monitor_auto_execute_default_off_and_switch_still_works(monitor_engine):
    """零配置下时间线回报的 auto_execute 为关（高危项出厂关闭）；运营层显式开/关都照旧生效。"""
    from fusion.config import registry, reload_config

    registry.clear_overrides()
    reload_config()
    client = _monitor_client(monitor_engine)
    assert client.get("/v1/fusion/monitor/events").json()["auto_execute"] is False

    registry.save_overrides({"FUSION_AUTO_EXECUTE": "true"})
    reload_config()
    assert client.get("/v1/fusion/monitor/events").json()["auto_execute"] is True

    registry.save_overrides({"FUSION_AUTO_EXECUTE": "false"})
    reload_config()
    assert client.get("/v1/fusion/monitor/events").json()["auto_execute"] is False
    registry.clear_overrides()
    reload_config()

def test_events_support_symbol_filter_and_limit(monitor_engine):
    from fusion.monitor import alert, condition

    hits = condition.evaluate(
        {"symbol": "600519", "entry_low": 1880, "entry_high": 1920, "conditions": condition.default_conditions()},
        {"price": 1900.0, "change_pct": 0.4},
    ).hits
    alert.record_events(
        "u1",
        {"id": 1, "symbol": "600519", "entry_low": 1880, "entry_high": 1920, "conditions": condition.default_conditions()},
        hits,
        {"price": 1900.0, "change_pct": 0.4},
        engine=monitor_engine,
    )
    client = _monitor_client(monitor_engine)
    assert client.get("/v1/fusion/monitor/events", params={"symbol": "600519"}).json()["count"] == 1
    assert client.get("/v1/fusion/monitor/events", params={"symbol": "300750"}).json()["count"] == 0
    assert client.get("/v1/fusion/monitor/events", params={"limit": 0}).status_code == 422

def test_stop_monitor_on_a_symbol_without_a_row_returns_400(monitor_engine):
    """派生行没有库行可停：端点必须明确拒绝，且一行都不落库。"""
    client = _monitor_client(monitor_engine)
    stopped = client.post("/v1/fusion/monitor/watch", json={"symbol": "000001", "enabled": False})
    assert stopped.status_code == 400
    assert "还没有盯盘配置" in stopped.json()["detail"]
    timeline = client.get("/v1/fusion/monitor/events").json()
    assert timeline["watches"] == []


def test_stop_monitor_on_an_existing_row_keeps_the_config(monitor_engine):
    client = _monitor_client(monitor_engine)
    created = client.post(
        "/v1/fusion/monitor/watch",
        json={"symbol": "600519", "entry_low": 1880, "entry_high": 1920},
    ).json()["watch"]
    stopped = client.post(
        "/v1/fusion/monitor/watch",
        json={"symbol": "600519", "entry_low": 1880, "entry_high": 1920, "enabled": False},
    ).json()["watch"]
    assert stopped["id"] == created["id"]
    assert stopped["enabled"] is False
    assert client.get("/v1/fusion/monitor/events").json()["watches"] == []
