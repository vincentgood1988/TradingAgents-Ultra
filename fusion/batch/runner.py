"""批量分析编排：复用底座单标的作业链路，不另建作业表。

编排层只依赖三个注入点：提交单标的作业、查询作业状态、进度回调，
因此可以脱离 FastAPI 与 LLM 单独测试。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = frozenset({"completed", "failed"})
NO_FAILURE_REASON = "无失败原因"
DEFAULT_MAX_CONCURRENT = 3
DEFAULT_PER_SYMBOL_TIMEOUT = 500.0
DEFAULT_POLL_INTERVAL = 1.0


@dataclass
class BatchTarget:
    symbol: str
    name: str = ""


@dataclass
class BatchOutcome:
    symbol: str
    status: str
    job_id: Optional[str] = None
    elapsed: float = 0.0
    error: Optional[str] = None
    report_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "status": self.status,
            "job_id": self.job_id,
            "elapsed": round(self.elapsed, 3),
            "error": failure_reason(self),
            "report_id": self.report_id,
        }


def failure_reason(outcome: "BatchOutcome") -> Optional[str]:
    """失败项必须带可读原因：上游给不出就写明确文案，别把空串留给前端兜底猜。"""
    if outcome.status != "failed":
        return None
    text = (outcome.error or "").strip()
    return text or NO_FAILURE_REASON


@dataclass
class BatchSummary:
    total: int = 0
    success: int = 0
    failed: int = 0
    elapsed_time: float = 0.0
    mode: str = "parallel"
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    results: List[BatchOutcome] = field(default_factory=list)

    @property
    def failed_stocks(self) -> List[str]:
        return [item.symbol for item in self.results if item.status == "failed"]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total": self.total,
            "success": self.success,
            "failed": self.failed,
            "elapsed_time": round(self.elapsed_time, 3),
            "mode": self.mode,
            "max_concurrent": self.max_concurrent,
            "results": [item.to_dict() for item in self.results],
            "failed_stocks": self.failed_stocks,
        }


class BatchAnalysisRunner:
    """并发受控的批量分析；单标的失败不影响其余标的。"""

    def __init__(
        self,
        submit: Callable[[str, Optional[str]], Awaitable[str]],
        job_lookup: Callable[[str], Dict[str, Any]],
        on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT,
        per_symbol_timeout: float = DEFAULT_PER_SYMBOL_TIMEOUT,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
    ) -> None:
        self._submit = submit
        self._job_lookup = job_lookup
        self._on_progress = on_progress
        self._max_concurrent = max(1, int(max_concurrent))
        self._per_symbol_timeout = float(per_symbol_timeout)
        self._poll_interval = max(0.01, float(poll_interval))

    async def run(
        self,
        symbols: Sequence[str],
        trade_date: Optional[str] = None,
        mode: str = "parallel",
        pool_strategy: Optional[str] = None,
    ) -> BatchSummary:
        targets = [BatchTarget(symbol=str(item).strip()) for item in symbols if str(item).strip()]
        limit = 1 if str(mode) == "sequential" else self._max_concurrent
        semaphore = asyncio.Semaphore(limit)
        lock = asyncio.Lock()
        summary = BatchSummary(
            total=len(targets), mode=str(mode), max_concurrent=limit
        )
        started = time.monotonic()

        async def guarded(target: BatchTarget) -> BatchOutcome:
            async with semaphore:
                outcome = await self._analyze_one(target, trade_date)
            async with lock:
                summary.results.append(outcome)
                if outcome.status == "completed":
                    summary.success += 1
                else:
                    summary.failed += 1
                self._emit_progress(summary, outcome)
            if pool_strategy and outcome.report_id:
                self._attach_report(pool_strategy, outcome.symbol, outcome.report_id)
            return outcome

        await asyncio.gather(*(guarded(item) for item in targets))
        summary.elapsed_time = time.monotonic() - started
        order = {item.symbol: index for index, item in enumerate(targets)}
        summary.results.sort(key=lambda item: order.get(item.symbol, len(order)))
        return summary

    async def _analyze_one(self, target: BatchTarget, trade_date: Optional[str]) -> BatchOutcome:
        started = time.monotonic()
        try:
            job_id = await asyncio.wait_for(
                self._submit(target.symbol, trade_date), timeout=self._per_symbol_timeout
            )
        except asyncio.TimeoutError:
            return BatchOutcome(
                symbol=target.symbol,
                status="failed",
                error=f"提交超时（{self._per_symbol_timeout:.0f} 秒）",
                elapsed=time.monotonic() - started,
            )
        except Exception as exc:
            return BatchOutcome(
                symbol=target.symbol,
                status="failed",
                error=f"{type(exc).__name__}: {exc}",
                elapsed=time.monotonic() - started,
            )
        status, job = await self._await_job(str(job_id), started)
        return BatchOutcome(
            symbol=target.symbol,
            status=status,
            job_id=str(job_id),
            elapsed=time.monotonic() - started,
            error=job.get("error") if status == "failed" else None,
            report_id=extract_report_id(job),
        )

    async def _await_job(self, job_id: str, started: float) -> Tuple[str, Dict[str, Any]]:
        job: Dict[str, Any] = {}
        misses = 0
        while True:
            try:
                job = self._job_lookup(job_id) or {}
            except Exception as exc:
                logger.warning("查询作业 %s 状态失败：%s", job_id, exc)
                job = {}
            state = str(job.get("status") or "")
            if state in TERMINAL_STATUSES:
                return state, job
            misses = misses + 1 if not job else 0
            if misses >= 3:
                return "failed", {"error": "作业不存在"}
            if time.monotonic() - started > self._per_symbol_timeout:
                return "failed", {"error": f"分析超时（{self._per_symbol_timeout:.0f} 秒）"}
            await asyncio.sleep(self._poll_interval)

    def _emit_progress(self, summary: BatchSummary, outcome: BatchOutcome) -> None:
        if self._on_progress is None:
            return
        payload = {
            "done": summary.success + summary.failed,
            "total": summary.total,
            "failed": summary.failed,
            "symbol": outcome.symbol,
            "status": outcome.status,
            "error": failure_reason(outcome),
        }
        try:
            self._on_progress(payload)
        except Exception as exc:
            logger.warning("批量进度回调失败：%s", exc)

    def _attach_report(self, strategy_id: str, symbol: str, report_id: str) -> None:
        from fusion.picker import repository

        try:
            repository.attach_report(symbol, report_id, strategy_id=strategy_id)
        except Exception as exc:
            logger.warning("候选池回填报告编号失败：%s", exc)


def extract_report_id(job: Dict[str, Any]) -> Optional[str]:
    """从作业状态里取报告编号，取不到就返回 None。"""
    if not isinstance(job, dict):
        return None
    direct = job.get("report_id")
    if direct:
        return str(direct)
    result = job.get("result")
    if isinstance(result, dict):
        for key in ("report_id", "reportId"):
            if result.get(key):
                return str(result[key])
    return None


def resolve_max_concurrent(value: Optional[int]) -> int:
    """并发上限：请求显式指定 > 底座调度并发配置 > 默认 3。"""
    import os

    if value:
        return max(1, int(value))
    raw = os.getenv("SCHEDULER_CONCURRENCY", "")
    try:
        configured = int(raw)
    except (TypeError, ValueError):
        configured = DEFAULT_MAX_CONCURRENT
    return max(1, configured or DEFAULT_MAX_CONCURRENT)
