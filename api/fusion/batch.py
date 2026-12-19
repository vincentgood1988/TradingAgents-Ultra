"""批量分析端点：在底座单标的作业链路之上做并发编排。"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from admin import quota_store
from fusion.batch.runner import DEFAULT_PER_SYMBOL_TIMEOUT, BatchAnalysisRunner, resolve_max_concurrent
from fusion.picker import repository
from fusion.picker.base import normalize_symbol

from .deps import ensure_module_effective, require_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/batch", tags=["fusion-batch"])


class BatchAnalyzeRequest(BaseModel):
    symbols: List[str] = Field(default_factory=list, description="标的列表，留空则取候选池")
    strategy_id: Optional[str] = Field(default=None, description="候选池筛选策略")
    pool_limit: int = Field(default=10, ge=1, le=50)
    trade_date: Optional[str] = Field(default=None, description="交易日 YYYY-MM-DD，留空取当日")
    mode: Literal["parallel", "sequential"] = "parallel"
    max_concurrent: Optional[int] = Field(default=None, ge=1, le=10)
    timeout_sec: float = Field(default=DEFAULT_PER_SYMBOL_TIMEOUT, gt=0, le=3600)


def _job_store() -> Any:
    from api.main import get_job_store

    return get_job_store()


class BatchJobStatus(BaseModel):
    batch_job_id: str
    status: str
    total: int = 0
    done: int = 0
    success: int = 0
    failed: int = 0
    error: Optional[str] = None
    result: Optional[Dict[str, Any]] = None
    symbols: List[Dict[str, Any]] = Field(default_factory=list)
    mode: Optional[str] = None
    created_at: Optional[str] = None
    finished_at: Optional[str] = None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _refund_batch_quota(current_user: Any, counted_at: Optional[datetime] = None) -> None:
    """把这次扣掉的分析额度还回去；退款自身出错只留痕，不许盖掉调用方的原始错误。

    ``counted_at`` 是 ``ensure_quota`` 返回的「这次计次用的那个时刻」，两个桶的退款都按它算
    日期键与小时键：退款不能自己重新取钟，跨整点时那样会把扣在 10 点的那一次退到 11 点的
    行上（10 点那格白挂着、11 点那格被凭空减一）。

    ``refund_quota`` 内部已经把写库失败吞成日志与 ``None``，这里再包一层是为了兜住别的
    意外（取用户 id、线程调度）：作业都没建起来这条失败语义比「退没退成功」重要，
    原始异常必须照常抛出去。
    """
    try:
        await asyncio.to_thread(
            quota_store.refund_quota, current_user, quota_store.KIND_ANALYSIS, now=counted_at
        )
    except Exception as exc:  # noqa: BLE001 - 退款失败不改变这次请求的失败语义
        logger.warning("批量分析准备失败后的配额退款未生效：%s", type(exc).__name__)


@router.post("/analyze")
async def analyze_batch(
    request: BatchAnalyzeRequest,
    current_user: Any = Depends(require_user),
) -> Dict[str, Any]:
    """提交一批标的分析：逐个复用底座作业，进度聚合成 batch.progress 事件。"""
    # 合并生效值（运营层 AND 本账号用户层）判定要打一次库，放进线程跑：
    # 这里是 async 处理函数，同步打库会把事件循环堵住。
    await asyncio.to_thread(ensure_module_effective, "batch", current_user)
    symbols = await _resolve_symbols(request)
    if not symbols:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="没有可分析的标的：请显式传 symbols，或先跑一次选股填充候选池",
        )

    # 免费期配额：只限制走系统兜底 Key 的调用，自带 Key 与已过免费期的用户直接放行。
    # 整批只扣这一次：逐标的提交走底座内层（``api.main._create_analysis_job``），那层不判额度。
    # 位置在标的校验之后、作业落库之前——参数错的请求不白吃一次额度。
    # 判定要连查几张表，放进线程跑：这里是 async 处理函数，同步打库会把事件循环堵住。
    # 返回值是这次计次用的时刻，失败退款拿它算桶，退款不重新取钟。
    counted_at = await asyncio.to_thread(
        quota_store.ensure_quota, current_user, quota_store.KIND_ANALYSIS
    )

    # 记次之后到真正调度之前这一段全是同步准备（并发上限、作业落库、建首条事件、造 runner），
    # 任一处抛出，用户一次分析都没跑就白掉一次额度：失败要把这一次退回去，原始异常原样抛出。
    try:
        limit = resolve_max_concurrent(request.max_concurrent)
        batch_job_id = uuid4().hex
        store = _job_store()
        store.set_job(
            batch_job_id,
            batch_job_id=batch_job_id,
            user_id=current_user.id,
            status="running",
            total=len(symbols),
            mode=request.mode,
            max_concurrent=limit,
            created_at=_now(),
            finished_at=None,
            error=None,
            result=None,
        )
        store.emit_event(
            batch_job_id,
            "batch.created",
            {"batch_job_id": batch_job_id, "total": len(symbols), "mode": request.mode},
        )

        runner = BatchAnalysisRunner(
            submit=lambda symbol, trade_date: _submit_symbol(symbol, trade_date, current_user),
            job_lookup=lambda job_id: store.get_job(job_id),
            on_progress=lambda payload: _emit_progress(batch_job_id, payload),
            max_concurrent=limit,
            per_symbol_timeout=request.timeout_sec,
        )
    except Exception:
        await _refund_batch_quota(current_user, counted_at)
        raise

    task = asyncio.create_task(
        _drive_batch(runner, request, symbols, batch_job_id),
        name=f"fusion-batch-{batch_job_id[:8]}",
    )
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)

    return {
        "batch_job_id": batch_job_id,
        "status": "running",
        "total": len(symbols),
        "symbols": symbols,
        "mode": request.mode,
        "max_concurrent": limit,
    }


_RUNNING: "set[asyncio.Task]" = set()


@router.get("/{batch_job_id}", response_model=BatchJobStatus)
async def read_batch_job(
    batch_job_id: str,
    current_user: Any = Depends(require_user),
) -> BatchJobStatus:
    """查询批次进度与结果；关掉弹窗不让任务停止，轮询随时可以再连回来。"""
    # 同上：合并判定打库走线程，不堵事件循环。
    await asyncio.to_thread(ensure_module_effective, "batch", current_user)
    job = _job_store().get_job(batch_job_id)
    # 跨用户访问返回 404 而不是 403：403 会暴露这个批号存在
    if not job or job.get("user_id") != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="批次不存在")
    return _job_view(job)


def _job_view(job: Dict[str, Any]) -> BatchJobStatus:
    result = job.get("result") if isinstance(job.get("result"), dict) else None
    total = int(job.get("total") or 0)
    success = int(job.get("success") or 0)
    failed = int(job.get("failed") or 0)
    done = int(job.get("done") or 0)
    symbols = [dict(item) for item in (job.get("symbols") or []) if isinstance(item, dict)]
    if result is not None:
        total = int(result.get("total") or total)
        success = int(result.get("success") or 0)
        failed = int(result.get("failed") or 0)
        done = success + failed
        symbols = [
            {"symbol": item.get("symbol"), "status": item.get("status"), "error": item.get("error")}
            for item in (result.get("results") or [])
            if isinstance(item, dict)
        ]
    return BatchJobStatus(
        batch_job_id=str(job.get("batch_job_id") or ""),
        status=str(job.get("status") or ""),
        total=total,
        done=done,
        success=success,
        failed=failed,
        error=job.get("error"),
        result=result,
        symbols=symbols,
        mode=job.get("mode"),
        created_at=job.get("created_at"),
        finished_at=job.get("finished_at"),
    )


async def _resolve_symbols(request: BatchAnalyzeRequest) -> List[str]:
    raw = [item for item in (request.symbols or []) if str(item).strip()]
    if not raw:
        pool = await asyncio.to_thread(
            repository.pool_symbols, request.strategy_id, request.pool_limit
        )
        return list(pool)
    symbols = [normalize_symbol(item) for item in raw]
    invalid = [item for item, code in zip(raw, symbols) if not code]
    if invalid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"标的代码无法识别：{', '.join(invalid[:5])}",
        )
    seen: List[str] = []
    for code in symbols:
        if code not in seen:
            seen.append(code)
    return seen[:50]


async def _submit_symbol(symbol: str, trade_date: Optional[str], current_user: Any) -> str:
    """提交一只标的：走底座内层建作业，额度由批次入口整批扣过的那一次负责。

    这里绝不能改调对外的 ``analyze``：它自己还要再扣一次，勾 N 只就变成 N+1 次。
    """
    from api.main import AnalyzeRequest, _create_analysis_job

    payload_kwargs: Dict[str, Any] = {"symbol": symbol}
    if trade_date:
        payload_kwargs["trade_date"] = trade_date
    response = await _create_analysis_job(AnalyzeRequest(**payload_kwargs), current_user)
    return str(response.job_id)


def _emit_progress(batch_job_id: str, payload: Dict[str, Any]) -> None:
    store = _job_store()
    job = store.get_job(batch_job_id)
    # 作业被 TTL 清掉后迟到的回调只能丢弃：这里放行就会把空壳作业写回来
    if not job:
        logger.debug("批次 %s 已清除，丢弃迟到的进度回调", batch_job_id)
        return
    store.emit_event(
        batch_job_id,
        "batch.progress",
        {
            "done": payload.get("done", 0),
            "total": payload.get("total", 0),
            "failed": payload.get("failed", 0),
            "symbol": payload.get("symbol"),
            "status": payload.get("status"),
            "error": payload.get("error"),
        },
    )
    # 计数同时落进作业状态：查进度的是 get_job 轮询，不订阅事件流
    done = int(payload.get("done") or 0)
    failed = int(payload.get("failed") or 0)
    symbols = [dict(item) for item in (job.get("symbols") or []) if isinstance(item, dict)]
    symbols.append(
        {
            "symbol": payload.get("symbol"),
            "status": payload.get("status"),
            "error": payload.get("error"),
        }
    )
    store.set_job(
        batch_job_id,
        done=done,
        failed=failed,
        success=max(0, done - failed),
        symbols=symbols,
    )


async def _drive_batch(
    runner: BatchAnalysisRunner,
    request: BatchAnalyzeRequest,
    symbols: List[str],
    batch_job_id: str,
) -> None:
    store = _job_store()
    try:
        summary = await runner.run(
            symbols,
            trade_date=request.trade_date,
            mode=request.mode,
            pool_strategy=request.strategy_id,
        )
    except Exception as exc:
        logger.error("批量分析失败 batch=%s: %s", batch_job_id, exc)
        store.set_job(batch_job_id, status="failed", error=repr(exc), finished_at=_now())
        store.emit_event(
            batch_job_id,
            "batch.failed",
            {"batch_job_id": batch_job_id, "error": str(exc)},
        )
        return
    payload = summary.to_dict()
    store.set_job(
        batch_job_id,
        status="completed",
        success=payload["success"],
        failed=payload["failed"],
        finished_at=_now(),
        result=payload,
    )
    store.emit_event(
        batch_job_id,
        "batch.completed",
        {"batch_job_id": batch_job_id, **payload},
    )
