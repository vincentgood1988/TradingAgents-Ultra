"""调度归并：把选股日更登记进底座 ``scheduler/`` 的任务类型注册表。

五套策略的执行、候选池落库与错误隔离都在 :class:`fusion.picker.service.StockPickerService`，
本文件只做编排：把异步的 ``run_all`` 包成同步任务体，不重写策略逻辑。

任务体必须同步（底座以 ``handler(*args, **kwargs)`` 直接调用），因此：

- 当前线程没有事件循环时用 ``asyncio.run`` 跑完；
- 已在事件循环内时另起线程跑，避免 ``asyncio.run() cannot be called from a running event loop``。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Dict, Optional, Sequence

from .repository import purge_old_pool
from .service import StockPickerService

logger = logging.getLogger(__name__)

#: 任务类型名（底座任务类型注册表里的键）。
TASK_TYPE = "fusion_picker_daily"

#: 候选池清理的任务类型名（每日 03:00 清掉 T+1 之前的数据）。
POOL_CLEANUP_TASK_TYPE = "fusion_picker_pool_cleanup"

#: 清理保留天数：1 即保留今天与昨天。
POOL_CLEANUP_KEEP_DAYS = 1

STATUS_SUCCESS = "success"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"
STATUS_DISABLED = "disabled"
STATUS_ERROR = "error"

PICKER_OFF = "选股模块开关未开启，未执行任何策略"


async def _run_all_async(
    strategy_ids: Optional[Sequence[str]] = None,
    top_n: Optional[int] = None,
    persist: bool = True,
    service: Any = None,
) -> Any:
    """异步小壳：只 ``await`` 既有入口 ``run_all``，不含策略逻辑。"""
    worker = service if service is not None else StockPickerService()
    return await worker.run_all(strategy_ids=strategy_ids, top_n=top_n, persist=persist)


def run_daily(
    strategy_ids: Optional[Sequence[str]] = None,
    top_n: Optional[int] = None,
    persist: bool = True,
    service: Any = None,
    config: Any = None,
) -> Dict[str, Any]:
    """任务体：跑一轮全策略选股并落候选池；单策略失败只记在 ``failures`` 里。"""
    settings = config
    if settings is None:
        from fusion.config import get_config

        settings = get_config()
    if not settings.enabled("picker"):
        return _payload(STATUS_DISABLED, message=PICKER_OFF)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        outcome = _run_inline(strategy_ids, top_n, persist, service)
    else:
        outcome = _run_in_thread(strategy_ids, top_n, persist, service)
    if isinstance(outcome, BaseException):
        logger.warning("选股日更失败（已降级）：%s", type(outcome).__name__)
        return _payload(STATUS_FAILED, message=f"选股异常：{type(outcome).__name__}")
    output, failures = outcome
    total = sum(int(item.get("count") or 0) for item in output.values())
    status = STATUS_PARTIAL if failures else STATUS_SUCCESS
    return _payload(status, strategies=output, failures=failures, count=total)


def _run_inline(strategy_ids: Any, top_n: Any, persist: bool, service: Any) -> Any:
    """当前线程没有事件循环：直接跑完协程，异常随结果带回。"""
    try:
        return asyncio.run(_run_all_async(strategy_ids, top_n, persist, service))
    except BaseException as exc:
        return exc


def _run_in_thread(strategy_ids: Any, top_n: Any, persist: bool, service: Any) -> Any:
    """已在事件循环内：另起线程跑，主线程等它跑完再取结果。"""
    box: Dict[str, Any] = {}

    def _worker() -> None:
        try:
            box["value"] = asyncio.run(_run_all_async(strategy_ids, top_n, persist, service))
        except BaseException as exc:
            box["error"] = exc

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    thread.join()
    return box.get("error") or box.get("value") or ({}, {})


def _payload(
    status: str,
    strategies: Optional[Dict[str, Any]] = None,
    failures: Optional[Dict[str, str]] = None,
    count: int = 0,
    message: str = "",
) -> Dict[str, Any]:
    """任务结果的统一形状：状态、逐策略结果、失败清单与命中总数。"""
    return {
        "task_type": TASK_TYPE,
        "status": status,
        "strategies": dict(strategies or {}),
        "failures": dict(failures or {}),
        "count": int(count),
        "message": message,
    }


def run_cleanup(engine: Any = None) -> Dict[str, Any]:
    """任务体：清掉 T+1 之前的候选池行，结果带回真实删除数与保留数。"""
    try:
        stats = purge_old_pool(keep_days=POOL_CLEANUP_KEEP_DAYS, engine=engine)
    except Exception as exc:
        logger.warning("候选池清理失败（已降级）：%s", type(exc).__name__)
        return {
            "task_type": POOL_CLEANUP_TASK_TYPE,
            "status": STATUS_ERROR,
            "deleted": 0,
            "kept": 0,
            "message": f"清理异常：{type(exc).__name__}: {exc}",
        }
    deleted = int(stats.get("deleted") or 0)
    kept = int(stats.get("kept") or 0)
    return {
        "task_type": POOL_CLEANUP_TASK_TYPE,
        "status": STATUS_SUCCESS,
        "deleted": deleted,
        "kept": kept,
        "message": f"deleted={deleted} kept={kept}",
    }


def register(registry: Any = None) -> Any:
    """把本模块两个任务类型登记进底座任务类型注册表（导入本模块时自动执行一次）。"""
    if registry is None:
        import scheduler as base_scheduler

        registry = base_scheduler
    registry.register_task_handler(TASK_TYPE, run_daily)
    registry.register_task_handler(POOL_CLEANUP_TASK_TYPE, run_cleanup)
    return registry


register()
