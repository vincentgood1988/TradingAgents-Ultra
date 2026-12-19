"""运营端个人中心：本人账号信息、改密与自己的登录历史。

三个端点都只认当前登录账号，不接受外部指定账号或邮箱，
因此别人拿不到他人的登录记录，也改不了别人的口令。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from admin import profile_store
from admin import settings as settings_module
from admin.accounts import AdminAccount
from admin.billing_store import InvalidPayload
from api.admin import support
from api.admin.deps import permission_grants, require_admin
from api.services import auth_service

router = APIRouter(prefix="/profile", tags=["admin-profile"])

PASSWORD_ACTION = "admin.password.change"
CONFIRM_MISMATCH = "两次输入的新密码不一致"


class ProfilePasswordRequest(BaseModel):
    current_password: Optional[str] = Field(None, description="当前密码")
    new_password: str = Field(..., description="新密码")
    confirm_password: Optional[str] = Field(None, description="确认新密码")


@router.get("")
def profile(current: AdminAccount = Depends(require_admin)) -> Dict[str, Any]:
    """本人账号：邮箱、角色、权限点、动态验证器状态与上次登录。"""
    role, permissions = permission_grants(current)
    body = profile_store.build_profile(current, role, permissions)
    body.update(support.viewer_payload(current))
    return body


@router.post("/password")
def change_password(
    payload: ProfilePasswordRequest,
    request: Request,
    current: AdminAccount = Depends(require_admin),
) -> Dict[str, Any]:
    """改自己的密码：校验当前密码后换哈希并递增会话版本，当前设备换发新令牌。"""
    confirm = payload.confirm_password
    if confirm is not None and confirm != payload.new_password:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=CONFIRM_MISMATCH)
    try:
        result = profile_store.change_password(
            current, payload.current_password, payload.new_password
        )
    except InvalidPayload as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    support.audit(
        current,
        PASSWORD_ACTION,
        target=current.email,
        request=request,
        after={"token_version": result["token_version"], "credential_source": result["credential_source"]},
    )
    hours = settings_module.session_hours()
    token = auth_service.create_admin_token(
        current.email, current.email, hours, token_version=result["token_version"]
    )
    return {
        "ok": True,
        "message": profile_store.PASSWORD_CHANGED,
        "token_version": result["token_version"],
        "credential_source": result["credential_source"],
        "token": token,
        "expires_in": hours * 3600,
    }


@router.get("/logins")
def logins(current: AdminAccount = Depends(require_admin)) -> Dict[str, Any]:
    """本人登录历史：时间、地址网段、设备描述与结果，按时间倒序。"""
    body = profile_store.login_history(current.email)
    body.update(support.viewer_payload(current))
    return body


__all__ = ["CONFIRM_MISMATCH", "PASSWORD_ACTION", "ProfilePasswordRequest", "router"]
