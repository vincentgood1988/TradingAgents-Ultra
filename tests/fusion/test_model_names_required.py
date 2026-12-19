"""用户端模型名必填（口径 B）：默认值清空 + 发起处 400。

钉四件事：

① 代码里不再有出厂模型名：``default_config`` 与注册表声明的默认值都是空串，
   ``DEFAULT_QUICK_MODEL`` / ``DEFAULT_DEEP_MODEL`` 两个常量已删净；
② 交叉互补的规则只有一份：只填一个时另一个跟着补上，两个都空才算配置不完整；
③ 三个发起入口（手动分析、回测、定时派发）在模型名空着时停下，文案是同一句；
④ 执行层兜底：空模型名到不了 ``TradingAgentsGraph``（dry_run 不调模型，不拦）。
"""

from __future__ import annotations

import asyncio
import importlib.util
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import api.main as api_main
from admin import store
from api.job_store import InMemoryJobStore
from api.services import auth_service
from fusion.config import registry, reload_config
from scheduler import main as scheduler_main
from tradingagents import default_config

# 种子用户、一次性客户端与「底座应用 + 真令牌」都复用 test_d6_quota 里那唯一一份
# （test_quota_hourly 也是这么取的）：配额与端点两条链的夹具不各写一遍。
from test_d6_quota import analysis_app_stub
from test_d6_quota import base_user_app, quota_engine, seed_user  # noqa: F401 - 夹具复用

MODEL_NAMES_MISSING = "请先在设置里填写常规模型与推理模型"
KEY_ROW = registry.MODEL_KEY_ROW


@pytest.fixture(autouse=True)
def clean_overrides():
    """配置覆盖层是全局单例：这条文件的读数不带上一条留下的键。"""
    registry.clear_overrides()
    reload_config()
    yield
    registry.clear_overrides()
    reload_config()


@pytest.fixture(autouse=True)
def admin_config_on_the_temp_engine(isolated_news_engine):
    """运营端 ``admin_config`` 也钉在临时库上：不读开发库，也不靠「那台连不上」凑读数。"""
    store.set_engine(isolated_news_engine)
    store.ensure_schema(isolated_news_engine)
    try:
        yield isolated_news_engine
    finally:
        store.set_engine(None)


# ── 判据 1/2：默认值清空、常量删净 ─────────────────────────────


def test_declared_defaults_for_model_names_are_empty(monkeypatch):
    """文件里声明的默认值：另起一次导入，避开 ``sync_runtime_defaults`` 对模块全局的改写。"""
    monkeypatch.delenv("TA_LLM_QUICK", raising=False)
    monkeypatch.delenv("TA_LLM_DEEP", raising=False)
    spec = importlib.util.spec_from_file_location("_default_config_fresh", default_config.__file__)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert fresh.DEFAULT_CONFIG["quick_think_llm"] == ""
    assert fresh.DEFAULT_CONFIG["deep_think_llm"] == ""
    assert registry.CONFIG_ITEMS["TA_LLM_QUICK"]["default"] == ""
    assert registry.CONFIG_ITEMS["TA_LLM_DEEP"]["default"] == ""


def test_default_model_constants_are_gone():
    assert not hasattr(registry, "DEFAULT_QUICK_MODEL")
    assert not hasattr(registry, "DEFAULT_DEEP_MODEL")


def test_model_values_have_no_display_layer_fallback(monkeypatch):
    """库里与 ``.env`` 都没有模型名时，读出来就是空串，不再冒出 ``gpt-4o-mini`` / ``gpt-4o``。"""
    monkeypatch.delenv("TA_LLM_QUICK", raising=False)
    monkeypatch.delenv("TA_LLM_DEEP", raising=False)
    values = registry.model_config_values()
    assert (values["quick_think_llm"], values["deep_think_llm"]) == ("", "")


# ── 判据 3：统一校验函数（交叉互补 + 文案） ─────────────────────


def test_require_model_names_cross_fills_the_side_that_is_missing():
    only_quick = api_main.require_model_names({"quick_think_llm": "quick-only", "deep_think_llm": ""})
    assert (only_quick["quick_think_llm"], only_quick["deep_think_llm"]) == ("quick-only", "quick-only")

    only_deep = api_main.require_model_names({"quick_think_llm": None, "deep_think_llm": "deep-only"})
    assert (only_deep["quick_think_llm"], only_deep["deep_think_llm"]) == ("deep-only", "deep-only")


def test_require_model_names_rejects_two_blanks_with_the_agreed_text():
    with pytest.raises(api_main.ModelNamesMissing) as info:
        api_main.require_model_names({"quick_think_llm": "   ", "deep_think_llm": ""})
    assert info.value.status_code == 400
    assert info.value.detail == MODEL_NAMES_MISSING


# ── 判据 4：手动分析入口（/v1/analyze）────────────────────────


@pytest.fixture
def analyze_app(quota_engine, monkeypatch, mysql_scratch):
    """底座真应用 + 真令牌：只把真跑分析换成空实现，模型名走真实取值链。"""
    user_id = seed_user("u-model-names")
    with analysis_app_stub(
        monkeypatch, mysql_scratch, label="model-names-analyze", user_id=user_id
    ) as app:
        yield app


def test_analyze_without_model_names_returns_400(analyze_app):
    client, headers, _user_id = analyze_app
    response = client.post(
        "/v1/analyze",
        headers=headers,
        json={"symbol": "600519.SH", "trade_date": "2026-11-16"},
    )
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == MODEL_NAMES_MISSING


