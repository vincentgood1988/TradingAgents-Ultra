"""D1 门禁第二十五轮意见的判别性用例：没有主源的链记「主源残缺」时角色是降级源，不是空串。

``chain.primary == ""``（文档里写的「只跑降级链」）是允许的配置。那种配置下
:func:`fusion.adapters.chain.remember_partial_primary` 记 ``primary_ok=None``（没有主源可
残缺）是对的，但把 ``role`` 留成空串不对：这一支的 ``source_used`` 是有值的，有一条来源
真的供过（部分）数，留空等于「有来源、没角色」，读侧分不出这条数据是哪一级供的。

角色按 :func:`fusion.adapters.chain.role_from_chain` 取：链上没它的位置就记降级源，
与 :func:`fusion.adapters.chain.remember` 同一口径。空串只留给
:func:`fusion.adapters.chain.remember_failure` 那种「整条链一条来源都没取到」的情形。
"""

from __future__ import annotations

from typing import Any

from fusion.adapters import chain as chain_mod


def _primaryless(module: str = "probe17", fallbacks: Any = ("tdx",)) -> Any:
    return chain_mod.SourceChain(module=module, primary="", fallbacks=tuple(fallbacks))


def _with_primary(module: str = "probe17ok") -> Any:
    return chain_mod.SourceChain(module=module, primary="monitor_tencent", fallbacks=("tdx",))


# ---------------------------------------------------------------------------
# 条目 1：没有主源的链记「主源残缺」时，角色是供数那一级的降级源角色
# ---------------------------------------------------------------------------

def test_item_01_primaryless_partial_primary_records_the_fallback_role():
    """修前这一支写 ``role=""``：来源有值、角色空着，读侧看不出是哪一级供的数。"""
    chain = _primaryless()
    chain_mod.reset_state()

    chain_mod.remember_partial_primary(chain, source_used="tdx", provider_used="tdx")

    state = chain_mod.module_state("probe17")
    assert state["last_role"] == chain_mod.ROLE_FALLBACK, "供数的那一级是降级源，角色照实记"
    assert state["primary_ok"] is None, "没有主源可残缺，这一项未知"
    assert state["fallback_in_use"] is False, "没有降级源在兜底，这不是降级在跑"
    assert state["last_source"] == "tdx"
    assert state["last_provider"] == "tdx"


def test_item_01_the_role_matches_what_remember_records_for_the_same_level():
    """同一份无主源链、同一个供数级别，两处记下的角色必须一样（同一事实只判一次）。"""
    chain = _primaryless()
    chain_mod.reset_state()

    outcome = chain_mod.ChainOutcome(
        chain=chain,
        payload={"ok": True},
        provider_used="tdx",
        source_used="tdx",
        role="",
    )
    chain_mod.remember(outcome)
    from_remember = chain_mod.module_state("probe17")["last_role"]

    chain_mod.reset_state()
    chain_mod.remember_partial_primary(chain, source_used="tdx", provider_used="tdx")
    from_partial = chain_mod.module_state("probe17")["last_role"]

    assert from_partial == from_remember == chain_mod.ROLE_FALLBACK


def test_item_01_a_level_outside_the_chain_is_recorded_as_fallback_never_primary():
    """链上没它的位置也按降级源记：空串与 ``primary`` 都会假报「有来源、没角色」或假主源。"""
    chain = _primaryless(fallbacks=("tdx",))
    chain_mod.reset_state()

    chain_mod.remember_partial_primary(chain, source_used="cn_akshare")

    state = chain_mod.module_state("probe17")
    assert state["last_role"] == chain_mod.ROLE_FALLBACK
    assert state["last_role"] != chain_mod.ROLE_PRIMARY
    assert state["last_source"] == "cn_akshare", "供数的来源照实写"
    assert state["last_provider"] == "cn_akshare"


def test_item_01_the_provider_used_falls_back_to_the_source_used_level():
    """只给 ``source_used`` 时角色取的是「记下的那一级」，不是一只空名字。"""
    chain = _primaryless()
    chain_mod.reset_state()

    chain_mod.remember_partial_primary(chain, source_used="tdx")

    state = chain_mod.module_state("probe17")
    assert state["last_provider"] == "tdx"
    assert state["last_role"] == chain_mod.ROLE_FALLBACK


# ---------------------------------------------------------------------------
# 口径锁：有主源的链一个字不动；一条来源都没有的失败仍留空
# ---------------------------------------------------------------------------

def test_item_01_a_chain_with_a_primary_still_records_the_primary_role():
    """配了主源时「主源残缺」照旧：主源不成、降级没在跑、角色是主源。"""
    chain = _with_primary()
    chain_mod.reset_state()

    chain_mod.remember_partial_primary(chain, source_used="monitor_tencent")

    state = chain_mod.module_state("probe17ok")
    assert state["primary_ok"] is False
    assert state["last_role"] == chain_mod.ROLE_PRIMARY
    assert state["fallback_in_use"] is False
    assert state["last_source"] == "monitor_tencent"


def test_item_01_remember_failure_keeps_the_empty_role():
    """整条链什么都没取到：没有任何来源，角色留空这一条不改。"""
    chain = _primaryless()
    chain_mod.reset_state()

    chain_mod.remember_failure(chain)

    state = chain_mod.module_state("probe17")
    assert state["last_role"] == "", "一条来源都没有，没有角色可记"
    assert state["primary_ok"] is None
    assert state["last_source"] == ""
