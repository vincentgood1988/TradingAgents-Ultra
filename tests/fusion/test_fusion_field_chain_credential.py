"""凭据门槛验收：未配凭据不构造适配器、不发请求、不计熔断；全链只剩跳过按不可用。"""

from __future__ import annotations

import asyncio
import logging

import pytest

from fusion.adapters import field_executor as field_executor_mod
from fusion.adapters.field_executor import fetch_field
from fusion.adapters.field_spec import FieldSpec
from fusion.config import loader as config_loader
from fusion.config.loader import FusionConfig


class _Adapter:
    def __init__(self):
        self.calls = 0

    def fetch(self, ctx):
        self.calls += 1
        return [{"tag": "network"}]


class _SpyBreaker:
    """记录放行调用；未配凭据时这些方法一次都不许被调用。"""

    def __init__(self):
        self.allowed = []
        self.aborted = []
        self.succeeded = []

    def allow(self, source, now=None):
        self.allowed.append(source)
        return True, "", None

    def abort(self, source, grant):
        self.aborted.append((source, grant))

    def record_failure(self, source, item, now=None):  # pragma: no cover - 不该被调用
        raise AssertionError("未配凭据不该记熔断失败")

    def record_empty(self, source, item, now=None):  # pragma: no cover
        raise AssertionError("未配凭据不该记空表")

    def record_success(self, source, item):
        self.succeeded.append(source)


@pytest.fixture(autouse=True)
def _fresh_warning_memo(monkeypatch):
    monkeypatch.setattr(field_executor_mod, "_warned_credentials", set())


def _pin_config(monkeypatch, chain):
    monkeypatch.setattr(
        config_loader, "_CONFIG_CACHE", FusionConfig({"FUSION_DATA_CHAIN": chain})
    )


def _credentials(monkeypatch, values):
    reads = []

    def _read(name, default=""):
        reads.append(name)
        return values.get(name, default)

    monkeypatch.setattr(field_executor_mod, "read_credential", _read)
    return reads


def _run(monkeypatch, sources, *, credentials=None, breaker=None):
    _pin_config(monkeypatch, ",".join(sources))
    reads = _credentials(monkeypatch, credentials or {})
    built = []
    network = _Adapter()

    def _make(source):
        built.append(source)
        return network

    spec = FieldSpec(
        name="demo",
        module="longhubang",
        sources=tuple(sources),
        make_adapter=_make,
    )
    outcome = asyncio.run(fetch_field(spec, {}, breaker=breaker))
    return outcome, built, network, reads


def test_credential_table_lists_exactly_the_required_keys():
    assert field_executor_mod.SOURCE_CREDENTIALS == {
        "wencai": ("FUSION_WENCAI_COOKIE",),
        "lhb_tushare": ("FUSION_TUSHARE_TOKEN",),
        "tushare": ("FUSION_TUSHARE_TOKEN",),
        "tdx": ("FUSION_TDX_ENDPOINT",),
    }


def test_wencai_without_cookie_is_skipped_as_unconfigured(monkeypatch):
    breaker = _SpyBreaker()
    outcome, built, network, reads = _run(monkeypatch, ["wencai"], breaker=breaker)

    assert outcome.ok is False
    assert outcome.source is None
    assert outcome.rows == []
    assert outcome.degraded == ("wencai",)
    assert outcome.attempts == [
        {
            "provider": "wencai",
            "ok": False,
            "reason": "unconfigured",
            "skipped_for_credential": True,
            "credential": ["FUSION_WENCAI_COOKIE"],
        }
    ]
    assert reads == ["FUSION_WENCAI_COOKIE"]
    assert built == [], "未配凭据不得构造适配器"
    assert network.calls == 0, "未配凭据不得发请求"
    assert breaker.allowed == [], "未配凭据不得问熔断"
    assert breaker.aborted == []


def test_lhb_tushare_without_token_is_skipped_as_unconfigured(monkeypatch):
    outcome, built, network, _ = _run(
        monkeypatch, ["lhb_tushare"], breaker=_SpyBreaker()
    )

    assert outcome.ok is False
    assert outcome.degraded == ("lhb_tushare",)
    assert outcome.attempts == [
        {
            "provider": "lhb_tushare",
            "ok": False,
            "reason": "unconfigured",
            "skipped_for_credential": True,
            "credential": ["FUSION_TUSHARE_TOKEN"],
        }
    ]
    assert built == []
    assert network.calls == 0


def test_tdx_without_endpoint_is_skipped_as_unconfigured(monkeypatch):
    outcome, built, network, _ = _run(monkeypatch, ["tdx"], breaker=_SpyBreaker())

    assert outcome.ok is False
    assert outcome.degraded == ("tdx",)
    assert outcome.attempts == [
        {
            "provider": "tdx",
            "ok": False,
            "reason": "unconfigured",
            "skipped_for_credential": True,
            "credential": ["FUSION_TDX_ENDPOINT"],
        }
    ]
    assert built == []
    assert network.calls == 0


def test_chain_with_only_credential_skips_is_unavailable(monkeypatch):
    breaker = _SpyBreaker()
    outcome, built, network, _ = _run(
        monkeypatch, ["wencai", "lhb_tushare"], breaker=breaker
    )

    assert outcome.ok is False, "全链只剩凭据跳过按不可用处理"
    assert outcome.rows == []
    assert outcome.source is None
    assert outcome.degraded == ("wencai", "lhb_tushare")
    assert [item["reason"] for item in outcome.attempts] == [
        "unconfigured",
        "unconfigured",
    ]
    assert built == []
    assert network.calls == 0
    assert breaker.allowed == []


def test_configured_source_is_still_fetched(monkeypatch):
    breaker = _SpyBreaker()
    outcome, built, network, _ = _run(
        monkeypatch,
        ["wencai"],
        credentials={"FUSION_WENCAI_COOKIE": "cookie-value"},
        breaker=breaker,
    )

    assert outcome.ok is True
    assert outcome.source == "wencai"
    assert outcome.rows == [{"tag": "network"}]
    assert outcome.attempts == [{"provider": "wencai", "ok": True, "reason": "ok"}]
    assert built == ["wencai"]
    assert network.calls == 1
    assert breaker.allowed == ["wencai"]


def test_unconfigured_warning_is_logged_once_per_source_and_key(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=field_executor_mod.__name__)
    _pin_config(monkeypatch, "wencai")
    _credentials(monkeypatch, {})

    spec = FieldSpec(
        name="demo",
        module="longhubang",
        sources=("wencai",),
        make_adapter=lambda source: _Adapter(),
    )
    asyncio.run(fetch_field(spec, {}))
    asyncio.run(fetch_field(spec, {}))

    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1, "同一「源 + 键」每进程只告警一次"
    assert "FUSION_WENCAI_COOKIE" in messages[0]
    assert "cookie-value" not in messages[0]
