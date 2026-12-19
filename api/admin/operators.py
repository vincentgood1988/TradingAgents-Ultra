"""运营账号端点：新增、详情、禁用、重置口令与重置动态验证器。

只处理运营账号与超级管理员两类账号；普通用户走用户管理端点。
临时口令只在创建与重置的响应里出现一次，库里只留哈希。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from admin import rbac
from admin import user_store
from admin.accounts import AdminAccount
from admin.security import password as password_tool
from api.admin import support
from api.admin.deps import require_super_admin

router = APIRouter(tags=["admin-operators"])

OPERATOR_ROLES = (rbac.ROLE_OPERATOR, rbac.ROLE_SUPER)
UNKNOWN_ROLE = "角色取值非法，只能是运营账号或超级管理员"
DUPLICATE_EMAIL = "该邮箱已被占用"
CREATED = "运营账号已创建，请把初始口令交给本人"
TEMP_PASSWORD_FAILED = "临时口令生成失败，请重试"


class OperatorCreateRequest(BaseModel):
    email: str = Field(..., description="运营账号邮箱")
    role: str = Field(rbac.ROLE_OPERATOR, description="operator / super_admin")
    permissions: List[str] = Field(default_factory=list, description="权限点数组")


def _operator_payload(row: Dict[str, Any]) -> Dict[str, Any]:
    public = user_store.public_row(row)
    role = public["role"]
    permissions = public["permissions"]
    return {
        **public,
        "permission_items": rbac.describe_permissions(role, permissions),
        "finance_zone": rbac.has_finance_zone(role, permissions),
    }


@router.get("")
def list_operators(
    operator_status: Optional[str] = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(user_store.DEFAULT_PAGE_SIZE),
    account: AdminAccount = Depends(require_super_admin),
) -> Dict[str, Any]:
    result = support.user_page(page=page, page_size=page_size, roles=OPERATOR_ROLES, status=operator_status)
    result["items"] = [_operator_payload(item) for item in result["items"]]
    result["super_admin_count"] = user_store.count_super_admins()
    return {**result, **support.viewer_payload(account)}


@router.post("", status_code=status.HTTP_201_CREATED)
def create_operator(
    payload: OperatorCreateRequest,
    request: Request,
    account: AdminAccount = Depends(require_super_admin),
) -> Dict[str, Any]:
    support.require_ready()
    if payload.role not in OPERATOR_ROLES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=UNKNOWN_ROLE)
    try:
        permissions = rbac.dump_permissions(payload.permissions)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    plain = user_store.new_temp_password()
    if password_tool.password_problems(plain):
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=TEMP_PASSWORD_FAILED)
    try:
        user_id = user_store.create_account(
            email=payload.email,
            role=payload.role,
            permissions=permissions,
            password_hash=password_tool.hash_password(plain),
            must_change_password=True,
        )
    except user_store.DuplicateEmail as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=DUPLICATE_EMAIL) from exc
    support.audit(
        account,
        "admin.operators.create",
        target=user_id,
        request=request,
        after={
            "email": payload.email,
            "role": payload.role,
            "permissions": list(rbac.parse_permissions(permissions)),
        },
    )
    return {
        "ok": True,
        "message": CREATED,
        "id": user_id,
        "email": str(payload.email).strip().lower(),
        "role": payload.role,
        "permissions": list(rbac.parse_permissions(permissions)),
        "temp_password": plain,
        "must_change_password": True,
    }


@router.get("/{user_id}")
def operator_detail(
    user_id: str,
    account: AdminAccount = Depends(require_super_admin),
) -> Dict[str, Any]:
    support.require_ready()
    return _operator_payload(support.operator_row(user_id))


@router.post("/{user_id}/disable")
def disable_operator(
    user_id: str,
    request: Request,
    account: AdminAccount = Depends(require_super_admin),
) -> Dict[str, Any]:
    return support.act(account, request, user_store.OPERATOR_ACTIONS["disable"], user_id)


@router.post("/{user_id}/reset-password")
def reset_operator_password(
    user_id: str,
    request: Request,
    account: AdminAccount = Depends(require_super_admin),
) -> Dict[str, Any]:
    return support.act(account, request, user_store.OPERATOR_ACTIONS["reset_password"], user_id)


@router.post("/{user_id}/reset-totp")
def reset_operator_totp(
    user_id: str,
    request: Request,
    account: AdminAccount = Depends(require_super_admin),
) -> Dict[str, Any]:
    return support.act(account, request, user_store.OPERATOR_ACTIONS["reset_totp"], user_id)


__all__ = [
    "CREATED",
    "DUPLICATE_EMAIL",
    "OperatorCreateRequest",
    "OPERATOR_ROLES",
    "UNKNOWN_ROLE",
    "router",
]
