"""运营端运行状态与维护模式：健康度读数、失败分类、版本分布与维护开关。

运行状态类读数只读既有表；维护模式是唯一可写块，写入只落在单行状态表。
取值口径统一走 `admin.ops_store`，端点只做参数收敛与响应拼装。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from admin import maintenance_store, ops_store, rbac
from admin.accounts import AdminAccount
from api.admin import deps, support
from api.admin.deps import require_super_admin

router = APIRouter(tags=["admin-ops"])

_bearer = HTTPBearer(auto_error=False)

MAINTENANCE_ACTION = "admin.maintenance.update"

READ_ONLY_ANONYMOUS = "维护状态可匿名读取，其余字段仅登录后可见"


class MaintenanceRequest(BaseModel):
    enabled: Optional[bool] = Field(default=None, description="维护开关")
    started_at: Optional[str] = Field(default=None, description="维护开始时间")
    expected_end: Optional[str] = Field(default=None, description="预计恢复时间")
    scope: Optional[str] = Field(default=None, description="影响范围")
    allow_list: Optional[Any] = Field(default=None, description="放行白名单（账号 ID 数组）")
    notice: Optional[str] = Field(default=None, description="用户端公告文案")


def _optional_admin(request: Request, credentials: Optional[HTTPAuthorizationCredentials]) -> Optional[AdminAccount]:
    """登录了就返回账号，未登录或令牌失效按匿名处理（维护状态本身可以匿名读）。"""
    if credentials is None:
        return None
    try:
        return deps.require_admin(request, credentials)
    except HTTPException:
        return None


def _can_edit(account: AdminAccount) -> bool:
    role, granted = deps.permission_grants(account)
    return rbac.has_permission(role, granted, "sys_config")


@router.get("/ops/status")
def status(
    current: AdminAccount = Depends(deps.require_view_log),
) -> Dict[str, Any]:
    """服务存活、库连接池与体积、最近 24 小时的登录失败与告警计数。"""
    body = support.call_guarded(ops_store.status_snapshot)
    body.update(support.viewer_payload(current))
    return body


@router.get("/ops/datasource-health")
def datasource_health(
    current: AdminAccount = Depends(deps.require_view_log),
) -> Dict[str, Any]:
    """数据源健康与降级状态。"""
    body = support.call_guarded(ops_store.datasource_health)
    body.update(support.viewer_payload(current))
    return body


@router.get("/ops/notify-health")
def notify_health(
    current: AdminAccount = Depends(deps.require_view_log),
) -> Dict[str, Any]:
    """通知通道状态。"""
    body = support.call_guarded(ops_store.notify_health)
    body.update(support.viewer_payload(current))
    return body


@router.get("/ops/failures")
def failures(
    hours: int = Query(default=ops_store.STATUS_WINDOW_HOURS, ge=1, le=168),
    current: AdminAccount = Depends(deps.require_view_log),
) -> Dict[str, Any]:
    """用户级任务失败原因分类 + 次数；只有聚合数字，没有用户标识。"""
    body = support.call_guarded(lambda: ops_store.failure_categories(hours))
    body.update(support.viewer_payload(current))
    return body


@router.get("/ops/failures/detail")
def failure_details(
    reason: str = Query(..., min_length=1, max_length=50, description="失败分类名，取自聚合接口的 reason"),
    hours: int = Query(default=ops_store.STATUS_WINDOW_HOURS, ge=1, le=168),
    limit: int = Query(
        default=ops_store.FAILURE_DETAIL_LIMIT,
        ge=1,
        le=500,
        description="最多回多少组明细；真截断了由返回体的 truncated 说明",
    ),
    current: AdminAccount = Depends(deps.require_view_log),
) -> Dict[str, Any]:
    """某个失败分类的明细：error 原文、次数、首末时间与触发用户；只此端点带用户标识。

    `count` 是窗口内该分类的真实次数，与聚合接口同值；`scanned` 是这次明细扫到的条数。
    两者不等或组数超过 `limit` 时 `truncated` 为真，前端据此说「仅显示前 N 条」。
    """
    body = support.call_guarded(lambda: ops_store.failure_details(reason, hours, limit))
    body.update(support.viewer_payload(current))
    return body


@router.get("/ops/version-stats")
def version_stats(
    hours: int = Query(default=ops_store.STATUS_WINDOW_HOURS, ge=1, le=720),
    current: AdminAccount = Depends(deps.require_view_log),
) -> Dict[str, Any]:
    """版本分布与活跃网段。"""
    body = support.call_guarded(lambda: ops_store.version_stats(hours))
    body.update(support.viewer_payload(current))
    return body


@router.get("/maintenance")
def read_maintenance(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> Dict[str, Any]:
    """维护状态与公告：未登录也能拿到「是否在维护」，登录后补白名单与操作人。"""
    body = support.call_guarded(maintenance_store.public_payload)
    account = _optional_admin(request, credentials)
    if account is None:
        body["viewer"] = None
        body["can_edit"] = False
        body["note"] = READ_ONLY_ANONYMOUS
        return body
    state = support.call_guarded(maintenance_store.read_state)
    body.update(
        {
            "allow_list": state["allow_list"],
            "allow_count": state["allow_count"],
            "scopes": state["scopes"],
            "max_notice": state["max_notice"],
            "updated_by": state["updated_by"],
            "can_edit": _can_edit(account),
            "viewer": {"email": account.email},
        }
    )
    return body


@router.put("/maintenance")
def update_maintenance(
    payload: MaintenanceRequest,
    request: Request,
    current: AdminAccount = Depends(require_super_admin),
) -> Dict[str, Any]:
    """开关维护模式并编辑公告、范围与白名单；动作写运营操作审计。"""
    before = support.call_guarded(maintenance_store.read_state)
    values = payload.model_dump(exclude_unset=True)
    state = support.call_guarded(
        lambda: maintenance_store.save_state(values, actor=current.email)
    )
    support.audit(
        current,
        MAINTENANCE_ACTION,
        target="maintenance",
        request=request,
        before={
            "enabled": before["enabled"],
            "scope": before["scope"],
            "allow_count": before["allow_count"],
        },
        after={
            "enabled": state["enabled"],
            "scope": state["scope"],
            "allow_count": state["allow_count"],
        },
    )
    ops_store.append_system_log(
        "WARNING" if state["enabled"] else "INFO",
        "admin.maintenance",
        f"维护模式{'开启' if state['enabled'] else '关闭'}：{state['scope_label']}",
        detail=f"allow_count={state['allow_count']}",
    )
    message = "维护模式已开启" if state["enabled"] else "维护模式已关闭"
    return {
        "ok": True,
        "message": message,
        "maintenance": {**state, "can_edit": True, "viewer": {"email": current.email}},
    }
