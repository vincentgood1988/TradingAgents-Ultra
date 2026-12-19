"""未配置端点的 tdx 不进取数链：注册期一次判定，取数期零调用。

三条主线：未配置时注册表里没有 tdx（其余 7 个照旧）、配置后自动恢复注册、
未配置时连续取数既不调用 tdx 也不产生 tdx 的 WARNING。
"""

from __future__ import annotations

import json
import logging

import pytest

from fusion.monitor import tick
from tradingagents.dataflows.providers import registry as registry_module
from tradingagents.dataflows.providers.cn_akshare_provider import CnAkshareProvider
from tradingagents.dataflows.providers.cn_baostock_provider import CnBaoStockProvider
from tradingagents.dataflows.providers.registry import build_default_registry, set_credential_reader
from tradingagents.dataflows.providers.tdx_provider import TdxProvider

OTHER_PROVIDERS = (
    "cn_akshare",
    "cn_baostock",
    "yfinance",
    "alpha_vantage",
    "cn_stub",
    "tushare",
    "wencai",
)


@pytest.fixture(autouse=True)
def _clear_endpoint(monkeypatch):
    """默认场景：tdx 端点为空；凭据只认注入值，环境变量不参与。"""
    set_credential_reader(None)
    monkeypatch.delenv("FUSION_TDX_ENDPOINT", raising=False)
    yield
    set_credential_reader(None)


@pytest.fixture
def skip_log_reset(monkeypatch):
    """把跳过日志的进程内标记复位，供「只打一次」用例重复观测。"""
    monkeypatch.setattr(registry_module, "_tdx_skip_logged", False)


def _forbid_tdx(monkeypatch, method: str) -> list:
    """给 tdx 的方法装陷阱：一旦被调用就记一笔并炸。"""
    calls: list = []

    def _trap(self, *args, **kwargs):
        calls.append(args)
        raise AssertionError(f"未配置端点时 tdx.{method} 不应被调用")

    monkeypatch.setattr(TdxProvider, method, _trap)
    return calls


# ── 一、注册期：未配置不注册，其余 8 个不动 ──────────────────

def test_unconfigured_tdx_is_absent_from_default_registry():
    registry = build_default_registry()
    names = registry.list_names()

    assert "tdx" not in names
    assert registry.get("tdx") is None
    for name in OTHER_PROVIDERS:
        assert name in names, name
    assert len(names) == len(OTHER_PROVIDERS)


def test_configured_tdx_returns_to_default_registry():
    set_credential_reader(
        lambda name: {"FUSION_TDX_ENDPOINT": "http://127.0.0.1:8181"}.get(name, "")
    )

    registry = build_default_registry()
    provider = registry.get("tdx")

    assert "tdx" in registry.list_names()
    assert isinstance(provider, TdxProvider)
    assert provider.endpoint == "http://127.0.0.1:8181"
    for name in OTHER_PROVIDERS:
        assert name in registry.list_names(), name


def test_skip_is_logged_once_at_info_level(caplog, skip_log_reset):
    with caplog.at_level(logging.INFO, logger="tradingagents.dataflows.providers.registry"):
        build_default_registry()
        build_default_registry()
        build_default_registry()

    records = [item for item in caplog.records if "tdx" in item.getMessage()]
    assert len(records) == 1, [item.getMessage() for item in records]
    assert records[0].levelno == logging.INFO
    assert "跳过" in records[0].getMessage()


# ── 二、取数期：不调用，而不是不打印 ────────────────────────

def test_quote_chain_never_calls_unconfigured_tdx(monkeypatch, caplog):
    """盯盘行情链走真实注册表：tdx 不在表里 → 取不到 provider，桩一次都进不去。"""
    tdx_calls = _forbid_tdx(monkeypatch, "get_realtime_quotes")
    monkeypatch.setattr(
        CnAkshareProvider,
        "get_realtime_quotes",
        lambda self, symbols: json.dumps({}),
    )

    source = tick.ProviderQuoteSource()
    with caplog.at_level(logging.DEBUG):
        for _ in range(5):
            assert source.fetch(["510300"]) == {}

    assert tdx_calls == []
    assert "tdx" not in source._providers().list_names()
    assert [item.getMessage() for item in caplog.records if "tdx" in item.getMessage()] == []


def test_route_to_vendor_skips_unconfigured_tdx_by_registry_lookup(monkeypatch, capsys):
    """链路在查表这一步就跳过 tdx：trace 明确是 not-registered，而不是调用后 fallback。"""
    from tradingagents.dataflows import interface

    tdx_calls = _forbid_tdx(monkeypatch, "get_stock_data")

    def _baostock_without_data(self, symbol, start_date, end_date):
        raise NotImplementedError("本用例不验证 baostock 取数，只验证 tdx 在查表处被跳过")

    monkeypatch.setattr(CnBaoStockProvider, "get_stock_data", _baostock_without_data)
    monkeypatch.setattr(
        CnAkshareProvider,
        "get_stock_data",
        lambda self, symbol, start_date, end_date: "# akshare-data",
    )
    monkeypatch.setattr(interface, "_registry", build_default_registry())
    monkeypatch.setenv("TA_TRACE", "1")

    result = interface.route_to_vendor("get_stock_data", "510300", "2026-01-05", "2026-01-09")

    trace = capsys.readouterr().out
    assert result == "# akshare-data"
    assert tdx_calls == []
    assert "vendor=tdx status=skip reason=not-registered" in trace
    assert "vendor=tdx status=fallback" not in trace
