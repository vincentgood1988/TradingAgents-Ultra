"""卡H：配置上下文隔离（Q-04，contextvars）与回测结果内存治理（Q-05，TTL + 上限 1）。

两个作业并发时，各自的配置只在自己的上下文里；回测结果只留最近 1 条、3 小时过期，
过期读取按不存在处理并清掉，淘汰在并发下不抛异常。
"""

from __future__ import annotations

import asyncio
import threading
import time
import types
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest

from api.services import backtest_service
from tradingagents.dataflows import config as ta_config


def _iso(minutes_ago: float = 0, *, hours_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago, hours=hours_ago)).isoformat()


# ── Q-04：配置上下文 ──────────────────────────────────────────────────

def test_use_config_restores_previous_value_even_after_inner_set_config():
    """出口复位：作用域内再 set_config 叠加的值，退出时也必须一起丢弃。"""
    before = ta_config.get_config()
    with ta_config.use_config({"quick_think_llm": "job-scope-model"}):
        assert ta_config.get_config()["quick_think_llm"] == "job-scope-model"
        ta_config.set_config({"api_key": "sk-inside-scope"})
        assert ta_config.get_config()["api_key"] == "sk-inside-scope"
    after = ta_config.get_config()
    assert after == before
    assert after.get("api_key") != "sk-inside-scope"


def test_use_config_restores_on_exception():
    """异常出口同样复位：try/finally + Token.reset，不留「设了就忘」。"""
    before = ta_config.get_config()
    with pytest.raises(RuntimeError):
        with ta_config.use_config({"quick_think_llm": "boom-model"}):
            raise RuntimeError("boom")
    assert ta_config.get_config() == before


def test_set_config_stays_in_current_context_not_process_baseline():
    """set_config 只写当前上下文，另一个线程（新上下文）读到的仍是基线。"""
    baseline = ta_config.get_config()
    token = ta_config.set_config({"quick_think_llm": "context-only-model"})
    try:
        assert ta_config.get_config()["quick_think_llm"] == "context-only-model"
        seen: dict = {}
        worker = threading.Thread(target=lambda: seen.update(ta_config.get_config()))
        worker.start()
        worker.join()
        assert seen["quick_think_llm"] == baseline["quick_think_llm"]
    finally:
        ta_config.reset_config(token)
    assert ta_config.get_config() == baseline


