"""用户管理端点：检索分页、三态处置、推广关系与导出。

列表与导出只承载账号面字段，不含任何交易数据列。权限点不足一律 404（见 deps）。
列表、导出与详情一律只认普通用户（``role='user'``）：运营账号归「账号管理」，不进本页。
运营角色与权限点只认 ``admin_accounts``（见设计文档 §3.1），本页不提供改角色的入口。
"""

from __future__ import annotations

import csv
import io
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from admin import rbac
from admin import user_store
from admin.accounts import AdminAccount
from api.admin import support
from api.admin.deps import require_permission

router = APIRouter(tags=["admin-users"])

USER_MGMT = "user_mgmt"

CSV_HEADER = ("邮箱", "手机号", "昵称", "角色", "状态", "注册时间")
CSV_LIMIT = 5000


class CommissionRatioRequest(BaseModel):
    """用户级佣金比例：null 恢复分档，数字按百分比；非数字交给存储层报 400。"""

    ratio_percent: Any = Field(None, description="百分比，最多 50；null 表示按分档规则")


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\r", " ").replace("\n", " ")


def _csv_stamp(value: Any) -> str:
    return _csv_cell(value).replace("T", " ")[:19]


def _detail_payload(row: Dict[str, Any], account: AdminAccount) -> Dict[str, Any]:
    public = user_store.public_row(row)
    role = public["role"]
    permissions = public["permissions"]
    user_id = public["id"]
    return {
        "account": {
            "id": user_id,
            "email": public["email"],
            "phone": public["phone"],
            "nickname": public["nickname"],
            "register_channel": row.get("register_channel"),
            "registered_at": public["registered_at"],
            "created_at": public["created_at"],
            "last_login_at": public["last_login_at"],
            "last_login_ip": public["last_login_ip"],
            "status": public["status"],
            "status_label": public["status_label"],
        },
        "role": {
            "role": role,
            "role_label": rbac.role_label(role),
            "permissions": permissions,
            "permission_items": rbac.describe_permissions(role, permissions),
            "finance_zone": rbac.has_finance_zone(role, permissions),
            "data_scope": "本人数据（行级隔离）",
            "token_version": public["token_version"],
            "must_change_password": public["must_change_password"],
            "totp_enabled": public["totp_enabled"],
        },
        "subscription": user_store.subscription_summary(user_id),
        "wallet": user_store.wallet_summary(user_id),
        "commission": user_store.commission_summary(user_id),
        "withdrawals": user_store.withdraw_summary(user_id),
        "realname": user_store.realname_summary(user_id),
        "invites": user_store.invite_summary(row),
        "commission_ratio_override": user_store.commission_ratio_percent(row),
        "viewer": {"email": account.email},
    }


@router.get("/export")
def export_users(
    request: Request,
    keyword: Optional[str] = Query(None),
    user_status: Optional[str] = Query(None, alias="status"),
    account: AdminAccount = Depends(require_permission(USER_MGMT)),
) -> Response:
    support.require_ready()
    result = user_store.list_users(keyword=keyword, role=rbac.ROLE_USER, status=user_status, page=1, page_size=CSV_LIMIT)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(CSV_HEADER)
    for item in result["items"]:
        writer.writerow(
            [
                _csv_cell(item["email"]),
                _csv_cell(item["phone"]),
                _csv_cell(item["nickname"]),
                _csv_cell(item["role_label"]),
                _csv_cell(item["status_label"]),
                _csv_stamp(item["registered_at"]),
            ]
        )
    body = ("\ufeff" + buffer.getvalue()).encode("utf-8")
    support.audit(
        account,
        "admin.users.export",
        target=f"rows={len(result['items'])}",
        request=request,
        after={"rows": len(result["items"]), "filters": {"keyword": keyword, "role": rbac.ROLE_USER, "status": user_status}},
    )
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="users-{datetime.now(timezone.utc).strftime("%Y%m%d")}.csv"'
        },
    )


@router.get("")
def list_users(
    keyword: Optional[str] = Query(None),
    email: Optional[str] = Query(None),
    phone: Optional[str] = Query(None),
    nickname: Optional[str] = Query(None),
    user_status: Optional[str] = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(user_store.DEFAULT_PAGE_SIZE),
    account: AdminAccount = Depends(require_permission(USER_MGMT)),
) -> Dict[str, Any]:
    # 本页只承载普通用户：运营账号一律在「账号管理」维护，这里把角色条件钉死成 user。
    filters = {"keyword": keyword, "email": email, "phone": phone, "nickname": nickname, "role": rbac.ROLE_USER}
    result = support.user_page(page=page, page_size=page_size, status=user_status, **filters)
    return {**result, **support.viewer_payload(account)}


@router.get("/{user_id}")
def user_detail(
    user_id: str,
    account: AdminAccount = Depends(require_permission(USER_MGMT)),
) -> Dict[str, Any]:
    support.require_ready()
    row = support.load_user(user_id)
    # 与列表同口径：非普通用户的账号不属于本页，按不存在处理而不是把运营账号详情漏出去。
    if rbac.normalize_role(row.get("role")) != rbac.ROLE_USER:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=support.USER_NOT_FOUND)
    return _detail_payload(row, account)


@router.put("/{user_id}/commission-ratio")
def set_commission_ratio(
    user_id: str,
    payload: CommissionRatioRequest,
    request: Request,
    account: AdminAccount = Depends(require_permission(USER_MGMT)),
) -> Dict[str, Any]:
    support.require_ready()
    row = support.load_user(user_id)
    if rbac.normalize_role(row.get("role")) != rbac.ROLE_USER:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=support.USER_NOT_FOUND)
    before = user_store.commission_ratio_percent(row)
    after = support.call_guarded(lambda: user_store.set_commission_ratio(user_id, payload.ratio_percent))
    support.audit(
        account,
        "admin.users.commission_ratio",
        target=user_id,
        request=request,
        before={"commission_ratio_override": before},
        after={"commission_ratio_override": after},
    )
    return {"ok": True, "commission_ratio_override": after}


@router.post("/{user_id}/disable")
def disable_user(
    user_id: str,
    request: Request,
    account: AdminAccount = Depends(require_permission(USER_MGMT)),
) -> Dict[str, Any]:
    return support.act(account, request, user_store.USER_ACTIONS["disable"], user_id)


@router.post("/{user_id}/enable")
def enable_user(
    user_id: str,
    request: Request,
    account: AdminAccount = Depends(require_permission(USER_MGMT)),
) -> Dict[str, Any]:
    return support.act(account, request, user_store.USER_ACTIONS["enable"], user_id)


@router.post("/{user_id}/delete")
def delete_user(
    user_id: str,
    request: Request,
    account: AdminAccount = Depends(require_permission(USER_MGMT)),
) -> Dict[str, Any]:
    return support.act(account, request, user_store.USER_ACTIONS["delete"], user_id)


@router.post("/{user_id}/force-logout")
def force_logout(
    user_id: str,
    request: Request,
    account: AdminAccount = Depends(require_permission(USER_MGMT)),
) -> Dict[str, Any]:
    return support.act(account, request, user_store.USER_ACTIONS["force_logout"], user_id)


__all__ = ["CSV_HEADER", "router"]
