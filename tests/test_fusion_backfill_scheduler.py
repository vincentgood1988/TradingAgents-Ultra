"""收盘后回补调度：任务注册、字段级防重入、非阻塞投递与当日跳过。"""

from __future__ import annotations

import threading
import time
from datetime import datetime

import pytest

from fusion.adapters.field_spec import FieldSpec
from fusion.adapters.local_tier import LocalTier, ensure_local_fresh, judge_freshness


class _LazyBackfillScheduler:
    """延迟导入被测模块：pytest 收集阶段不向底座全局注册表登记任务类型。

    ``fusion.market.backfill_scheduler`` 导入即登记 ``fusion_market_daily_backfill``。
    若在测试模块导入期就登记，会污染同一次 pytest 会话里 ``tests/fusion`` 的两条
    「任务类型集合恰好等于派发表」断言。测试仍覆盖「导入即登记」，由
    :func:`test_import_registers_task_type_once` 在用例执行期验证。
    """

    _module = None

    def load(self):
        if self._module is None:
            from fusion.market import backfill_scheduler as module

            self._module = module
        return self._module

    def __getattr__(self, name):
        # pytest 会逐个探测模块全局对象的 ``__test__`` 等 dunder 属性；这里若不拦，
        # 探测本身就会触发导入，等于又回到「收集期登记」。dunder 一律按不存在处理。
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(self.load(), name)


bs = _LazyBackfillScheduler()


@pytest.fixture(scope="module", autouse=True)
def _restore_task_registry():
    """本模块用例结束后把全局任务注册表还原，避免影响同会话的其它测试模块。"""

    import scheduler as base_scheduler

    original = dict(base_scheduler.TASK_HANDLERS)
    yield
    base_scheduler.TASK_HANDLERS.clear()
    base_scheduler.TASK_HANDLERS.update(original)


class _ManualExecutor:
    """受控执行器：只收下任务，由测试决定何时执行。"""

    def __init__(self) -> None:
        self.jobs = []

    def submit(self, job):
        self.jobs.append(job)
        return job


class _BrokenExecutor:
    """执行器自己挂了：投递这一步就失败。"""

    def submit(self, job):
        raise RuntimeError("executor down")


def _tier(name="daily_kline", expected="2026-11-28", latest="2026-11-28", worker=None):
    calls = []

    def backfill(start, end):
        calls.append((start, end))
        return 0 if worker is None else worker(start, end)

    tier = LocalTier(
        field=name,
        table=f"t_{name}",
        expected_key=lambda: expected,
        latest_key=lambda: latest,
        backfill=backfill,
    )
    return tier, calls


def _spec(name, tier):
    return FieldSpec(
        name=name,
        module="market",
        sources=(),
        make_adapter=lambda source: None,
        local_tier=tier,
    )


@pytest.fixture
def registry(monkeypatch):
    """用局部字段表替换全局注册表，测试之间互不污染。"""

    module = bs.load()
    specs = {}
    monkeypatch.setattr(module, "registered_fields", lambda: tuple(specs))
    monkeypatch.setattr(module, "get_field", lambda name: specs[name])

    def add(spec):
        specs[spec.name] = spec
        return spec

    return add


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# ---------------------------------------------------------------------------
# 一、任务类型注册
# ---------------------------------------------------------------------------

def test_task_type_is_prefixed():
    assert bs.TASK_TYPE.startswith("fusion_")


def test_register_uses_base_style_registry():
    class _Registry:
        def __init__(self):
            self.calls = []

        def register_task_handler(self, task_type, handler):
            self.calls.append((task_type, handler))
            return handler

    registry = _Registry()
    assert bs.register(registry) is registry
    assert registry.calls == [(bs.TASK_TYPE, bs.run_daily)]


def test_import_registers_task_type_once():
    import scheduler as base_scheduler

    assert base_scheduler.get_task_handler(bs.TASK_TYPE) is bs.run_daily


def test_importing_the_api_router_registers_the_task_type():
    """生产进程加载接口层时导入本模块：不需要另有代码显式调用 register()。"""
    import importlib

    import scheduler as base_scheduler

    importlib.import_module("api.fusion.router")
    assert base_scheduler.get_task_handler(bs.TASK_TYPE) is bs.run_daily