def test_two_thread_jobs_keep_their_own_config():
    """两个线程作业交错读配置：各自读到的模型名与密钥互不串。"""
    job_a = {"quick_think_llm": "job-a-model", "api_key": "sk-job-a"}
    job_b = {"quick_think_llm": "job-b-model", "api_key": "sk-job-b"}
    barrier = threading.Barrier(2)
    observed: dict = {}

    def _job(name, cfg):
        with ta_config.use_config(cfg):
            barrier.wait(timeout=5)
            seen = []
            for _ in range(20):
                current = ta_config.get_config()
                seen.append((current["quick_think_llm"], current["api_key"]))
                time.sleep(0.001)
            observed[name] = seen

    threads = [
        threading.Thread(target=_job, args=("a", job_a)),
        threading.Thread(target=_job, args=("b", job_b)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert set(observed["a"]) == {("job-a-model", "sk-job-a")}
    assert set(observed["b"]) == {("job-b-model", "sk-job-b")}


def test_two_asyncio_jobs_keep_their_own_config():
    """两个协程作业共用事件循环：await 交错时各自读到自己的配置。"""
    job_a = {"quick_think_llm": "async-a-model", "api_key": "sk-async-a"}
    job_b = {"quick_think_llm": "async-b-model", "api_key": "sk-async-b"}

    async def _job(cfg, out):
        with ta_config.use_config(cfg):
            for _ in range(20):
                current = ta_config.get_config()
                out.append((current["quick_think_llm"], current["api_key"]))
                await asyncio.sleep(0.001)

    async def _scenario():
        seen_a: list = []
        seen_b: list = []
        await asyncio.gather(_job(job_a, seen_a), _job(job_b, seen_b))
        return seen_a, seen_b

    seen_a, seen_b = asyncio.run(_scenario())
    assert set(seen_a) == {("async-a-model", "sk-async-a")}
    assert set(seen_b) == {("async-b-model", "sk-async-b")}


def test_async_job_set_config_does_not_leak_into_sibling_job():
    """模拟 TradingAgentsGraph.__init__ 的 set_config：只落在本作业的任务上下文里。"""
    job_a = {"quick_think_llm": "graph-a-model", "api_key": "sk-graph-a"}
    job_b = {"quick_think_llm": "graph-b-model", "api_key": "sk-graph-b"}
    baseline = ta_config.get_config()

    async def _job(cfg, out):
        ta_config.set_config(cfg)
        for _ in range(10):
            current = ta_config.get_config()
            out.append((current["quick_think_llm"], current["api_key"]))
            await asyncio.sleep(0)

    async def _scenario():
        seen_a: list = []
        seen_b: list = []
        await asyncio.gather(_job(job_a, seen_a), _job(job_b, seen_b))
        return seen_a, seen_b

    seen_a, seen_b = asyncio.run(_scenario())
    assert set(seen_a) == {("graph-a-model", "sk-graph-a")}
    assert set(seen_b) == {("graph-b-model", "sk-graph-b")}
    assert ta_config.get_config() == baseline


def test_run_job_inner_activates_and_resets_config(monkeypatch):
    """作业入口设置配置、出口复位：dry_run 结束回到进入前的上下文。"""
    from api import main as api_main
    from api.job_store import InMemoryJobStore

    before = ta_config.get_config()
    job_config = dict(before)
    job_config["quick_think_llm"] = "job-config-model"
    job_config["api_key"] = "sk-job-config"

    @contextmanager
    def _dummy_db():
        yield types.SimpleNamespace(commit=lambda: None)

    seen: dict = {}

    def _capture_event(job_id, event, data):
        if event == "job.completed":
            seen["config"] = ta_config.get_config()

    monkeypatch.setattr(api_main, "_job_store_instance", InMemoryJobStore())
    monkeypatch.setattr(api_main, "get_db_ctx", _dummy_db)
    monkeypatch.setattr(api_main.report_service, "init_report", lambda **kwargs: None)
    monkeypatch.setattr(api_main.report_service, "update_report_partial", lambda *args, **kwargs: None)
    monkeypatch.setattr(api_main, "_build_runtime_config", lambda *args, **kwargs: dict(job_config))
    monkeypatch.setattr(api_main, "_emit_job_event", _capture_event)
    monkeypatch.setattr(api_main._shared_data_collector, "evict", lambda *args, **kwargs: None)

    request = api_main.AnalyzeRequest(symbol="600519.SH", trade_date="2026-11-07", dry_run=True)
    asyncio.run(api_main._run_job_inner("job-cardh-reset", request))

    assert seen["config"]["quick_think_llm"] == "job-config-model"
    assert seen["config"]["api_key"] == "sk-job-config"
    assert ta_config.get_config() == before


# ── Q-05：回测结果 TTL + 上限 1 ──────────────────────────────────────

@pytest.fixture(autouse=True)
def _clean_backtest_jobs():
    with backtest_service._lock:
        backtest_service._backtest_jobs.clear()
    try:
        yield
    finally:
        with backtest_service._lock:
            backtest_service._backtest_jobs.clear()


def test_backtest_keeps_only_latest_result():
    """连续写入 3 条结果，只保留最近 1 条。"""
    now = datetime.now(timezone.utc)
    for index in range(3):
        stamp = (now - timedelta(seconds=3 - index)).isoformat()
        backtest_service._set(
            f"job-{index}",
            status="completed",
            created_at=stamp,
            finished_at=stamp,
        )

    assert list(backtest_service._backtest_jobs) == ["job-2"]
    assert backtest_service.get_job("job-2")["status"] == "completed"


def test_backtest_running_job_is_not_evicted_by_result_cap():
    """上限只裁已有结果，运行中的作业不被别的结果淘汰。"""
    now = _iso()
    backtest_service._set("old-done", status="completed", created_at=now, finished_at=now)
    backtest_service._set("running", status="running", created_at=now)
    backtest_service._set("new-done", status="completed", created_at=now, finished_at=now)

    assert set(backtest_service._backtest_jobs) == {"running", "new-done"}


def test_backtest_expired_result_reads_as_missing_and_is_removed():
    """4 小时前的结果按不存在处理，读取时顺手清掉；新鲜结果不受影响。"""
    stale = _iso(hours_ago=4)
    fresh = _iso(hours_ago=1)
    with backtest_service._lock:
        backtest_service._backtest_jobs["stale"] = {
            "job_id": "stale",
            "status": "completed",
            "created_at": stale,
            "finished_at": stale,
        }
        backtest_service._backtest_jobs["fresh"] = {
            "job_id": "fresh",
            "status": "completed",
            "created_at": fresh,
            "finished_at": fresh,
        }

    assert backtest_service.get_job("stale") is None
    assert "stale" not in backtest_service._backtest_jobs
    assert backtest_service.get_job("fresh") is not None


def test_backtest_prune_under_concurrent_access_does_not_raise():
    """并发写入/读取/淘汰：不加锁外读，不抛 KeyError，最终仍不超过 1 条结果。"""
    errors: list = []
    start = threading.Barrier(4)

    def _writer(worker: int):
        try:
            start.wait(timeout=5)
            for index in range(30):
                stamp = _iso(minutes_ago=index)
                backtest_service._set(
                    f"w{worker}-{index}",
                    status="completed",
                    created_at=stamp,
                    finished_at=stamp,
                )
        except Exception as exc:  # noqa: BLE001 - 断言用，收集任何异常
            errors.append(exc)

    def _reader():
        try:
            start.wait(timeout=5)
            for index in range(30):
                backtest_service.get_job(f"w0-{index}")
                backtest_service.list_jobs()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=_writer, args=(0,)),
        threading.Thread(target=_writer, args=(1,)),
        threading.Thread(target=_writer, args=(2,)),
        threading.Thread(target=_reader),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(backtest_service._backtest_jobs) <= backtest_service.BACKTEST_MAX_RESULTS
