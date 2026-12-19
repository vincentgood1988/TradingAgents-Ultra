"""两处「两种状态被压成同一种读数」的分界：千分位净额被当成缺失、降级清单换序被判成同一条链。

每条用例都带一个口径锁对照，钉住修法不许把相邻的正确行为一起改掉。
"""

from __future__ import annotations

from typing import Any, Dict, Sequence

from fusion.adapters import FusionAdapter
from fusion.config import FusionConfig

#: 打分用例的交易日：日期只参与落库回填。
DAY = "2025-06-10"


# ---------------------------------------------------------------------------
# 条目 1：上游给的净额带千分位，是「给了」还是「没给」不许由解析器的写法决定
# ---------------------------------------------------------------------------

def test_item_01_a_thousands_separated_net_amount_is_read_not_written_off_as_missing():
    """``net_amt="1,000"`` 是上游给了的读数：读得出来就不许改写成买卖差额 60。"""
    from fusion.longhubang import score as score_mod

    result = score_mod.score_stock(
        DAY, "600519", [], {"buy_amt": 100.0, "sell_amt": 40.0, "net_amt": "1,000"}
    )

    assert result.detail["net_amt"] == 1000.0
    assert result.detail["dims"]["net_inflow"]["net_amt"] == 1000.0


def test_item_01_both_amount_entries_read_the_same_caliber():
    """口径锁：``_amount`` 与 ``_amount_or_none`` 对同一格给同一个读数，只差「读不出怎么落」。"""
    from fusion.longhubang import score as score_mod

    thousands = {"net_amt": "1,234.56"}
    assert score_mod._amount(thousands, "net_amt") == 1234.56
    assert score_mod._amount_or_none(thousands, "net_amt") == 1234.56

    for junk in ("--", "", None, ",", "nan", "inf", "-inf"):
        assert score_mod._amount_or_none({"net_amt": junk}, "net_amt") is None, junk
        assert score_mod._amount({"net_amt": junk}, "net_amt") == 0.0, junk

    assert score_mod._amount_or_none({}, "net_amt") is None
    assert score_mod._amount({"net_amt": "0"}, "net_amt") == 0.0


# ---------------------------------------------------------------------------
# 条目 2：降级清单的顺序是链身份的一部分，「哪一级先供数」变了就不是同一条链
# ---------------------------------------------------------------------------

class _HitProvider(FusionAdapter):
    """取数替身：给一只行情，来源写自己。"""

    module = "monitor"

    def __init__(self, name: str) -> None:
        super().__init__(
            FusionConfig({"FUSION_ENABLE_MONITOR": "true"}), max_retries=0, backoff_base=0.0
        )
        self.name = name

    def _fetch(self, symbols: Sequence[Any], **_kwargs: Any) -> Dict[str, Any]:
        return {"600519": {"price": 1688.0, "source": self.name}}


def _run(module: str, primary: str, fallbacks: Sequence[str], provider: str) -> None:
    from fusion.adapters import FusionAdapterRegistry
    from fusion.adapters.chain import SourceChain, run_chain

    registry = FusionAdapterRegistry()
    registry.register(_HitProvider(provider))
    chain = SourceChain(module=module, primary=primary, fallbacks=tuple(fallbacks))
    run_chain(registry, chain, ["600519"])


def test_item_02_reordering_the_fallbacks_makes_the_old_facts_unknown():
    """``a,b`` → ``b,a`` 换掉的是「哪一级先供数」：旧事实不属于当前链，读侧必须报未知。"""
    import importlib

    from fusion.adapters import SourceChain
    from fusion.adapters.chain import reset_state

    router_mod = importlib.import_module("api.fusion.router")

    reset_state()
    _run("probe_d1fix10a", "", ("tdx", "cn_akshare"), "tdx")
    reordered = SourceChain(module="probe_d1fix10a", primary="", fallbacks=("cn_akshare", "tdx"))
    assert router_mod.chain_facts(reordered) == router_mod.UNKNOWN_CHAIN_FACTS

    reset_state()
    _run("probe_d1fix10b", "monitor_tencent", ("tdx", "cn_akshare"), "monitor_tencent")
    reordered_under_primary = SourceChain(
        module="probe_d1fix10b", primary="monitor_tencent", fallbacks=("cn_akshare", "tdx")
    )
    assert router_mod.chain_facts(reordered_under_primary) == router_mod.UNKNOWN_CHAIN_FACTS


def test_item_02_adding_a_level_to_the_chain_keeps_its_facts():
    """口径锁：当前链比记下的多几级仍是同一条链，换个顺序才算另一条。"""
    import importlib

    from fusion.adapters import SourceChain
    from fusion.adapters.chain import reset_state

    router_mod = importlib.import_module("api.fusion.router")

    reset_state()
    _run("probe_d1fix10c", "monitor_tencent", ("tdx",), "monitor_tencent")
    extended = SourceChain(
        module="probe_d1fix10c", primary="monitor_tencent", fallbacks=("tdx", "cn_akshare")
    )
    facts = router_mod.chain_facts(extended)

    assert facts["last_source"] == "monitor_tencent"
    assert facts["fallback_in_use"] is False

    reset_state()
    _run("probe_d1fix10d", "monitor_tencent", ("tdx", "cn_akshare"), "monitor_tencent")
    inserted = SourceChain(
        module="probe_d1fix10d",
        primary="monitor_tencent",
        fallbacks=("tdx", "new_leg", "cn_akshare"),
    )
    assert router_mod.chain_facts(inserted)["last_source"] == "monitor_tencent"