def _at(hour, minute=0):
    return datetime(2026, 11, 30, hour, minute)


def test_window_and_interval_are_written_down_not_configured(monkeypatch):
    from fusion import config as config_mod

    def _forbidden(*args, **kwargs):
        raise AssertionError("回补时点写死在代码里，不许读配置")

    monkeypatch.setattr(config_mod, "get_config", _forbidden)
    assert bs.daily_interval() == 86400
    assert bs.daily_windows() == (((16, 30), (23, 59)),)


def test_register_injects_the_window_and_interval_resolvers():
    from scheduler import fusion_dispatch

    bs.register()
    assert fusion_dispatch.WINDOW_RESOLVERS[bs.TASK_TYPE] is bs.daily_windows
    assert fusion_dispatch.INTERVAL_RESOLVERS[bs.TASK_TYPE] is bs.daily_interval


def test_backfill_is_due_only_inside_the_after_close_window():
    from scheduler import fusion_dispatch

    bs.register()
    assert bs.TASK_TYPE in fusion_dispatch.DISPATCH_TABLE
    assert fusion_dispatch.is_due(bs.TASK_TYPE, _at(16, 29)) is False
    assert fusion_dispatch.is_due(bs.TASK_TYPE, _at(16, 30)) is True
    assert fusion_dispatch.is_due(bs.TASK_TYPE, _at(23, 59)) is True
    assert fusion_dispatch.is_due(bs.TASK_TYPE, _at(0, 0)) is False


def test_dispatcher_hands_the_task_to_the_base_registry_in_the_window(mysql_scratch):
    """真派发器按窗口把任务交出去：16:29 不派，16:30 派。"""
    from scheduler import fusion_dispatch

    bs.register()
    engine = mysql_scratch("dispatch-window")
    seen = []

    def runner(task_type):
        seen.append(task_type)
        return {"status": "success"}

    early = fusion_dispatch.dispatch_due_tasks(_at(16, 29), runner=runner, engine=engine)
    assert bs.TASK_TYPE not in seen
    assert bs.TASK_TYPE not in [item["task_type"] for item in early]

    seen.clear()
    on_time = fusion_dispatch.dispatch_due_tasks(_at(16, 30), runner=runner, engine=engine)
    assert bs.TASK_TYPE in seen
    assert bs.TASK_TYPE in [item["task_type"] for item in on_time]


# ---------------------------------------------------------------------------
# 二、防重入与非阻塞
# ---------------------------------------------------------------------------

def test_same_field_reuses_running_job_and_runs_once():
    executor = _ManualExecutor()
    scheduler = bs.BackfillScheduler(executor=executor)
    tier, calls = _tier()

    assert scheduler.submit(tier, "2026-11-27", "2026-11-28") == bs.SUBMIT_SUBMITTED
    assert scheduler.submit(tier, "2026-11-27", "2026-11-28") == bs.SUBMIT_REUSED

    assert len(executor.jobs) == 1, "同字段重复投递不许再排一个任务"
    assert scheduler.status("daily_kline")["reused"] == 1

    executor.jobs[0]()
    assert calls == [("2026-11-27", "2026-11-28")], "任务体只执行一次"
    status = scheduler.status("daily_kline")
    assert status["state"] == bs.STATE_DONE
    assert scheduler.is_running("daily_kline") is False


def test_different_fields_are_independent():
    executor = _ManualExecutor()
    scheduler = bs.BackfillScheduler(executor=executor)
    daily, _ = _tier("daily_kline")
    flow, _ = _tier("fund_flow")

    assert scheduler.submit(daily, "a", "b") == bs.SUBMIT_SUBMITTED
    assert scheduler.submit(flow, "a", "b") == bs.SUBMIT_SUBMITTED
    assert len(executor.jobs) == 2


def test_submit_returns_before_worker_finishes():
    started = threading.Event()
    release = threading.Event()

    def worker(start, end):
        started.set()
        release.wait(5)
        return 1

    tier, _ = _tier(worker=worker)
    scheduler = bs.BackfillScheduler()

    begin = time.monotonic()
    outcome = scheduler.submit(tier, "2026-11-27", "2026-11-28")
    elapsed = time.monotonic() - begin

    assert outcome == bs.SUBMIT_SUBMITTED
    assert elapsed < 1.0, "投递必须立即返回，不等待任务体"
    assert started.wait(2), "后台任务应当真的跑起来"
    assert scheduler.status("daily_kline")["state"] == bs.STATE_RUNNING

    release.set()
    assert _wait_until(lambda: not scheduler.is_running("daily_kline"))
    assert scheduler.status("daily_kline")["state"] == bs.STATE_DONE


