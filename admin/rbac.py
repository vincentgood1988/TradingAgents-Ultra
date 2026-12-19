"""角色与权限点判定：六个权限点、三种角色，超管恒为全真。

权限点存放在 ``admin_accounts.permissions``（JSON 数组），角色存放在 ``admin_accounts.role``；
用户表里的角色与权限点属于用户端，不参与运营端判定。
本模块只做纯函数判定，不读库、不抛 HTTP 异常，便于单测与复用。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Iterable, List, Optional, Tuple

LOGGER = logging.getLogger(__name__)

PERMISSIONS: dict = {
    "finance": "财务",
    "approve": "审批",
    "user_mgmt": "用户管理",
    "sys_config": "系统配置",
    "view_log": "日志查看",
    "task_admin": "任务管理",
}

PERMISSION_KEYS: Tuple[str, ...] = tuple(PERMISSIONS)

ROLE_USER = "user"
ROLE_OPERATOR = "operator"
ROLE_SUPER = "super_admin"
ROLES: Tuple[str, ...] = (ROLE_USER, ROLE_OPERATOR, ROLE_SUPER)

ROLE_LABELS = {
    ROLE_USER: "普通用户",
    ROLE_OPERATOR: "运营账号",
    ROLE_SUPER: "超级管理员",
}

FINANCE_PAIR = ("finance", "approve")


def normalize_role(raw: Any) -> str:
    """认不出的角色一律按普通用户处理，避免脏值意外提权。"""
    text = str(raw or "").strip().lower()
    return text if text in ROLES else ROLE_USER


def role_label(role: Any) -> str:
    return ROLE_LABELS.get(normalize_role(role), ROLE_LABELS[ROLE_USER])


def parse_permissions(raw: Any) -> Tuple[str, ...]:
    """把 ``admin_accounts.permissions`` 的 JSON 数组解成权限点元组。

    未知权限点丢弃，顺序按声明顺序固定：库里多写了一项也提不了权。
    """
    if raw is None or raw == "":
        return ()
    values: Iterable[Any]
    if isinstance(raw, (list, tuple, set)):
        values = raw
    else:
        try:
            decoded = json.loads(str(raw))
        except (TypeError, ValueError):
            LOGGER.warning("权限点字段不是合法 JSON，按空集合处理")
            return ()
        values = decoded if isinstance(decoded, (list, tuple, set)) else ()
    picked = {str(item).strip() for item in values if isinstance(item, str)}
    return tuple(key for key in PERMISSION_KEYS if key in picked)


def dump_permissions(values: Any) -> Optional[str]:
    """校验并序列化权限点；返回 ``None`` 表示空集合（库里存 NULL）。"""
    if values is None:
        return None
    if not isinstance(values, (list, tuple, set)):
        raise ValueError("权限点必须是数组")
    unknown = [str(item) for item in values if str(item) not in PERMISSIONS]
    if unknown:
        raise ValueError("未知权限点：" + "、".join(sorted(unknown)))
    picked = {str(item) for item in values}
    ordered = [key for key in PERMISSION_KEYS if key in picked]
    return json.dumps(ordered, ensure_ascii=False) if ordered else None


def effective_permissions(role: Any, permissions: Any) -> Tuple[str, ...]:
    """超管隐含全部权限点；其余角色按存储值返回。"""
    if normalize_role(role) == ROLE_SUPER:
        return PERMISSION_KEYS
    return parse_permissions(permissions)


def has_permission(role: Any, permissions: Any, key: str) -> bool:
    return key in effective_permissions(role, permissions)


def has_finance_zone(role: Any, permissions: Any) -> bool:
    """财务区入口要求两个权限点同时为真，只勾一个进不去。"""
    granted = effective_permissions(role, permissions)
    return all(key in granted for key in FINANCE_PAIR)


def describe_permissions(role: Any, permissions: Any) -> List[dict]:
    """给前端渲染权限点 chip 用：每个权限点带中文名与是否已授予。"""
    granted = set(effective_permissions(role, permissions))
    return [
        {"key": key, "label": label, "granted": key in granted}
        for key, label in PERMISSIONS.items()
    ]


__all__ = [
    "FINANCE_PAIR",
    "PERMISSION_KEYS",
    "PERMISSIONS",
    "ROLES",
    "ROLE_LABELS",
    "ROLE_OPERATOR",
    "ROLE_SUPER",
    "ROLE_USER",
    "describe_permissions",
    "dump_permissions",
    "effective_permissions",
    "has_finance_zone",
    "has_permission",
    "normalize_role",
    "parse_permissions",
    "role_label",
]
