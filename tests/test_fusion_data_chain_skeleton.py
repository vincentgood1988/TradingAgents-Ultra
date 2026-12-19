"""取数降级链公共骨架层单测：熔断语义、全局链解析、字段注册表与唯一执行器。

本文件只测新增骨架，不触碰现有取数路径。熔断用例全部传入受控的 ``now``，不真实等待
冷却期；全局链用例把进程级配置快照换成固定取值，不读库、不读环境。
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from fusion.adapters import field_executor as field_executor_mod
from fusion.adapters.breaker import Breaker, BreakerPolicy
from fusion.adapters.chain import (
    CHAIN_MEMBERS,
    CHAIN_ORDER,
    FACTORY_CHAIN,
    SOURCE_POSITION,
    expand_tokens,
    global_chain,
    resolve_sources,
)
from fusion.adapters.errors import FusionError, FusionErrorCode
from fusion.adapters.field_executor import fetch_field
from fusion.adapters.field_spec import (
    FieldSpec,
    get_field,
    register_field,
    registered_fields,
    reset_registry,
)
from fusion.adapters.local_tier import LocalTier, judge_freshness
from fusion.config import loader as config_loader
from fusion.config.loader import FusionConfig
from fusion.picker import sources as picker_sources

T = 1000.0


def _pin_config(monkeypatch, **values):
    """把进程级配置快照换成固定取值，避开真实环境与库里的覆盖层。"""
    config = FusionConfig({key: str(value) for key, value in values.items()})
    monkeypatch.setattr(config_loader, "_CONFIG_CACHE", config)
    return config


@pytest.fixture(autouse=True)
def _clean_field_registry():
    reset_registry()
    yield
    reset_registry()


# ---------------------------------------------------------------------------
# 一、全局链解析
# ---------------------------------------------------------------------------

def test_factory_chain_matches_design_order():
    assert FACTORY_CHAIN == (
        "tencent_rank",
        "tencent_pt",
        "monitor_tencent",
        "tencent",
        "lhb_exchange",
        "sina_sector",
        "sina_members",
        "sina",
        "nbs",
        "wencai",
        "eastmoney",
        "lhb_akshare",
        "cn_akshare",
        "akshare",
        "lhb_tushare",
        "macro_official",
        "sector_board",
        "sector_flow",
        "ths_flow",
        "astock",
        "tdx",
        "ths",
    )
    assert len(set(FACTORY_CHAIN)) == len(FACTORY_CHAIN)


def test_factory_chain_opens_with_the_tencent_position_then_lhb_exchange():
    assert FACTORY_CHAIN[:3] == ("tencent_rank", "tencent_pt", "monitor_tencent")
    assert FACTORY_CHAIN[:4] == CHAIN_MEMBERS["tencent"]
    assert FACTORY_CHAIN.index("lhb_exchange") == len(CHAIN_MEMBERS["tencent"])


def test_chain_order_lists_the_ten_positions_in_priority_order():
    assert CHAIN_ORDER == (
        "tencent",
        "lhb_exchange",
        "sina",
        "nbs",
        "wencai",
        "eastmoney",
        "akshare",
        "tushare",
        "macro",
        "websites",
    )
    assert len(CHAIN_ORDER) == len(CHAIN_MEMBERS)
    assert set(CHAIN_ORDER) == set(CHAIN_MEMBERS)


def test_chain_members_cover_the_factory_chain_exactly():
    members = tuple(name for position in CHAIN_ORDER for name in CHAIN_MEMBERS[position])
    assert len(members) == len(set(members)), "成员不许跨链位重复"
    assert set(members) == set(FACTORY_CHAIN)
    assert len(set(FACTORY_CHAIN)) == len(FACTORY_CHAIN)


def test_source_position_is_derived_from_chain_members():
    derived = {
        name: index
        for index, position in enumerate(CHAIN_ORDER, start=1)
        for name in CHAIN_MEMBERS[position]
    }
    assert SOURCE_POSITION == derived
    assert SOURCE_POSITION["lhb_exchange"] == 2
    assert SOURCE_POSITION["eastmoney"] == 6
    assert CHAIN_MEMBERS["macro"] == ("macro_official",)


def test_chain_members_follow_their_appearance_order_in_the_factory_chain():
    for position in CHAIN_ORDER:
        indexes = [FACTORY_CHAIN.index(name) for name in CHAIN_MEMBERS[position]]
        assert indexes == sorted(indexes), position


def test_global_chain_unconfigured_returns_factory(monkeypatch):
    _pin_config(monkeypatch)
    assert global_chain() == FACTORY_CHAIN


def test_global_chain_empty_string_returns_factory(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="")
    assert global_chain() == FACTORY_CHAIN


def test_global_chain_whitespace_returns_factory(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="   ")
    assert global_chain() == FACTORY_CHAIN


def test_global_chain_configured_value_is_used(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="sina, eastmoney")
    assert global_chain() == ("sina", "eastmoney")


def test_global_chain_deduplicates_configured_value(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="sina,sina,,eastmoney")
    assert global_chain() == ("sina", "eastmoney")


def test_resolve_sources_keeps_global_chain_order(monkeypatch):
    """字段声明的顺序与全局链不同时，结果按全局链排。"""
    _pin_config(monkeypatch)
    spec = SimpleNamespace(sources=("akshare", "wencai", "eastmoney", "unknown"))
    assert resolve_sources(spec) == ("wencai", "eastmoney", "akshare")


def test_resolve_sources_uses_configured_chain_order(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="sina,akshare")
    spec = SimpleNamespace(sources=("akshare", "sina", "tencent"))
    assert resolve_sources(spec) == ("sina", "akshare")


def test_resolve_sources_empty_intersection(monkeypatch):
    _pin_config(monkeypatch)
    spec = SimpleNamespace(sources=("unknown",))
    assert resolve_sources(spec) == ()


# ---------------------------------------------------------------------------
# 二、链位 token 展开
# ---------------------------------------------------------------------------

def test_expand_tokens_expands_a_chain_position():
    assert expand_tokens(("tencent",)) == CHAIN_MEMBERS["tencent"]
    assert expand_tokens(("macro",)) == ("macro_official",)


def test_expand_tokens_passes_named_sources_through():
    assert expand_tokens(("eastmoney", "lhb_exchange")) == ("eastmoney", "lhb_exchange")


def test_expand_tokens_keeps_order_and_drops_repeats():
    expanded = expand_tokens(("eastmoney", "tencent", "tencent_pt", "eastmoney"))
    assert expanded == ("eastmoney",) + CHAIN_MEMBERS["tencent"]


def test_expand_tokens_passes_unknown_tokens_through():
    assert expand_tokens(("no_such_source",)) == ("no_such_source",)


def test_resolve_sources_expands_configured_chain_tokens(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="eastmoney,tencent")
    spec = SimpleNamespace(sources=("monitor_tencent", "tencent", "eastmoney"))
    assert resolve_sources(spec) == ("eastmoney", "monitor_tencent", "tencent")


# ---------------------------------------------------------------------------
# 三、熔断器
# ---------------------------------------------------------------------------

def test_breaker_policy_defaults_share_picker_constants():
    policy = BreakerPolicy()
    assert policy.fail_threshold == picker_sources.FAIL_THRESHOLD == 3
    assert policy.empty_threshold == picker_sources.EMPTY_THRESHOLD == 6
    assert policy.cooldown_sec == picker_sources.FAIL_COOLDOWN_SEC == 300.0
    assert policy.probe_stale_sec == picker_sources.PROBE_STALE_SEC == 900.0


def _open_breaker(breaker, source="s", now=T):
    for _ in range(breaker.policy.fail_threshold):
        allowed, _, grant = breaker.allow(source, now=now)
        assert allowed
        breaker.record_failure(source, grant, now=now)


def test_failure_threshold_opens_cooldown():
    breaker = Breaker()
    for index in range(3):
        allowed, _, grant = breaker.allow("s", now=T)
        assert allowed
        message = breaker.record_failure("s", grant, now=T)
        if index < 2:
            assert message is None
    assert message is not None and "熔断" in message and "s" in message
    state = breaker.snapshot("s")
    assert state["failures"] == 3
    assert state["open_until"] == T + 300.0


def test_cooldown_blocks_requests_until_expiry():
    breaker = Breaker()
    _open_breaker(breaker)
    allowed, reason, grant = breaker.allow("s", now=T + 1.0)
    assert allowed is False
    assert grant is None
    assert "冷却" in reason


def test_cooldown_expiry_allows_exactly_one_probe():
    breaker = Breaker()
    _open_breaker(breaker)
    allowed, reason, grant = breaker.allow("s", now=T + 300.0)
    assert allowed is True
    assert grant is not None and grant.probe_seq == 1
    assert "试探" in reason

    allowed_again, reason_again, grant_again = breaker.allow("s", now=T + 300.0)
    assert allowed_again is False
    assert grant_again is None
    assert "在途" in reason_again


def test_stale_probe_is_reissued():
    breaker = Breaker()
    _open_breaker(breaker)
    _, _, first = breaker.allow("s", now=T + 300.0)
    assert first.probe_seq == 1

    allowed, _, second = breaker.allow("s", now=T + 300.0 + 901.0)
    assert allowed is True
    assert second.probe_seq == 2


def test_probe_success_resets_counts_and_closes_cooldown():
    breaker = Breaker()
    _open_breaker(breaker)
    allowed, _, grant = breaker.allow("s", now=T + 300.0)
    assert allowed
    breaker.record_success("s", grant)
    state = breaker.snapshot("s")
    assert state["failures"] == 0
    assert state["open_until"] == 0.0
    assert state["probing"] is False


def test_old_epoch_success_cannot_clear_new_cooldown():
    breaker = Breaker()
    allowed, _, old_grant = breaker.allow("s", now=T)
    assert allowed and old_grant.epoch == 0

    _open_breaker(breaker)
    assert breaker.snapshot("s")["epoch"] == 1

    breaker.record_success("s", old_grant)
    state = breaker.snapshot("s")
    assert state["open_until"] == T + 300.0
    assert state["failures"] == 3


def test_empty_count_is_independent_and_clears_failures():
    breaker = Breaker()
    for _ in range(2):
        _, _, grant = breaker.allow("s", now=T)
        breaker.record_failure("s", grant, now=T)
    assert breaker.snapshot("s")["failures"] == 2

    _, _, grant = breaker.allow("s", now=T)
    assert breaker.record_empty("s", grant, now=T) is None
    state = breaker.snapshot("s")
    assert state["failures"] == 0
    assert state["empties"] == 1

    message = None
    for _ in range(5):
        _, _, grant = breaker.allow("s", now=T)
        message = breaker.record_empty("s", grant, now=T)
    assert message is not None and "空结果" in message
    state = breaker.snapshot("s")
    assert state["empties"] == 6
    assert state["open_until"] == T + 300.0


def test_failure_clears_empty_count():
    breaker = Breaker()
    for _ in range(2):
        _, _, grant = breaker.allow("s", now=T)
        breaker.record_empty("s", grant, now=T)
    assert breaker.snapshot("s")["empties"] == 2

    _, _, grant = breaker.allow("s", now=T)
    breaker.record_failure("s", grant, now=T)
    state = breaker.snapshot("s")
    assert state["empties"] == 0
    assert state["failures"] == 1


def test_success_advances_epoch_only_when_dirty():
    breaker = Breaker()
    _, _, grant = breaker.allow("s", now=T)
    breaker.record_success("s", grant)
    assert breaker.snapshot("s")["epoch"] == 0, "干净状态的成功不推进代次"

    _, _, grant = breaker.allow("s", now=T)
    breaker.record_failure("s", grant, now=T)
    _, _, grant = breaker.allow("s", now=T)
    breaker.record_success("s", grant)
    state = breaker.snapshot("s")
    assert state["failures"] == 0
    assert state["epoch"] == 1


def test_abort_releases_probe_without_counting_failure():
    breaker = Breaker()
    _open_breaker(breaker)
    allowed, _, grant = breaker.allow("s", now=T + 300.0)
    assert allowed
    breaker.abort("s", grant)
    state = breaker.snapshot("s")
    assert state["probing"] is False
    assert state["failures"] == 3

    allowed_again, _, second = breaker.allow("s", now=T + 300.0)
    assert allowed_again is True
    assert second.probe_seq == 2


def test_sources_are_independent():
    breaker = Breaker()
    _open_breaker(breaker, source="alpha")
    allowed, _, grant = breaker.allow("beta", now=T)
    assert allowed is True
    assert grant is not None
    assert breaker.snapshot("beta")["failures"] == 0


def test_concurrent_cooldown_allows_single_probe():
    breaker = Breaker()
    _open_breaker(breaker)
    granted = []
    barrier = threading.Barrier(8)

    def _probe():
        barrier.wait()
        granted.append(breaker.allow("s", now=T + 300.0)[0])

    threads = [threading.Thread(target=_probe) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert granted.count(True) == 1
    assert granted.count(False) == 7


# ---------------------------------------------------------------------------
# 四、本地层
# ---------------------------------------------------------------------------

def _tier(expected="2026-11-28", latest="2026-11-28"):
    calls = {"backfill": 0}

    def _backfill(start, end):
        calls["backfill"] += 1
        return 0

    tier = LocalTier(
        field="daily_kline",
        table="fusion_daily_kline",
        expected_key=lambda: expected,
        latest_key=lambda: latest,
        backfill=_backfill,
    )
    return tier, calls


def test_freshness_fresh_when_keys_match():
    tier, calls = _tier()
    freshness = judge_freshness(tier)
    assert freshness.state == "fresh"
    assert freshness.expected == "2026-11-28"
    assert freshness.local_latest == "2026-11-28"
    assert calls["backfill"] == 0, "判定不投递补数"


def test_freshness_stale_when_keys_differ():
    tier, calls = _tier(latest="2026-11-27")
    freshness = judge_freshness(tier)
    assert freshness.state == "stale"
    assert freshness.local_latest == "2026-11-27"
    assert calls["backfill"] == 0


def test_freshness_empty_when_local_has_no_key():
    tier, calls = _tier(latest=None)
    freshness = judge_freshness(tier)
    assert freshness.state == "empty"
    assert freshness.local_latest is None
    assert calls["backfill"] == 0


# ---------------------------------------------------------------------------
# 五、字段注册表
# ---------------------------------------------------------------------------

def _spec(name="demo", sources=("wencai",), **kwargs):
    return FieldSpec(
        name=name,
        module="picker",
        sources=tuple(sources),
        make_adapter=lambda source: None,
        **kwargs,
    )


def test_register_and_get_field():
    spec = _spec()
    register_field(spec)
    assert get_field("demo") is spec
    assert registered_fields() == ("demo",)


def test_register_same_object_is_idempotent():
    spec = _spec()
    register_field(spec)
    register_field(spec)
    assert registered_fields() == ("demo",)


def test_register_different_object_same_name_raises():
    register_field(_spec())
    with pytest.raises(ValueError):
        register_field(_spec())


def test_get_unknown_field_raises_with_registered_names():
    register_field(_spec("demo"))
    with pytest.raises(KeyError) as excinfo:
        get_field("missing")
    assert "missing" in str(excinfo.value)
    assert "demo" in str(excinfo.value)


def test_reset_registry_clears_fields():
    register_field(_spec())
    reset_registry()
    assert registered_fields() == ()
    with pytest.raises(KeyError):
        get_field("demo")


# ---------------------------------------------------------------------------
# 六、唯一执行器
# ---------------------------------------------------------------------------

class _Adapter:
    """可控适配器：返回固定结果或抛出指定异常，并记录调用次数。"""

    def __init__(self, rows=None, exc=None):
        self.rows = rows
        self.exc = exc
        self.calls = 0

    def fetch(self, ctx):
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return self.rows


def _fetch_spec(sources, adapters, *, local_tier=None, read_local=None, policy=None):
    return FieldSpec(
        name="demo",
        module="picker",
        sources=tuple(sources),
        make_adapter=lambda source: adapters.get(source),
        local_tier=local_tier,
        read_local=read_local,
        breaker=policy,
    )


def test_local_fresh_returns_local_without_network(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    tier, calls = _tier()
    network = _Adapter([{"tag": "network"}])
    spec = _fetch_spec(
        ("alpha",),
        {"alpha": network},
        local_tier=tier,
        read_local=lambda ctx: [{"tag": "local"}],
    )
    outcome = asyncio.run(fetch_field(spec, {}))
    assert outcome.ok is True
    assert outcome.source == "local"
    assert outcome.rows == [{"tag": "local"}]
    assert outcome.degraded == ()
    assert network.calls == 0
    assert calls["backfill"] == 0


def test_local_stale_falls_through_to_network(monkeypatch):
    from fusion.market.backfill_scheduler import SUBMIT_SUBMITTED

    class _Scheduler:
        def __init__(self):
            self.submissions = []

        def submit(self, tier, start, end):
            self.submissions.append((tier.field, start, end))
            return SUBMIT_SUBMITTED

    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha")
    tier, _ = _tier(latest="2026-11-27")
    network = _Adapter([{"tag": "network"}])
    reader_calls = []
    scheduler = _Scheduler()
    spec = _fetch_spec(
        ("alpha",),
        {"alpha": network},
        local_tier=tier,
        read_local=lambda ctx: reader_calls.append(1) or [{"tag": "local"}],
    )
    outcome = asyncio.run(fetch_field(spec, {"backfill_scheduler": scheduler}))
    assert outcome.ok is True
    assert outcome.source == "alpha"
    assert reader_calls == [], "本地不新鲜时不读本地"
    assert scheduler.submissions == [("daily_kline", "2026-11-27", "2026-11-28")]
    assert outcome.attempts[0] == {
        "provider": "local",
        "ok": False,
        "reason": "stale",
        "backfill_scheduled": True,
    }


def test_local_fresh_but_empty_read_falls_through(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha")
    tier, _ = _tier()
    network = _Adapter([{"tag": "network"}])
    spec = _fetch_spec(
        ("alpha",),
        {"alpha": network},
        local_tier=tier,
        read_local=lambda ctx: [],
    )
    outcome = asyncio.run(fetch_field(spec, {}))
    assert outcome.ok is True
    assert outcome.source == "alpha"
    assert outcome.attempts[0] == {"provider": "local", "ok": False, "reason": "empty"}


def test_local_freshness_error_degrades_to_network(monkeypatch):
    """本地判定抛异常时按本级失败降级，不能掐断整次取数。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha")

    def _boom():
        raise OSError("local db down")

    tier = LocalTier(
        field="daily_kline",
        table="fusion_daily_kline",
        expected_key=_boom,
        latest_key=lambda: None,
        backfill=lambda start, end: 0,
    )
    network = _Adapter([{"tag": "network"}])
    spec = _fetch_spec(
        ("alpha",),
        {"alpha": network},
        local_tier=tier,
        read_local=lambda ctx: [{"tag": "local"}],
    )
    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.ok is True
    assert outcome.source == "alpha"
    assert network.calls == 1
    assert outcome.attempts[0] == {
        "provider": "local",
        "ok": False,
        "reason": "upstream",
        "error": "OSError",
    }


