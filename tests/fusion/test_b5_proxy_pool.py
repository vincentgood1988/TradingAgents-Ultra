"""B5：东财 / 问财请求接代理池，逐次随机轮换。

四类判据都在这里钉住：开关关闭不带代理、开启且有池时逐次换地址、池空直连并留日志、
拉取失败保留上一批。全部用替身挡住真实网络（会话 / 通道 / 拉取 HTTP 都是本地假对象）。
"""

from __future__ import annotations

import logging
import threading
from types import SimpleNamespace

import pytest
import requests

from fusion.adapters.eastmoney import EastmoneyChannel
from tradingagents.dataflows import proxy_pool
from tradingagents.dataflows.providers.registry import set_credential_reader
from tradingagents.dataflows.providers.tdx_provider import patch_requests

TWO_PROXIES = "10.0.0.1:8080\n10.0.0.2:8080"
JSON_PROXIES = '[{"ip": "10.0.0.3", "port": 9000}, {"host": "10.0.0.4", "port": 9001}]'


class _FetchResponse:
    def __init__(self, text):
        self.text = text
        self.status_code = 200

    def raise_for_status(self):
        return None


class _RecordingSession(requests.Session):
    """记录每次请求的 kwargs；不发网络。"""

    def __init__(self):
        super().__init__()
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(status_code=200, text="{}")


class _RecordingHttp:
    """东财通道的替身 HTTP：记录参数，不发网络。"""

    def __init__(self):
        self.calls = []
        self._lock = threading.Lock()

    def get(self, url, **kwargs):
        with self._lock:
            self.calls.append(dict(kwargs, url=url))
        return SimpleNamespace(status_code=200, text="{}")


@pytest.fixture
def proxy_config(monkeypatch):
    """注入四项配置并屏蔽后台拉取线程；返回改配置的函数。"""
    values = {
        proxy_pool.CONFIG_ENABLED: "false",
        proxy_pool.CONFIG_API_URL: "",
        proxy_pool.CONFIG_API_KEY: "",
        proxy_pool.CONFIG_FETCH_INTERVAL: "300",
    }
    proxy_pool.reset()
    set_credential_reader(lambda name: values.get(name, ""))
    monkeypatch.setattr(proxy_pool, "start_fetch_task", lambda: None)

    def configure(**changes):
        values.update(changes)
        proxy_pool.invalidate_settings()

    yield configure

    proxy_pool.reset()
    set_credential_reader(None)


def _stub_fetch(monkeypatch, text=None, error=None):
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append({"url": url, "headers": dict(headers or {})})
        if error is not None:
            raise error
        return _FetchResponse(text or "")

    monkeypatch.setattr(proxy_pool, "_http_get", fake_get)
    return calls


def _load_pool(monkeypatch, text=TWO_PROXIES):
    _stub_fetch(monkeypatch, text)
    result = proxy_pool.refresh()
    assert result["status"] == "ok"
    return result


# ── 一、开关关闭：请求不带代理 ─────────────────────────────


def test_disabled_requests_carry_no_proxy(proxy_config, monkeypatch):
    proxy_config(
        **{
            proxy_pool.CONFIG_ENABLED: "true",
            proxy_pool.CONFIG_API_URL: "https://proxy.example/api",
        }
    )
    _load_pool(monkeypatch)
    assert proxy_pool.pool_size() == 2

    proxy_config(**{proxy_pool.CONFIG_ENABLED: "false"})
    session = _RecordingSession()
    patch_requests(session, use_proxy=True, source="wencai")
    session.get("http://example.invalid/1")
    session.get("http://example.invalid/2")

    assert all("proxies" not in call for call in session.calls)


def test_disabled_eastmoney_requests_carry_no_proxy(proxy_config, monkeypatch):
    proxy_config(
        **{
            proxy_pool.CONFIG_ENABLED: "true",
            proxy_pool.CONFIG_API_URL: "https://proxy.example/api",
        }
    )
    _load_pool(monkeypatch)
    proxy_config(**{proxy_pool.CONFIG_ENABLED: "false"})

    http = _RecordingHttp()
    channel = EastmoneyChannel(http=http, interval=0, jitter=0)
    channel.get("https://example.invalid/1")
    channel.get("https://example.invalid/2")

    assert all("proxies" not in call for call in http.calls)


# ── 二、开关打开且有池：连续两次用不同地址 ─────────────────


def test_enabled_pool_rotates_each_request(proxy_config, monkeypatch):
    proxy_config(
        **{
            proxy_pool.CONFIG_ENABLED: "true",
            proxy_pool.CONFIG_API_URL: "https://proxy.example/api",
        }
    )
    _load_pool(monkeypatch)

    session = _RecordingSession()
    patch_requests(session, use_proxy=True, source="wencai")
    session.get("http://example.invalid/1")
    session.get("http://example.invalid/2")

    first = session.calls[0]["proxies"]
    second = session.calls[1]["proxies"]
    assert first["http"].startswith("http://10.0.0.")
    assert first["http"] == first["https"]
    assert first["http"] != second["http"], "连续两次请求必须换代理，不粘性"