def test_worker_failure_is_recorded_not_raised():
    executor = _ManualExecutor()
    scheduler = bs.BackfillScheduler(executor=executor)

    def boom(start, end):
        raise RuntimeError("db down")

    tier, _ = _tier(worker=boom)
    assert scheduler.submit(tier, "a", "b") == bs.SUBMIT_SUBMITTED

    executor.jobs[0]()  # 不抛

    status = scheduler.status("daily_kline")
    assert status["state"] == bs.STATE_FAILED
    assert "RuntimeError" in status["error"]
    assert "db down" in status["error"]
    assert scheduler.is_running("daily_kline") is False

    # 失败后释放字段，下一次仍可投递。
    assert scheduler.submit(tier, "a", "b") == bs.SUBMIT_SUBMITTED


def test_executor_rejection_is_recorded_not_raised():
    scheduler = bs.BackfillScheduler(executor=_BrokenExecutor())
    tier, _ = _tier()

    assert scheduler.submit(tier, "a", "b") == bs.SUBMIT_FAILED
    status = scheduler.status("daily_kline")
    assert status["state"] == bs.STATE_FAILED
    assert "executor down" in status["error"]
    assert scheduler.is_running("daily_kline") is False


def test_unknown_field_status_is_idle():
    scheduler = bs.BackfillScheduler(executor=_ManualExecutor())
    assert scheduler.status("never_seen") == {
        "field": "never_seen",
        "state": bs.STATE_IDLE,
        "submitted_at": None,
        "finished_at": None,
        "result": None,
        "error": None,
        "reused": 0,
    }


# ---------------------------------------------------------------------------
# 三、当日回补：fresh 跳过，stale / empty 投递
# ---------------------------------------------------------------------------

def test_run_daily_skips_field_that_already_has_today(registry):
    executor = _ManualExecutor()
    scheduler = bs.BackfillScheduler(executor=executor)
    tier, calls = _tier(latest="2026-11-28")
    registry(_spec("daily_kline", tier))

    summary = bs.run_daily(scheduler=scheduler)

    assert summary["fresh"] == ["daily_kline"]
    assert summary["submitted"] == []
    assert executor.jobs == [], "当日已有数据不许投递"
    assert calls == []


def test_run_daily_submits_stale_field_with_local_latest_start(registry):
    executor = _ManualExecutor()
    scheduler = bs.BackfillScheduler(executor=executor)
    tier, calls = _tier(latest="2026-11-27")
    registry(_spec("daily_kline", tier))

    summary = bs.run_daily(scheduler=scheduler)

    assert summary["submitted"] == ["daily_kline"]
    assert len(executor.jobs) == 1
    executor.jobs[0]()
    assert calls == [("2026-11-27", "2026-11-28")]


def test_run_daily_submits_empty_field_for_expected_day_only(registry):
    executor = _ManualExecutor()
    scheduler = bs.BackfillScheduler(executor=executor)
    tier, calls = _tier(latest=None)
    registry(_spec("daily_kline", tier))

    summary = bs.run_daily(scheduler=scheduler)

    assert summary["submitted"] == ["daily_kline"]
    executor.jobs[0]()
    assert calls == [("2026-11-28", "2026-11-28")]


def test_run_daily_skips_field_without_local_tier(registry):
    executor = _ManualExecutor()
    scheduler = bs.BackfillScheduler(executor=executor)
    registry(_spec("spot", None))

    summary = bs.run_daily(scheduler=scheduler)

    assert summary["no_local_tier"] == ["spot"]
    assert summary["fields"] == 0
    assert executor.jobs == []


