"""运营端鉴权依赖：令牌校验（``aud=admin``）、权限点判定与首登放行面。

用户端令牌（无 ``aud`` 或 ``aud="user"``）在这里一律 401：两端签名同一把密钥，
只有 ``aud`` 声明能把「同一个浏览器同时登录双端」与「令牌互不通用」同时成立。
"""

from __future__ import annotations

from typing import Callable, Optional, Tuple

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from admin import accounts as accounts_store
from admin import rbac
from admin import session_version
from admin.accounts import AdminAccount
from api.services import auth_service

_auth_scheme = HTTPBearer(auto_error=False)

ADMIN_AUDIENCE = auth_service.ADMIN_AUDIENCE

AUTH_REQUIRED = "请先登录运营账号"
AUTH_INVALID = "运营端登录状态无效，请重新登录"
PERMISSION_DENIED = "当前运营账号没有该权限"
PASSWORD_CHANGE_REQUIRED = "password_change_required"

#: 首次登录必须改密时唯一放行的接口尾缀；其余一律 403，避免拿着初始口令逛后台。
FIRST_LOGIN_ALLOWED = ("/me", "/password", "/totp/bind", "/logout")


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)


def decode_admin_credentials(token: str) -> dict:
    """解运营端令牌；解密失败、过期、``aud`` 不匹配都在这里收成 401。"""
    try:
        return auth_service.decode_admin_token(token)
    except Exception as exc:  # noqa: BLE001 - 任何解码失败都按未认证处理
        raise _unauthorized(AUTH_INVALID) from exc


def _account_for(payload: dict) -> AdminAccount:
    email = str(payload.get("email") or payload.get("sub") or "").strip().lower()
    if not email:
        raise _unauthorized(AUTH_INVALID)
    account = accounts_store.load(email)
    if account is None or account.email != email:
        raise _unauthorized(AUTH_INVALID)
    return account


def require_admin(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_auth_scheme),
) -> AdminAccount:
    """运营端唯一鉴权入口：不复用用户端 ``RequireUser``，只复用签名密钥。"""
    if not credentials:
        raise _unauthorized(AUTH_REQUIRED)
    payload = decode_admin_credentials(credentials.credentials)
    account = _account_for(payload)
    if not session_version.matches(payload, account.email):
        raise _unauthorized(AUTH_INVALID)
    if account.must_change_password and not any(
        request.url.path.endswith(suffix) for suffix in FIRST_LOGIN_ALLOWED
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=PASSWORD_CHANGE_REQUIRED)
    return account


def permission_grants(account: AdminAccount) -> Tuple[str, Tuple[str, ...]]:
    """取当前运营账号的角色与权限点：只认加载这个账号时读到的那一行。

    运营账号与用户账号是两套身份，邮箱相同也不互相覆盖；角色与权限点只从
    ``admin_accounts`` 读，改完下一次请求即生效。
    """
    return rbac.normalize_role(account.role), rbac.parse_permissions(account.permissions)


def _denied() -> HTTPException:
    """权限点不足一律 404：不回 403，避免泄露入口是否存在。"""
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=PERMISSION_DENIED)


def require_permission(permission: str) -> Callable[..., AdminAccount]:
    """按权限点收敛；超管视作全真，其余角色按表内权限点判定。"""

    def dependency(current: AdminAccount = Depends(require_admin)) -> AdminAccount:
        role, granted = permission_grants(current)
        if not rbac.has_permission(role, granted, permission):
            raise _denied()
        return current

    return dependency


def require_permissions(*permissions: str) -> Callable[..., AdminAccount]:
    """多个权限点同时成立才算通过（AND）；缺任一个都按 404 处理。"""

    def dependency(current: AdminAccount = Depends(require_admin)) -> AdminAccount:
        role, granted = permission_grants(current)
        if not all(rbac.has_permission(role, granted, key) for key in permissions):
            raise _denied()
        return current

    return dependency


def require_super_admin(current: AdminAccount = Depends(require_admin)) -> AdminAccount:
    role, _granted = permission_grants(current)
    if role != rbac.ROLE_SUPER:
        raise _denied()
    return current


require_finance = require_permission("finance")

require_finance_approve = require_permissions(*rbac.FINANCE_PAIR)

require_sys_config = require_permission("sys_config")

require_task_admin = require_permission("task_admin")

require_user_mgmt = require_permission("user_mgmt")

require_view_log = require_permission("view_log")

__all__ = [
    "ADMIN_AUDIENCE",
    "AUTH_INVALID",
    "AUTH_REQUIRED",
    "FIRST_LOGIN_ALLOWED",
    "PASSWORD_CHANGE_REQUIRED",
    "PERMISSION_DENIED",
    "decode_admin_credentials",
    "permission_grants",
    "require_admin",
    "require_finance",
    "require_finance_approve",
    "require_permission",
    "require_permissions",
    "require_sys_config",
    "require_super_admin",
    "require_task_admin",
    "require_user_mgmt",
    "require_view_log",
]