def test_analyze_with_model_names_still_creates_the_job(analyze_app):
    client, headers, user_id = analyze_app
    with api_main.get_db_ctx() as db:
        auth_service.upsert_user_llm_config(
            db, user_id, quick_think_llm="quick-model", deep_think_llm="deep-model"
        )
        db.commit()

    response = client.post(
        "/v1/analyze",
        headers=headers,
        json={"symbol": "600519.SH", "trade_date": "2026-11-16"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["job_id"]


# ── 判据 5：回测入口（/v1/backtest）──────────────────────────


@pytest.fixture
def backtest_app(quota_engine, monkeypatch, mysql_scratch, admin_config_on_the_temp_engine):
    """回测入口只要「提交成功」这条读数：真正的回测线程换成桩。

    ``strict_key=True`` 要有系统 Key 才过：这里写一份真密文进临时库，让这条读数是
    「模型名空着」那一件事，而不是被 Key 未配置先挡下。
    """
    user_id = seed_user("u-model-names-bt")
    engine = mysql_scratch("model-names-backtest")
    api_client, headers, _report_id = base_user_app(monkeypatch, engine, user_id)
    store.config_set(
        KEY_ROW,
        auth_service.encrypt_secret("sk-model-names"),
        secret=True,
        engine=admin_config_on_the_temp_engine,
    )
    submitted: list = []
    monkeypatch.setattr(api_main._bt, "submit", lambda **kwargs: submitted.append(kwargs) or "bt-job-1")
    try:
        yield api_client, headers, user_id, submitted
    finally:
        api_main.app.dependency_overrides.pop(api_main.get_db, None)


PAYLOAD = {"symbol": "600519.SH", "start_date": "2026-10-01", "end_date": "2026-10-31"}


def test_backtest_without_model_names_returns_400(backtest_app):
    client, headers, _user_id, submitted = backtest_app
    response = client.post("/v1/backtest", headers=headers, json=PAYLOAD)
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == MODEL_NAMES_MISSING
    assert submitted == []


def test_backtest_with_model_names_still_submits(backtest_app):
    client, headers, user_id, submitted = backtest_app
    with api_main.get_db_ctx() as db:
        auth_service.upsert_user_llm_config(db, user_id, quick_think_llm="quick-model")
        db.commit()

    response = client.post("/v1/backtest", headers=headers, json=PAYLOAD)
    assert response.status_code == 200, response.text
    assert response.json()["job_id"] == "bt-job-1"
    assert len(submitted) == 1
    # 只填了常规模型：交叉互补之后推理模型跟着补上，回测拿到的是两个能用的名字
    assert submitted[0]["config"]["quick_think_llm"] == "quick-model"
    assert submitted[0]["config"]["deep_think_llm"] == "quick-model"


# ── 判据 6：执行层兜底（空模型名到不了图） ─────────────────────


def test_run_job_never_reaches_the_graph_without_model_names(monkeypatch):
    """配置解析出来两个模型名都空：作业按原文记失败，图一次都不构造。"""
    monkeypatch.setattr(api_main, "_job_store_instance", InMemoryJobStore())
    monkeypatch.setattr(api_main, "get_db_ctx", lambda: nullcontext(SimpleNamespace(commit=lambda: None)))
    monkeypatch.setattr(api_main.report_service, "init_report", lambda **kwargs: None)
    monkeypatch.setattr(api_main.report_service, "update_report_partial", lambda *args, **kwargs: None)
    monkeypatch.setattr(api_main.report_service, "mark_report_failed", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        api_main,
        "_build_runtime_config",
        lambda *args, **kwargs: {"llm_provider": "openai", "api_key": "sk-user", "quick_think_llm": "", "deep_think_llm": ""},
    )
    graph_calls: list = []
    monkeypatch.setattr(api_main, "TradingAgentsGraph", lambda **kwargs: graph_calls.append(kwargs))

    request = api_main.AnalyzeRequest(symbol="600519.SH", trade_date="2026-11-07")
    asyncio.run(api_main._run_job("job-model-names-empty", request, save_report=False))

    job = api_main._get_job("job-model-names-empty")
    assert job["status"] == "failed"
    assert job["error"] == MODEL_NAMES_MISSING
    assert graph_calls == []


# ── 判据 7：定时任务派发 ──────────────────────────────────────


def test_scheduled_dispatch_stops_before_the_job_when_model_names_are_missing():
    """派发处先校验：模型名空着这一轮记为失败，``_run_job`` 一次都不调。"""
    called = {"run": False, "failed": False}

    def _refuse(**_kwargs):
        raise api_main.ModelNamesMissing(MODEL_NAMES_MISSING)

    async def _must_not_run(*_args, **_kwargs):
        called["run"] = True

    def _mark_failed(*_args, **_kwargs):
        called["failed"] = True

    task = {
        "id": "schedule-model-names",
        "user_id": "u-model-names-scheduled",
        "symbol": "600519.SH",
        "horizon": "short",
        "manual_user_context": {"objective": "模型名缺失时不发起"},
    }

    async def scenario():
        with (
            patch.object(scheduler_main, "get_db_ctx", side_effect=lambda: nullcontext(SimpleNamespace())),
            patch.object(
                scheduler_main,
                "build_scheduled_request",
                return_value=SimpleNamespace(symbol="600519.SH"),
            ),
            patch.object(scheduler_main, "require_configured_model_names", side_effect=_refuse),
            patch.object(scheduler_main, "_run_job", side_effect=_must_not_run),
            patch.object(scheduler_main.scheduled_service, "mark_run_failed", side_effect=_mark_failed),
            patch.object(scheduler_main.scheduled_service, "finish_due_run", lambda *a, **k: None),
        ):
            await scheduler_main._run_scheduled_analysis_once(
                task, "2026-11-27", "job-model-names-scheduled", mark_schedule_run=True
            )

    asyncio.run(scenario())

    assert called == {"run": False, "failed": True}
