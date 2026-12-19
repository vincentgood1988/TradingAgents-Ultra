"""支付端点：订单检索与退款、渠道凭据配置与自检。

渠道凭据一律加密入库、掩码出库：列表与详情都不返回明文或密文。
权限点不足一律 404（见 deps）：订单面要求 finance 与 approve 同时成立，渠道面要求 sys_config。
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from admin import channel_store
from admin import order_store
from admin.accounts import AdminAccount
from admin.billing_store import InvalidPayload, NotFound
from api.admin import support
from api.admin.deps import require_finance_approve, require_sys_config

router = APIRouter(tags=["admin-payment"])

REFUNDED = "退款已完成，订阅已撤销，佣金撤销标记位已置为待处理"
REDEEMED = "人工核销已完成，订阅已开通"
REDEEM_NOTE_REQUIRED = "请填写核销备注"
REDEEM_NOT_PENDING = "订单不是待支付状态，不能核销"
CHANNEL_UPDATED = "渠道凭据已保存，掩码字段保持原值"
CHANNEL_TOGGLED = "渠道启停状态已切换"

REFUND_AUDIT_FIELDS = ("status", "refunded_at", "reason", "revoked_subscriptions", "watches_disabled", "commission_revoked")
REDEEM_AUDIT_FIELDS = ("status", "paid_at", "channel_txn_id")


def order_audit_after(item: Dict[str, Any]) -> Dict[str, Any]:
    return {key: item[key] for key in REFUND_AUDIT_FIELDS}


def redeem_audit_after(item: Dict[str, Any], note: str) -> Dict[str, Any]:
    body = {key: item[key] for key in REDEEM_AUDIT_FIELDS}
    body["note"] = note
    return body


class RefundRequest(BaseModel):
    reason: str = Field(..., description="退款原因，必填")


class RedeemRequest(BaseModel):
    channel_txn_id: Optional[str] = Field(None, description="渠道流水号，选填")
    note: str = Field(..., description="核销备注，必填")


class ChannelCredentialsRequest(BaseModel):
    credentials: Dict[str, str] = Field(default_factory=dict, description="凭据键值；传掩码表示不改")


class ChannelToggleRequest(BaseModel):
    enabled: Optional[bool] = Field(None, description="不传则按当前状态取反")


@router.get("/orders")
def list_orders(
    trade_id: Optional[str] = Query(None),
    email: Optional[str] = Query(None),
    channel: Optional[str] = Query(None),
    order_status: Optional[str] = Query(None, alias="status"),
    created_from: Optional[str] = Query(None),
    created_to: Optional[str] = Query(None),
    pager: Tuple[int, int] = Depends(support.page_params),
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    filters = dict(
        trade_id=trade_id, email=email, channel=channel, status=order_status,
        created_from=created_from, created_to=created_to,
    )
    return support.list_body(
        account, filters, order_store.list_orders, page=pager[0], page_size=pager[1], extra=order_store.summary
    )


@router.get("/orders/{order_id}")
def order_detail(
    order_id: str,
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    item = support.call_guarded(lambda: order_store.get_order(order_id))
    return {**item, **support.viewer_payload(account)}


@router.post("/orders/{order_id}/refund")
def refund_order(
    order_id: str, payload: RefundRequest, request: Request,
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    item = support.call_guarded(lambda: order_store.refund(order_id, payload.reason))
    return support.audited_write(
        account, "admin.orders.refund", order_id, request, message=REFUNDED, item=item, body_key="order",
        before={"status": order_store.STATUS_PAID, "amount_cents": item["amount_cents"]},
        after=order_audit_after(item),
    )


@router.post("/orders/{order_id}/redeem")
def redeem_order(
    order_id: str, payload: RedeemRequest, request: Request,
    account: AdminAccount = Depends(require_finance_approve),
) -> Dict[str, Any]:
    note = (payload.note or "").strip()
    if not note:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=REDEEM_NOTE_REQUIRED)
    before = support.call_guarded(lambda: order_store.get_order(order_id))
    if before["status"] != order_store.STATUS_PENDING:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=REDEEM_NOT_PENDING)
    payload_body = {"source": "manual", "operator": account.email, "note": note}
    try:
        item = order_store.mark_paid(
            before["trade_id"], channel_txn_id=payload.channel_txn_id, raw_payload=payload_body
        )
    except NotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidPayload as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if item.get("idempotent"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=REDEEM_NOT_PENDING)
    return support.audited_write(
        account, "admin.orders.redeem", order_id, request, message=REDEEMED, item=item, body_key="order",
        before={"status": before["status"]},
        after=redeem_audit_after(item, note),
    )


@router.get("/channels")
def list_channels(account: AdminAccount = Depends(require_sys_config)) -> Dict[str, Any]:
    return {**channel_store.list_channels(), **support.viewer_payload(account)}


@router.put("/channels/{code}")
def update_channel(
    code: str,
    payload: ChannelCredentialsRequest,
    request: Request,
    account: AdminAccount = Depends(require_sys_config),
) -> Dict[str, Any]:
    before = support.call_guarded(lambda: channel_store.get_channel(code))
    channel = support.call_guarded(
        lambda: channel_store.update_credentials(code, payload.credentials, actor=account.email)
    )
    filled = [item["key"] for item in channel["credentials"] if item["filled"]]
    return support.audited_write(
        account, "admin.channels.update", code, request, message=CHANNEL_UPDATED, item=channel,
        body_key="channel",
        before={"configured": before["configured"], "enabled": before["enabled"]},
        after={"configured": channel["configured"], "enabled": channel["enabled"], "fields": filled},
    )


@router.post("/channels/{code}/toggle")
def toggle_channel(
    code: str,
    request: Request,
    payload: Optional[ChannelToggleRequest] = None,
    account: AdminAccount = Depends(require_sys_config),
) -> Dict[str, Any]:
    before = support.call_guarded(lambda: channel_store.get_channel(code))
    channel = support.call_guarded(
        lambda: channel_store.set_enabled(code, None if payload is None else payload.enabled, actor=account.email)
    )
    return support.audited_write(
        account, "admin.channels.toggle", code, request, message=CHANNEL_TOGGLED, item=channel, body_key="channel",
        before={"enabled": before["enabled"]},
        after={"enabled": channel["enabled"]},
    )


@router.post("/channels/{code}/test")
def test_channel(
    code: str,
    request: Request,
    account: AdminAccount = Depends(require_sys_config),
) -> Dict[str, Any]:
    channel = support.call_guarded(lambda: channel_store.get_channel(code))
    result = support.call_guarded(lambda: channel_store.verify(code))
    support.audit(
        account,
        "admin.channels.test",
        target=code,
        request=request,
        after={"status": result["status"], "ok": result["ok"], "configured": channel["configured"]},
    )
    return {"ok": result["ok"], "message": result["detail"], "result": result, "channel": channel}


__all__ = [
    "CHANNEL_TOGGLED",
    "CHANNEL_UPDATED",
    "ChannelCredentialsRequest",
    "ChannelToggleRequest",
    "REDEEMED",
    "REDEEM_NOTE_REQUIRED",
    "REDEEM_NOT_PENDING",
    "REFUNDED",
    "RedeemRequest",
    "RefundRequest",
    "router",
]
