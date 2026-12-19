"""现价表兜底通道：超时与缓存配置化、统一执行器降级与熔断集成。

熔断器本身的语义（代次、半开试探、空表阈值）在 ``tests/test_fusion_data_chain_skeleton.py``
按受控时钟单测；本文件只验收现价表真的走统一执行器、共享熔断状态跨调用保留。
"""

from __future__ import annotations

import asyncio
import logging
import sys
import types
from unittest.mock import Mock

import pytest

from fusion.adapters.errors import FusionError, FusionErrorCode
from fusion.config import loader as config_loader
from fusion.config import registry
from fusion.config import values as config_values
from fusion.config.loader import FusionConfig
from fusion.news import collector
from fusion.picker import sources


def _pin_config(monkeypatch, **values):
    """把进程级配置快照换成固定取值，避开真实环境与库里的覆盖层。"""
    config = FusionConfig({key: str(value) for key, value in values.items()})
    monkeypatch.setattr(config_loader, "_CONFIG_CACHE", config)
    return config


class _FakeClock:
    """把 sources 里的时钟换成可控时钟，避免用真实等待跨过缓存有效期。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.module = types.SimpleNamespace(
            monotonic=lambda: self.now,
            time=lambda: self.now,
            strftime=__import__("time").strftime,
            localtime=__import__("time").localtime,
        )

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _gtimg_payload(code: str, name: str, price: str) -> str:
    fields = [""] * 50
    fields[0] = "1"
    fields[1] = name
    fields[2] = code
    fields[3] = price
    return 'v_sh' + code + '="' + "~".join(fields) + '"'


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self.content = body
        self.status_code = 200

    def raise_for_status(self) -> None:
        return None


class _RecordingRequests:
    """顶替 requests：记下每次请求的参数，返回一份可解析的腾讯报价串。"""

    def __init__(self, body: bytes) -> None:
        self.body = body
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(dict(kwargs, url=url))
        return _FakeResponse(self.body)


def _install_tencent_stubs(monkeypatch, payload: str) -> _RecordingRequests:
    import pandas as pd

    recorder = _RecordingRequests(payload.encode("gbk"))
    listing = pd.DataFrame({"code": ["600000"]})
    monkeypatch.setitem(sys.modules, "requests", types.SimpleNamespace(get=recorder.get))
    monkeypatch.setitem(
        sys.modules,
        "akshare",
        types.SimpleNamespace(stock_info_a_code_name=lambda: listing),
    )
    return recorder


class _RecordingHttp:
    """顶替新闻通道的 http：只记参数，返回一份可解析的热榜响应。"""

    def __init__(self) -> None:
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(dict(kwargs, url=url))
        response = Mock(status_code=200)
        response.json.return_value = {"data": [{"title": "热榜条目", "url": "https://example.test/a"}]}
        return response


def _news_adapter() -> tuple:
    http = _RecordingHttp()
    adapter = collector.HotListAdapter(
        {"key": "demo", "channel": "http", "endpoint": "https://example.test/hot"},
        http=http,
    )
    return adapter, http


@pytest.fixture(autouse=True)
def _fresh_spot_field():
    """注册表可能被其它用例清空；熔断状态是进程级的，用例之间必须先归零。"""
    sources.register_spot_field()
    sources._spot_breaker().reset()
    yield
    sources._spot_breaker().reset()


def _install(monkeypatch, **outcomes):
    """把三个 loader 换成假实现；返回按请求顺序记录源名的列表。"""
    calls = []

    def _make(name, outcome):
        def _loader():
            calls.append(name)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        return _loader

    mapping = {
        name: _make(name, outcomes[name] if name in outcomes else RuntimeError(f"{name} 未指定"))
        for name in sources.SPOT_SOURCES
    }
    monkeypatch.setattr(sources, "_SPOT_LOADERS", mapping)
    return calls


def _tencent_rows():
    return [{"代码": "000001", "名称": "平安银行", "最新价": 11.2}]


def _sina_rows():
    return [{"代码": "600519", "名称": "贵州茅台", "最新价": 1932.0}]


# ---------------------------------------------------------------------------
# 一、取数超时配置
# ---------------------------------------------------------------------------

def test_fetch_timeout_follows_config_at_both_call_points(monkeypatch):
    """配置成 15 时，新闻通道与腾讯通道实际发出的请求都用 15，而不是各自的 10 / 20。"""
    _pin_config(monkeypatch, FUSION_FETCH_TIMEOUT_SEC="15")

    assert collector._fetch_timeout(collector.REQUEST_TIMEOUT_SEC) == 15.0
    assert sources._fetch_timeout(sources.TENCENT_TIMEOUT) == 15.0

    recorder = _install_tencent_stubs(monkeypatch, _gtimg_payload("600000", "浦发银行", "10.35"))
    frame = sources._load_tencent_spot()
    assert len(frame) == 1
    assert recorder.calls[0]["timeout"] == 15.0

    adapter, http = _news_adapter()
    adapter._fetch(1)
    assert http.calls[0]["timeout"] == 15.0


def test_fetch_timeout_falls_back_to_each_call_site_default(monkeypatch):
    """配置层读取失败时各回各的兜底值：10 与 20 依然是两个数，没有被强行统一。"""
    def _boom():
        raise RuntimeError("配置层读取失败")

    monkeypatch.setattr(config_values, "get_config", _boom)

    assert collector._fetch_timeout(collector.REQUEST_TIMEOUT_SEC) == 10.0
    assert sources._fetch_timeout(sources.TENCENT_TIMEOUT) == 20.0
    assert collector.REQUEST_TIMEOUT_SEC != sources.TENCENT_TIMEOUT

    recorder = _install_tencent_stubs(monkeypatch, _gtimg_payload("600000", "浦发银行", "10.35"))
    sources._load_tencent_spot()
    assert recorder.calls[0]["timeout"] == 20.0

    adapter, http = _news_adapter()
    adapter._fetch(1)
    assert http.calls[0]["timeout"] == 10.0


def test_fetch_timeout_ignores_non_positive_config_value(monkeypatch):
    """配成 0 这种非法取值时同样回落兜底值，不会让请求永不超时。"""
    _pin_config(monkeypatch, FUSION_FETCH_TIMEOUT_SEC="0")

    assert collector._fetch_timeout(collector.REQUEST_TIMEOUT_SEC) == 10.0
    assert sources._fetch_timeout(sources.TENCENT_TIMEOUT) == 20.0


def test_fetch_timeout_defaults_to_15_at_both_call_points(monkeypatch):
    """未配置时默认 15 秒：注册表、默认值表与两个调用点读到同一个数，兜底常量仍是 10 / 20。"""
    spec = registry.CONFIG_ITEMS["FUSION_FETCH_TIMEOUT_SEC"]
    assert spec["default"] == 15
    assert (spec["min"], spec["max"]) == (1, 120)
    assert config_loader.DEFAULT_ENV["FUSION_FETCH_TIMEOUT_SEC"] == "15"

    _pin_config(monkeypatch)

    assert collector._fetch_timeout(collector.REQUEST_TIMEOUT_SEC) == 15.0
    assert sources._fetch_timeout(sources.TENCENT_TIMEOUT) == 15.0
    assert collector.REQUEST_TIMEOUT_SEC == 10.0
    assert sources.TENCENT_TIMEOUT == 20.0


def test_news_timeout_uses_the_same_bounds_as_the_picker(monkeypatch):
    """同一个超时键在两条通道上口径一致：越界值两边都按注册表上限收口。"""
    _pin_config(monkeypatch, FUSION_FETCH_TIMEOUT_SEC="900")

    assert collector._fetch_timeout(collector.REQUEST_TIMEOUT_SEC) == 120.0
    assert sources._fetch_timeout(sources.TENCENT_TIMEOUT) == 120.0


def test_both_channels_read_the_same_bounded_value(monkeypatch, caplog):
    """两条通道读同一个键必得同一个数，越界收口也一样：读取逻辑只有一份。"""
    assert sources.positive_float is collector.positive_float is config_values.positive_float

    _pin_config(monkeypatch, FUSION_FETCH_TIMEOUT_SEC="42")
    assert sources._fetch_timeout(20.0) == collector._fetch_timeout(10.0) == 42.0

    _pin_config(monkeypatch, FUSION_FETCH_TIMEOUT_SEC="900")
    with caplog.at_level(logging.WARNING):
        assert sources._fetch_timeout(20.0) == collector._fetch_timeout(10.0) == 120.0
    assert "FUSION_FETCH_TIMEOUT_SEC=900.0 高于上限，按 120 生效" in caplog.text
    assert any(record.name == "fusion.config.values" for record in caplog.records)

    _pin_config(monkeypatch, FUSION_FETCH_TIMEOUT_SEC="1")
    assert sources._fetch_timeout(20.0) == collector._fetch_timeout(10.0) == 1.0


# ---------------------------------------------------------------------------
# 二、现价表缓存
# ---------------------------------------------------------------------------

def test_spot_cache_ttl_defaults_to_180_and_follows_config(monkeypatch):
    """现价表缓存默认 180 秒；配成 600 时生效，且 600 秒内不再重复取数。"""
    assert sources.SPOT_CACHE_TTL == 180.0
    assert sources.AkshareSource.CACHE_TTL == 180.0
    spec = registry.CONFIG_ITEMS["FUSION_SPOT_CACHE_TTL_SEC"]
    assert (spec["default"], spec["min"], spec["max"]) == (180, 60, 3600)
    assert config_loader.DEFAULT_ENV["FUSION_SPOT_CACHE_TTL_SEC"] == "180"

    _pin_config(monkeypatch, FUSION_SPOT_CACHE_TTL_SEC="600")
    clock = _FakeClock()
    monkeypatch.setattr(sources, "time", clock.module)

    calls = []

    def _loader():
        calls.append(1)
        return [{"代码": "600000", "名称": "浦发银行", "最新价": 10.35}]

    source = sources.AkshareSource(loader=_loader)
    assert source._cache_ttl == 600.0

    assert asyncio.run(source.spot_table())
    clock.advance(599.0)
    assert asyncio.run(source.spot_table())
    assert len(calls) == 1, "600 秒内复用缓存"

    clock.advance(2.0)
    assert asyncio.run(source.spot_table())
    assert len(calls) == 2, "超过有效期重新取数"

    assert sources.AkshareSource(loader=_loader, cache_ttl=5.0)._cache_ttl == 5.0


def test_spot_cache_default_180_seconds_boundary(monkeypatch):
    """默认有效期 180 秒：179 秒内复用缓存，到 180 秒整即重新取数（判据仍是严格小于）。"""
    _pin_config(monkeypatch)
    assert sources._spot_cache_ttl() == 180.0

    clock = _FakeClock()
    monkeypatch.setattr(sources, "time", clock.module)

    calls = []

    def _loader():
        calls.append(1)
        return [{"代码": "600000", "名称": "浦发银行", "最新价": 10.35}]

    source = sources.AkshareSource(loader=_loader)
    assert source._cache_ttl == 180.0

    assert asyncio.run(source.spot_table())
    clock.advance(179.0)
    assert asyncio.run(source.spot_table())
    assert len(calls) == 1, "179 秒仍在 180 秒有效期内，复用缓存"

    clock.advance(1.0)
    assert asyncio.run(source.spot_table())
    assert len(calls) == 2, "180 秒整即过期，重新取数"

    clock.advance(179.999)
    assert asyncio.run(source.spot_table())
    assert len(calls) == 2, "差 1 毫秒到 180 秒仍复用缓存"

    clock.advance(0.001)
    assert asyncio.run(source.spot_table())
    assert len(calls) == 3, "整 180 秒的边界不放宽"


def test_cache_ttl_follows_config_changes_after_construction(monkeypatch):
    """有效期每次判定都读配置，配置页改完不必重启进程。"""
    _pin_config(monkeypatch, FUSION_SPOT_CACHE_TTL_SEC="600")
    source = sources.AkshareSource(loader=lambda: [])

    assert source._cache_ttl == 600.0
    _pin_config(monkeypatch, FUSION_SPOT_CACHE_TTL_SEC="120")
    assert source._cache_ttl == 120.0


def test_config_values_are_clamped_to_registry_bounds(monkeypatch):
    """越界的配置取值按注册表上下界收口，运行期口径与写入侧校验一致。"""
    _pin_config(monkeypatch, FUSION_SPOT_CACHE_TTL_SEC="86400", FUSION_FETCH_TIMEOUT_SEC="900")
    assert sources._spot_cache_ttl() == 3600.0
    assert sources._fetch_timeout(sources.TENCENT_TIMEOUT) == 120.0

    _pin_config(monkeypatch, FUSION_SPOT_CACHE_TTL_SEC="5")
    assert sources._spot_cache_ttl() == 60.0


def test_non_finite_config_values_fall_back_to_defaults(monkeypatch):
    """nan / inf 这类非有限值按读不到配置处理，不会让超时或有效期失去意义。"""
    _pin_config(monkeypatch, FUSION_FETCH_TIMEOUT_SEC="nan", FUSION_SPOT_CACHE_TTL_SEC="inf")

    assert collector._fetch_timeout(collector.REQUEST_TIMEOUT_SEC) == 10.0
    assert sources._fetch_timeout(sources.TENCENT_TIMEOUT) == 20.0
    assert sources._spot_cache_ttl() == sources.SPOT_CACHE_TTL


# ---------------------------------------------------------------------------
# 三、统一执行器：降级与熔断集成
# ---------------------------------------------------------------------------

def test_breaker_skips_source_after_three_failed_rounds(monkeypatch, caplog):
    """新浪连续失败 3 轮进入冷却，第 4 轮不再向它发请求；熔断状态跨调用保留。"""
    calls = _install(
        monkeypatch,
        tencent=_tencent_rows(),
        sina=RuntimeError("新浪断连"),
    )

    for _ in range(sources.FAIL_THRESHOLD):
        frame = sources._default_spot_loader()
        assert frame.to_dict(orient="records") == _tencent_rows()
    assert calls.count("sina") == sources.FAIL_THRESHOLD

    with caplog.at_level(logging.WARNING, logger="fusion.picker.sources"):
        frame = sources._default_spot_loader()

    assert frame.to_dict(orient="records") == _tencent_rows()
    assert calls.count("sina") == sources.FAIL_THRESHOLD, "冷却期内不得请求新浪"
    assert calls.count("tencent") == sources.FAIL_THRESHOLD + 1
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any("sina" in text and "熔断" in text for text in warnings), warnings


def test_all_sources_open_raise_fusion_error_instead_of_empty_table(monkeypatch):
    """可用源全部熔断时不返回静默空表：抛 FUSION_PROVIDER_UNAVAILABLE。"""
    calls = _install(
        monkeypatch,
        tencent=RuntimeError("腾讯超时"),
        sina=RuntimeError("新浪断连"),
    )

    for _ in range(sources.FAIL_THRESHOLD):
        with pytest.raises(FusionError) as excinfo:
            sources._default_spot_loader()
        assert excinfo.value.code == FusionErrorCode.PROVIDER_UNAVAILABLE.code

    with pytest.raises(FusionError) as excinfo:
        sources._default_spot_loader()
    assert excinfo.value.code == FusionErrorCode.PROVIDER_UNAVAILABLE.code
    assert "熔断" in str(excinfo.value)
    assert all(calls.count(name) == sources.FAIL_THRESHOLD for name in sources.SPOT_SOURCES)

    with pytest.raises(FusionError):
        asyncio.run(sources.AkshareSource(loader=sources._default_spot_loader).spot_table())
