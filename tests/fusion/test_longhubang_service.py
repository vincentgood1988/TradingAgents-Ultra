"""龙虎榜取数编排与端点契约验收。"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from api.fusion import longhubang as lhb_api
from conftest import assert_field_spec_registered, assert_module_switch_gates
from fusion.adapters import FusionAdapter, FusionAdapterRegistry
from fusion.config import FusionConfig
from fusion.longhubang import fetch as lhb_fetch
from fusion.longhubang import score as lhb_score

DAY = "2025-06-10"
REASON = "日涨幅偏离值达7%的前5只证券"
YOUZI_SEAT = "中信证券股份有限公司上海溧阳路证券营业部"


def _config(enabled: bool = True) -> FusionConfig:
    return FusionConfig({"FUSION_ENABLE_LONGHUBANG": "true" if enabled else "false"})


class _StubAdapter(FusionAdapter):
    """可控桩：返回预置载荷、抛预置异常或记录调用次数。"""

    module = "longhubang"
    name = "stub"

    def __init__(self, name: str, payload=None) -> None:
        super().__init__(_config(), backoff_base=0.0)
        self.name = name
        self.payload = payload
        self.calls = 0

    def _fetch(self, *args, **kwargs):
        self.calls += 1
        if isinstance(self.payload, BaseException):
            raise self.payload
        return self.payload


def _payload():
    return {
        "source": "stub",
        "stocks": [
            {
                "trade_date": DAY,
                "symbol": "600519",
                "name": "贵州茅台",
                "reason": REASON,
                "pct_chg": 1.68,
                "turnover": 1.25,
                "buy_amt": 410_000_000.0,
                "sell_amt": 120_000_000.0,
                "net_amt": 290_000_000.0,
            }
        ],
        "records": [
            {
                "trade_date": DAY,
                "symbol": "600519",
                "name": "贵州茅台",
                "seat": YOUZI_SEAT,
                "buy_amt": 186_000_000.0,
                "sell_amt": 0.0,
                "net_amt": 186_000_000.0,
                "reason": REASON,
            },
            {
                "trade_date": DAY,
                "symbol": "600519",
                "name": "贵州茅台",
                "seat": "机构专用",
                "buy_amt": 120_000_000.0,
                "sell_amt": 30_000_000.0,
                "net_amt": 90_000_000.0,
                "reason": REASON,
            },
        ],
    }


def _service(*adapters, chain=None):
    """按桩名组链：源名必须取自全局链支持的那一组，执行器才调度得到。"""
    registry = FusionAdapterRegistry()
    for adapter in adapters:
        registry.register(adapter)
    names = ",".join(adapter.name for adapter in adapters)
    return lhb_fetch.LonghubangService(registry=registry, chain=chain or names)


@pytest.fixture(autouse=True)
def trading_day(monkeypatch):
    monkeypatch.setattr(lhb_fetch, "is_trade_day", lambda day: True)


def test_fetch_persists_seats_and_scores():
    service = _service(_StubAdapter("lhb_exchange", _payload()), _StubAdapter("lhb_akshare", None))
    result = service.fetch(DAY, top_n=5)
    assert result["status"] == "success"
    assert result["count"] == 1
    assert result["seat_rows"] == 2
    assert result["items"][0]["symbol"] == "600519"
    assert len(lhb_fetch.load_seats(DAY)) == 2
    assert lhb_score.load_scores(DAY)[0]["symbol"] == "600519"


def test_fetch_degrades_to_empty_when_all_sources_fail():
    service = _service(
        _StubAdapter("lhb_exchange", RuntimeError("upstream")),
        _StubAdapter("lhb_akshare", RuntimeError("x")),
    )
    result = service.fetch(DAY)
    assert result["status"] == "degraded"
    assert result["degraded"] is True
    assert result["count"] == 0
    assert result["items"] == []
    assert [item["provider"] for item in result["attempts"]] == ["lhb_exchange", "lhb_akshare"]
    # 逐级原文照旧可读：页面上屏的那一句只带第一条，结构化字段一条不丢。
    assert [item["message"] for item in result["attempts"]] == ["upstream", "x"]
    assert result["message"].startswith(
        "数据源链 lhb_exchange,lhb_akshare 全部失败：lhb_exchange：upstream"
    )


def test_disabled_module_never_calls_provider():
    adapter = _StubAdapter("lhb_exchange", _payload())
    adapter.enabled = lambda: False
    service = lhb_fetch.LonghubangService(
        registry=_registry_with(adapter), chain="lhb_exchange", engine=None
    )
    result = service.fetch(DAY)
    assert result["status"] == "degraded"
    assert adapter.calls == 0


def _registry_with(adapter):
    registry = FusionAdapterRegistry()
    registry.register(adapter)
    return registry


def test_non_trading_day_returns_closed_without_fetch(monkeypatch):
    monkeypatch.setattr(lhb_fetch, "is_trade_day", lambda day: False)
    adapter = _StubAdapter("lhb_exchange", _payload())
    result = _service(adapter).fetch("2025-06-08")
    assert result["status"] == "closed"
    assert result["items"] == []
    assert adapter.calls == 0


def _empty_payload():
    return {"source": "empty", "stocks": [], "records": []}


def test_empty_board_from_every_source_is_an_empty_day_not_a_chain_failure():
    """每一级都只是空表：记「当日无榜」，不是全链失败，运行态也不记主源故障。"""
    result = _service(
        _StubAdapter("lhb_exchange", _empty_payload()),
        _StubAdapter("lhb_akshare", _empty_payload()),
    ).fetch(DAY)

    assert result["status"] == "empty"
    assert result["degraded"] is False
    assert [item["provider"] for item in result["attempts"]] == ["lhb_exchange", "lhb_akshare"]
    assert [item["reason"] for item in result["attempts"]] == ["empty", "empty"]
    assert result["message"] == "当日无龙虎榜数据（非异动日属正常）"


def test_empty_board_from_the_main_source_degrades_to_the_next_source():
    """空榜按本级失败换源：不把「主源这一级没取到人」当成整次取数成功。"""
    result = _service(
        _StubAdapter("lhb_exchange", _empty_payload()),
        _StubAdapter("lhb_akshare", _payload()),
    ).fetch(DAY, top_n=5)

    assert result["status"] == "success"
    assert result["degraded"] is True
    assert result["source_used"] == "stub"
    assert result["count"] == 1
    assert result["attempts"] == [
        {
            "provider": "lhb_exchange",
            "role": "primary",
            "reason": "empty",
            "message": "未取到数据（空表）",
        }
    ]


def test_auto_failover_switch_off_tries_only_the_first_source(monkeypatch):
    """急停开关关掉自动降级：只跑链上第一级，备用源一次都不打（与 run_chain 同口径）。"""
    monkeypatch.setattr(lhb_fetch, "auto_failover_enabled", lambda: False)
    primary = _StubAdapter("lhb_exchange", RuntimeError("down"))
    fallback = _StubAdapter("lhb_akshare", _payload())
    result = _service(primary, fallback).fetch(DAY)

    assert result["status"] == "degraded"
    assert fallback.calls == 0
    assert [item["provider"] for item in result["attempts"]] == ["lhb_exchange"]


def test_field_spec_is_registered_for_the_unified_executor():
    """字段登记是执行器取数的前提：名字、模块、三个源与「无本地层」都要对得上。"""
    assert_field_spec_registered(
        lhb_fetch, "longhubang.daily", "longhubang", lhb_fetch.LHB_SOURCES, "lhb_exchange"
    )


def test_refetch_same_day_replaces_rows():
    service = _service(_StubAdapter("lhb_exchange", _payload()))
    service.fetch(DAY)
    service.fetch(DAY)
    assert len(lhb_fetch.load_seats(DAY)) == 2


def test_ranking_reads_local_scores_and_seat_detail():
    service = _service(_StubAdapter("lhb_exchange", _payload()))
    service.fetch(DAY)
    ranking = service.ranking(limit=10, symbol="600519")
    assert ranking["trade_date"] == DAY
    assert ranking["count"] == 1
    assert ranking["items"][0]["verdict"]
    assert ranking["summary"]["listed_stocks"] == 1
    assert ranking["seat_profile"][0]["seat"] == YOUZI_SEAT
    assert ranking["seats"][0]["alias"] == "章盟主"


def test_ranking_without_data_is_empty():
    ranking = _service(_StubAdapter("lhb_exchange", _payload())).ranking()
    assert ranking == {"trade_date": "", "count": 0, "items": [], "summary": {},
                       "seat_profile": [], "seats": []}


def test_analyze_returns_rule_based_verdicts():
    service = _service(_StubAdapter("lhb_exchange", _payload()))
    service.fetch(DAY)
    analysis = service.analyze(top_n=5)
    assert analysis["mode"] == "rule_based"
    assert analysis["count"] == 1
    item = analysis["items"][0]
    assert item["reasons"]
    assert item["youzi"] and item["youzi"][0]["alias"] == "章盟主"
    assert analysis["youzi_tracking"][0]["seat"] == YOUZI_SEAT


def test_trade_date_normalization():
    assert lhb_fetch.normalize_trade_date("20250610") == DAY
    assert lhb_fetch.normalize_trade_date("2025-06-10") == DAY
    assert lhb_fetch.normalize_trade_date("2025/06/10") == DAY
    assert lhb_fetch.normalize_trade_date("bad") == ""


def test_chain_falls_back_to_base_data_vendors(monkeypatch):
    monkeypatch.delenv("FUSION_LONGHUBANG_CHAIN", raising=False)
    assert "lhb_akshare" in lhb_fetch.load_chain()


def test_router_exposes_exactly_three_endpoints():
    routes = [
        (sorted(route.methods), route.path)
        for route in lhb_api.router.routes
        if getattr(route, "methods", None)
    ]
    assert routes == [
        (["POST"], "/longhubang/fetch"),
        (["GET"], "/longhubang/ranking"),
        (["POST"], "/longhubang/analyze"),
    ]


def test_openapi_paths_are_namespaced_under_fusion_prefix():
    from api.main import app

    schema = app.openapi()
    for path in (
        "/v1/fusion/longhubang/fetch",
        "/v1/fusion/longhubang/ranking",
        "/v1/fusion/longhubang/analyze",
    ):
        assert path in schema["paths"]


def test_write_endpoints_require_login():
    from fastapi.testclient import TestClient

    from api.main import app

    client = TestClient(app)
    assert client.post("/v1/fusion/longhubang/fetch", json={}).status_code == 401
    assert client.post("/v1/fusion/longhubang/analyze", json={}).status_code == 401


def test_ranking_endpoint_serves_empty_board_when_logged_in():
    from conftest import authed_fusion_client

    response = authed_fusion_client().get("/v1/fusion/longhubang/ranking")
    assert response.status_code == 200
    assert response.json()["items"] == []


def test_module_switch_blocks_longhubang():
    # 三段断言（未配置放行 / 显式写 false 后 403 / 写回 true 再放行）收在 conftest 的公共 helper 里。
    assert_module_switch_gates(
        lhb_api.ensure_module_effective, "longhubang", "FUSION_ENABLE_LONGHUBANG"
    )


def _fetch_client(service):
    """抓取端点的已登录客户端：服务换成桩，判定只落在开关上，不发任何外部请求。"""
    from conftest import authed_fusion_client

    return authed_fusion_client({lhb_api.get_longhubang_service: lambda: service})


def test_fetch_returns_200_when_operator_and_user_layers_are_both_on():
    """两层都开 → 200（放行门不误杀）。"""
    stub = _service(_StubAdapter("lhb_exchange", _payload()))
    response = _fetch_client(stub).post("/v1/fusion/longhubang/fetch", json={})
    assert response.status_code == 200


def test_fetch_is_403_when_the_user_turned_it_off():
    """用户层关闭 → 403，且提示语说的是「本账号关闭」，不是「运营端未开启」。"""
    from api.fusion.prefs import write_user_pref

    write_user_pref("u-fusion-read", "FUSION_ENABLE_LONGHUBANG", False)
    stub = _service(_StubAdapter("lhb_exchange", _payload()))
    response = _fetch_client(stub).post("/v1/fusion/longhubang/fetch", json={})
    assert response.status_code == 403
    assert response.json()["detail"] == "你已在本账号关闭该功能"


def test_invalid_trade_date_is_rejected():
    with pytest.raises(HTTPException) as excinfo:
        lhb_api._require_valid_date("2025-13")
    assert excinfo.value.status_code == 400
    assert lhb_api._require_valid_date("20250610") == DAY


def test_chain_levels_without_a_registered_adapter_are_reported_per_source():
    """链上有这一级但注册表里没有它：记成这一级未取到数，不掐断整条链。"""
    service = _service(
        _StubAdapter("lhb_exchange", RuntimeError("upstream")),
        chain="lhb_exchange,lhb_akshare",
    )
    result = service.fetch(DAY)

    assert result["status"] == "degraded"
    assert [item["provider"] for item in result["attempts"]] == [
        "lhb_exchange",
        "lhb_akshare",
    ]
    assert "未注册" in result["attempts"][1]["message"]
