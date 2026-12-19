"""运营端 API 路由聚合：前缀由运营参数 ``TA_ADMIN_PATH`` 决定，不写死在代码里。

装配点在 ``api/main.py`` 的 SPA 兜底之前；前缀改动后重启即生效，
前端按访问路径自己推出前缀，不需要重新构建。
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter

from admin import settings as settings_module
from api.admin.auth import router as auth_router
from api.admin.commission import router as commission_router
from api.admin.config import router as config_router
from api.admin.dashboard import router as dashboard_router
from api.admin.deps import (
    require_admin,
    require_finance,
    require_finance_approve,
    require_permission,
    require_permissions,
    require_super_admin,
    require_sys_config,
    require_view_log,
)
from api.admin.feedback import router as feedback_router
from api.admin.logs import router as logs_router
from api.admin.ops import router as ops_router
from api.admin.operators import router as operators_router
from api.admin.payment import router as payment_router
from api.admin.profile import router as profile_router
from api.admin.realname import router as realname_router
from api.admin.subscription import router as subscription_router
from api.admin.tasks import router as tasks_router
from api.admin.withdraw import router as withdraw_router
from api.admin.users import router as users_router

DEFAULT_PATH = settings_module.DEFAULT_PATH


def router_prefix(path: Optional[str] = None) -> str:
    resolved = settings_module.admin_path() if path is None else settings_module.normalize_path(path)
    return f"/{resolved or DEFAULT_PATH}/api"


def build_router(path: Optional[str] = None) -> APIRouter:
    """按当前运营参数装配一次路由；改完参数重新调用即可拿到新前缀。"""
    aggregator = APIRouter(prefix=router_prefix(path), tags=["admin"])
    aggregator.include_router(auth_router)
    aggregator.include_router(dashboard_router)
    aggregator.include_router(feedback_router)
    aggregator.include_router(profile_router)
    aggregator.include_router(users_router, prefix="/users")
    aggregator.include_router(operators_router, prefix="/operators")
    aggregator.include_router(subscription_router)
    aggregator.include_router(payment_router)
    aggregator.include_router(commission_router)
    aggregator.include_router(withdraw_router)
    aggregator.include_router(realname_router)
    aggregator.include_router(config_router)
    aggregator.include_router(tasks_router)
    aggregator.include_router(ops_router)
    aggregator.include_router(logs_router)
    return aggregator


router = build_router()

__all__ = [
    "DEFAULT_PATH",
    "build_router",
    "require_admin",
    "require_finance",
    "require_finance_approve",
    "require_permission",
    "require_permissions",
    "require_super_admin",
    "require_sys_config",
    "require_view_log",
    "router",
    "router_prefix",
]
