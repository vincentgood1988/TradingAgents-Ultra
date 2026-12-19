"""生产模式密钥校验：缺少或显式设成默认值都拒绝启动；开发与测试模式只告警不阻断。

验证码回显与主密钥门禁用同一条生产判定：``ENV`` 与 ``APP_ENV`` 任一为
prod/production 即按生产处理。
"""

from __future__ import annotations

import asyncio
import socket

import pytest

import api.main as api_main
from api.services import auth_service

STARTUP_FAKE_STORE_CALLS: list = []


class _FakeJobStore:
    def clear(self) -> None:
        STARTUP_FAKE_STORE_CALLS.append("clear")


class _FakeExecutor:
    def shutdown(self, wait: bool = True) -> None:
        STARTUP_FAKE_STORE_CALLS.append("shutdown")


@pytest.fixture
def fast_startup(monkeypatch):
    """把启动期的重活（建库、交易日历、股票名映射、线程池）换成空实现，只留密钥校验分支。"""
    monkeypatch.setattr(api_main, "init_db", lambda: None)
    monkeypatch.setattr(api_main, "get_job_store", lambda: _FakeJobStore())
    monkeypatch.setattr(api_main, "_load_cn_stock_map", lambda: {})
    monkeypatch.setattr(api_main, "_executor", _FakeExecutor())
    monkeypatch.setattr(
        "tradingagents.dataflows.trade_calendar._load_cn_trade_dates", lambda: None
    )
    original_timeout = socket.getdefaulttimeout()
    try:
        yield
    finally:
        socket.setdefaulttimeout(original_timeout)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """每条用例从「无 ENV / 无 APP_ENV / 无密钥」起跑，避免开发机环境影响判定。"""
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("TA_APP_SECRET_KEY", raising=False)


def _run_startup() -> str:
    """真实走一遍 FastAPI lifespan 的启动与关闭，返回启动完成的标记。"""

    async def _inner() -> str:
        async with api_main.lifespan(api_main.app):
            return "started"

    return asyncio.run(_inner())


def test_prod_without_secret_refuses_to_start(fast_startup, monkeypatch):
    monkeypatch.setenv("ENV", "prod")

    with pytest.raises(RuntimeError) as excinfo:
        _run_startup()

    message = str(excinfo.value)
    assert "TA_APP_SECRET_KEY" in message
    assert "ENV=prod" in message
    assert "openssl rand -base64 32" in message
    assert auth_service._DEFAULT_SECRET not in message


def test_prod_with_default_secret_refuses_to_start(fast_startup, monkeypatch):
    monkeypatch.setenv("ENV", "prod")
    monkeypatch.setenv("TA_APP_SECRET_KEY", auth_service._DEFAULT_SECRET)

    with pytest.raises(RuntimeError) as excinfo:
        _run_startup()

    message = str(excinfo.value)
    assert "TA_APP_SECRET_KEY" in message
    assert "default" in message.lower()
    assert auth_service._DEFAULT_SECRET not in message


def test_app_env_production_without_env_refuses_to_start(fast_startup, monkeypatch):
    """只看 ENV 是偏差来源：APP_ENV=production 同样必须拦住。"""
    monkeypatch.setenv("APP_ENV", "production")

    with pytest.raises(RuntimeError) as excinfo:
        _run_startup()

    assert "TA_APP_SECRET_KEY" in str(excinfo.value)


def test_prod_with_secret_starts(fast_startup, monkeypatch):
    monkeypatch.setenv("ENV", "prod")
    monkeypatch.setenv("TA_APP_SECRET_KEY", "unit-test-random-value")

    assert _run_startup() == "started"


@pytest.mark.parametrize("env_value", [None, "dev"])
def test_non_prod_without_secret_still_starts(fast_startup, monkeypatch, caplog, env_value):
    if env_value is not None:
        monkeypatch.setenv("ENV", env_value)

    with caplog.at_level("INFO", logger=api_main.logger.name):
        assert _run_startup() == "started"

    assert any("WARNING: TA_APP_SECRET_KEY is not set!" in rec.message for rec in caplog.records)


def test_scheduler_uses_the_same_production_secret_gate(monkeypatch):
    """调度器进程启动时执行同一道检查：默认密钥 + 生产语义即拒绝。"""
    from scheduler import main as scheduler_main

    monkeypatch.setenv("ENV", "prod")
    monkeypatch.setenv("TA_APP_SECRET_KEY", auth_service._DEFAULT_SECRET)

    with pytest.raises(RuntimeError) as excinfo:
        scheduler_main._require_production_secret()

    assert "TA_APP_SECRET_KEY" in str(excinfo.value)


def test_scheduler_starts_with_default_secret_outside_production(monkeypatch):
    from scheduler import main as scheduler_main

    scheduler_main._require_production_secret()
