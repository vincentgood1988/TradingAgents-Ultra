"""盯盘行情改走全局链 + 出厂链盯盘段源名修正的单测。

全局链用例把进程级配置换成固定取值，不读库、不联网。
"""

from __future__ import annotations

import pytest

from fusion import config as config_module
from fusion.adapters.chain import DEFAULT_CHAINS, FACTORY_CHAIN, SourceChain, build_chain
from fusion.config import FusionConfig
from fusion.monitor import tick

#: 本字段支持的源，也是模块出厂链（旧 run_chain / 健康检查）的顺序。
MONITOR_SEGMENT = ("monitor_tencent", "tdx", "cn_akshare")

#: 十位默认链下本字段的交集顺序：腾讯位（第 1 位）→ akshare 位（第 7 位）→ 各类网站位（第 10 位）。
DEFAULT_DATA_CHAIN_ORDER = ("monitor_tencent", "cn_akshare", "tdx")


def _pin_config(monkeypatch, **values: str) -> None:
    """把进程级配置快照换成固定取值，避开真实环境与库里的覆盖层。"""
    config = FusionConfig(values)
    monkeypatch.setattr(config_module, "get_config", lambda *args, **kwargs: config)


def _names(source: tick.ChainedQuoteSource) -> tuple:
    return source.chain.names()


# ---------------------------------------------------------------------------
# 一、出厂链盯盘段
# ---------------------------------------------------------------------------


def test_factory_chain_orders_the_monitor_sources_by_chain_position():
    """默认链按链位排：腾讯位 → akshare 位 → 各类网站位，不含从未注册的 cn_baostock。"""
    positions = {name: FACTORY_CHAIN.index(name) for name in MONITOR_SEGMENT}

    assert positions["monitor_tencent"] < positions["cn_akshare"] < positions["tdx"]
    assert "cn_baostock" not in FACTORY_CHAIN


def test_module_factory_declaration_keeps_the_same_sources():
    """模块出厂声明仍是同一套源（旧 run_chain 的兼容口径），只是顺序不等于十位链。"""
    declared = DEFAULT_CHAINS["monitor"]

    assert (declared["primary"],) + tuple(declared["fallbacks"]) == MONITOR_SEGMENT
    assert set(MONITOR_SEGMENT) == set(DEFAULT_DATA_CHAIN_ORDER)


# ---------------------------------------------------------------------------
# 二、全局链生效与回退
# ---------------------------------------------------------------------------


def test_unconfigured_global_chain_uses_the_ten_position_order(monkeypatch):
    """全局链未配置：生效链按十位默认链排，不再等于模块出厂声明的旧顺序。"""
    _pin_config(monkeypatch)

    source = tick.ChainedQuoteSource()

    assert _names(source) == DEFAULT_DATA_CHAIN_ORDER
    assert _names(source) != build_chain("monitor").names()
    assert source.chain.primary == "monitor_tencent"


def test_global_chain_reorders_the_monitor_sources(monkeypatch):
    """全局链把 tdx 排到腾讯之前：生效链顺序跟随全局链。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="tdx,monitor_tencent,cn_akshare")

    source = tick.ChainedQuoteSource()

    assert _names(source) == ("tdx", "monitor_tencent", "cn_akshare")
    assert source.chain.primary == "tdx"


def test_empty_intersection_falls_back_to_the_module_chain(monkeypatch):
    """全局链一个盯盘源都不含：回退模块链，不报错。"""
    _pin_config(
        monkeypatch,
        FUSION_DATA_CHAIN="sina,eastmoney",
        FUSION_MONITOR_FALLBACKS="tdx",
    )

    source = tick.ChainedQuoteSource()

    assert _names(source) == ("monitor_tencent", "tdx")


def test_explicit_chain_argument_wins_over_the_global_chain(monkeypatch):
    """构造时显式注入的链优先级最高。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="cn_akshare,tdx")

    source = tick.ChainedQuoteSource(
        chain=SourceChain(
            module="monitor", primary="monitor_tencent", fallbacks=("cn_akshare",)
        )
    )

    assert _names(source) == ("monitor_tencent", "cn_akshare")
