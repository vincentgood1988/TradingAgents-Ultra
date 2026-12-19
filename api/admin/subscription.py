"""套餐与订阅端点：档位维护、订阅检索、手动授予与撤销。

金额一律以整数分收发，时间一律以 UTC ISO 收发。
权限点不足一律 404（见 deps）：财务区要求 finance 与 approve 同时成立。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field

from admin import plan_store
from admin import subscription_store
from admin.accounts import AdminAccount
from api.admin import support
from api.admin.deps import require_admin, require_finance_approve, require_sys_config

router = APIRouter(tags=["admin-subscription"])

PLAN_CREATED = "套餐已创建"
PLAN_UPDATED = "套餐已更新，改价只影响新订单"
PLAN_TOGGLED = "套餐上下架状态已切换"
GRANTED = "订阅已授予，该用户原有生效订阅已置为已到期"
REVOKED = "订阅已撤销，该用户盯盘开关已全部关闭"

REVOKE_AUDIT_FIELDS = ("status", "revoked_at", "reason", "watches_disabled")


class PlanCreateRequest(BaseModel):
    name: str = Field(..., description="套餐名称")
    period_unit: str = Field(..., description="day / month / year")
    period_count: int = Field(1, description="周期数量")
    price_cents: int = Field(..., description="价格，单位分")
    sort_order: int = Field(0, description="排序值，越小越靠前")
    enabled: bool = Field(True, description="是否上架")
    description: Optional[str] = Field(None, description="套餐说明")


class PlanUpdateRequest(BaseModel):
    name: Optional[str] = None
    period_unit: Optional[str] = None
    period_count: Optional[int] = None
    price_cents: Optional[int] = None
    sort_order: Optional[int] = None
    enabled: Optional[bool] = None
    description: Optional[str] = None


class ToggleRequest(BaseModel):
    enabled: Optional[bool] = Field(None, description="不传则按当前状态取反")


class GrantRequest(BaseModel):
    email: str = Field(..., description="用户邮箱，需完全一致")
    plan_id: str = Field(..., description="套餐 ID")
    start_at: Optional[str] = Field(None, description="开始时间，默认当前时间")
    expires_at: Optional[str] = Field(None, description="到期时间，默认按套餐周期推算")
    source: str = Field(subscription_store.SOURCE_GRANT, description="grant / manual")
    note: Optional[str] = Field(None, description="备注，只进审计")


class RevokeRequest(BaseModel):
    reason: str = Field(..., description="撤销原因，必填")


@router.get("/plans")
def list_plans(account: AdminAccount = Depends(require_admin)) -> Dict[str, Any]:
    return {**plan_store.list_plans(), **support.viewer_payload(account)}


@router.post("/plans", status_code=status.HTTP_201_CREATED)
def create_plan(
    payload: PlanCreateRequest,
    request: Request,
    account: AdminAccount = Depends(require_sys_config),
) -> Dict[str, Any]:
    plan = support.call_guarded(lambda: plan_store.create_plan(payload.model_dump()))
    return support.audited_write(
        account, "admin.plans.create", str(plan["id"]), request, message=PLAN_CREATED, item=plan, body_key="plan", after=plan
    )


@router.patch("/plans/{plan_id}")
def update_plan(
    plan_id: str,
    payload: PlanUpdateRequest,
    request: Request,
    account: AdminAccount = Depends(require_sys_config),
) -> Dict[str, Any]:
    before = support.call_guarded(lambda: plan_store.get_plan(plan_id))
    plan = support.call_guarded(lambda: plan_store.update_plan(plan_id, payload.model_dump(exclude_unset=True)))
    fields = ("price_cents", "period_unit", "period_count", "sort_order")
    return support.audited_write(
        account, "admin.plans.update", plan_id, request, message=PLAN_UPDATED, item=plan, body_key="plan",
        before={key: before[key] for key in fields},
        after={key: plan[key] for key in fields},
    )


@router.post("/plans/{plan_id}/toggle")
def toggle_plan(
    plan_id: str,
    request: Request,
    payload: Optional[ToggleRequest] = None,
    account: AdminAccount = Depends(require_sys_config),
) -> Dict[str, Any]:
    before = support.call_guarded(lambda: plan_store.get_plan(plan_id))
    plan = support.call_guarded(lambda: plan_store.toggle_plan(plan_id, None if payload is None else payload.enabled))
    return support.audited_write(
        account, "admin.plans.toggle", plan_id, request, message=PLAN_TOGGLED, item=plan, body_key="plan",
        before={"enabled": before["enabled"]},
        after={"enabled": plan["enabled"]},
    )


@router.get("/subscriptions")
def list_subscriptions(
    email: Optional[str] = Query(None),
    plan_id: Optional[str] = Query(None),
    subscription_status: Optional[str] = Query(None, alias="status"),
    expires_from: Optional[str] = Query(None),
    expires_to: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20),
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    filters = {
        "email": email,
        "plan_id": plan_id,
        "status": subscription_status,
        "expires_from": expires_from,
        "expires_to": expires_to,
    }
    result = support.call_guarded(lambda: subscription_store.list_subscriptions(filters, page, page_size))
    return {**result, **support.viewer_payload(account)}


@router.get("/subscriptions/{subscription_id}")
def subscription_detail(
    subscription_id: str,
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    item = support.call_guarded(lambda: subscription_store.get_subscription(subscription_id))
    return {**item, **support.viewer_payload(account)}


@router.post("/subscriptions/grant", status_code=status.HTTP_201_CREATED)
def grant_subscription(
    payload: GrantRequest,
    request: Request,
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    item = support.call_guarded(
        lambda: subscription_store.grant_subscription(
            email=payload.email,
            plan_id=payload.plan_id,
            start_at=payload.start_at,
            expires_at=payload.expires_at,
            source=payload.source,
            note=payload.note,
        )
    )
    snapshot = ("user_id", "plan_id", "source", "started_at", "expires_at", "superseded", "note")
    return support.audited_write(
        account,
        "admin.subscriptions.grant",
        str(item["id"]),
        request,
        message=GRANTED,
        item=item,
        body_key="subscription",
        after={key: item[key] for key in snapshot},
    )


@router.post("/subscriptions/{subscription_id}/revoke")
def revoke_subscription(
    subscription_id: str, payload: RevokeRequest, request: Request,
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    item = support.call_guarded(lambda: subscription_store.revoke_subscription(subscription_id, payload.reason))
    return support.audited_write(
        account, "admin.subscriptions.revoke", subscription_id, request, message=REVOKED, item=item,
        body_key="subscription", before={"status": subscription_store.STATUS_ACTIVE, "user_id": item["user_id"]},
        after={key: item[key] for key in REVOKE_AUDIT_FIELDS},
    )


__all__ = [
    "GRANTED",
    "GrantRequest",
    "PLAN_CREATED",
    "PLAN_TOGGLED",
    "PLAN_UPDATED",
    "PlanCreateRequest",
    "PlanUpdateRequest",
    "REVOKED",
    "RevokeRequest",
    "ToggleRequest",
    "router",
]
