"""D1 门禁第二十四轮 medium 意见的判别性用例：只跑降级链时「主源残缺」不许记成主源故障。

``chain.primary == ""``（文档里写的「只跑降级链」）是允许的配置。那种配置下
:func:`fusion.adapters.chain.remember_partial_primary` 旧实现无条件写
``primary_ok=False`` 与 ``role=ROLE_PRIMARY``，凭空造出一条「主源部分失败」的运行态事实：
健康检查挂着一个根本不存在的主源故障，读侧也分不出「主源供得残缺」与「这条链压根没有主源」。
"""

from __future__ import annotations

from typing import Any

from fusion.adapters import chain as chain_mod


def _primaryless(module: str = "probe16") -> Any:
    return chain_mod.SourceChain(module=module, primary="", fallbacks=("tdx",))


def _with_primary(module: str = "probe16ok") -> Any:
    return chain_mod.SourceChain(module=module, primary="monitor_tencent", fallbacks=("tdx",))


# ---------------------------------------------------------------------------
# 条目 1：没有主源的链记「主源残缺」时，读到的是未知而不是失败
# ---------------------------------------------------------------------------

def test_item_01_a_primaryless_chain_partial_primary_is_unknown_not_failed():
    """旧实现无条件记 ``primary_ok=False`` / ``role=primary``：没有主源也报出一条主源故障。"""
    chain = _primaryless()
    chain_mod.reset_state()

    chain_mod.remember_partial_primary(chain, source_used="tdx", provider_used="tdx")

    state = chain_mod.module_state("probe16")
    assert state["primary_ok"] is None, "压根没有主源可残缺，这一项不适用"
    assert state["last_role"] == chain_mod.ROLE_FALLBACK, "供数的那一级不是主源，按降级源记"
    assert state["fallback_in_use"] is False, "没有降级源在兜底，这不是降级"
    assert state["last_source"] == "tdx", "供数的来源是真发生过的事，照实写"


def test_item_01_the_health_snapshot_does_not_report_a_primary_gap():
    """健康检查读同一份链事实：只跑降级链的一轮残缺不许被判成「主源失手」。"""
    import importlib

    chain = _primaryless("monitor")
    chain_mod.reset_state()
    chain_mod.remember_partial_primary(chain, source_used="tdx", provider_used="tdx")

    facts = importlib.import_module("api.fusion.router").chain_facts(chain)

    assert facts["primary_ok"] is None
    assert facts["fallback_in_use"] is False
    assert facts["last_source"] == "tdx"
    assert facts["primary_ok"] is not False, "这一项为 False 就把整条链报成 degraded"


def test_item_01_a_chain_with_a_primary_still_records_the_partial_gap():
    """口径锁：配了主源时「主源残缺」一字不改，仍是主源不成、降级没在跑。"""
    chain = _with_primary()
    chain_mod.reset_state()

    chain_mod.remember_partial_primary(chain, source_used="monitor_tencent")

    state = chain_mod.module_state("probe16ok")
    assert state["primary_ok"] is False
    assert state["last_role"] == chain_mod.ROLE_PRIMARY
    assert state["fallback_in_use"] is False
    assert state["last_source"] == "monitor_tencent"
    assert state["last_provider"] == "monitor_tencent"


# ---------------------------------------------------------------------------
# 条目 1（调用点复查）：三个调用点都不会把没有主源的链送进来
# ---------------------------------------------------------------------------

def test_item_01_the_macro_primary_leg_skips_a_primaryless_chain(monkeypatch):
    """宏观主源那一级在没有主源时整级跳过：``remember_partial_primary`` 收不到这种链。

    ``monitor/tick.py`` 的调用点在 ``if chain.primary:`` 之内，龙虎榜按
    ``bool(chain.primary)`` 先判 ``from_primary``，宏观这里先整级跳过——三处都到不了
    「无主源的链记主源残缺」这一格，所以那条口径是契约层面的洞，不是线上能撞见的假故障。
    """
    from fusion.macro import scheduler as macro_scheduler

    monkeypatch.setattr(
        macro_scheduler,
        "build_chain",
        lambda module: chain_mod.SourceChain(module=module, primary="", fallbacks=("akshare",)),
    )
    chain_mod.reset_state()

    def _boom(*args, **kwargs):
        raise AssertionError("没有主源时不许去打主源")

    primary = macro_scheduler.collect_official(official_fetcher=_boom)

    assert primary["ok"] is False
    assert primary["skipped"] is True
    assert chain_mod.module_state("macro")["primary_ok"] is None
