"""佣金与邀请端点：分档规则、佣金流水、批量结算与邀请关系。

规则保存时校验边界单调递增；结算按 T+N 解冻并写入钱包；邀请关系只读。
权限点不足一律 404（见 deps）。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from admin import commission_store, invite_store
from admin.accounts import AdminAccount
from api.admin import support
from api.admin.deps import require_finance_approve, require_user_mgmt

router = APIRouter(tags=["admin-commission"])

RULES_SAVED = "分档规则已保存，次日生效"
SETTLED = "批量结算已完成"


class RuleTier(BaseModel):
    min_invitee: int = Field(..., ge=0, description="人数下限（含）")
    max_invitee: Optional[int] = Field(None, description="人数上限（含），留空表示不封顶")
    ratio_bp: int = Field(..., description="佣金万分比，2000 表示 20%")


class RulesRequest(BaseModel):
    tiers: List[RuleTier] = Field(..., description="按人数下限升序排列的档位")
    unlock_days: Optional[int] = Field(None, description="解冻天数，留空沿用当前值")


@router.get("/commission/rules")
def read_rules(account: AdminAccount = Depends(require_finance_approve)) -> Dict[str, Any]:
    return {**commission_store.describe_rules(), **support.viewer_payload(account)}


@router.put("/commission/rules")
def save_rules(
    payload: RulesRequest, request: Request,
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    before = commission_store.describe_rules()
    tiers = [tier.model_dump() for tier in payload.tiers]
    rules = support.call_guarded(
        lambda: commission_store.save_rules(tiers, payload.unlock_days, actor=account.email)
    )
    return support.audited_write(
        account, "admin.commission.rules", "commission.rules", request, message=RULES_SAVED,
        item=rules, body_key="rules",
        before={"tiers": before["tiers"], "unlock_days": before["unlock_days"]},
        after={"tiers": rules["tiers"], "unlock_days": rules["unlock_days"]},
    )


@router.get("/commission/records")
def list_records(
    inviter: Optional[str] = Query(None, description="推广人 ID 或邮箱"),
    order_id: Optional[str] = Query(None),
    record_status: Optional[str] = Query(None, alias="status"),
    created_from: Optional[str] = Query(None),
    created_to: Optional[str] = Query(None),
    unlock_from: Optional[str] = Query(None),
    unlock_to: Optional[str] = Query(None),
    pager: Tuple[int, int] = Depends(support.page_params),
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    filters = dict(
        inviter=inviter, order_id=order_id, status=record_status, created_from=created_from,
        created_to=created_to, unlock_from=unlock_from, unlock_to=unlock_to,
    )
    return support.list_body(account, filters, commission_store.list_records, page=pager[0], page_size=pager[1])


@router.get("/commission/records/{record_id}")
def record_detail(
    record_id: str,
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    item = support.call_guarded(lambda: commission_store.get_record(record_id))
    return {**item, **support.viewer_payload(account)}


@router.post("/commission/settle")
def settle(
    request: Request,
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    """手动跑一次批量结算：先补齐缺佣金的有效订单，再解冻到期的佣金。"""
    accrued = commission_store.accrue_pending()
    settled = commission_store.settle_due()
    item = {
        "accrued": accrued,
        "accrued_count": len(accrued),
        "settled": settled["settled"],
        "settled_count": settled["count"],
        "total_cents": settled["total_cents"],
    }
    return support.audited_write(
        account, "admin.commission.settle", "commission", request, message=SETTLED,
        item=item, body_key="result",
        after={"accrued_count": item["accrued_count"], "settled_count": item["settled_count"],
               "total_cents": item["total_cents"]},
    )


@router.get("/invites")
def list_invites(
    inviter: Optional[str] = Query(None, description="推广人邮箱或 ID"),
    invitee_user_id: Optional[str] = Query(None),
    bound_from: Optional[str] = Query(None),
    bound_to: Optional[str] = Query(None),
    pager: Tuple[int, int] = Depends(support.page_params),
    account: AdminAccount = Depends(require_user_mgmt),
) -> Dict[str, Any]:
    filters = dict(inviter=inviter, invitee_user_id=invitee_user_id, bound_from=bound_from, bound_to=bound_to)
    return support.list_body(account, filters, invite_store.list_invites, page=pager[0], page_size=pager[1])


__all__ = [
    "RULES_SAVED",
    "SETTLED",
    "RuleTier",
    "RulesRequest",
    "router",
]
