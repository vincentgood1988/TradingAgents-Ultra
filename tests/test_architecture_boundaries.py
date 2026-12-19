"""T0 架构边界守卫 + 融合适配层骨架自检。

本文件是任务书 §1.1 明确允许新增的测试文件（既有 26 个 ``test_*.py`` 零改动）。
前半部分守住底座不可变边界（端点/表数量、单向依赖、只读区），
后半部分验证融合骨架的对外契约（配置默认关闭、统一错误码、重试、限流、兜底路由、健康检查）。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]

BASE_MIN_ENDPOINTS = 54
BASE_MIN_TABLES = 11
FUSION_REQUIRED_FILES = (
    "fusion/__init__.py",
    "fusion/adapters/__init__.py",
    "fusion/adapters/base.py",
    "fusion/adapters/registry.py",
    "fusion/adapters/errors.py",
    "fusion/config/__init__.py",
    "fusion/config/loader.py",
    "api/fusion/__init__.py",
    "api/fusion/router.py",
)
BASE_PY_DIRS = ("api", "tradingagents", "scheduler")
FUSION_MODULES = {
    "picker",
    "longhubang",
    "sector",
    "macro",
    "newsflow",
    "monitor",
    "trading",
    "batch",
}


def _make_adapter(name, responses=None, module="picker", enabled=True, config=None):
    """构造一个可控的测试适配器；enabled=False 时由显式关闭的配置驱动开关判定。"""
    from fusion.adapters import FusionAdapter
    from fusion.config import FusionConfig

    config = config if config is not None else FusionConfig()

    class _Adapter(FusionAdapter):
        def __init__(self):
            super().__init__(config, backoff_base=0.0)
            self.calls = 0

        def _fetch(self, *args, **kwargs):
            self.calls += 1
            outcome = self._responses.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

    _Adapter.name = name
    _Adapter.module = module

    adapter = _Adapter()
    adapter._responses = list(responses if responses is not None else ["ok"])
    if enabled:
        adapter.enabled = lambda: True
    return adapter


# ---------------------------------------------------------------------------
# 一、底座不可变边界（对应架构判据 A1–A5）
# ---------------------------------------------------------------------------

def test_fusion_skeleton_files_exist():
    for rel in FUSION_REQUIRED_FILES:
        assert (PROJECT_ROOT / rel).is_file(), rel
    assert (PROJECT_ROOT / "fusion/config").is_dir()
    assert not (PROJECT_ROOT / "fusion/config.py").exists()


def test_base_endpoints_not_reduced():
    source = (PROJECT_ROOT / "api/main.py").read_text(encoding="utf-8")
    assert len(re.findall(r"^@app\.", source, flags=re.M)) >= BASE_MIN_ENDPOINTS


def test_base_tables_not_reduced():
    source = (PROJECT_ROOT / "api/database.py").read_text(encoding="utf-8")
    assert source.count("__tablename__") >= BASE_MIN_TABLES


def test_base_does_not_import_fusion():
    hits = []
    for sub in BASE_PY_DIRS:
        for path in (PROJECT_ROOT / sub).rglob("*.py"):
            rel = path.relative_to(PROJECT_ROOT).as_posix()
            if rel.startswith("api/fusion/"):
                continue
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if re.search(r"(from|import)\s+fusion\b", line):
                    hits.append(f"{rel}:{lineno}: {line.strip()}")
    assert hits == []


def test_fusion_tables_use_prefix():
    offenders = []
    for path in (PROJECT_ROOT / "fusion").rglob("*.py"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if "CREATE TABLE" not in line.upper():
                continue
            table = line.upper().split("CREATE TABLE", 1)[1].replace("IF NOT EXISTS", "").strip()
            if not table.startswith("FUSION_"):
                offenders.append(f"{path.name}: {line.strip()}")
    assert offenders == []


def test_adapter_base_does_not_import_agents():
    source = (PROJECT_ROOT / "fusion/adapters/base.py").read_text(encoding="utf-8")
    assert "tradingagents.agents" not in source


def test_fusion_router_registered_before_spa_catchall():
    source = (PROJECT_ROOT / "api/main.py").read_text(encoding="utf-8")
    assert source.count("api.fusion.router") == 1
    assert source.count("include_router") == 1
    assert source.index("api.fusion.router") < source.index('@app.get("/{full_path:path}")')


# ---------------------------------------------------------------------------
# 二、配置层：默认关闭 + 凭据打码
# ---------------------------------------------------------------------------

#: 出厂关闭的高危项（§13.2）：自动执行。
#: 实盘交易通道按 Boss 2026-11-22 裁定改为出厂开启（与其余功能开关一致，开关默认全开）。
HIGH_RISK_DEFAULTS = ("FUSION_AUTO_EXECUTE",)


def test_config_defaults_keep_the_high_risk_switch_off():
    from fusion.config import DEFAULT_ENV, FusionConfig

    config = FusionConfig()
    states = config.module_states()
    assert set(states) == FUSION_MODULES
    # 8 个功能开关默认开启；自动执行是高危项，出厂关闭
    assert all(enabled is True for module, enabled in states.items())
    for key, value in DEFAULT_ENV.items():
        if key.startswith("FUSION_ENABLE_") or key == "FUSION_AUTO_EXECUTE":
            assert value == ("false" if key in HIGH_RISK_DEFAULTS else "true"), key
    # 实采类开关不在双层模型里，默认开启（后台可见可改；关闭时不发任何请求）
    for live_key in ("FUSION_NEWS_LIVE", "FUSION_SECTOR_LIVE", "FUSION_MARKET_LIVE"):
        assert config.get_bool(live_key) is True, live_key
    # 运行模式默认仍是模拟盘：开关开不等于自动下真单
    assert config.get_str("FUSION_TRADE_MODE") == "sim"


def test_config_reads_env_override():
    from fusion.config import FusionConfig

    config = FusionConfig({"FUSION_ENABLE_PICKER": "true", "FUSION_MONITOR_INTERVAL_SEC": "15"})
    assert config.enabled("picker") is True
    # 实盘交易默认开启（开关默认全开）：未配置即为开，覆盖层可显式关闭
    assert config.enabled("trading") is True
    assert FusionConfig({"FUSION_ENABLE_TRADING": "false"}).enabled("trading") is False
    assert config.get_int("FUSION_MONITOR_INTERVAL_SEC") == 15
    assert config.get_str("FUSION_TDX_ENDPOINT", "未配置") == "未配置"


def test_config_masks_credentials():
    from fusion.config import FusionConfig

    secret = "token-value-should-not-leak"
    snapshot = FusionConfig(
        {"FUSION_TUSHARE_TOKEN": secret, "FUSION_FEISHU_WEBHOOK": secret}
    ).describe()
    assert secret not in str(snapshot)
    assert snapshot["FUSION_TUSHARE_TOKEN"]
    assert snapshot["FUSION_FEISHU_WEBHOOK"]
    assert snapshot["FUSION_ENABLE_PICKER"] == "true"


def test_get_config_is_cached_singleton():
    from fusion.config import get_config

    assert get_config() is get_config()


# ---------------------------------------------------------------------------
# 三、错误码层
# ---------------------------------------------------------------------------

def test_error_codes_have_unique_strings_and_statuses():
    from fusion.adapters import FusionErrorCode

    specs = FusionErrorCode.all_specs()
    codes = [spec.code for spec in specs]
    assert len(codes) == len(set(codes))
    assert all(code.startswith("FUSION_") for code in codes)
    assert all(400 <= spec.http_status <= 599 for spec in specs)


def test_fusion_error_payload_and_status():
    from fusion.adapters import FusionError, FusionErrorCode

    error = FusionError(FusionErrorCode.DISABLED, "picker 未启用", provider="wencai")
    assert error.http_status == 403
    assert error.retryable is False
    payload = error.to_dict()
    assert payload["error"]["code"] == "FUSION_DISABLED"
    assert payload["error"]["provider"] == "wencai"


def test_fusion_error_wrap_maps_timeout_and_value_error():
    from fusion.adapters import FusionError, FusionErrorCode

    assert FusionError.wrap(TimeoutError("slow")).code == FusionErrorCode.TIMEOUT.code
    assert FusionError.wrap(ValueError("bad")).http_status == 400


# ---------------------------------------------------------------------------
# 四、限流 / 重试 / 兜底路由
# ---------------------------------------------------------------------------

def test_rate_limiter_rejects_invalid_rate():
    from fusion.adapters import FusionError, RateLimiter

    with pytest.raises(FusionError):
        RateLimiter(0)
    limiter = RateLimiter(rate_per_sec=1000)
    assert limiter.acquire() >= 0
    with pytest.raises(FusionError):
        limiter.acquire(limiter.capacity + 1)


def test_disabled_module_blocks_fetch_without_calling_provider():
    from fusion.adapters import FusionError

    # B22：未配置即开启，所以这里必须显式把运营层开关写 false 才构成「模块关闭」。
    from fusion.config import FusionConfig

    adapter = _make_adapter(
        "wencai", enabled=False, config=FusionConfig({"FUSION_ENABLE_PICKER": "false"})
    )
    with pytest.raises(FusionError) as excinfo:
        adapter.fetch("query")
    assert excinfo.value.code == "FUSION_DISABLED"
    assert adapter.calls == 0


def test_enabled_adapter_retries_retryable_error_then_succeeds():
    adapter = _make_adapter("retry", responses=[TimeoutError("t1"), "ok-value"])
    adapter.max_retries = 1
    assert adapter.fetch() == "ok-value"
    assert adapter.calls == 2


def test_non_retryable_error_is_not_retried():
    from fusion.adapters import FusionError, FusionErrorCode

    adapter = _make_adapter("boom", responses=["unused"])
    adapter.max_retries = 3

    def _raise(*args, **kwargs):
        adapter.calls += 1
        raise FusionError(FusionErrorCode.INVALID_PARAM, "bad input")

    adapter._fetch = _raise
    with pytest.raises(FusionError) as excinfo:
        adapter.fetch()
    assert excinfo.value.code == "FUSION_INVALID_PARAM"
    assert adapter.calls == 1


def test_retry_budget_is_bounded():
    adapter = _make_adapter("always_fail", responses=[TimeoutError("t1"), TimeoutError("t2"), "never"])
    adapter.max_retries = 1
    with pytest.raises(Exception) as excinfo:
        adapter.fetch()
    assert getattr(excinfo.value, "code", "") == "FUSION_TIMEOUT"
    assert adapter.calls == 2


def test_registry_route_to_vendor_falls_back():
    from fusion.adapters import FusionAdapterRegistry

    registry = FusionAdapterRegistry()
    registry.register(_make_adapter("a_first", responses=[RuntimeError("upstream down")]))
    registry.register(_make_adapter("b_second", responses=["second-value"]))
    assert registry.route_to_vendor("a_first, b_second") == "second-value"
    assert registry.list_names() == ["a_first", "b_second"]


def test_registry_route_to_vendor_raises_unified_error():
    from fusion.adapters import FusionAdapterRegistry, FusionError

    registry = FusionAdapterRegistry()
    with pytest.raises(FusionError) as excinfo:
        registry.route_to_vendor("missing_a,missing_b")
    assert excinfo.value.code == "FUSION_PROVIDER_UNAVAILABLE"
    attempts = excinfo.value.details["attempts"]
    assert [item["provider"] for item in attempts] == ["missing_a", "missing_b"]


def test_registry_rejects_duplicate_and_non_adapter():
    from fusion.adapters import FusionAdapterRegistry, FusionError

    registry = FusionAdapterRegistry()
    registry.register(_make_adapter("dup"))
    with pytest.raises(FusionError):
        registry.register(_make_adapter("dup"))
    with pytest.raises(FusionError):
        registry.register(object())


def test_default_registry_starts_empty():
    from fusion.adapters import build_default_registry, get_default_registry

    assert build_default_registry().list_names() == []
    assert get_default_registry() is get_default_registry()


# ---------------------------------------------------------------------------
# 五、健康检查端点
# ---------------------------------------------------------------------------

def test_health_endpoint_contract():
    from api.fusion.router import router

    app = FastAPI()
    app.include_router(router)
    response = TestClient(app).get("/v1/fusion/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] in ("ok", "degraded")
    # I-3：各模块已实现的适配器已注册进 health 的 provider 采集路径，默认注册表不再为空
    assert body["registry"]["total"] > 0
    modules = body["modules"]
    assert set(modules) == FUSION_MODULES
    # 零配置下 8 个模块开关全开（实盘交易按 2026-11-22 裁定改为出厂开启）
    assert all(entry["enabled"] is True for module, entry in modules.items())
    assert modules["trading"]["providers"] == 0

    # 运营层显式关掉一个模块后，健康检查必须如实回报关闭
    from fusion.config import registry, reload_config

    registry.save_overrides({"FUSION_ENABLE_MONITOR": "false"})
    reload_config()
    try:
        again = TestClient(app).get("/v1/fusion/health").json()["modules"]
        assert again["monitor"]["enabled"] is False
        assert sum(1 for entry in again.values() if entry["enabled"]) == len(FUSION_MODULES) - 1
    finally:
        registry.clear_overrides()
        reload_config()
