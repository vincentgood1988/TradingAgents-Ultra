"""批量分析编排验收：并发上限、失败隔离、超时与进度聚合。"""

from __future__ import annotations

import asyncio
import inspect

import pytest

from fusion.batch.runner import (
    DEFAULT_PER_SYMBOL_TIMEOUT,
    BatchAnalysisRunner,
    extract_report_id,
    resolve_max_concurrent,
)


class FakeStore:
    def __init__(self, statuses=None, completed_after=1):
        self.statuses = statuses or {}
        self.completed_after = completed_after
        self.calls = 0

    def lookup(self, job_id):
        self.calls += 1
        status = self.statuses.get(job_id, "running")
        if status == "running" and self.calls >= self.completed_after:
            return {"status": "completed", "result": {"report_id": f"report-{job_id}"}}
        return {"status": status, "job_id": job_id}


def _runner(store, progress=None, max_concurrent=2, submit=None, timeout=5.0):
    async def default_submit(symbol, trade_date):
        return f"job-{symbol}"

    return BatchAnalysisRunner(
        submit=submit or default_submit,
        job_lookup=store.lookup,
        on_progress=progress,
        max_concurrent=max_concurrent,
        per_symbol_timeout=timeout,
        poll_interval=0.01,
    )


def test_parallel_run_aggregates_summary():
    store = FakeStore()
    progress = []
    runner = _runner(store, progress=lambda item: progress.append(item), max_concurrent=3)
    summary = asyncio.run(runner.run(["600519", "300750", "601899"]))
    payload = summary.to_dict()
    assert payload["total"] == 3
    assert payload["success"] == 3
    assert payload["failed"] == 0
    assert payload["failed_stocks"] == []
    assert payload["mode"] == "parallel"
    assert payload["max_concurrent"] == 3
    assert [item["symbol"] for item in payload["results"]] == ["600519", "300750", "601899"]
    assert progress[-1]["done"] == 3
    assert payload["results"][0]["report_id"] == "report-job-600519"


def test_concurrency_never_exceeds_limit():
    state = {"inflight": 0, "peak": 0}

    async def submit(symbol, trade_date):
        state["inflight"] += 1
        state["peak"] = max(state["peak"], state["inflight"])
        await asyncio.sleep(0.02)
        state["inflight"] -= 1
        return f"job-{symbol}"

    runner = _runner(FakeStore(), max_concurrent=2, submit=submit)
    summary = asyncio.run(runner.run(["600519", "300750", "601899", "600000"]))
    assert summary.success == 4
    assert state["peak"] <= 2


def test_sequential_mode_runs_one_at_a_time():
    state = {"inflight": 0, "peak": 0}

    async def submit(symbol, trade_date):
        state["inflight"] += 1
        state["peak"] = max(state["peak"], state["inflight"])
        await asyncio.sleep(0.01)
        state["inflight"] -= 1
        return f"job-{symbol}"

    runner = _runner(FakeStore(), max_concurrent=4, submit=submit)
    summary = asyncio.run(runner.run(["600519", "300750", "601899"], mode="sequential"))
    assert summary.mode == "sequential"
    assert summary.max_concurrent == 1
    assert state["peak"] == 1


def test_failed_symbol_does_not_break_the_batch():
    async def submit(symbol, trade_date):
        if symbol == "300750":
            raise RuntimeError("作业提交被拒")
        return f"job-{symbol}"

    store = FakeStore(statuses={"job-601899": "failed"})
    runner = _runner(store, submit=submit)
    summary = asyncio.run(runner.run(["600519", "300750", "601899"]))
    assert summary.success == 1
    assert summary.failed == 2
    assert set(summary.failed_stocks) == {"300750", "601899"}
    failed = {item.symbol: item for item in summary.results if item.status == "failed"}
    assert "作业提交被拒" in (failed["300750"].error or "")


def test_stuck_job_times_out():
    store = FakeStore(statuses={"job-600519": "running"})
    store.lookup = lambda job_id: {"status": "running"}
    runner = BatchAnalysisRunner(
        submit=_runner(FakeStore())._submit,
        job_lookup=store.lookup,
        max_concurrent=1,
        per_symbol_timeout=0.05,
        poll_interval=0.01,
    )
    summary = asyncio.run(runner.run(["600519"]))
    assert summary.failed == 1
    assert "超时" in (summary.results[0].error or "")