def test_local_reader_defect_degrades_to_network(monkeypatch):
    """本地读取抛编程错误时同样降级，并把缺陷类型留在尝试记录里。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha")
    tier, _ = _tier()

    def _bad_reader(ctx):
        raise TypeError("bad local reader")

    network = _Adapter([{"tag": "network"}])
    spec = _fetch_spec(
        ("alpha",),
        {"alpha": network},
        local_tier=tier,
        read_local=_bad_reader,
    )
    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.ok is True
    assert outcome.source == "alpha"
    assert network.calls == 1
    assert outcome.attempts[0] == {
        "provider": "local",
        "ok": False,
        "reason": "defect",
        "error": "TypeError",
    }


def test_local_tier_without_reader_reports_no_reader(monkeypatch):
    """声明了本地层但没有 read_local：记 no_reader 并继续网络链，不冒充空表。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha")
    tier, _ = _tier()
    network = _Adapter([{"tag": "network"}])
    spec = _fetch_spec(("alpha",), {"alpha": network}, local_tier=tier)
    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.ok is True
    assert outcome.source == "alpha"
    assert network.calls == 1
    assert outcome.attempts[0] == {
        "provider": "local",
        "ok": False,
        "reason": "no_reader",
    }


def test_upstream_failure_degrades_to_next_source(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    failing = _Adapter(exc=TimeoutError("timeout"))
    working = _Adapter([{"tag": "beta"}])
    breaker = Breaker()
    spec = _fetch_spec(("alpha", "beta"), {"alpha": failing, "beta": working})
    outcome = asyncio.run(fetch_field(spec, {}, breaker=breaker))

    assert outcome.ok is True
    assert outcome.source == "beta"
    assert outcome.rows == [{"tag": "beta"}]
    assert outcome.degraded == ("alpha",)
    assert outcome.attempts[0]["provider"] == "alpha"
    assert outcome.attempts[0]["reason"] == "upstream"
    assert outcome.attempts[0]["error"] == "TimeoutError"
    state = breaker.snapshot("alpha")
    assert state["failures"] == 1
    assert state["probing"] is False


def test_defect_is_marked_defect_and_degrades(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    broken = _Adapter(exc=TypeError("adapter bug"))
    working = _Adapter([{"tag": "beta"}])
    spec = _fetch_spec(("alpha", "beta"), {"alpha": broken, "beta": working})
    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.ok is True
    assert outcome.source == "beta"
    assert outcome.degraded == ("alpha",)
    assert outcome.attempts[0]["reason"] == "defect"
    assert outcome.attempts[0]["error"] == "TypeError"


def test_wrapped_defect_in_fusion_error_is_marked_defect(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    wrapped = FusionError(
        FusionErrorCode.UPSTREAM_ERROR, "boom", cause=KeyError("payload")
    )
    broken = _Adapter(exc=wrapped)
    working = _Adapter([{"tag": "beta"}])
    spec = _fetch_spec(("alpha", "beta"), {"alpha": broken, "beta": working})
    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.attempts[0]["reason"] == "defect"
    assert outcome.attempts[0]["error"] == "KeyError"


def test_empty_result_counts_as_empty_and_degrades(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    empty = _Adapter(rows=[])
    working = _Adapter([{"tag": "beta"}])
    breaker = Breaker()
    spec = _fetch_spec(("alpha", "beta"), {"alpha": empty, "beta": working})
    outcome = asyncio.run(fetch_field(spec, {}, breaker=breaker))

    assert outcome.ok is True
    assert outcome.source == "beta"
    assert outcome.degraded == ("alpha",)
    assert outcome.attempts[0]["reason"] == "empty"
    state = breaker.snapshot("alpha")
    assert state["empties"] == 1
    assert state["failures"] == 0


def test_open_breaker_skips_source_without_calling_adapter(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    breaker = Breaker(BreakerPolicy(fail_threshold=1, cooldown_sec=3600.0))
    allowed, _, grant = breaker.allow("alpha")
    assert allowed
    breaker.record_failure("alpha", grant)

    built = []
    working = _Adapter([{"tag": "beta"}])

    def _make(source):
        built.append(source)
        return working if source == "beta" else _Adapter([{"tag": "alpha"}])

    spec = FieldSpec(
        name="demo",
        module="picker",
        sources=("alpha", "beta"),
        make_adapter=_make,
    )
    outcome = asyncio.run(fetch_field(spec, {}, breaker=breaker))

    assert outcome.ok is True
    assert outcome.source == "beta"
    assert outcome.degraded == ("alpha",)
    assert outcome.attempts[0]["reason"] == "breaker"
    assert "alpha" not in built, "熔断中的源不应构造适配器"


def test_unsupported_source_is_skipped(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    working = _Adapter([{"tag": "beta"}])
    breaker = Breaker()
    spec = _fetch_spec(("alpha", "beta"), {"beta": working})
    outcome = asyncio.run(fetch_field(spec, {}, breaker=breaker))

    assert outcome.ok is True
    assert outcome.source == "beta"
    assert outcome.degraded == ("alpha",)
    assert outcome.attempts[0]["reason"] == "unsupported"
    state = breaker.snapshot("alpha")
    assert state["probing"] is False
    assert state["failures"] == 0


def test_factory_failure_does_not_open_source_breaker(monkeypatch):
    """工厂抛错不是来源失败：没有发过请求，不能把健康来源记到熔断阈值。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    breaker = Breaker(BreakerPolicy(fail_threshold=1, cooldown_sec=3600.0))

    def _make(source):
        if source == "alpha":
            raise TypeError("factory bug")
        return _Adapter([{"tag": "beta"}])

    spec = FieldSpec(
        name="demo",
        module="picker",
        sources=("alpha", "beta"),
        make_adapter=_make,
    )
    for _ in range(3):
        outcome = asyncio.run(fetch_field(spec, {}, breaker=breaker))
        assert outcome.ok is True
        assert outcome.source == "beta"

    state = breaker.snapshot("alpha")
    assert state["failures"] == 0
    assert state["open_until"] == 0.0
    assert state["probing"] is False


def test_cancellation_releases_probe(monkeypatch):
    """取数被 CancelledError 打断时，finally 必须归还半开试探凭证。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha")
    grant = SimpleNamespace(source="alpha", epoch=0, probe_seq=1)

    class _SpyBreaker:
        def __init__(self):
            self.aborts = []

        def allow(self, source, now=None):
            return True, "放行一次试探", grant

        def abort(self, source, item):
            self.aborts.append((source, item))

        def record_failure(self, source, item, now=None):
            raise AssertionError("取消不应记来源失败")

        def record_empty(self, source, item, now=None):
            raise AssertionError("取消不应记空结果")

        def record_success(self, source, item):
            raise AssertionError("取消不应记成功")

    class _CancelAdapter:
        def fetch(self, ctx):
            raise asyncio.CancelledError()

    spec = _fetch_spec(("alpha",), {"alpha": _CancelAdapter()})
    spy = _SpyBreaker()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(fetch_field(spec, {}, breaker=spy))

    assert spy.aborts == [("alpha", grant)]


def test_all_sources_fail_returns_not_ok(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta,gamma")
    spec = _fetch_spec(
        ("alpha", "beta", "gamma"),
        {
            "alpha": _Adapter(exc=OSError("down")),
            "beta": _Adapter(rows=[]),
            "gamma": _Adapter(exc=ValueError("bad")),
        },
    )
    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.ok is False
    assert outcome.rows == []
    assert outcome.source is None
    assert outcome.degraded == ("alpha", "beta", "gamma")
    assert [item["reason"] for item in outcome.attempts] == ["upstream", "empty", "defect"]


def test_spec_breaker_policy_is_used_when_no_breaker_passed(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha")
    captured = {}

    class _SpyBreaker(Breaker):
        def __init__(self, policy=None):
            captured["policy"] = policy
            super().__init__(policy)

    monkeypatch.setattr(field_executor_mod, "Breaker", _SpyBreaker)
    policy = BreakerPolicy(fail_threshold=1, empty_threshold=1)
    spec = _fetch_spec(("alpha",), {"alpha": _Adapter([{"tag": "alpha"}])}, policy=policy)
    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.ok is True
    assert captured["policy"] is policy


def test_explicit_breaker_takes_precedence(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha")
    captured = {}

    class _SpyBreaker(Breaker):
        def __init__(self, policy=None):
            captured["policy"] = policy
            super().__init__(policy)

    monkeypatch.setattr(field_executor_mod, "Breaker", _SpyBreaker)
    explicit = Breaker(BreakerPolicy(fail_threshold=2))
    spec = _fetch_spec(
        ("alpha",),
        {"alpha": _Adapter([{"tag": "alpha"}])},
        policy=BreakerPolicy(fail_threshold=9),
    )
    asyncio.run(fetch_field(spec, {}, breaker=explicit))

    assert captured == {}, "传入 breaker 时不再构造新的"


def test_attempts_record_success_source(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha")
    spec = _fetch_spec(("alpha",), {"alpha": _Adapter([{"tag": "alpha"}])})
    outcome = asyncio.run(fetch_field(spec, {}))
    assert outcome.attempts == [{"provider": "alpha", "ok": True, "reason": "ok"}]


# ---------------------------------------------------------------------------
# 七、字段级缝合（步 6）
# ---------------------------------------------------------------------------

from fusion.adapters.field_executor import _is_blank, _stitch  # noqa: E402  （紧随本节用例，保持文件原有分节）


def _stitch_spec(sources, adapters, *, key=("symbol",), columns=("a", "b"), **kwargs):
    return FieldSpec(
        name="demo",
        module="picker",
        sources=tuple(sources),
        make_adapter=lambda source: adapters.get(source),
        key=key,
        columns=columns,
        **kwargs,
    )


def test_stitch_fills_only_blanks_and_keeps_truthy_values():
    current = [{"symbol": "600519", "a": 1, "b": None, "c": "", "d": float("nan")}]
    partial = [{"symbol": "600519", "a": 9, "b": 2, "c": 3, "d": 4}]

    merged, filled = _stitch(
        current, partial, ("symbol",), ("a", "b", "c", "d"), source="beta"
    )

    assert merged == [{"symbol": "600519", "a": 1, "b": 2, "c": 3, "d": 4}]
    assert filled == {"b": "beta", "c": "beta", "d": "beta"}
    assert current[0]["a"] == 1 and current[0]["b"] is None, "纯函数不得改入参"
    assert current[0]["c"] == "" and current[0]["d"] != current[0]["d"], "NaN 原值保留"


def test_stitch_adds_missing_row_keys_without_touching_existing_rows():
    current = [{"symbol": "600519", "a": 1}]
    partial = [{"symbol": "600519", "a": 9}, {"symbol": "000001", "a": 2}]

    merged, filled = _stitch(current, partial, ("symbol",), ("a",), source="beta")

    assert merged == [
        {"symbol": "600519", "a": 1},
        {"symbol": "000001", "a": 2},
    ]
    assert filled == {"a": "beta"}


def test_columns_are_completed_across_sources(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    writes = []
    alpha = _Adapter([{"symbol": "600519", "a": 1, "b": 2, "c": 3}])
    beta = _Adapter([{"symbol": "600519", "d": 4, "e": 5}])
    spec = _stitch_spec(
        ("alpha", "beta"),
        {"alpha": alpha, "beta": beta},
        columns=("a", "b", "c", "d", "e"),
        write_local=lambda rows: writes.append([dict(row) for row in rows]),
    )

    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.ok is True
    assert len(outcome.rows) == 1
    assert outcome.rows[0] == {
        "symbol": "600519", "a": 1, "b": 2, "c": 3, "d": 4, "e": 5,
    }
    assert outcome.column_sources == {
        "a": "alpha", "b": "alpha", "c": "alpha", "d": "beta", "e": "beta",
    }
    assert outcome.missing_columns == ()
    assert outcome.stitched_from == ("alpha", "beta")
    assert outcome.source == "alpha+beta"
    assert len(writes) == 2, "两个源各采纳一次，进入下一源前已落库"


def test_missing_row_keys_are_completed_up_to_the_union(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    alpha = _Adapter([
        {"symbol": "600519", "v": 1},
        {"symbol": "000001", "v": 2},
    ])
    beta = _Adapter([
        {"symbol": "600519", "w": 10},
        {"symbol": "300750", "w": 30},
    ])
    spec = _stitch_spec(
        ("alpha", "beta"),
        {"alpha": alpha, "beta": beta},
        columns=("v", "w"),
        extend_keys=("symbol",),
    )

    outcome = asyncio.run(fetch_field(spec, {}))

    assert sorted(row["symbol"] for row in outcome.rows) == ["000001", "300750", "600519"]
    assert outcome.missing_columns == ()
    assert outcome.stitched_from == ("alpha", "beta")
    assert outcome.source == "alpha+beta"


def test_pandas_na_is_treated_as_blank():
    pd = pytest.importorskip("pandas")
    assert _is_blank(pd.NA) is True

    merged, filled = _stitch(
        [{"symbol": "600519", "v": pd.NA}],
        [{"symbol": "600519", "v": 1}],
        ("symbol",),
        ("v",),
        source="beta",
    )
    assert merged == [{"symbol": "600519", "v": 1}]
    assert filled == {"v": "beta"}


def test_is_blank_explicit_cases():
    """显式钉住哪些算空白：只有真缺失与空串；文本 ``"nan"`` 和 0/False 都是真值。"""
    pd = pytest.importorskip("pandas")
    numpy = pytest.importorskip("numpy")

    assert _is_blank(None) is True
    assert _is_blank("") is True
    assert _is_blank(pd.NA) is True
    assert _is_blank(numpy.nan) is True
    assert _is_blank(float("nan")) is True
    assert _is_blank("nan") is False
    assert _is_blank(0) is False
    assert _is_blank(False) is False
    assert _is_blank([]) is False


def test_stitch_leaves_both_input_row_sets_cell_by_cell_unchanged():
    """纯函数：``current`` 与 ``partial`` 在调用后逐格不变（深比较断言）。"""
    import copy

    current = [{"symbol": "600519", "a": None, "b": 2}]
    partial = [{"symbol": "600519", "a": 3}, {"symbol": "000001", "a": 4}]
    current_before = copy.deepcopy(current)
    partial_before = copy.deepcopy(partial)

    merged, filled = _stitch(current, partial, ("symbol",), ("a", "b"), source="beta")

    assert merged == [
        {"symbol": "600519", "a": 3, "b": 2},
        {"symbol": "000001", "a": 4},
    ]
    assert filled == {"a": "beta"}
    assert current == current_before, "入参基线行集不得被原地修改"
    assert partial == partial_before, "入参补齐行集不得被原地修改"


def test_no_gap_before_the_loop_never_enters_the_source_loop(monkeypatch):
    """列集为空 = 一开始就没有缺口：按设计 5.1「gap 为空即 break」，连源循环都不进。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha")
    alpha = _Adapter([{"symbol": "600519", "v": 1}])
    spec = _stitch_spec(("alpha",), {"alpha": alpha}, columns=())

    outcome = asyncio.run(fetch_field(spec, {}))

    assert alpha.calls == 0
    assert outcome.ok is False
    assert outcome.missing_columns == ()


def test_extend_keys_keeps_looking_for_new_rows_after_columns_are_complete(monkeypatch):
    """列已补齐但声明了 extend_keys：后续源仍要补新行，且新行带上它供的列。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    alpha = _Adapter([{"symbol": "600519", "v": 1}])
    beta = _Adapter([{"symbol": "000001", "v": 2}])
    spec = _stitch_spec(
        ("alpha", "beta"),
        {"alpha": alpha, "beta": beta},
        columns=("v",),
        extend_keys=("symbol",),
    )

    outcome = asyncio.run(fetch_field(spec, {}))

    assert sorted(row["symbol"] for row in outcome.rows) == ["000001", "600519"]
    assert {row["symbol"]: row["v"] for row in outcome.rows} == {"600519": 1, "000001": 2}
    assert outcome.column_sources == {"v": "alpha"}, "列来源仍归首次供数源"
    assert outcome.stitched_from == ("alpha", "beta"), "补新行的源也算参与缝合"
    assert outcome.source == "alpha+beta"


def test_empty_extend_keys_stops_once_columns_are_complete(monkeypatch):
    """``extend_keys=()`` 与不声明同义：不允许补新行，列齐即停，不再打后续源。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    alpha = _Adapter([{"symbol": "600519", "v": 1}])
    beta = _Adapter([{"symbol": "000001", "v": 2}])
    spec = _stitch_spec(
        ("alpha", "beta"),
        {"alpha": alpha, "beta": beta},
        columns=("v",),
        extend_keys=(),
    )

    outcome = asyncio.run(fetch_field(spec, {}))

    assert [row["symbol"] for row in outcome.rows] == ["600519"]
    assert beta.calls == 0


def test_key_only_rows_without_any_value_are_not_added(monkeypatch):
    """后续源只回一个键、没有任何数据列：不新增空行，也不落库。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    writes = []
    alpha = _Adapter([{"symbol": "600519", "v": 1}])
    beta = _Adapter([{"symbol": "000001"}])
    spec = _stitch_spec(
        ("alpha", "beta"),
        {"alpha": alpha, "beta": beta},
        columns=("v", "w"),
        extend_keys=("symbol",),
        write_local=lambda rows: writes.append(len(rows)),
    )

    outcome = asyncio.run(fetch_field(spec, {}))

    assert [row["symbol"] for row in outcome.rows] == ["600519"]
    assert outcome.stitched_from == ("alpha",)
    assert outcome.missing_columns == ("w",)
    assert writes == [1], "只有首源采纳过，空行不触发第二次落库"


def test_unhashable_key_cells_do_not_crash_stitching():
    merged, filled = _stitch(
        [{"k": ["a"], "v": 1}],
        [{"k": ["a"], "v": 2}],
        ("k",),
        ("v",),
        source="beta",
    )
    assert merged == [{"k": ["a"], "v": 1}]
    assert filled == {}


def test_new_keys_are_rejected_when_extend_keys_is_not_declared(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    alpha = _Adapter([{"symbol": "600519", "v": 1}])
    beta = _Adapter([
        {"symbol": "600519", "w": 10},
        {"symbol": "300750", "w": 30},
    ])
    spec = _stitch_spec(
        ("alpha", "beta"), {"alpha": alpha, "beta": beta}, columns=("v", "w")
    )

    outcome = asyncio.run(fetch_field(spec, {}))

    assert [row["symbol"] for row in outcome.rows] == ["600519"]
    assert outcome.rows[0]["w"] == 10


def test_failing_source_is_skipped_without_losing_adopted_rows(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    alpha = _Adapter([{"symbol": "600519", "v": 1}])
    beta = _Adapter(exc=TimeoutError("down"))
    spec = _stitch_spec(
        ("alpha", "beta"), {"alpha": alpha, "beta": beta}, columns=("v", "w")
    )

    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.ok is True
    assert outcome.rows == [{"symbol": "600519", "v": 1}]
    assert outcome.stitched_from == ("alpha",)
    assert outcome.missing_columns == ("w",)
    assert outcome.degraded == ("beta",)
    assert [item["provider"] for item in outcome.attempts] == ["alpha", "beta"]
    assert outcome.attempts[1]["reason"] == "upstream"


def test_missing_columns_stay_null_in_the_rows_handed_to_write_local(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha")
    writes = []
    alpha = _Adapter([{"symbol": "600519", "a": 1}])
    spec = _stitch_spec(
        ("alpha",),
        {"alpha": alpha},
        columns=("a", "b"),
        write_local=lambda rows: writes.append([dict(row) for row in rows]),
    )

    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.ok is True, "有行即为部分成功"
    assert outcome.missing_columns == ("b",)
    assert outcome.column_sources == {"a": "alpha"}
    assert writes and writes[0][0]["a"] == 1
    assert writes[0][0].get("b") is None, "缺列落 NULL，不能是 0 或空串"


def test_write_local_is_called_once_per_adopted_source(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta,gamma")
    writes = []
    spec = _stitch_spec(
        ("alpha", "beta", "gamma"),
        {
            "alpha": _Adapter([{"symbol": "600519", "a": 1}]),
            "beta": _Adapter([{"symbol": "600519", "b": 2}]),
            "gamma": _Adapter([{"symbol": "600519", "c": 3}]),
        },
        columns=("a", "b", "c"),
        write_local=lambda rows: writes.append(len(rows)),
    )

    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.missing_columns == ()
    assert len(writes) == 3, "三个源各采纳一次；收尾不重复写"


def test_duplicate_keys_in_the_first_source_are_deduped(monkeypatch):
    """首源重复键先到为准；补齐落在唯一保留的那一行上，不再有补不到的副本。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    alpha = _Adapter([
        {"symbol": "600519", "v": 1},
        {"symbol": "600519", "w": 2},
    ])
    beta = _Adapter([{"symbol": "600519", "w": 9}])
    spec = _stitch_spec(("alpha", "beta"), {"alpha": alpha, "beta": beta}, columns=("v", "w"))

    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.rows == [{"symbol": "600519", "v": 1, "w": 9}]
    assert outcome.stitched_from == ("alpha", "beta")


def test_first_source_key_only_rows_stay_for_later_fills_but_are_not_persisted(monkeypatch):
    """首源只有键：行集保留给后续源补值，但空行不落库。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    writes = []
    alpha = _Adapter([{"symbol": "600519"}])
    beta = _Adapter([{"symbol": "600519", "v": 2}])
    spec = _stitch_spec(
        ("alpha", "beta"),
        {"alpha": alpha, "beta": beta},
        columns=("v",),
        write_local=lambda rows: writes.append([dict(row) for row in rows]),
    )

    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.ok is True
    assert outcome.rows == [{"symbol": "600519", "v": 2}]
    assert outcome.source == "alpha+beta"
    assert outcome.stitched_from == ("alpha", "beta")
    assert outcome.missing_columns == ()
    assert len(writes) == 1 and writes[0] == [{"symbol": "600519", "v": 2}], (
        "首源空行不落库，补上值后跟着第二次采纳一起写"
    )


def test_empty_key_is_treated_as_no_key(monkeypatch):
    """``key=()`` 没有行标识：按未声明 key 处理，首源整表返回，不塌成一行。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    alpha = _Adapter([{"symbol": "600519", "v": 1}, {"symbol": "000001", "v": 2}])
    beta = _Adapter([{"symbol": "300750", "v": 3}])
    spec = _stitch_spec(
        ("alpha", "beta"),
        {"alpha": alpha, "beta": beta},
        key=(),
        columns=("v",),
    )

    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.ok is True
    assert outcome.source == "alpha"
    assert len(outcome.rows) == 2
    assert outcome.stitched_from == ()
    assert beta.calls == 0


def test_key_none_keeps_first_source_whole_table_and_never_writes(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="alpha,beta")
    writes = []
    alpha = _Adapter([{"symbol": "600519", "a": 1}])
    beta = _Adapter([{"symbol": "000001", "a": 2}])
    spec = FieldSpec(
        name="demo",
        module="picker",
        sources=("alpha", "beta"),
        make_adapter=lambda source: {"alpha": alpha, "beta": beta}[source],
        write_local=lambda rows: writes.append(rows),
    )

    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.ok is True
    assert outcome.source == "alpha"
    assert outcome.rows == [{"symbol": "600519", "a": 1}]
    assert outcome.stitched_from == ()
    assert outcome.missing_columns == ()
    assert beta.calls == 0
    assert writes == [], "未声明 key 的字段不落库"


# ---------------------------------------------------------------------------
# 八、时间戳新鲜度判据（步 7d）
# ---------------------------------------------------------------------------

def _timestamp_tier(latest, expected="2026-11-28 15:00:00.000000"):
    return LocalTier(
        field="daily_kline",
        table="fusion_daily_kline",
        expected_key=lambda: expected,
        latest_key=lambda: latest,
        backfill=lambda start, end: 0,
        compare=lambda latest_value, expected_value: latest_value >= expected_value,
    )


def test_compare_none_keeps_the_business_key_equality_rule():
    tier, _ = _tier(expected="2026-11-28", latest="2026-11-28T15:00:00")
    assert tier.compare is None
    assert judge_freshness(tier).state == "stale", "默认判据仍是严格相等"


def test_timestamp_freshness_empty_when_timestamp_is_none():
    assert judge_freshness(_timestamp_tier(None)).state == "empty"


def test_timestamp_freshness_stale_before_the_expected_write_time():
    freshness = judge_freshness(_timestamp_tier("2026-11-28 14:59:59.000000"))
    assert freshness.state == "stale"
    assert freshness.local_latest == "2026-11-28 14:59:59.000000"


def test_timestamp_freshness_fresh_at_or_after_the_expected_write_time():
    assert judge_freshness(_timestamp_tier("2026-11-28 15:00:00.000000")).state == "fresh"
    assert judge_freshness(_timestamp_tier("2026-11-28 15:00:01.000000")).state == "fresh"


def test_non_canonical_timestamp_is_stale_and_logged(caplog):
    """时间戳不是定宽 26 字符格式时不靠字典序瞎判：按 stale 处理并留日志。"""
    tier = _timestamp_tier("2026-11-28T15:00:00")
    with caplog.at_level("WARNING", logger="fusion.adapters.local_tier"):
        freshness = judge_freshness(tier)
    assert freshness.state == "stale"
    assert "定宽格式" in caplog.text

    tier = _timestamp_tier("2026-11-28 15:00:00.000000", expected="2026-11-28T15:00:00")
    assert judge_freshness(tier).state == "stale", "expected 形状不符同样不能判 fresh"