def test_run_daily_isolates_one_broken_field(registry):
    executor = _ManualExecutor()
    scheduler = bs.BackfillScheduler(executor=executor)

    def broken_key():
        raise OSError("local db down")

    broken = LocalTier(
        field="broken",
        table="t_broken",
        expected_key=broken_key,
        latest_key=lambda: None,
        backfill=lambda start, end: 0,
    )
    healthy, _ = _tier("daily_kline", latest="2026-11-27")
    registry(_spec("broken", broken))
    registry(_spec("daily_kline", healthy))

    summary = bs.run_daily(scheduler=scheduler)

    assert [item["field"] for item in summary["failed"]] == ["broken"]
    assert summary["submitted"] == ["daily_kline"]
    assert len(executor.jobs) == 1


# ---------------------------------------------------------------------------
# 三之二、回执状态：底座派发按 status 落库
# ---------------------------------------------------------------------------

def test_run_daily_reports_success_status(registry):
    from scheduler.fusion_dispatch import dispatch_status

    executor = _ManualExecutor()
    scheduler = bs.BackfillScheduler(executor=executor)
    tier, _ = _tier(latest="2026-11-27")
    registry(_spec("daily_kline", tier))

    summary = bs.run_daily(scheduler=scheduler)

    assert summary["status"] == "success"
    assert dispatch_status(summary["status"]) == "success", "回执状态必须在派发白名单内"


def test_run_daily_reports_skipped_when_no_fields(registry):
    from scheduler.fusion_dispatch import dispatch_status

    summary = bs.run_daily(scheduler=bs.BackfillScheduler(executor=_ManualExecutor()))

    assert summary["status"] == "skipped"
    assert dispatch_status(summary["status"]) == "skipped"


def test_run_daily_reports_degraded_when_field_fails(registry):
    from scheduler.fusion_dispatch import dispatch_status

    def broken_key():
        raise OSError("local db down")

    broken = LocalTier(
        field="broken",
        table="t_broken",
        expected_key=broken_key,
        latest_key=lambda: None,
        backfill=lambda start, end: 0,
    )
    registry(_spec("broken", broken))
    summary = bs.run_daily(scheduler=bs.BackfillScheduler(executor=_ManualExecutor()))

    assert summary["status"] == "degraded"
    assert dispatch_status(summary["status"]) == "degraded"


# ---------------------------------------------------------------------------
# 四、ensure_local_fresh：判定不变，落后才投递
# ---------------------------------------------------------------------------

def test_judge_freshness_stays_pure():
    tier, calls = _tier()
    verdict = judge_freshness(tier)
    assert verdict.state == "fresh"
    assert verdict.backfill_scheduled is False
    assert calls == []


def test_ensure_local_fresh_fresh_does_not_submit():
    executor = _ManualExecutor()
    scheduler = bs.BackfillScheduler(executor=executor)
    tier, calls = _tier()

    verdict = ensure_local_fresh(tier, scheduler=scheduler)

    assert verdict.state == "fresh"
    assert verdict.backfill_scheduled is False
    assert executor.jobs == []
    assert calls == []


def test_ensure_local_fresh_stale_submits_and_returns_immediately():
    executor = _ManualExecutor()
    scheduler = bs.BackfillScheduler(executor=executor)
    tier, calls = _tier(latest="2026-11-27")

    verdict = ensure_local_fresh(tier, scheduler=scheduler)

    assert verdict.state == "stale"
    assert verdict.local_latest == "2026-11-27"
    assert verdict.backfill_scheduled is True
    assert len(executor.jobs) == 1
    assert calls == [], "投递立即返回，不执行任务体"

    executor.jobs[0]()
    assert calls == [("2026-11-27", "2026-11-28")]


def test_ensure_local_fresh_empty_submits_expected_day():
    executor = _ManualExecutor()
    scheduler = bs.BackfillScheduler(executor=executor)
    tier, calls = _tier(latest=None)

    verdict = ensure_local_fresh(tier, scheduler=scheduler)

    assert verdict.state == "empty"
    assert verdict.backfill_scheduled is True
    executor.jobs[0]()
    assert calls == [("2026-11-28", "2026-11-28")]


def test_ensure_local_fresh_reuses_running_job():
    executor = _ManualExecutor()
    scheduler = bs.BackfillScheduler(executor=executor)
    tier, _ = _tier(latest="2026-11-27")

    first = ensure_local_fresh(tier, scheduler=scheduler)
    second = ensure_local_fresh(tier, scheduler=scheduler)

    assert first.backfill_scheduled is True
    assert second.backfill_scheduled is True, "已有任务在跑也算补数在途"
    assert len(executor.jobs) == 1
