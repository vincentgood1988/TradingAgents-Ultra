"""W1 数据源韧性验收：新增 provider 注册、默认不发请求、降级链、重试与请求补丁。

除末尾 baostock 真实日线冒烟外，其余用例全部打桩，不发真实网络请求。
"""

from __future__ import annotations

import sys
import types

import requests
import pytest
from requests.adapters import HTTPAdapter

from tradingagents.dataflows.providers.base import BaseMarketDataProvider
from tradingagents.dataflows.providers.registry import (
    DataProviderRegistry,
    build_default_registry,
    read_credential,
    set_credential_reader,
)
from tradingagents.dataflows.providers.tdx_provider import (
    TdxProvider,
    patch_requests,
    retry_on_failure,
)
from tradingagents.dataflows.providers.tushare_provider import TushareProvider
from tradingagents.dataflows.providers.wencai_provider import WencaiProvider

NEW_PROVIDERS = ("tdx", "tushare", "wencai")


@pytest.fixture(autouse=True)
def _clear_fusion_env(monkeypatch):
    """默认场景：三个新 provider 的配置项全部为空（未启用）。

    凭据只认注入值，环境变量不再起作用；同时清空注入，避免别的用例残留。
    """
    set_credential_reader(None)
    for key in (
        "FUSION_TDX_ENDPOINT",
        "FUSION_TUSHARE_TOKEN",
        "FUSION_WENCAI_COOKIE",
    ):
        monkeypatch.delenv(key, raising=False)
    yield
    set_credential_reader(None)


def _inject_credentials(**values):
    """把配置中心的值注入 provider 凭据读取点。"""
    set_credential_reader(lambda name: values.get(name, ""))


def _forbid_network(monkeypatch):
    """任何真实 HTTP 请求都直接判失败。"""

    def _blocked(*args, **kwargs):
        raise AssertionError("未显式配置时不允许发出网络请求")

    monkeypatch.setattr(requests.Session, "request", _blocked)
    monkeypatch.setattr(requests, "get", _blocked)
    monkeypatch.setattr(requests, "post", _blocked)


def _stub_provider(name: str, payload: str) -> BaseMarketDataProvider:
    class _Stub(BaseMarketDataProvider):
        @property
        def name(self) -> str:
            return _stub_name

        def get_stock_data(self, symbol, start_date, end_date):
            return _stub_payload

        def get_indicators(self, symbol, indicator, curr_date, look_back_days):
            raise NotImplementedError

        def get_fundamentals(self, ticker, curr_date=None):
            raise NotImplementedError

        def get_balance_sheet(self, ticker, freq="quarterly", curr_date=None):
            raise NotImplementedError

        def get_cashflow(self, ticker, freq="quarterly", curr_date=None):
            raise NotImplementedError

        def get_income_statement(self, ticker, freq="quarterly", curr_date=None):
            raise NotImplementedError

        def get_news(self, ticker, start_date, end_date):
            raise NotImplementedError

        def get_global_news(self, curr_date, look_back_days=7, limit=50):
            raise NotImplementedError

        def get_insider_transactions(self, symbol, curr_date=None):
            raise NotImplementedError

    _stub_name = name
    _stub_payload = payload
    return _Stub()


# ---------------------------------------------------------------------------
# 一、注册机制：走底座 DataProviderRegistry，不自建第二套
# ---------------------------------------------------------------------------

def test_new_providers_registered_in_base_registry():
    _inject_credentials(FUSION_TDX_ENDPOINT="http://127.0.0.1:8181")
    registry = build_default_registry()
    names = registry.list_names()
    for name in NEW_PROVIDERS:
        assert name in names, name
    for name in NEW_PROVIDERS:
        provider = registry.get(name)
        assert isinstance(provider, BaseMarketDataProvider)
        assert type(provider).__module__.startswith("tradingagents.dataflows.providers")


def test_provider_priority_follows_design_chain_order():
    assert TdxProvider().priority == 10
    assert TushareProvider().priority == 20
    assert WencaiProvider().priority == 30


def test_vendor_chain_includes_fusion_providers_without_dropping_base():
    """新链不变量：融合源置首并接入对应类目，底座既有源一个都不许被挤掉。"""
    from tradingagents.default_config import DEFAULT_CONFIG

    def _chain(category: str) -> list[str]:
        raw = DEFAULT_CONFIG["data_vendors"][category]
        return [name.strip() for name in raw.split(",") if name.strip()]

    core = _chain("core_stock_apis")
    realtime = _chain("realtime_data")
    screening = _chain("stock_screening")

    assert core[0] == "tdx"
    assert realtime[0] == "tdx"
    assert "tushare" in core
    assert "wencai" in screening
    for base_source in ("cn_akshare", "cn_baostock", "yfinance"):
        assert base_source in core, base_source