def test_eastmoney_channel_rotates_each_request(proxy_config, monkeypatch):
    proxy_config(
        **{
            proxy_pool.CONFIG_ENABLED: "true",
            proxy_pool.CONFIG_API_URL: "https://proxy.example/api",
        }
    )
    _load_pool(monkeypatch)

    http = _RecordingHttp()
    channel = EastmoneyChannel(http=http, interval=0, jitter=0)
    channel.get("https://example.invalid/1")
    channel.get("https://example.invalid/2")

    first = http.calls[0]["proxies"]
    second = http.calls[1]["proxies"]
    assert first["http"] != second["http"], "连续两次请求必须换代理，不粘性"


# ── 三、池为空：直连并留日志 ───────────────────────────────


def test_empty_pool_goes_direct_and_logs_once(proxy_config, caplog):
    proxy_config(
        **{
            proxy_pool.CONFIG_ENABLED: "true",
            proxy_pool.CONFIG_API_URL: "https://proxy.example/api",
        }
    )
    caplog.set_level(logging.WARNING, logger="tradingagents.dataflows.proxy_pool")
    assert proxy_pool.pool_size() == 0

    session = _RecordingSession()
    patch_requests(session, use_proxy=True, source="wencai")
    session.get("http://example.invalid/1")
    session.get("http://example.invalid/2")

    assert all("proxies" not in call for call in session.calls)
    empty_logs = [record.message for record in caplog.records if "代理池为空" in record.message]
    assert len(empty_logs) == 1, "池空日志每次空档只记一条，不按请求刷屏"


# ── 四、拉取失败：保留上一批 ───────────────────────────────


def test_fetch_failure_keeps_previous_batch(proxy_config, monkeypatch):
    proxy_config(
        **{
            proxy_pool.CONFIG_ENABLED: "true",
            proxy_pool.CONFIG_API_URL: "https://proxy.example/api",
        }
    )
    _load_pool(monkeypatch)
    assert proxy_pool.pool_size() == 2

    _stub_fetch(monkeypatch, error=requests.ConnectionError("upstream down"))
    result = proxy_pool.refresh()

    assert result["status"] == "error"
    assert proxy_pool.pool_size() == 2, "拉取失败不许清空上一批"


def test_invalid_json_keeps_previous_batch(proxy_config, monkeypatch):
    proxy_config(
        **{
            proxy_pool.CONFIG_ENABLED: "true",
            proxy_pool.CONFIG_API_URL: "https://proxy.example/api",
        }
    )
    _load_pool(monkeypatch)

    _stub_fetch(monkeypatch, '{"data": []}')
    result = proxy_pool.refresh()

    assert result["status"] == "invalid"
    assert proxy_pool.pool_size() == 2


def test_parse_accepts_text_and_json_shapes():
    assert proxy_pool.parse_proxy_payload(TWO_PROXIES) == [
        "http://10.0.0.1:8080",
        "http://10.0.0.2:8080",
    ]
    assert proxy_pool.parse_proxy_payload(JSON_PROXIES) == [
        "http://10.0.0.3:9000",
        "http://10.0.0.4:9001",
    ]
    assert proxy_pool.parse_proxy_payload("not a proxy") == []


# ── 五、密码打码 ───────────────────────────────────────────


def test_proxy_password_is_masked_in_logs_and_errors(proxy_config, monkeypatch, caplog):
    raw = "http://alice:s3cret@10.0.0.9:8080"
    proxy_config(
        **{
            proxy_pool.CONFIG_ENABLED: "true",
            proxy_pool.CONFIG_API_URL: "https://proxy.example/api",
            proxy_pool.CONFIG_API_KEY: "secret-key",
        }
    )
    _load_pool(monkeypatch, raw)
    caplog.set_level(logging.WARNING, logger="tradingagents.dataflows.proxy_pool")

    session = _RecordingSession()

    def boom(method, url, **kwargs):
        raise requests.exceptions.ProxyError(f"cannot connect via {raw}")

    monkeypatch.setattr(session, "request", boom)
    patch_requests(session, use_proxy=True, source="wencai")
    with pytest.raises(proxy_pool.ProxyRequestError):
        session.get("http://example.invalid/1")

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "alice:***@" in logged
    assert "s3cret" not in logged
    assert "secret-key" not in logged


def test_eastmoney_proxy_failure_names_source_and_masked_proxy(proxy_config, monkeypatch):
    raw = "http://alice:s3cret@10.0.0.9:8080"
    proxy_config(
        **{
            proxy_pool.CONFIG_ENABLED: "true",
            proxy_pool.CONFIG_API_URL: "https://proxy.example/api",
        }
    )
    _load_pool(monkeypatch, raw)

    class _BrokenHttp:
        def get(self, url, **kwargs):
            raise requests.exceptions.ProxyError(f"cannot connect via {raw}")

    channel = EastmoneyChannel(http=_BrokenHttp(), interval=0, jitter=0)
    with pytest.raises(proxy_pool.ProxyRequestError) as caught:
        channel.get("https://example.invalid/1")

    message = str(caught.value)
    assert "eastmoney" in message
    assert "alice:***@" in message
    assert "s3cret" not in message


# ── 六、问财会话确实接上代理补丁 ───────────────────────────


def test_wencai_binds_its_patched_session_into_pywencai():
    from pywencai import wencai as pywencai_impl

    from tradingagents.dataflows.providers.wencai_provider import WencaiProvider

    provider = WencaiProvider(cookie="x" * 12)
    origin = pywencai_impl.rq
    try:
        provider._require_ready()
        assert pywencai_impl.rq is provider._session
    finally:
        pywencai_impl.rq = origin
