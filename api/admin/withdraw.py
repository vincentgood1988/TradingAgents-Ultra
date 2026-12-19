"""提现端点：列表与详情、一级审批、大额复审、驳回解冻、凭证与打款。

详情只给银行卡尾号与审批链，完整卡号与户名任何响应都不带出；
权限点不足一律 404，复审只放行超级管理员。
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from admin import withdraw_store
from admin.accounts import AdminAccount
from api.admin import support
from api.admin.deps import require_finance_approve, require_super_admin

router = APIRouter(tags=["admin-withdraw"])

APPROVED = "一级审批已记录"
LARGE_REVIEWED = "大额复审已通过"
REJECTED = "提现已驳回，冻结金额已解冻"
VOUCHER_SAVED = "打款凭证已登记"
PAID = "提现已标记打款"


class RejectRequest(BaseModel):
    reason: str = Field(..., description="驳回原因，必填")


class VoucherRequest(BaseModel):
    voucher_path: str = Field(..., description="打款凭证地址")


@router.get("/withdrawals")
def list_withdrawals(
    keyword: Optional[str] = Query(None, description="提现单号"),
    withdraw_status: Optional[str] = Query(None, alias="status"),
    amount_min: Optional[str] = Query(None, description="金额下限（元）"),
    amount_max: Optional[str] = Query(None, description="金额上限（元）"),
    created_from: Optional[str] = Query(None),
    created_to: Optional[str] = Query(None),
    pager: Tuple[int, int] = Depends(support.page_params),
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    filters = dict(
        keyword=keyword, status=withdraw_status, amount_min=amount_min, amount_max=amount_max,
        created_from=created_from, created_to=created_to,
    )
    return support.list_body(account, filters, withdraw_store.list_requests, page=pager[0], page_size=pager[1])


@router.get("/withdrawals/{request_id}")
def withdrawal_detail(
    request_id: str,
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    item = support.call_guarded(lambda: withdraw_store.get_request(request_id))
    return {**item, **support.viewer_payload(account)}


@router.post("/withdrawals/{request_id}/approve")
def approve_withdrawal(
    request_id: str, request: Request,
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    before = support.call_guarded(lambda: withdraw_store.get_request(request_id))
    item = support.call_guarded(lambda: withdraw_store.approve(request_id, actor=account.email))
    return support.audited_write(
        account, "admin.withdrawals.approve", request_id, request, message=APPROVED,
        item=item, body_key="withdrawal",
        before={"status": before["status"]},
        after={"status": item["status"], "reviewer": account.email},
    )


@router.post("/withdrawals/{request_id}/large-review")
def large_review(
    request_id: str, request: Request,
    account: AdminAccount = Depends(require_super_admin),
) -> Dict[str, Any]:
    before = support.call_guarded(lambda: withdraw_store.get_request(request_id))
    item = support.call_guarded(lambda: withdraw_store.large_review(request_id, actor=account.email))
    return support.audited_write(
        account, "admin.withdrawals.large_review", request_id, request, message=LARGE_REVIEWED,
        item=item, body_key="withdrawal",
        before={"status": before["status"], "reviewer": before.get("reviewer_id")},
        after={"status": item["status"], "large_reviewer": account.email},
    )


@router.post("/withdrawals/{request_id}/reject")
def reject_withdrawal(
    request_id: str, payload: RejectRequest, request: Request,
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    before = support.call_guarded(lambda: withdraw_store.get_request(request_id))
    item = support.call_guarded(
        lambda: withdraw_store.reject(request_id, payload.reason, actor=account.email)
    )
    return support.audited_write(
        account, "admin.withdrawals.reject", request_id, request, message=REJECTED,
        item=item, body_key="withdrawal",
        before={"status": before["status"], "amount_cents": before["amount_cents"]},
        after={"status": item["status"], "reason": payload.reason},
    )


@router.post("/withdrawals/{request_id}/voucher")
def upload_voucher(
    request_id: str, payload: VoucherRequest, request: Request,
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    item = support.call_guarded(
        lambda: withdraw_store.attach_voucher(request_id, payload.voucher_path)
    )
    return support.audited_write(
        account, "admin.withdrawals.voucher", request_id, request, message=VOUCHER_SAVED,
        item=item, body_key="withdrawal",
        after={"voucher_path": item.get("voucher_path")},
    )


@router.post("/withdrawals/{request_id}/paid")
def mark_paid(
    request_id: str, request: Request,
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    before = support.call_guarded(lambda: withdraw_store.get_request(request_id))
    item = support.call_guarded(lambda: withdraw_store.mark_paid(request_id, actor=account.email))
    return support.audited_write(
        account, "admin.withdrawals.paid", request_id, request, message=PAID,
        item=item, body_key="withdrawal",
        before={"status": before["status"]},
        after={"status": item["status"], "amount_cents": item["amount_cents"]},
    )


__all__ = [
    "APPROVED",
    "LARGE_REVIEWED",
    "PAID",
    "REJECTED",
    "RejectRequest",
    "VOUCHER_SAVED",
    "VoucherRequest",
    "router",
]