def test_default_per_symbol_timeout_is_500():
    assert DEFAULT_PER_SYMBOL_TIMEOUT == 500.0


def test_runner_default_timeout_follows_constant():
    default = inspect.signature(BatchAnalysisRunner.__init__).parameters["per_symbol_timeout"].default
    assert default == DEFAULT_PER_SYMBOL_TIMEOUT == 500.0


def test_api_default_timeout_follows_constant():
    from api.fusion.batch import BatchAnalyzeRequest

    assert BatchAnalyzeRequest().timeout_sec == DEFAULT_PER_SYMBOL_TIMEOUT


def test_timeout_message_carries_configured_seconds():
    runner = BatchAnalysisRunner(
        submit=_runner(FakeStore())._submit,
        job_lookup=lambda job_id: {"status": "running"},
        max_concurrent=1,
        per_symbol_timeout=1.0,
        poll_interval=0.01,
    )
    summary = asyncio.run(runner.run(["600519"]))
    assert summary.results[0].error == "分析超时（1 秒）"


def test_missing_job_is_reported_as_failure():
    runner = BatchAnalysisRunner(
        submit=_runner(FakeStore())._submit,
        job_lookup=lambda job_id: {},
        max_concurrent=1,
        per_symbol_timeout=1.0,
        poll_interval=0.01,
    )
    summary = asyncio.run(runner.run(["600519"]))
    assert summary.results[0].error == "作业不存在"


def test_progress_payload_carries_failure_reason():
    async def submit(symbol, trade_date):
        raise RuntimeError("作业提交被拒")

    progress = []
    runner = BatchAnalysisRunner(
        submit=submit,
        job_lookup=lambda job_id: {},
        on_progress=progress.append,
        max_concurrent=1,
        per_symbol_timeout=1.0,
        poll_interval=0.01,
    )
    asyncio.run(runner.run(["000001"]))
    assert progress[-1]["status"] == "failed"
    assert "作业提交被拒" in (progress[-1].get("error") or "")


def test_result_items_always_carry_error_text():
    async def submit(symbol, trade_date):
        if symbol == "000001":
            raise RuntimeError("作业提交被拒")
        return f"job-{symbol}"

    def job_lookup(job_id):
        if job_id == "job-600519":
            return {"status": "completed"}
        return {"status": "failed"}

    runner = BatchAnalysisRunner(
        submit=submit,
        job_lookup=job_lookup,
        max_concurrent=3,
        per_symbol_timeout=1.0,
        poll_interval=0.01,
    )
    payload = asyncio.run(runner.run(["000001", "600519", "601899"])).to_dict()
    items = {item["symbol"]: item for item in payload["results"]}
    assert all("error" in item for item in payload["results"])
    assert "作业提交被拒" in items["000001"]["error"]
    assert items["600519"]["error"] is None
    assert items["601899"]["error"] == "无失败原因"


def test_progress_callback_errors_are_swallowed():
    def boom(payload):
        raise RuntimeError("前端断线")

    runner = _runner(FakeStore(), progress=boom, max_concurrent=1)
    summary = asyncio.run(runner.run(["600519"]))
    assert summary.success == 1


def test_trade_date_is_forwarded_to_submit():
    seen = {}

    async def submit(symbol, trade_date):
        seen["trade_date"] = trade_date
        return f"job-{symbol}"

    runner = _runner(FakeStore(), submit=submit)
    asyncio.run(runner.run(["600519"], trade_date="2026-10-20"))
    assert seen["trade_date"] == "2026-10-20"


def test_blank_symbols_are_ignored():
    runner = _runner(FakeStore(), max_concurrent=1)
    summary = asyncio.run(runner.run(["600519", " ", ""]))
    assert summary.total == 1


def test_report_id_extraction_handles_both_shapes():
    assert extract_report_id({"report_id": "r1"}) == "r1"
    assert extract_report_id({"result": {"report_id": "r2"}}) == "r2"
    assert extract_report_id({"result": {"reportId": "r3"}}) == "r3"
    assert extract_report_id({}) is None


def test_max_concurrent_falls_back_to_scheduler_config(monkeypatch):
    monkeypatch.delenv("SCHEDULER_CONCURRENCY", raising=False)
    assert resolve_max_concurrent(None) == 3
    monkeypatch.setenv("SCHEDULER_CONCURRENCY", "5")
    assert resolve_max_concurrent(None) == 5
    assert resolve_max_concurrent(2) == 2
