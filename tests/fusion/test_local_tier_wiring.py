"""本地第 0 级接后台补库的验收：新鲜零投递、陈旧投递一次、本次仍按链取数、投递不阻塞。"""

from __future__ import annotations

import asyncio

import pytest

from fusion.adapters import field_executor as field_executor_mod
from fusion.adapters.field_executor import fetch_field
from fusion.adapters.field_spec import FieldSpec
from fusion.adapters.local_tier import LocalTier
from fusion.config import loader as config_loader
from fusion.config.loader import FusionConfig

TODAY = "2026-11-28"
YESTERDAY = "2026-11-27"


def _pin_config(monkeypatch, chain="alpha"):
    config = FusionConfig({"FUSION_DATA_CHAIN": chain})
    monkeypatch.setattr(config_loader, "_CONFIG_CACHE", config)
    return config


def _tier(field="daily_kline", latest=TODAY):
    calls = []

    def backfill(start, end):
        calls.append((start, end))
        return 0

    tier = LocalTier(
        field=field,
        table=f"t_{field}",
        expected_key=lambda: TODAY,
        latest_key=lambda: latest,
        backfill=backfill,
    )
    return tier, calls


class _Adapter:
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def fetch(self, ctx):
        self.calls += 1
        return self.rows


class _ManualExecutor:
    """受控执行器：只收下任务，由用例决定何时执行，用来钉住「投递不执行任务体」。"""

    def __init__(self):
        self.jobs = []

    def submit(self, job):
        self.jobs.append(job)
        return job


def _spec(tier, adapters, *, reader=None, policy=None):
    return FieldSpec(
        name="demo",
        module="picker",
        sources=tuple(adapters),
        make_adapter=lambda source: adapters[source],
        local_tier=tier,
        read_local=reader,
        breaker=policy,
    )


def _scheduler():
    """真实调度器 + 受控执行器：任务只入队，用例自己决定何时执行。"""
    from fusion.market.backfill_scheduler import BackfillScheduler

    executor = _ManualExecutor()
    return BackfillScheduler(executor=executor), executor


def test_fresh_local_returns_rows_with_zero_network_and_zero_submit(monkeypatch):
    _pin_config(monkeypatch)
    tier, calls = _tier(latest=TODAY)
    network = _Adapter([{"tag": "network"}])
    scheduler, executor = _scheduler()
    spec = _spec(tier, {"alpha": network}, reader=lambda ctx: [{"tag": "local"}])

    outcome = asyncio.run(fetch_field(spec, {"backfill_scheduler": scheduler}))

    assert outcome.ok is True
    assert outcome.source == "local"
    assert outcome.rows == [{"tag": "local"}]
    assert network.calls == 0
    assert calls == []
    assert executor.jobs == []


def test_stale_local_submits_once_then_returns_chain_result(monkeypatch):
    _pin_config(monkeypatch)
    tier, calls = _tier(latest=YESTERDAY)
    network = _Adapter([{"tag": "network"}])
    scheduler, executor = _scheduler()
    reader_calls = []
    spec = _spec(
        tier,
        {"alpha": network},
        reader=lambda ctx: reader_calls.append(1) or [{"tag": "local"}],
    )

    outcome = asyncio.run(fetch_field(spec, {"backfill_scheduler": scheduler}))

    assert outcome.ok is True
    assert outcome.source == "alpha", "本次仍按链取数并返回链结果"
    assert outcome.rows == [{"tag": "network"}]
    assert reader_calls == [], "陈旧时不读本地"
    assert len(executor.jobs) == 1
    assert scheduler.is_running("daily_kline") is True, "补数只投递，未在本轮执行"
    assert outcome.attempts[0] == {
        "provider": "local",
        "ok": False,
        "reason": "stale",
        "backfill_scheduled": True,
    }
    assert calls == []


def test_stale_local_submits_the_gap_between_local_latest_and_expected(monkeypatch):
    _pin_config(monkeypatch)
    tier, calls = _tier(latest=YESTERDAY)
    scheduler, executor = _scheduler()
    spec = _spec(tier, {"alpha": _Adapter([{"tag": "network"}])})

    asyncio.run(fetch_field(spec, {"backfill_scheduler": scheduler}))
    executor.jobs[0]()

    assert calls == [(YESTERDAY, TODAY)]


def test_empty_local_also_submits_for_the_expected_day(monkeypatch):
    _pin_config(monkeypatch)
    tier, calls = _tier(latest=None)
    scheduler, executor = _scheduler()
    spec = _spec(tier, {"alpha": _Adapter([{"tag": "network"}])})

    outcome = asyncio.run(fetch_field(spec, {"backfill_scheduler": scheduler}))
    assert outcome.attempts[0] == {
        "provider": "local",
        "ok": False,
        "reason": "empty",
        "backfill_scheduled": True,
    }

    executor.jobs[0]()
    assert calls == [(TODAY, TODAY)]


def test_backfill_submission_does_not_block_the_chain(monkeypatch):
    """投递只入队就返回：fetch_field 回来时补数任务体一次都没跑。"""
    _pin_config(monkeypatch)
    tier, calls = _tier(latest=YESTERDAY)
    scheduler, executor = _scheduler()
    spec = _spec(tier, {"alpha": _Adapter([{"tag": "network"}])})

    outcome = asyncio.run(fetch_field(spec, {"backfill_scheduler": scheduler}))

    assert outcome.ok is True and outcome.source == "alpha"
    assert calls == [], "本次取数不等补数，任务体未执行"
    assert len(executor.jobs) == 1
    assert scheduler.is_running("daily_kline") is True

    executor.jobs[0]()
    assert calls == [(YESTERDAY, TODAY)]
    assert scheduler.is_running("daily_kline") is False


def test_missing_ctx_scheduler_uses_the_process_shared_default(monkeypatch):
    """``ctx`` 未注入 scheduler 时落到进程内共享调度器，不是不投递。"""
    _pin_config(monkeypatch)
    from fusion.market import backfill_scheduler as backfill_mod

    scheduler, executor = _scheduler()
    monkeypatch.setattr(backfill_mod, "default_scheduler", lambda: scheduler)
    tier, _ = _tier(latest=YESTERDAY)
    spec = _spec(tier, {"alpha": _Adapter([{"tag": "network"}])})

    outcome = asyncio.run(fetch_field(spec, {}))

    assert outcome.attempts[0]["backfill_scheduled"] is True
    assert len(executor.jobs) == 1


def test_all_sources_fail_still_returns_local_attempt_first(monkeypatch):
    _pin_config(monkeypatch)
    tier, _ = _tier(latest=YESTERDAY)
    scheduler, _ = _scheduler()
    failing = _Adapter([])
    spec = _spec(tier, {"alpha": failing})

    outcome = asyncio.run(fetch_field(spec, {"backfill_scheduler": scheduler}))

    assert outcome.ok is False
    assert [item["reason"] for item in outcome.attempts] == ["stale", "empty"]
    assert outcome.degraded == ("alpha",)


def test_ensure_local_fresh_error_still_degrades_to_the_chain(monkeypatch):
    """投递路径自己抛异常时沿用既有降级：记 reason 后走链，不新增抛出点。"""
    _pin_config(monkeypatch)

    def _boom(tier, *, scheduler=None):
        raise OSError("scheduler down")

    monkeypatch.setattr(field_executor_mod, "ensure_local_fresh", _boom)
    tier, _ = _tier(latest=YESTERDAY)
    network = _Adapter([{"tag": "network"}])
    spec = _spec(tier, {"alpha": network})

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
