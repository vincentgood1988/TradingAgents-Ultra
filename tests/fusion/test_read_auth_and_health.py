"""读端点鉴权、健康检查的空注册表判定与回测任务端点鉴权。

三条口径：

- 融合层八个读端点与回测任务端点一律要求登录：无 token 一律 401，合法 token 放行；
- ``/v1/fusion/health`` 保持公开（部署脚本与外部监控裸调它做探活），且响应体不含凭据细节；
- 健康检查不再把「已启用但零 provider」报成健康：这类模块判降级并留下 ``reason``，
  未启用的模块不参与降级判定（没开不是故障）；
- 不取数的模块（:data:`api.fusion.router.NO_FETCH_MODULES`，当前只有 ``batch``）不生成
  健康条目：它不需要源，与「需要源但一个都没有」不是同一句话。
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import api.main as api_main
from api import database as auth_database
from api.database import Base, UserDB
from importlib import import_module

from api.fusion.router import NO_FETCH_MODULES, NO_PROVIDER
from api.fusion.router import router as fusion_router
from api.services import auth_service, backtest_service
from fusion.config import get_config, registry, reload_config

#: 健康检查所在模块：包属性 ``router`` 被 APIRouter 占用，故按模块名取真正的模块对象。
health_router = import_module("api.fusion.router")

#: 要求登录的八个读端点，以及带 token 时用的取数参数（demo 模式不读库、不发外部请求）。
READ_ENDPOINTS = [
    ("/v1/fusion/macro/cycle", {"demo": True}),
    ("/v1/fusion/macro/stat", {"demo": True}),
    ("/v1/fusion/news/hot", {"demo": True}),
    ("/v1/fusion/news/sentiment", {"demo": True}),
    ("/v1/fusion/news/alerts", {"demo": True}),
    ("/v1/fusion/longhubang/ranking", None),
    ("/v1/fusion/picker/strategies", None),
    ("/v1/fusion/picker/pool", None),
]


class _HealthyAdapter:
    """健康自检通过的最小 provider。"""

    def health(self):
        return {"enabled": True}


class _StubRegistry:
    """按模块名给出 provider 列表的注册表替身。"""

    def __init__(self, per_module=None):
        self._per_module = dict(per_module or {})

    def list_for_module(self, module):
        return list(self._per_module.get(module, []))

    def list_names(self):
        return ["stub"]


class _StubConfig:
    """只提供模块开关的配置替身，用于造既无适配器也无融合字段的假模块。"""

    def __init__(self, modules):
        self._modules = dict(modules)

    def module_states(self):
        return dict(self._modules)


def _fusion_app():
    app = FastAPI()
    app.include_router(fusion_router)
    return app


@pytest.fixture
def valid_token(mysql_scratch, monkeypatch):
    """临时库里造一个真实用户并签出 JWT；鉴权仍走真实的 RequireUser，不替换守卫。"""
    engine = mysql_scratch("auth-probe")
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine)
    now = datetime.now(timezone.utc)
    with session_factory() as db:
        user = UserDB(
            id=str(uuid4()),
            email=f"probe-{uuid4().hex[:8]}@example.com",
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        token = auth_service.create_access_token(user)

    @contextmanager
    def _session():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    # RequireUser 通过模块全局名取库连接，替换它即可把鉴权读库接到临时库上。
    monkeypatch.setattr(api_main, "get_db_ctx", _session)
    monkeypatch.setattr(auth_database, "get_db_ctx", _session, raising=False)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def seeded_backtest_job(monkeypatch):
    """用公开入口造一个回测任务并停掉后台线程，避免真跑分析。"""
    monkeypatch.setattr(backtest_service, "_run_backtest", lambda *args, **kwargs: None)
    job_id = backtest_service.submit(
        symbol="600519",
        start_date="2026-01-05",
        end_date="2026-01-09",
        selected_analysts=["market"],
        hold_days=5,
        sample_interval=7,
        config={},
    )
    try:
        yield job_id
    finally:
        backtest_service.delete_job(job_id)


@pytest.fixture(autouse=True)
def clean_market_data_env(monkeypatch):
    """数据源自检不受宿主环境变量影响，降级结论只由模块条目决定。"""
    from tradingagents.dataflows.providers.registry import set_credential_reader

    set_credential_reader(None)
    for key in ("FUSION_TDX_ENDPOINT", "FUSION_TUSHARE_TOKEN", "FUSION_WENCAI_COOKIE"):
        monkeypatch.delenv(key, raising=False)
    yield
    registry.clear_overrides()
    reload_config()


@pytest.mark.parametrize("path,params", READ_ENDPOINTS)
def test_read_endpoint_rejects_request_without_token(path, params):
    response = TestClient(_fusion_app()).get(path, params=params)
    assert response.status_code == 401
    assert response.json()["detail"] == "请先登录"


@pytest.mark.parametrize("path,params", READ_ENDPOINTS)
def test_read_endpoint_serves_request_with_valid_token(path, params, valid_token):
    response = TestClient(_fusion_app()).get(path, params=params, headers=valid_token)
    assert response.status_code == 200
    assert isinstance(response.json(), dict)


def test_eight_read_endpoints_are_covered():
    """矩阵固定为八个端点，路径不重复，避免参数化漏项时静默通过。"""
    paths = [path for path, _ in READ_ENDPOINTS]
    assert len(paths) == 8 == len(set(paths))


def test_health_endpoint_stays_public_and_carries_no_credentials():
    """探活口不许上锁：部署脚本与外部监控裸调它，响应体也不得回显凭据。"""
    response = TestClient(_fusion_app()).get("/v1/fusion/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] in ("ok", "degraded")
    rendered = json.dumps(body, ensure_ascii=False).lower()
    for word in ("secret", "access_token", "password", "webhook", "bearer "):
        assert word not in rendered


def test_enabled_module_without_providers_is_degraded(monkeypatch):
    """空注册表上 all([]) 恒真，必须显式判降级并写明原因。

    走统一链的模块例外：它们不向底座注册适配器，取数能力写在融合字段声明里，
    此时 providers 取声明源并集，ok 为真；真正没有任何源的模块才报 no_provider。
    """
    monkeypatch.setattr(health_router, "get_default_registry", lambda: _StubRegistry({}))
    body = TestClient(_fusion_app()).get("/v1/fusion/health").json()
    modules = body["modules"]
    assert body["status"] == "degraded"
    assert modules
    picker = modules["picker"]
    assert picker["enabled"] is True
    assert picker["mode"] == "unified_chain"
    # 并集去重：spot 与 refine 共有 eastmoney，refine 与 five_day 共有 akshare。
    assert picker["providers"] == 7
    assert picker["fields"] == [
        "picker.spot_table",
        "picker.candidate_pool",
        "picker.refine",
        "picker.five_day",
    ]
    assert picker["ok"] is True
    assert "reason" not in picker
    for name in ("newsflow", "trading"):
        entry = modules[name]
        assert entry["enabled"] is True
        assert entry["mode"] == "registry"
        assert entry["providers"] == 0
        assert entry["ok"] is False
        assert entry["reason"] == NO_PROVIDER


def test_no_fetch_module_is_absent_from_health(monkeypatch):
    """不取数的模块不进取数健康：``batch`` 不生成条目，而不是标 ok 或换一个 reason。"""
    monkeypatch.setattr(health_router, "get_default_registry", lambda: _StubRegistry({}))
    body = TestClient(_fusion_app()).get("/v1/fusion/health").json()
    modules = body["modules"]
    assert "batch" not in modules
    assert set(modules).isdisjoint(NO_FETCH_MODULES)
    assert {"picker", "newsflow", "trading"} <= set(modules)


def test_enabled_module_with_one_provider_is_healthy(monkeypatch):
    """桩注册表给每个模块一个健康适配器：对应模块 providers>0 且 ok=true。"""
    modules = list(get_config().module_states())
    monkeypatch.setattr(
        health_router,
        "get_default_registry",
        lambda: _StubRegistry({name: [_HealthyAdapter()] for name in modules}),
    )
    body = TestClient(_fusion_app()).get("/v1/fusion/health").json()
    entry = body["modules"]["longhubang"]
    assert entry["providers"] == 1
    assert entry["ok"] is True
    assert "reason" not in entry


def test_trading_keeps_no_provider_after_batch_excluded(monkeypatch):
    """负控：剔除 ``batch`` 不能顺手抹掉别的零源模块。

    ``trading`` 有真实取数需求（``fusion/trading/order.py`` 调底座 vendor 链取市价单
    风控参考价），尚未并入统一链，必须仍出现在条目里并报 ``no_provider``；整体也仍为
    ``degraded``——本卡只处理「不取数」，不解决 trading 的遗留。
    """
    modules = list(get_config().module_states())
    monkeypatch.setattr(
        health_router,
        "get_default_registry",
        lambda: _StubRegistry(
            {name: [_HealthyAdapter()] for name in modules if name != "trading"}
        ),
    )
    body = TestClient(_fusion_app()).get("/v1/fusion/health").json()
    entry = body["modules"]["trading"]
    assert entry["providers"] == 0
    assert entry["ok"] is False
    assert entry["reason"] == NO_PROVIDER
    assert body["status"] == "degraded"


def test_module_without_adapters_or_fields_is_no_provider(monkeypatch):
    """负控：既无注册表适配器、又无融合字段的模块必须仍报 no_provider。"""
    monkeypatch.setattr(health_router, "get_config", lambda: _StubConfig({"ghost": True}))
    monkeypatch.setattr(health_router, "get_default_registry", lambda: _StubRegistry({}))
    body = TestClient(_fusion_app()).get("/v1/fusion/health").json()
    entry = body["modules"]["ghost"]
    assert entry == {
        "enabled": True,
        "providers": 0,
        "mode": "registry",
        "ok": False,
        "reason": NO_PROVIDER,
    }
    assert body["status"] == "degraded"


def test_disabled_module_without_providers_does_not_degrade(monkeypatch):
    """未启用不是故障：它既不写 ok 字段，也不把顶层状态拖成 degraded。"""
    modules = list(get_config().module_states())
    monkeypatch.setattr(
        health_router,
        "get_default_registry",
        lambda: _StubRegistry({name: [_HealthyAdapter()] for name in modules if name != "monitor"}),
    )
    registry.save_overrides({"FUSION_ENABLE_MONITOR": "false"})
    reload_config()

    body = TestClient(_fusion_app()).get("/v1/fusion/health").json()
    disabled = body["modules"]["monitor"]
    assert disabled == {"enabled": False, "providers": 0, "mode": "registry"}
    assert "ok" not in disabled
    # 唯一被关的就是 monitor：其余模块（含默认开启的实盘交易）都健康，顶层仍为 ok
    assert all(
        entry["ok"] is True
        for name, entry in body["modules"].items()
        if name != "monitor"
    )
    assert body["status"] == "ok"


def test_backtest_job_endpoints_require_login(seeded_backtest_job):
    client = TestClient(api_main.app)
    assert client.get("/v1/backtest").status_code == 401
    assert client.get(f"/v1/backtest/{seeded_backtest_job}").status_code == 401
    assert client.delete(f"/v1/backtest/{seeded_backtest_job}").status_code == 401


def test_backtest_job_endpoints_serve_with_valid_token(valid_token, seeded_backtest_job):
    client = TestClient(api_main.app)
    listing = client.get("/v1/backtest", headers=valid_token)
    assert listing.status_code == 200
    assert set(listing.json()) == {"jobs", "total"}
    job = client.get(f"/v1/backtest/{seeded_backtest_job}", headers=valid_token)
    assert job.status_code == 200
    assert job.json()["job_id"] == seeded_backtest_job
    removed = client.delete(f"/v1/backtest/{seeded_backtest_job}", headers=valid_token)
    assert removed.status_code == 200
    assert removed.json() == {"message": "已删除"}


#: 融合层唯一允许公开的端点：部署脚本与外部监控裸调它做探活。
PUBLIC_FUSION_ENDPOINTS = {"fusion_health"}

#: 连接守卫的允许形态（含通知模块本地封装的网页登录守卫；更严的运营管理员守卫同样算已加门）。
GUARD_MARKERS = ("require_user", "require_web_user", "require_admin")


def _fusion_route_functions():
    """列出 api/fusion/*.py 里被 `${router}.<method>` 装饰的模块级函数及是否带守卫。"""
    import ast
    from pathlib import Path

    rows = []
    for path in sorted(Path("api/fusion").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            decorated = any(
                isinstance(item, ast.Call)
                and isinstance(item.func, ast.Attribute)
                and item.func.attr in ("get", "post", "put", "patch", "delete")
                for item in node.decorator_list
            )
            if not decorated:
                continue
            params = ast.unparse(node.args)
            rows.append((node.name, any(marker in params for marker in GUARD_MARKERS)))
    return rows


def test_every_fusion_endpoint_requires_login_except_health():
    """融合端点必须逐个带守卫：新加端点漏挂鉴权会在这里被拦住，不必等审计。"""
    rows = _fusion_route_functions()
    # 38 条融合端点 + 批 7b 用户端 10 条（订阅/套餐/下单/邀请/钱包/流水/提现两条/实名两条）+ 批量进度查询 1 条
    # + 站内通知最近列表、邮件发送测试 2 条 + T4-3 模拟盘资金读取/保存 2 条（两条都挂 require_user）。
    # F8 / I-9 下架 ``api/fusion/config.py``（GET/PUT）与 ``api/fusion/trading_gate.py``（GET/POST）
    # 四个无前端消费者的端点后，条数由 53 降到 49；等式强度不变，仍是逐个端点的精确计数。
    assert len(rows) == 49
    unguarded = {name for name, guarded in rows if not guarded}
    assert unguarded == PUBLIC_FUSION_ENDPOINTS