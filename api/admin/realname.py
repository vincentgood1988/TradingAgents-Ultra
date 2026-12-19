"""运营端实名审核：脱敏列表、解密详情（写审计）、通过与驳回。

列表与审核动作都要求 ``approve`` 权限点；权限不足一律 404，不泄露入口是否存在。
完整姓名与身份证号只在详情端点返回，且每次解密都写一条 ``admin.realname.reveal`` 审计，
审计里只记字段名与尾号，不记明文。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status as http_status
from pydantic import BaseModel, Field

from admin import realname_store
from admin.accounts import AdminAccount
from api.admin import support
from api.admin.deps import require_permission

router = APIRouter(tags=["admin-realname"])

REQUIRED_PERMISSION = "approve"

REVEAL_ACTION = "admin.realname.reveal"
APPROVE_ACTION = "admin.realname.approve"
REJECT_ACTION = "admin.realname.reject"

APPROVE_MESSAGE = "已通过该实名申请"
REJECT_MESSAGE = "已驳回该实名申请"
STATUS_HINT = "状态只能是：" + "、".join(realname_store.STATUSES)

#: 审计里登记的字段名（不含值）。
REVEALED_FIELDS = ("real_name", "id_card_no")


class RejectRequest(BaseModel):
    reason: str = Field(default="", description="驳回原因，必填")


def _status_value(raw: Optional[str]) -> Optional[str]:
    text = str(raw or "").strip()
    if not text:
        return None
    if text not in realname_store.STATUSES:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=STATUS_HINT)
    return text


@router.get("/realname")
def list_realname(
    status: Optional[str] = Query(None),
    keyword: Optional[str] = Query(None),
    created_from: Optional[str] = Query(None),
    created_to: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20),
    current: AdminAccount = Depends(require_permission(REQUIRED_PERMISSION)),
) -> Dict[str, Any]:
    """待审列表：姓名脱敏、身份证只给尾号；响应体里没有密文与完整明文。"""
    current_page, size = support.page_args(page, page_size)
    body = support.call_guarded(
        lambda: realname_store.list_rows(
            status=_status_value(status),
            keyword=keyword,
            created_from=created_from,
            created_to=created_to,
            page=current_page,
            page_size=size,
        )
    )
    body.update(support.viewer_payload(current))
    return body


@router.get("/realname/{row_id}")
def realname_detail(
    row_id: str,
    request: Request,
    current: AdminAccount = Depends(require_permission(REQUIRED_PERMISSION)),
) -> Dict[str, Any]:
    """详情：点开才解密；每次解密写一条审计，审计里不含明文身份证。"""
    item = support.call_guarded(lambda: realname_store.reveal(row_id))
    support.audit(
        current,
        REVEAL_ACTION,
        target=row_id,
        request=request,
        after={
            "user_id": item.get("user_id"),
            "id_card_tail": item.get("id_card_tail"),
            "fields": list(REVEALED_FIELDS),
        },
    )
    body = dict(item)
    body.update({"audited": True, "audit_action": REVEAL_ACTION})
    body.update(support.viewer_payload(current))
    return body


@router.post("/realname/{row_id}/approve")
def approve_realname(
    row_id: str,
    request: Request,
    current: AdminAccount = Depends(require_permission(REQUIRED_PERMISSION)),
) -> Dict[str, Any]:
    """审核通过：只有待审核的申请能推进，记录审核人与时间。"""
    item = support.call_guarded(lambda: realname_store.approve(row_id, current.email))
    return support.audited_write(
        current,
        APPROVE_ACTION,
        target=row_id,
        request=request,
        message=APPROVE_MESSAGE,
        item=item,
        body_key="item",
        after={"status": item.get("status"), "reviewer_id": item.get("reviewer_id")},
    )


@router.post("/realname/{row_id}/reject")
def reject_realname(
    row_id: str,
    payload: RejectRequest,
    request: Request,
    current: AdminAccount = Depends(require_permission(REQUIRED_PERMISSION)),
) -> Dict[str, Any]:
    """审核驳回：原因必填，写入 reject_reason 后回给列表同一套结构。"""
    item = support.call_guarded(lambda: realname_store.reject(row_id, current.email, payload.reason))
    return support.audited_write(
        current,
        REJECT_ACTION,
        target=row_id,
        request=request,
        message=REJECT_MESSAGE,
        item=item,
        body_key="item",
        after={
            "status": item.get("status"),
            "reviewer_id": item.get("reviewer_id"),
            "reject_reason": item.get("reject_reason"),
        },
    )
