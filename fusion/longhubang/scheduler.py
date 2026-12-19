"""调度归并：把龙虎榜日更登记进底座 ``scheduler/`` 的任务类型注册表。

取数、落库与打分都在 :mod:`fusion.longhubang.fetch`，本文件只做编排：
按交易日跑一次抓取并把结果原样带回，不建循环、不建线程、不自带定时。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from .fetch import LonghubangService

logger = logging.getLogger(__name__)

#: 任务类型名（底座任务类型注册表里的键）。
TASK_TYPE = "fusion_longhubang_daily"


def run_daily(
    trade_date: Any = None,
    top_n: Optional[int] = None,
    include_seats: bool = True,
    service: Any = None,
) -> Dict[str, Any]:
    """任务体：抓取当日龙虎榜并落库；异常一律降级成结果字典，不抛给调度循环。"""
    worker = service if service is not None else LonghubangService()
    try:
        return dict(worker.fetch(trade_date, top_n, include_seats))
    except Exception as exc:
        logger.warning("龙虎榜日更失败（已降级）：%s", type(exc).__name__)
        return {
            "trade_date": str(trade_date or ""),
            "status": "degraded",
            "degraded": True,
            "source": "",
            "count": 0,
            "seat_rows": 0,
            "message": f"抓取异常：{type(exc).__name__}",
            "summary": {},
            "items": [],
        }


def register(registry: Any = None) -> Any:
    """把 :data:`TASK_TYPE` 登记进底座任务类型注册表（导入本模块时自动执行一次）。"""
    if registry is None:
        import scheduler as base_scheduler

        registry = base_scheduler
    registry.register_task_handler(TASK_TYPE, run_daily)
    return registry


register()
