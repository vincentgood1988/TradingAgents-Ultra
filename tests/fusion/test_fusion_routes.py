"""融合端点契约验收：路径、方法、鉴权与模块开关。"""

from __future__ import annotations

import pytest

from api.fusion import batch as batch_module
from api.fusion import stock_picker as picker_module
from api.fusion.deps import ensure_module_effective
from conftest import assert_module_switch_gates


def _routes(module):
    return [
        (sorted(route.methods), route.path)
        for route in module.router.routes
        if getattr(route, "methods", None)
    ]


def test_picker_router_exposes_exactly_three_endpoints():
    routes = _routes(picker_module)
    assert len(routes) == 3
    assert routes == [
        (["GET"], "/picker/strategies"),
        (["POST"], "/picker/run"),
        (["GET"], "/picker/pool"),
    ]


def test_batch_router_exposes_analyze_and_status_endpoints():
    routes = _routes(batch_module)
    assert routes == [
        (["POST"], "/batch/analyze"),
        (["GET"], "/batch/{batch_job_id}"),
    ]


def test_openapi_paths_are_namespaced_under_fusion_prefix():
    from api.main import app

    schema = app.openapi()
    for path in (
        "/v1/fusion/picker/strategies",
        "/v1/fusion/picker/run",
        "/v1/fusion/picker/pool",
        "/v1/fusion/batch/analyze",
        "/v1/fusion/batch/{batch_job_id}",
    ):
        assert path in schema["paths"]


def test_run_endpoints_require_login():
    from fastapi.testclient import TestClient

    from api.main import app

    client = TestClient(app)
    assert client.post("/v1/fusion/picker/run", json={"strategy_id": "main_force"}).status_code == 401
    assert client.post("/v1/fusion/batch/analyze", json={"symbols": ["600519"]}).status_code == 401


def test_strategy_listing_requires_login_and_reads_local_catalog():
    from conftest import authed_fusion_client

    from fastapi.testclient import TestClient

    from api.main import app

    assert TestClient(app).get("/v1/fusion/picker/strategies").status_code == 401
    client = authed_fusion_client()
    response = client.get("/v1/fusion/picker/strategies")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 5
    assert {item["strategy_id"] for item in body["strategies"]} == {
        "main_force",
        "low_price_bull",
        "small_cap",
        "value_low_pe",
        "profit_growth",
    }


def test_module_switch_blocks_disabled_modules():
    # 三段断言（未配置放行 / 显式写 false 后 403 / 写回 true 再放行）收在 conftest 的公共 helper 里。
    assert_module_switch_gates(ensure_module_effective, "picker", "FUSION_ENABLE_PICKER")


def test_picker_run_is_403_when_the_user_turned_the_module_off():
    """用户层关闭 → 接口 403（不是只在前端藏入口）：放行门读到的是合并生效值。"""
    from api.fusion.prefs import write_user_pref

    from conftest import authed_fusion_client

    write_user_pref("u-fusion-read", "FUSION_ENABLE_PICKER", False)
    response = authed_fusion_client().post(
        "/v1/fusion/picker/run", json={"strategy_id": "main_force"}
    )
    assert response.status_code == 403
    # 原样上屏的拒绝口径：只有这一句，不夹带配置键名（用户拿它没有可操作空间）
    assert response.json()["detail"] == "你已在本账号关闭该功能"


def test_batch_request_limits_are_validated():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        batch_module.BatchAnalyzeRequest(max_concurrent=0)
    with pytest.raises(ValidationError):
        batch_module.BatchAnalyzeRequest(mode="serial")
