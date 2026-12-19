"""板块两个端点：路由清单、演示契约、空库口径、四维研判与实采开关。"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.fusion import deps
from api.fusion.router import router as fusion_router
from api.fusion.sector import get_sector_service
from fusion.sector import heat, rotation
from fusion.sector.rotation import SectorService


class _NoCallAdapter:
    """被调用即断言失败：用来证明「开关关闭时不发任何外部请求」。"""

    name = "sector_board"
    module = "sector"

    def __init__(self) -> None:
        self.calls = 0

    def fetch(self, *args, **kwargs):
        self.calls += 1
        raise AssertionError("开关关闭时不应发起取数")

    def health(self):
        return {"provider": self.name, "module": self.module, "enabled": False}


class _RecordingRegistry:
    def __init__(self, *adapters) -> None:
        self._adapters = {adapter.name: adapter for adapter in adapters}

    def get(self, name):
        return self._adapters.get(name)


def _client(service) -> TestClient:
    app = FastAPI()
    app.include_router(fusion_router)
    app.dependency_overrides[get_sector_service] = lambda: service
    app.dependency_overrides[deps.require_user] = lambda: {"id": "u1"}
    return TestClient(app)


def test_only_two_sector_endpoints_are_registered():
    from api.fusion.sector import router as sector_router

    assert sector_router.prefix == "/sector"
    assert sorted(route.path for route in sector_router.routes) == ["/sector/analyze", "/sector/rotation"]
    app = FastAPI()
    app.include_router(fusion_router)
    paths = sorted(path for path in app.openapi()["paths"] if "/sector/" in path)
    assert paths == ["/v1/fusion/sector/analyze", "/v1/fusion/sector/rotation"]


def test_demo_rotation_contract(sector_engine):
    body = _client(SectorService(engine=sector_engine)).get(
        "/v1/fusion/sector/rotation", params={"demo": True}
    ).json()
    assert body["status"] == "success"
    assert body["demo"] is True
    assert body["trade_date"] == "2026-03-03"
    assert len(body["sectors"]) == 18
    assert body["sectors"][0]["sector_name"] == "计算机"
    assert body["sectors"][0]["heat_level"] == "过热"
    assert len(body["rotation_trend"]) == 8
    assert len(body["flow_ranking"]) == 6
    assert [item["direction"] for item in body["signals"]] == ["偏多", "偏空"]
    assert body["summary"]["total"] == 18
    assert set(body["weights"]) == {"change_pct", "net_inflow", "turnover"}


def test_empty_database_returns_empty_without_numbers(sector_engine):
    client = _client(SectorService(engine=sector_engine))
    body = client.get("/v1/fusion/sector/rotation").json()
    assert body["status"] == "empty"
    assert body["sectors"] == [] and body["rotation_trend"] == [] and body["signals"] == []
    analyzed = client.post("/v1/fusion/sector/analyze", json={}).json()
    assert analyzed["status"] == "empty"
    assert analyzed["agents"] == [] and analyzed["items"] == []


def test_rotation_reads_persisted_signals(sector_engine):
    rows = rotation.enrich(heat.compute_heat(heat.demo_rows()))
    heat.replace_day("2026-03-03", rows, engine=sector_engine)
    body = _client(SectorService(engine=sector_engine)).get("/v1/fusion/sector/rotation").json()
    assert body["status"] == "success"
    assert body["trade_date"] == "2026-03-03"
    assert body["sectors"][0]["sector_name"] == "计算机"
    assert body["updated_at"]


def test_demo_analyze_returns_four_agents(sector_engine):
    body = _client(SectorService(engine=sector_engine)).post(
        "/v1/fusion/sector/analyze", json={"demo": True, "top_n": 5}
    ).json()
    assert body["status"] == "success"
    assert body["mode"] == "rule_based"
    assert body["demo"] is True
    assert [item["agent"] for item in body["agents"]] == [
        "宏观策略师",
        "板块诊断师",
        "资金流分析师",
        "市场情绪解码师",
    ]
    assert all(item["stance"] in {"偏多", "偏空", "中性"} for item in body["agents"])
    assert all(0.5 <= item["confidence"] <= 0.85 for item in body["agents"])
    assert body["count"] == 5
    assert body["items"][0]["sector_name"] == "计算机"
    assert set(body["conclusion"]) == {"main_line", "rotation_in", "rotation_out", "net_inflow_5d"}


def test_analyze_sync_without_switch_sends_no_request(sector_engine):
    # 实采开关默认开启，这里显式关掉，验「关闭时不发任何外部请求」这一条口径。
    from fusion.config import registry, reload_config

    board = _NoCallAdapter()
    flow = _NoCallAdapter()
    flow.name = "sector_flow"
    service = SectorService(
        registry=_RecordingRegistry(board, flow), engine=sector_engine
    )
    registry.save_overrides({"FUSION_SECTOR_LIVE": "false"})
    reload_config()
    try:
        body = _client(service).post("/v1/fusion/sector/analyze", json={"sync": True}).json()
    finally:
        registry.clear_overrides()
        reload_config()
    assert board.calls == 0 and flow.calls == 0
    assert body["message"].startswith("实采开关未开启")
    assert body["status"] == "empty"


def test_rotation_never_calls_providers(sector_engine):
    board = _NoCallAdapter()
    flow = _NoCallAdapter()
    flow.name = "sector_flow"
    service = SectorService(registry=_RecordingRegistry(board, flow), engine=sector_engine)
    _client(service).get("/v1/fusion/sector/rotation")
    _client(service).get("/v1/fusion/sector/rotation", params={"trade_date": "2026-03-03"})
    assert board.calls == 0 and flow.calls == 0


def test_refresh_requires_both_switches(sector_engine):
    # 开关键只认数据库覆盖层（环境变量对非凭据键无效），两个开关各自单独缺一都必须拦下。
    from fusion.config import registry, reload_config

    board = _NoCallAdapter()
    service = SectorService(registry=_RecordingRegistry(board), engine=sector_engine)
    cases = (
        {"FUSION_ENABLE_SECTOR": "true", "FUSION_SECTOR_LIVE": "false"},
        {"FUSION_ENABLE_SECTOR": "false", "FUSION_SECTOR_LIVE": "true"},
    )
    try:
        for index, overrides in enumerate(cases):
            registry.save_overrides(dict(overrides))
            reload_config()
            result = service.refresh("2026-03-03")
            assert result["status"] == "disabled", index
            assert result["attempts"] == [], index
            assert result["summary"]["total"] == 0, index
        assert board.calls == 0
    finally:
        registry.clear_overrides()
        reload_config()
    assert result["status"] == "disabled"
    assert result["attempts"] == []
    assert board.calls == 0
    assert result["summary"]["total"] == 0
