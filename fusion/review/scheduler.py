"""调度归并：把复盘日更登记进底座 ``scheduler/`` 的任务类型注册表。

复盘口径、三维归因与两张表的落库都在 :mod:`fusion.review.snapshot`，
本文件只做编排：决定对哪些用户跑、逐个调用既有 ``run``，并汇总结果。

目标用户的取法：显式给了 ``user_id`` 就跑这一个；没给则取成交流水里出现过的
全部用户，读不到时回 ``skipped``，不猜、不写脏数据。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

#: 任务类型名（底座任务类型注册表里的键）。
TASK_TYPE = "fusion_review_daily"

STATUS_SUCCESS = "success"
STATUS_PARTIAL = "partial"
STATUS_SKIPPED = "skipped"

NO_TARGETS = "本地没有可复盘的成交记录，未写入快照"


def run_daily(
    user_id: Any = None,
    start: Any = None,
    end: Any = None,
    scope: str = "all",
    engine: Any = None,
    runner: Any = None,
) -> Dict[str, Any]:
    """任务体：按用户逐个跑复盘并落快照；单个用户失败不影响其余用户。"""
    from . import snapshot as review_snapshot

    worker = runner if runner is not None else review_snapshot.run
    targets = [str(user_id)] if user_id else _users_with_trades(engine)
    if not targets:
        return {
            "task_type": TASK_TYPE,
            "status": STATUS_SKIPPED,
            "users": 0,
            "results": [],
            "message": NO_TARGETS,
        }
    results: List[Dict[str, Any]] = []
    for target in targets:
        results.append(_run_one(worker, target, start, end, scope, engine))
    failed = [item for item in results if item.get("status") != STATUS_SUCCESS]
    return {
        "task_type": TASK_TYPE,
        "status": STATUS_PARTIAL if failed else STATUS_SUCCESS,
        "users": len(targets),
        "results": results,
        "message": "",
    }


def _run_one(
    worker: Any,
    user_id: str,
    start: Any,
    end: Any,
    scope: str,
    engine: Any,
) -> Dict[str, Any]:
    """跑一个用户的复盘；异常与非法区间都折成 ``status=failed`` 的一条结果。"""
    try:
        payload = dict(worker(user_id, start=start, end=end, scope=scope, engine=engine))
    except Exception as exc:
        logger.warning("用户 %s 复盘失败：%s", user_id, type(exc).__name__)
        return {"user_id": user_id, "status": "failed", "error": type(exc).__name__}
    payload.setdefault("user_id", user_id)
    return payload


def _users_with_trades(engine: Any = None) -> List[str]:
    """成交流水里出现过的用户；表不存在或读失败时返回空清单。"""
    from fusion import db

    from .snapshot import TRADE_TABLE

    sql = f"SELECT DISTINCT user_id FROM {TRADE_TABLE} WHERE user_id IS NOT NULL"
    try:
        rows = db.fetch_all(sql, engine=engine)
    except Exception as exc:
        logger.warning("复盘目标用户读取失败：%s", type(exc).__name__)
        return []
    return [str(row["user_id"]) for row in rows if str(row.get("user_id") or "").strip()]


def register(registry: Any = None) -> Any:
    """把 :data:`TASK_TYPE` 登记进底座任务类型注册表（导入本模块时自动执行一次）。"""
    if registry is None:
        import scheduler as base_scheduler

        registry = base_scheduler
    registry.register_task_handler(TASK_TYPE, run_daily)
    return registry


register()
