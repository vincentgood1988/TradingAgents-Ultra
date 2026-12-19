"""T2-1：``FUSION_AUTO_FAILOVER`` 真正接入取数链。

关闭开关时 ``run_chain`` 只尝试链上第一级（主源），失败即抛原来的
``FUSION_PROVIDER_UNAVAILABLE``，**不**再尝试降级链；开启时行为与原来一致，
主源失败照旧降级到备用源。两种情况都必须把主源那条尝试记录留在 ``attempts`` 里
——排查「主源为什么没取到数」只能靠它。

开关从 ``fusion_config`` 覆盖层读（与运营端「保存即生效」同一条路径），所以用例走
``registry.save_overrides`` + ``reload_config``，并先断言 ``auto_failover_enabled()``：
不这么断言，两条链的行为差异可能来自别的巧合而不是这个键。

本文件禁网：适配器全是桩，不发任何外部请求。
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

import pytest

from fusion.adapters import (
    FusionAdapter,
    FusionAdapterRegistry,
    FusionError,
    FusionErrorCode,
    SourceChain,
    auto_failover_enabled,
    reset_state,
    run_chain,
)
from fusion.config import FusionConfig

#: 三条共用 ``run_chain`` 的链：关闭开关要同时影响这三条，这是开关的本意。
CHAIN_MODULES = ("longhubang", "macro", "monitor")


def _config(module: str) -> FusionConfig:
    return FusionConfig({f"FUSION_ENABLE_{module.upper()}": "true"})


class _Stub(FusionAdapter):
    """可控桩：返回预置载荷或抛预置异常，并记录被调用次数。"""

    def __init__(self, name: str, payload=None, *, module: str, error=None) -> None:
        super().__init__(_config(module), max_retries=0, backoff_base=0.0)
        self.name = name
        self.module = module
        self.payload = payload
        self.error = error
        self.calls = 0

    def _fetch(self, *args, **kwargs):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.payload


def _registry(*adapters: FusionAdapter) -> FusionAdapterRegistry:
    registry = FusionAdapterRegistry()
    for adapter in adapters:
        registry.register(adapter)
    return registry


def _chain(module: str = "longhubang") -> SourceChain:
    return SourceChain(module=module, primary="a", fallbacks=("b", "c"))


@contextmanager
def _switch(enabled: bool) -> Iterator[None]:
    """把开关落到覆盖层再重新加载；退出时清干净，不给后面的用例留状态。"""
    from fusion.config import registry, reload_config

    registry.save_overrides({"FUSION_AUTO_FAILOVER": "true" if enabled else "false"})
    reload_config()
    try:
        yield
    finally:
        registry.clear_overrides()
        reload_config()


@pytest.fixture(autouse=True)
def _clean_state() -> Iterator[None]:
    reset_state()
    yield
    reset_state()


def test_switch_defaults_on():
    """注册表默认值与读取口径同一个值：没配过就是自动降级。"""
    assert auto_failover_enabled() is True


def test_switch_off_stops_at_the_primary_and_keeps_its_attempt():
    primary = _Stub("a", error=FusionError(FusionErrorCode.UPSTREAM_ERROR, "主源 502"), module="longhubang")
    fallback = _Stub("b", {"source": "b_payload"}, module="longhubang")
    with _switch(False):
        assert auto_failover_enabled() is False
        with pytest.raises(FusionError) as caught:
            run_chain(_registry(primary, fallback), _chain())
    assert caught.value.code == "FUSION_PROVIDER_UNAVAILABLE"
    attempts = caught.value.details["attempts"]
    # 只有主源一级：备用源一次都没被调用，attempts 里也没有它。
    assert [item["provider"] for item in attempts] == ["a"]
    assert attempts[0]["role"] == "primary"
    assert fallback.calls == 0
    assert primary.calls == 1


def test_switch_on_degrades_to_the_fallback():
    primary = _Stub("a", error=FusionError(FusionErrorCode.UPSTREAM_ERROR, "主源 502"), module="longhubang")
    fallback = _Stub("b", {"source": "b_payload"}, module="longhubang")
    with _switch(True):
        assert auto_failover_enabled() is True
        outcome = run_chain(_registry(primary, fallback), _chain())
    assert outcome.provider_used == "b"
    assert outcome.source_used == "b_payload"
    assert outcome.degraded is True
    assert [item["provider"] for item in outcome.attempts] == ["a"]


def test_switch_off_leaves_a_working_primary_untouched():
    """关的是「降级」，不是取数：主源取到数就照常返回，走不到备用源。"""
    primary = _Stub("a", {"source": "a_payload"}, module="longhubang")
    fallback = _Stub("b", {"source": "b_payload"}, module="longhubang")
    with _switch(False):
        outcome = run_chain(_registry(primary, fallback), _chain())
    assert outcome.provider_used == "a"
    assert outcome.attempts == []
    assert fallback.calls == 0


@pytest.mark.parametrize("module", CHAIN_MODULES)
def test_switch_off_reaches_every_shared_chain(module):
    """龙虎榜 / 宏观 / 盯盘三条链共用 run_chain：一个开关关掉三条同时只跑主源。"""
    primary = _Stub("a", error=FusionError(FusionErrorCode.TIMEOUT, "超时"), module=module)
    fallback = _Stub("b", {"source": "b_payload"}, module=module)
    with _switch(False):
        with pytest.raises(FusionError) as caught:
            run_chain(_registry(primary, fallback), _chain(module))
    assert [item["provider"] for item in caught.value.details["attempts"]] == ["a"]
    assert fallback.calls == 0


def test_switch_off_still_records_the_primary_failure_in_module_state():
    """运行态照旧：主源失败要落成 primary_ok=False，别因为不降级就不记。"""
    from fusion.adapters import module_state

    primary = _Stub("a", error=FusionError(FusionErrorCode.UPSTREAM_ERROR, "封了"), module="longhubang")
    with _switch(False):
        with pytest.raises(FusionError):
            run_chain(_registry(primary), _chain())
    state = module_state("longhubang")
    assert state["primary_ok"] is False
    assert state["fallback_in_use"] is False
    assert state["last_source"] == ""
