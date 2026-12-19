"""个人中心读数：本人账号信息、登录历史与改密。

账号来源二选一：账号表里同邮箱且有口令哈希的一行优先，没有就回落到引导超管记录。
两处口令都按同一套 scrypt 哈希校验，改密只写命中的那一处，写完全不落明文。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from admin import accounts as accounts_store
from admin import audit_store, device, ops_store, rbac, session_version, store, user_store
from admin.billing_store import InvalidPayload
from admin.security import password as password_tool
from admin.task_registry import to_cst

LOGIN_TABLE = "admin_login_log"

#: 个人中心只列最近几条：与静态稿的「最近 5 条」一致。
LOGIN_LIMIT = 5

SOURCE_USERS = "users"
SOURCE_BOOTSTRAP = "bootstrap"

MISSING_CURRENT = "请输入当前密码"
CURRENT_WRONG = "当前密码不正确"
MISSING_NEW = "请输入新密码"
SAME_AS_CURRENT = "新密码不能与当前密码相同"
PASSWORD_CHANGED = "密码已更新，其他设备需要重新登录"

LOGIN_COLUMNS = "id, ip, ua, result, reason, created_at"


def credential_source(email: str, engine: Any = None) -> Tuple[str, Optional[Dict[str, Any]]]:
    """口令存在哪一处：账号表里的行带哈希时走账号表，否则走引导超管记录。

    列表口径的行不带口令列，哈希单独按主键取，明文只在本次比对时进内存。
    """
    row = user_store.find_by_email(email, engine=engine)
    if row is None:
        return SOURCE_BOOTSTRAP, None
    return (SOURCE_USERS if _password_hash(row, engine=engine) else SOURCE_BOOTSTRAP), row


def _password_hash(row: Dict[str, Any], engine: Any = None) -> str:
    """取一行的口令哈希；行不存在或没有哈希时返回空串。"""
    secret = user_store.credential_row(str(row.get("id") or ""), engine=engine) or {}
    return str(secret.get("password_hash") or "")


def verify_current(email: str, plain: str, engine: Any = None) -> bool:
    source, row = credential_source(email, engine=engine)
    if source == SOURCE_USERS:
        return password_tool.verify_password(plain, _password_hash(row or {}, engine=engine))
    return accounts_store.verify_password(plain, engine=engine, email=email)


def _last_login(email: str, row: Optional[Dict[str, Any]], engine: Any = None) -> Dict[str, Optional[str]]:
    """上一次成功登录：优先取登录记录，没有记录时回落到账号表上的最后登录时间。"""
    latest = store.fetch_one(
        f"SELECT ip, created_at FROM {LOGIN_TABLE} WHERE lower(email) = :email AND result = :result "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        {"email": email.lower(), "result": "success"},
        engine=engine,
    )
    if latest:
        return {
            "last_login_at": latest.get("created_at"),
            "last_login_ip": ops_store.mask_ip_segment(latest.get("ip")),
        }
    if row:
        return {
            "last_login_at": row.get("last_login_at"),
            "last_login_ip": ops_store.mask_ip_segment(row.get("last_login_ip")),
        }
    return {"last_login_at": None, "last_login_ip": None}


def build_profile(
    account: Any,
    role: str,
    permissions: Tuple[str, ...],
    engine: Any = None,
) -> Dict[str, Any]:
    """本人账号：邮箱、角色、权限点、动态验证器状态、上次登录与会话版本。"""
    email = str(account.email or "").strip().lower()
    source, row = credential_source(email, engine=engine)
    role_key = rbac.normalize_role(role)
    granted = rbac.effective_permissions(role_key, list(permissions))
    last = _last_login(email, row, engine=engine)
    return {
        "account": {
            "id": str((row or {}).get("id") or ""),
            "email": email,
            "role": role_key,
            "role_label": rbac.role_label(role_key),
            "permissions": list(granted),
            "permission_items": rbac.describe_permissions(role_key, list(granted)),
            "totp_enabled": bool(account.totp_enabled),
            "must_change_password": bool(account.must_change_password),
            "token_version": session_version.current(email, engine=engine),
            "credential_source": source,
            "last_login_at": to_cst(last["last_login_at"]),
            "last_login_ip": last["last_login_ip"],
        }
    }


def login_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """一条登录记录：地址只给网段，设备给可读描述，原始 UA 不出服务端。"""
    return {
        "id": row.get("id"),
        "created_at": to_cst(row.get("created_at")),
        "ip": ops_store.mask_ip_segment(row.get("ip")),
        "device": device.describe(row.get("ua")),
        "result": str(row.get("result") or ""),
        "result_label": audit_store.LOGIN_RESULTS.get(
            str(row.get("result") or ""), str(row.get("result") or "")
        ),
        "reason": row.get("reason") or "",
    }


def login_history(email: str, *, limit: int = LOGIN_LIMIT, engine: Any = None) -> Dict[str, Any]:
    """只按当前登录账号取自己的登录记录，时间倒序；不接受外部指定账号。"""
    cleaned = str(email or "").strip().lower()
    rows: List[Dict[str, Any]] = store.fetch_all(
        f"SELECT {LOGIN_COLUMNS} FROM {LOGIN_TABLE} WHERE lower(email) = :email "
        "ORDER BY created_at DESC, id DESC LIMIT :limit",
        {"email": cleaned, "limit": max(1, int(limit))},
        engine=engine,
    )
    total = store.fetch_one(
        f"SELECT COUNT(*) AS total FROM {LOGIN_TABLE} WHERE lower(email) = :email",
        {"email": cleaned},
        engine=engine,
    ) or {}
    return {"items": [login_row(row) for row in rows], "total": int(total.get("total") or 0), "limit": limit}


def password_problems(current: str, new_password: str, *, allow_empty_current: bool = False) -> Optional[str]:
    """逐条给出不满足项；全部通过时返回 ``None``。"""
    supplied = str(current or "").strip()
    target = str(new_password or "")
    if not supplied and not allow_empty_current:
        return MISSING_CURRENT
    if not target:
        return MISSING_NEW
    if supplied and target == supplied:
        return SAME_AS_CURRENT
    issues = password_tool.password_problems(target, current=supplied)
    return "；".join(issues) if issues else None


def change_password(
    account: Any,
    current_password: Optional[str],
    new_password: Optional[str],
    *,
    allow_empty_current: bool = False,
    engine: Any = None,
) -> Dict[str, Any]:
    """改自己的口令：校验当前口令 → 校验新口令 → 换哈希 → 递增会话版本。"""
    email = str(account.email or "").strip().lower()
    supplied = str(current_password or "").strip()
    problem = password_problems(supplied, str(new_password or ""), allow_empty_current=allow_empty_current)
    if problem:
        raise InvalidPayload(problem)
    if supplied and not verify_current(email, supplied, engine=engine):
        raise InvalidPayload(CURRENT_WRONG)
    plain = str(new_password or "")
    if verify_current(email, plain, engine=engine):
        raise InvalidPayload(SAME_AS_CURRENT)
    source, row = credential_source(email, engine=engine)
    if source == SOURCE_USERS:
        user_store.set_password(
            str(row.get("id") or ""),
            password_tool.hash_password(plain),
            must_change_password=False,
            engine=engine,
        )
    else:
        accounts_store.set_password(
            plain, must_change_password=False, actor=email, engine=engine, email=email
        )
    return {
        "token_version": session_version.bump(email, actor=email, engine=engine),
        "credential_source": source,
    }


__all__ = [
    "CURRENT_WRONG",
    "LOGIN_LIMIT",
    "MISSING_CURRENT",
    "MISSING_NEW",
    "PASSWORD_CHANGED",
    "SAME_AS_CURRENT",
    "SOURCE_BOOTSTRAP",
    "SOURCE_USERS",
    "build_profile",
    "change_password",
    "credential_source",
    "login_history",
    "login_row",
    "password_problems",
    "verify_current",
]
