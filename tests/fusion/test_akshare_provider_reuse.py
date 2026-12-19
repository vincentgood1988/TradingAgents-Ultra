"""复用的底座 provider 实例（T-10 / AUD-06）：连续两次取数不得每次重造注册表。

每次 ``build_default_registry()`` 都会新建整套 provider（tdx / wencai 各带一个
``requests.Session``）；两个融合取数模块改走 ``interface._registry`` 里那一个实例后，
连续两次取数拿到的是同一个 provider，取数期间不再触发注册表重建。
"""

from __future__ import annotations

import importlib

import pytest

MODULES = ("fusion.news.sentiment", "fusion.activity.snapshot")


@pytest.mark.parametrize("module_name", MODULES)
def test_akshare_provider_is_reused_across_calls(module_name):
    from tradingagents.dataflows import interface, providers

    module = importlib.import_module(module_name)
    builds = []
    original = providers.build_default_registry

    def _counting_build():
        builds.append(1)
        return original()

    providers.build_default_registry = _counting_build
    try:
        first = module._akshare_provider()
        second = module._akshare_provider()
    finally:
        providers.build_default_registry = original

    assert builds == []
    assert first is second is interface._registry.get("cn_akshare")