def test_baostock_is_second_in_market_vendor_chains():
    """L1：baostock 提到行情类链第二顺位；investoday 已从所有链摘除。"""
    from tradingagents.default_config import DEFAULT_CONFIG

    def _chain(category: str) -> list[str]:
        raw = DEFAULT_CONFIG["data_vendors"][category]
        return [name.strip() for name in raw.split(",") if name.strip()]

    assert _chain("core_stock_apis") == [
        "tdx",
        "cn_baostock",
        "cn_akshare",
        "tushare",
        "yfinance",
    ]
    assert _chain("technical_indicators") == [
        "tdx",
        "cn_baostock",
        "cn_akshare",
        "tushare",
        "yfinance",
    ]
    assert _chain("fundamental_data") == [
        "cn_akshare",
        "cn_baostock",
        "tushare",
        "yfinance",
    ]
    assert _chain("news_data") == [
        "cn_akshare",
        "cn_baostock",
        "yfinance",
    ]
    assert _chain("realtime_data") == ["tdx", "cn_akshare"]
    assert "cn_baostock" not in _chain("realtime_data")


def test_tdx_failure_tries_cn_baostock_next(monkeypatch):
    """L3：tdx 抛错后，实际尝试序列的第二个必须是 cn_baostock，不能先撞 cn_akshare。"""
    from tradingagents.default_config import DEFAULT_CONFIG
    from tradingagents.dataflows import interface

    _inject_credentials(FUSION_TDX_ENDPOINT="http://127.0.0.1:8181")
    registry = build_default_registry()
    attempts: list[str] = []

    for name in registry.list_names():
        provider = registry.get(name)

        def _fake(*args, _name=name, **kwargs):
            attempts.append(_name)
            if _name == "cn_baostock":
                return "# baostock-daily-bars"
            raise RuntimeError(f"{_name} is down")

        monkeypatch.setattr(provider, "get_stock_data", _fake, raising=False)

    monkeypatch.setattr(interface, "_registry", registry)
    monkeypatch.setattr(
        interface,
        "get_vendor",
        lambda category, method=None: DEFAULT_CONFIG["data_vendors"][category],
    )

    result = interface.route_to_vendor(
        "get_stock_data", "600519", "2026-11-10", "2026-11-21"
    )

    assert result == "# baostock-daily-bars"
    assert attempts == ["tdx", "cn_baostock"]


@pytest.mark.allow_network
def test_smoke_real_baostock_daily_bars():
    """真实冒烟：拉 600519 最近日线；有网必须绿，无网直接红（不 skip、不 mock）。"""
    from datetime import date, timedelta

    from tradingagents.dataflows.providers.cn_baostock_provider import CnBaoStockProvider

    end = date.today()
    start = end - timedelta(days=20)
    text = CnBaoStockProvider().get_stock_data(
        "600519", start.isoformat(), end.isoformat()
    )

    rows = [
        line
        for line in text.splitlines()
        if len(line) >= 10 and line[:4].isdigit() and line.count(",") >= 5
    ]
    assert rows, f"baostock 未返回日线记录（无网或服务不可达）：\n{text[:500]}"
    close = float(rows[-1].split(",")[4])
    assert close > 0


# ---------------------------------------------------------------------------
# 二、默认关闭：未配置时快速失败且零网络
# ---------------------------------------------------------------------------

def test_new_providers_are_disabled_by_default():
    assert TdxProvider().configured is False
    assert TushareProvider().configured is False
    assert WencaiProvider().configured is False


def test_health_check_is_false_without_configuration(monkeypatch):
    _forbid_network(monkeypatch)
    assert TdxProvider().health_check() is False
    assert TushareProvider().health_check() is False
    assert WencaiProvider().health_check() is False


def test_credentials_ignore_environment_variables(monkeypatch):
    """凭据只认注入值：环境变量里有同名值也不算配置。"""
    monkeypatch.setenv("FUSION_WENCAI_COOKIE", "env-cookie")
    monkeypatch.setenv("FUSION_TUSHARE_TOKEN", "env-token")
    monkeypatch.setenv("FUSION_TDX_ENDPOINT", "http://127.0.0.1:8181")
    assert WencaiProvider().cookie == ""
    assert TushareProvider().token == ""
    assert TdxProvider().endpoint == ""


def test_injected_credentials_reach_providers():
    _inject_credentials(
        FUSION_WENCAI_COOKIE="db-cookie",
        FUSION_TUSHARE_TOKEN="db-token",
        FUSION_TDX_ENDPOINT="http://127.0.0.1:8181/",
    )
    assert WencaiProvider().cookie == "db-cookie"
    assert TushareProvider().token == "db-token"
    assert TdxProvider().endpoint == "http://127.0.0.1:8181"


def test_injected_wencai_cookie_length_and_health(monkeypatch):
    """注入即生效：cookie 长度与注入值一致，SDK 可用时 health_check 为 True。"""
    cookie = "c" * 24
    _inject_credentials(FUSION_WENCAI_COOKIE=cookie)
    provider = WencaiProvider()
    assert len(provider.cookie) == len(cookie)
    monkeypatch.setitem(sys.modules, "pywencai", types.ModuleType("pywencai"))
    assert provider.health_check() is True


def test_read_credential_empty_injection_returns_default():
    set_credential_reader(lambda name: "")
    assert read_credential("FUSION_WENCAI_COOKIE", "fallback") == "fallback"


