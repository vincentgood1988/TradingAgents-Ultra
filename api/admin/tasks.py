"""运营端平台任务：清单、单任务时间表、启停、立即执行与执行记录。

清单本身取自调度侧的派发表，本模块只负责把时间表与执行留痕暴露给运营端；
用户级任务不在这条链路上出现。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from admin import tasks_store
from admin.accounts import AdminAccount
from api.admin import support
from api.admin.deps import require_task_admin

router = APIRouter(tags=["admin-tasks"])

SCHEDULE_ACTION = "admin.task.schedule.update"

TOGGLE_ACTION = "admin.task.toggle"

RUN_ACTION = "admin.task.run"


class ScheduleRequest(BaseModel):
    enabled: Optional[bool] = Field(default=None, description="是否启用")
    time_window: Optional[str] = Field(default=None, description="允许时段，如 0915-1130,1300-1500")
    interval_sec: Optional[int] = Field(default=None, description="间隔秒数")
    trading_day_only: Optional[bool] = Field(default=None, description="是否只在交易日执行")


class ToggleRequest(BaseModel):
    enabled: bool = Field(description="目标启停状态")


@router.get("/tasks")
def list_tasks(
    current: AdminAccount = Depends(require_task_admin),
) -> Dict[str, Any]:
    """平台任务清单 + 每个任务的上次执行状态。"""
    body = support.call_guarded(tasks_store.list_tasks)
    body.update(support.viewer_payload(current))
    return body


@router.get("/tasks/runs")
def list_runs(
    task_type: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20),
    current: AdminAccount = Depends(require_task_admin),
) -> Dict[str, Any]:
    """执行记录：按任务、状态与时间范围筛选。"""
    criteria = {"task_type": task_type, "status": status, "date_from": date_from, "date_to": date_to}
    return support.guarded_page(
        current,
        lambda current_page, size: tasks_store.list_runs(criteria, page=current_page, page_size=size),
        page=page,
        page_size=page_size,
    )


@router.get("/tasks/{task_type}/schedule")
def read_schedule(
    task_type: str,
    current: AdminAccount = Depends(require_task_admin),
) -> Dict[str, Any]:
    """单任务时间表：时段、间隔与交易日规则。"""
    schedule = support.call_guarded(lambda: tasks_store.read_schedule(task_type))
    return {"schedule": schedule, **support.viewer_payload(current)}


@router.put("/tasks/{task_type}/schedule")
def update_schedule(
    task_type: str,
    payload: ScheduleRequest,
    request: Request,
    current: AdminAccount = Depends(require_task_admin),
) -> Dict[str, Any]:
    """改时间表；未提交的字段保持原值。"""
    before = support.call_guarded(lambda: tasks_store.read_schedule(task_type))
    values = payload.model_dump(exclude_unset=True)
    schedule = support.call_guarded(
        lambda: tasks_store.save_schedule(task_type, values, actor=current.email)
    )
    support.audit(
        current,
        SCHEDULE_ACTION,
        target=task_type,
        request=request,
        before={
            "time_window": before.get("time_window"),
            "interval_sec": before.get("interval_sec"),
            "trading_day_only": before.get("trading_day_only"),
        },
        after={
            "time_window": schedule.get("time_window"),
            "interval_sec": schedule.get("interval_sec"),
            "trading_day_only": schedule.get("trading_day_only"),
        },
    )
    return {"ok": True, "message": "时间表已保存", "schedule": schedule, **support.viewer_payload(current)}


@router.post("/tasks/{task_type}/toggle")
def toggle_task(
    task_type: str,
    payload: ToggleRequest,
    request: Request,
    current: AdminAccount = Depends(require_task_admin),
) -> Dict[str, Any]:
    """启停单任务。"""
    before = support.call_guarded(lambda: tasks_store.read_schedule(task_type))
    schedule = support.call_guarded(
        lambda: tasks_store.set_enabled(task_type, payload.enabled, actor=current.email)
    )
    support.audit(
        current,
        TOGGLE_ACTION,
        target=task_type,
        request=request,
        before={"enabled": before.get("enabled")},
        after={"enabled": schedule.get("enabled")},
    )
    state = "已启用" if schedule.get("enabled") else "已停用"
    return {"ok": True, "message": f"{schedule.get('label')}{state}", "schedule": schedule, **support.viewer_payload(current)}


@router.post("/tasks/{task_type}/run-now")
def run_now(
    task_type: str,
    request: Request,
    current: AdminAccount = Depends(require_task_admin),
) -> Dict[str, Any]:
    """立即执行一次，并把这一次执行写进执行记录。"""
    result = support.call_guarded(lambda: tasks_store.run_now(task_type))
    record = result["run"]
    support.audit(
        current,
        RUN_ACTION,
        task_type,
        request=request,
        after={"run_id": record["id"], "status": record["status"]},
    )
    return {"ok": result["ok"], "message": result["message"], "run": record, **support.viewer_payload(current)}
