"""运营端用户与账号端点共用的小工具：分页参数、审计落库、金额与时间格式化。

两个路由模块都从这里取，避免同一段参数处理各写一份。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from fastapi import Depends, HTTPException, Query, Request, status

from admin import store
from admin import user_store
from admin.accounts import AdminAccount
from admin.billing_store import InvalidPayload, NotFound
from admin.user_store import Action

PAGE_SIZE_MIN = 1
PAGE_SIZE_MAX = user_store.MAX_PAGE_SIZE

USER_NOT_FOUND = "账号不存在或已被清理"
USERS_NOT_READY = "账号数据尚未完成升级，请稍后重试"
SELF_ROLE_FORBIDDEN = "不能修改自己的角色或权限点"
LAST_SUPER_FORBIDDEN = "系统只剩这一个超级管理员，请先新增另一个超管再操作"
WALLET_NOT_CLEARED = "该账号钱包仍有余额，请先结清后再删除"


def client_ip(request: Optional[Request]) -> Optional[str]:
    if request is None:
        return None
    from api.main import _get_real_ip

    return _get_real_ip(request)


def page_args(page: int, page_size: int) -> tuple:
    """收敛分页入参：越界值钳到合法区间，不抛 400。"""
    current = max(1, int(page or 1))
    size = max(PAGE_SIZE_MIN, min(PAGE_SIZE_MAX, int(page_size or user_store.DEFAULT_PAGE_SIZE)))
    return current, size


def user_page(*, page: int, page_size: int, **filters: Any) -> Dict[str, Any]:
    """统一分页取数：先确认扩展列就绪，再收敛分页入参，最后交给读写层。"""
    require_ready()
    current, size = page_args(page, page_size)
    return user_store.list_users(page=current, page_size=size, **filters)


def viewer_payload(account: AdminAccount) -> Dict[str, Dict[str, str]]:
    return {"viewer": {"email": account.email}}


def page_params(page: int = Query(1, ge=1), page_size: int = Query(20)) -> Tuple[int, int]:
    """列表端点共用的分页入参：越界值钳到合法区间，四个财务列表只声明一次。"""
    return page_args(page, page_size)


def list_body(
    account: AdminAccount,
    filters: Any,
    loader: Callable[..., Dict[str, Any]],
    *,
    page: int,
    page_size: int,
    extra: Optional[Callable[[], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """列表端点统一收尾：分页取数（失败转 404/400）+ 可选附加读数 + viewer 段落。"""
    body = dict(call_guarded(lambda: loader(filters, page, page_size)))
    if extra is not None:
        body.update(call_guarded(extra))
    body.update(viewer_payload(account))
    return body


def guarded_page(
    account: AdminAccount,
    loader: Callable[[int, int], Dict[str, Any]],
    *,
    page: int,
    page_size: int,
    extra: Optional[Callable[[], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """分页端点统一收尾：收敛分页入参、失败转 404/400、附可选读数与 viewer 段落。"""
    current_page, size = page_args(page, page_size)
    body = dict(call_guarded(lambda: loader(current_page, size)))
    if extra is not None:
        body.update(call_guarded(extra))
    body.update(viewer_payload(account))
    return body


def call_guarded(call):
    """统一把存储层的「行不存在 / 入参不合法」转成 404 / 400，端点里不再各写一份。"""
    try:
        return call()
    except NotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidPayload as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


def audit(
    account: AdminAccount,
    action: str,
    target: str,
    *,
    request: Optional[Request] = None,
    before: Any = None,
    after: Any = None,
) -> None:
    store.write_audit(
        account.email,
        action,
        target=target,
        before=before,
        after=after,
        ip=client_ip(request),
    )


def audited_write(
    account: AdminAccount,
    action: str,
    target: str,
    request: Optional[Request],
    *,
    message: str,
    item: Any,
    body_key: str,
    before: Any = None,
    after: Any = None,
) -> Dict[str, Any]:
    """写操作统一收尾：先落审计，再回「ok + 文案 + 结果」三段式响应体。"""
    audit(account, action, target=target, request=request, before=before, after=after)
    return {"ok": True, "message": message, body_key: item}


def operator_row(user_id: str) -> Dict[str, Any]:
    """运营端只认运营账号与超级管理员；普通用户在这条链路上按不存在处理。"""
    from admin import rbac

    row = load_user(user_id)
    if rbac.normalize_role(row.get("role")) not in (rbac.ROLE_OPERATOR, rbac.ROLE_SUPER):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=USER_NOT_FOUND)
    return row


def act(
    account: AdminAccount,
    request: Optional[Request],
    action: Action,
    user_id: str,
) -> Dict[str, Any]:
    """按声明执行一次写操作：守卫 → 写入 → 审计 → 统一响应体。"""
    require_ready()
    row = operator_row(user_id) if action.operator_only else load_user(user_id)
    if action.self_guard:
        guard_self(account, row)
    if action.super_guard:
        guard_last_super(row)
    if action.wallet_guard:
        pending = user_store.wallet_total_cents(user_id)
        if pending > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"{WALLET_NOT_CLEARED}（当前余额 {yuan(pending)} 元）",
            )
    extra = action.apply(row) or {}
    audit(
        account,
        action.name,
        target=user_id,
        request=request,
        before=dict(action.before(row)) if action.before else None,
        after=dict(action.after(row, extra)) if action.after else None,
    )
    return {"ok": True, "message": action.message, **extra}


def require_ready() -> None:
    if not user_store.users_ready():
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=USERS_NOT_READY)


def load_user(user_id: str) -> Dict[str, Any]:
    row = user_store.get_user(user_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=USER_NOT_FOUND)
    return row


def guard_self(account: AdminAccount, row: Mapping[str, Any]) -> None:
    if str(account.email or "").strip().lower() == str(row.get("email") or "").strip().lower():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=SELF_ROLE_FORBIDDEN)


def guard_last_super(row: Mapping[str, Any]) -> None:
    """最后一个在用超管不允许被降级、禁用或删除，避免把自己锁在门外。"""
    from admin import rbac

    if rbac.normalize_role(row.get("role")) != rbac.ROLE_SUPER:
        return
    if user_store.count_super_admins(exclude_user_id=str(row.get("id"))) > 0:
        return
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=LAST_SUPER_FORBIDDEN)


def yuan(cents: int) -> str:
    return f"{int(cents or 0) / 100:.2f}"


def text_or_none(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


__all__ = [
    "LAST_SUPER_FORBIDDEN",
    "PAGE_SIZE_MAX",
    "PAGE_SIZE_MIN",
    "SELF_ROLE_FORBIDDEN",
    "USER_NOT_FOUND",
    "USERS_NOT_READY",
    "WALLET_NOT_CLEARED",
    "act",
    "audit",
    "audited_write",
    "call_guarded",
    "client_ip",
    "guard_last_super",
    "guard_self",
    "guarded_page",
    "list_body",
    "load_user",
    "operator_row",
    "page_args",
    "page_params",
    "user_page",
    "viewer_payload",
    "require_ready",
    "text_or_none",
    "yuan",
]