def test_unconfigured_providers_raise_not_implemented_without_network(monkeypatch):
    _forbid_network(monkeypatch)
    cases = (
        (TdxProvider(), "get_stock_data", ("600519", "2026-01-01", "2026-01-05")),
        (TdxProvider(), "get_realtime_quotes", (["600519"],)),
        (TushareProvider(), "get_stock_data", ("600519", "2026-01-01", "2026-01-05")),
        (TushareProvider(), "get_fundamentals", ("600519",)),
        (WencaiProvider(), "get_stock_data", ("600519", "2026-01-01", "2026-01-05")),
        (WencaiProvider(), "query", ("低市盈率 新能源",)),
    )
    for provider, method, args in cases:
        with pytest.raises(NotImplementedError):
            getattr(provider, method)(*args)


# ---------------------------------------------------------------------------
# 三、降级链：链首不可用时自动落到下一个源
# ---------------------------------------------------------------------------

def test_route_to_vendor_degrades_from_unconfigured_tdx(monkeypatch):
    from tradingagents.dataflows import interface

    registry = DataProviderRegistry()
    registry.register(TdxProvider())
    registry.register(_stub_provider("stub_source", "# stub-source-data"))
    monkeypatch.setattr(interface, "_registry", registry)
    monkeypatch.setattr(interface, "get_vendor", lambda category, method=None: "tdx,stub_source")

    result = interface.route_to_vendor("get_stock_data", "600519", "2026-01-01", "2026-01-05")
    assert result == "# stub-source-data"


def test_route_to_vendor_reports_unavailable_when_whole_chain_fails(monkeypatch):
    from tradingagents.dataflows import interface

    registry = DataProviderRegistry()
    registry.register(TdxProvider())
    monkeypatch.setattr(interface, "_registry", registry)
    monkeypatch.setattr(interface, "get_vendor", lambda category, method=None: "tdx")

    with pytest.raises(RuntimeError):
        interface.route_to_vendor("get_stock_data", "600519", "2026-01-01", "2026-01-05")


# ---------------------------------------------------------------------------
# 四、TDX 报价口径（打桩，不发真实请求）
# ---------------------------------------------------------------------------

class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_tdx_quote_converts_milli_yuan_and_lots(monkeypatch):
    provider = TdxProvider(endpoint="http://127.0.0.1:8181")
    payload = {
        "code": 0,
        "message": "",
        "data": [
            {
                "K": {"Close": 12340, "Last": 12000, "Open": 12100, "High": 12400, "Low": 11950},
                "TotalHand": 1500,
                "Amount": 1851000000,
            }
        ],
    }
    monkeypatch.setattr(provider._session, "get", lambda *a, **kw: _FakeResponse(payload))

    quotes = provider.get_realtime_quotes(["600519.SH"])
    quote = __import__("json").loads(quotes)["600519.SH"]
    assert quote["price"] == 12.34
    assert quote["previous_close"] == 12.0
    assert quote["change_pct"] == pytest.approx(2.8333, abs=1e-3)
    assert quote["volume"] == 150000.0
    assert quote["amount"] == 1851000.0


def test_tdx_quote_raises_when_service_reports_failure(monkeypatch):
    provider = TdxProvider(endpoint="http://127.0.0.1:8181", max_retries=1)
    monkeypatch.setattr(
        provider._session, "get", lambda *a, **kw: _FakeResponse({"code": 1, "data": [], "message": "bad"})
    )
    with pytest.raises(RuntimeError):
        provider.get_realtime_quotes(["600519"])


# ---------------------------------------------------------------------------
# 五、W1 迁入的稳定性 helper
# ---------------------------------------------------------------------------

def test_retry_on_failure_succeeds_after_transient_errors():
    calls = {"n": 0}

    @retry_on_failure(max_retries=3, base_delay=0.0, backoff=1.0)
    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise TimeoutError("transient")
        return "ok"

    assert flaky() == "ok"
    assert calls["n"] == 3


def test_retry_on_failure_raises_after_budget_exhausted():
    calls = {"n": 0}

    @retry_on_failure(max_retries=2, base_delay=0.0, backoff=1.0)
    def always_fail():
        calls["n"] += 1
        raise ValueError("boom")

    with pytest.raises(ValueError):
        always_fail()
    assert calls["n"] == 2


def test_patch_requests_is_idempotent():
    session = requests.Session()
    patched = patch_requests(session)
    first = session.request
    patch_requests(session)
    assert session is patched
    assert session.request is first
    assert session._fusion_patched is True


def test_patch_requests_injects_headers_and_default_timeout(monkeypatch):
    session = patch_requests(requests.Session(), timeout=12.0)
    captured = {}

    def fake_send(self, request, **kwargs):
        captured["headers"] = request.headers
        captured["timeout"] = kwargs.get("timeout")
        response = requests.Response()
        response.status_code = 200
        response._content = b"{}"
        response.request = request
        return response

    monkeypatch.setattr(HTTPAdapter, "send", fake_send)
    session.get("http://127.0.0.1:9/probe")
    assert "User-Agent" in captured["headers"]
    assert captured["timeout"] == 12.0
