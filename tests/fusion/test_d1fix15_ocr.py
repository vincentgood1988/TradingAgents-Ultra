"""D1-FIX15：降级链的「口径面」与「取数腿」取同一个来源。

降级段起不来的那一轮，缺口靠 ``_fallback_coverage()`` 分成「有口径没补到」（unfilled）
与「根本没有降级口径」（unfillable）。这个口径面必须与真正跑的那几级同源：链被清空
或某一级没接入时，同一轮的两个清单一正一反地报错，缺口就永远补不上也查不出原因。

D3 起宏观的级序由任务卡钉死（:data:`fusion.macro.scheduler.DATASET_CHAIN`：
统计局 → a-stock-data → akshare），所以「链的形状」在这里由 ``_fallback_providers`` 与
``_fallback_modules`` 两个入口模拟：它们就是取数腿与口径面共同的那份来源。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

import pytest

#: 只有统计局声明过的序列键：a-stock-data 与 akshare 都没有这条口径。
NBS_ONLY_GAP = "ppi_mom"
#: 统计局与 akshare 都声明过的序列键：两级都有口径。
BOTH_GAP = "pmi"


def _chain(monkeypatch, providers: List[str], modules: Mapping[str, Any] = None) -> None:
    """把「这一轮的级序 + 已接入的模块」按需换掉：级序与口径面都从这里读。"""
    from fusion.macro import scheduler as macro_scheduler

    if modules is None:
        real = macro_scheduler._fallback_modules()
        modules = {name: real[name] for name in providers if name in real}
    monkeypatch.setattr(macro_scheduler, "_fallback_providers", lambda: tuple(providers))
    monkeypatch.setattr(macro_scheduler, "_fallback_modules", lambda: dict(modules))


def _legs_unavailable(monkeypatch) -> None:
    """让降级段整段起不来：这正是走早退分支的那一轮。"""
    from fusion.macro import scheduler as macro_scheduler

    def _boom(*args, **kwargs):
        raise RuntimeError("依赖缺失")

    monkeypatch.setattr(macro_scheduler, "_fallback_legs", _boom)


def test_empty_chain_reports_every_gap_as_having_no_fallback_caliber(monkeypatch):
    """链被清空：这次压根没有降级口径，缺口不许记成「有口径、这次没补到」。"""
    from fusion.macro import scheduler as macro_scheduler

    _chain(monkeypatch, [], modules={})
    _legs_unavailable(monkeypatch)

    filled = macro_scheduler._fill_missing_series([BOTH_GAP])

    assert filled["unfilled"] == [], "链上空无一级，却报成「有口径没补到」"
    assert filled["unfillable"] == [BOTH_GAP]


def test_one_level_chain_drops_the_calibers_of_the_missing_level(monkeypatch):
    """链只留 akshare：只有统计局有口径的那条缺口按「没有降级口径」报。"""
    from fusion.macro import scheduler as macro_scheduler

    _chain(monkeypatch, ["akshare"])
    _legs_unavailable(monkeypatch)

    filled = macro_scheduler._fill_missing_series([BOTH_GAP, NBS_ONLY_GAP])

    assert filled["unfilled"] == [BOTH_GAP]
    assert filled["unfillable"] == [NBS_ONLY_GAP], "把不该在链上的那一级的口径算进来了"


def test_registered_but_unwired_provider_has_no_caliber(monkeypatch):
    """链上登记了没接入的名字：与 ``unknown`` 腿同口径，一条序列也不算覆盖。"""
    from fusion.macro import scheduler as macro_scheduler

    _chain(monkeypatch, ["tdx"], modules={})
    _legs_unavailable(monkeypatch)

    filled = macro_scheduler._fill_missing_series([BOTH_GAP])

    assert filled["unfilled"] == []
    assert filled["unfillable"] == [BOTH_GAP]


@pytest.mark.parametrize(
    "providers",
    [[], ["akshare"], ["nbs"], ["tdx"], ["nbs", "astock", "akshare"]],
)
def test_early_exit_and_normal_branch_see_the_same_caliber(monkeypatch, providers):
    """两条路给出同一份降级面：早退分支与正常分支的 unfillable 必须逐条相同。"""
    from fusion.macro import scheduler as macro_scheduler

    gaps: List[str] = [BOTH_GAP, NBS_ONLY_GAP, "lpr_1y"]

    _chain(monkeypatch, providers)
    normal = macro_scheduler._fill_missing_series(gaps, live_fallback=False)

    _legs_unavailable(monkeypatch)
    early = macro_scheduler._fill_missing_series(gaps, live_fallback=False)

    # 两条路对「哪条缺口有降级口径」必须一致；有口径的那几条落在哪张清单，
    # 早退分支按「没补到」、正常分支按「这一级本次没打」，各自的口径不变。
    assert early["unfillable"] == normal["unfillable"]
    fillable_early = set(early["unfilled"]) | set(early["untried"])
    fillable_normal = set(normal["unfilled"]) | set(normal["untried"])
    assert fillable_early == fillable_normal


def test_receipt_of_a_cannot_start_fallback_follows_the_empty_chain(monkeypatch, mysql_scratch):
    """端到端：主源残缺 + 链清空 + 降级段起不来，回执按「没有降级口径」报缺口。"""
    from fusion.macro import scheduler as macro_scheduler
    from macro_data import series_row

    _chain(monkeypatch, [], modules={})
    _legs_unavailable(monkeypatch)

    def _official() -> Dict[str, Any]:
        return {
            "source": "macro_official",
            "series": [series_row(BOTH_GAP, value=49.5)],
            "errors": [{"series": BOTH_GAP}],
            "missing_series": [BOTH_GAP],
            "degraded": True,
        }

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_official,
        engine=mysql_scratch("d1fix15-empty-chain"),
    )

    assert result["missing_series"] == [BOTH_GAP]
    assert result["unfilled"] == []
    assert result["unfillable"] == [BOTH_GAP]
    assert "降级链没有" in result["message"]
