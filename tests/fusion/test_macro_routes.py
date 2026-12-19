"""宏观两个端点：演示 / 空库 / 实采关闭 / 实采成功 / 实采失败回落。"""

from __future__ import annotations

from conftest import authed_fusion_client

from api.fusion.macro import MacroService, get_macro_service
from fusion.macro import nbs_api, snapshot


def _client(engine, fetcher=None):
    service = MacroService(engine=engine, fetcher=fetcher)
    return authed_fusion_client({get_macro_service: lambda: service})


def test_only_two_macro_endpoints_are_registered():
    from api.fusion.macro import router as macro_router

    assert macro_router.prefix == "/macro"
    assert [route.path for route in macro_router.routes] == ["/macro/cycle", "/macro/stat"]
    app = authed_fusion_client().app
    paths = sorted(path for path in app.openapi()["paths"] if "/macro/" in path)
    assert paths == ["/v1/fusion/macro/cycle", "/v1/fusion/macro/stat"]


def test_demo_cycle_contract(macro_engine):
    body = _client(macro_engine).get("/v1/fusion/macro/cycle", params={"demo": True}).json()
    assert body["status"] == "ok"
    assert body["demo"] is True
    assert body["data_date"] == "2026-02"
    assert body["cycle"]["quadrant"] == "复苏"
    assert body["kondratiev"]["phase"] == "萧条末期"
    assert body["policy"]["fiscal"] == "积极加力"
    assert len(body["indicators"]) == 9
    assert [item["industry"] for item in body["industry_map"]][:2] == ["电力设备", "半导体"]
    assert body["stale"] is False


def test_demo_stat_contract(macro_engine):
    body = _client(macro_engine).get("/v1/fusion/macro/stat", params={"demo": True}).json()
    assert body["status"] == "ok"
    assert body["total_rows"] == 334
    assert [item["name"] for item in body["datasets"]] == [
        "PMI 月度",
        "CPI / PPI 月度",
        "社融与货币供应",
        "GDP 与产业增加值",
        "进出口月度",
    ]
    assert body["sync"]["live"] is False
    assert len(body["indicators"]) == 9


def test_empty_database_returns_empty_without_numbers(macro_engine):
    client = _client(macro_engine)
    cycle = client.get("/v1/fusion/macro/cycle").json()
    assert cycle["status"] == "empty"
    assert cycle["indicators"] == [] and cycle["cycle"] == {}
    stat = client.get("/v1/fusion/macro/stat").json()
    assert stat["status"] == "empty" and stat["series"] == []


def test_sync_without_live_switch_sends_no_request(macro_engine):
    # FUSION_MACRO_LIVE 入库默认 true，这里显式关掉，继续钉死「开关关闭时一个外部请求都不发」。
    from fusion.config import registry, reload_config

    registry.save_overrides({"FUSION_MACRO_LIVE": "false"})
    reload_config()

    def _boom():
        raise AssertionError("开关关闭时不得发起外部请求")

    body = _client(macro_engine, fetcher=_boom).get(
        "/v1/fusion/macro/stat", params={"sync": True}
    ).json()
    assert body["sync"] == {"requested": True, "live": False, "fetched": 0, "errors": 0}
    # B3c 口径反转（Boss 2026-10-24 定：用户可见文案不得含后端环境变量名）。
    # 本用例由『断言变量名存在』反转为『断言原因语义存在 + 变量名不存在』，强度不低于原断言。
    assert "实采开关未开启" in body["message"]
    assert "FUSION_" not in body["message"]


def test_sync_success_writes_snapshot(macro_engine, monkeypatch):
    monkeypatch.setattr(nbs_api, "live_enabled", lambda: True)
    rows = [
        {
            "series_code": "pmi",
            "nbs_code": "A0G0101",
            "name": "制造业 PMI",
            "dataset": "pmi",
            "indicator": "pmi",
            "period_code": "202603",
            "period": "2026-03",
            "value": 51.2,
            "unit": "",
            "transform": "none",
        }
    ]
    body = _client(macro_engine, fetcher=lambda: {"series": rows, "errors": []}).get(
        "/v1/fusion/macro/stat", params={"sync": True}
    ).json()
    assert body["status"] == "ok"
    assert body["sync"] == {"requested": True, "live": True, "fetched": 1, "errors": 0}
    assert body["data_date"] == "2026-03"
    assert body["indicators"][0]["value"] == 51.2
    saved = snapshot.load_latest(engine=macro_engine)
    assert saved is not None and saved["clock_quadrant"] == "复苏"


def test_sync_failure_falls_back_to_previous_snapshot(macro_engine, monkeypatch):
    monkeypatch.setattr(nbs_api, "live_enabled", lambda: True)
    payload = snapshot.compose(series=nbs_api.demo_series(), demo=True)
    snapshot.record(payload, engine=macro_engine)
    client = _client(macro_engine, fetcher=lambda: {"series": [], "errors": [{"series": "pmi", "error": "Timeout"}]})
    stat = client.get("/v1/fusion/macro/stat", params={"sync": True}).json()
    assert stat["stale"] is True
    assert "上一快照" in stat["message"]
    # 口径反转：回落出口是接口路径，同样不下发序列正文；统计与清单照常给值。
    assert stat["series"] == [] and stat["sync"]["errors"] == 1
    assert stat["datasets"] and stat["indicators"] and stat["total_rows"] > 0
    cycle = client.get("/v1/fusion/macro/cycle").json()
    assert cycle["status"] == "ok"
    assert cycle["indicators"][0]["value"] == 50.8


def test_sync_failure_without_snapshot_returns_empty_and_stale(macro_engine, monkeypatch):
    monkeypatch.setattr(nbs_api, "live_enabled", lambda: True)
    body = _client(macro_engine, fetcher=lambda: {"series": [], "errors": []}).get(
        "/v1/fusion/macro/stat", params={"sync": True}
    ).json()
    assert body["status"] == "empty"
    assert body["stale"] is True
    assert body["series"] == []


def test_fetcher_exception_is_absorbed(macro_engine, monkeypatch):
    monkeypatch.setattr(nbs_api, "live_enabled", lambda: True)

    def _boom():
        raise RuntimeError("dns")

    body = _client(macro_engine, fetcher=_boom).get(
        "/v1/fusion/macro/stat", params={"sync": True}
    ).json()
    assert body["status"] == "empty"
    assert body["stale"] is True
