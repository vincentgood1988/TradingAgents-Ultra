"""超管引导：首次启动按环境里的凭据落一条超管记录，已存在则一律忽略。

环境缺失时只留下可见告警，不阻断服务启动——运营端没引导时登录接口回「账号或密码不正确」，
运维从日志能看到缺失的是哪个键，不需要翻代码。
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict

from admin import accounts, store
from admin.security import password as password_tool

LOGGER = logging.getLogger(__name__)

ENV_EMAIL = "TA_ADMIN_SUPER_EMAIL"
ENV_PASSWORD = "TA_ADMIN_SUPER_PASSWORD"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

RESULT_CREATED = "created"
RESULT_EXISTS = "exists"
RESULT_ENV_MISSING = "env_missing"
RESULT_INVALID_EMAIL = "invalid_email"
RESULT_WEAK_PASSWORD = "weak_password"


def seed_from_env(engine: Any = None) -> Dict[str, Any]:
    """返回引导结果；``created`` 为 True 表示本次真的写入了超管记录。"""
    existing = accounts.load(engine=engine)
    if existing is not None:
        return {"created": False, "reason": RESULT_EXISTS, "email": existing.email}

    email = (os.getenv(ENV_EMAIL) or "").strip().lower()
    plain = os.getenv(ENV_PASSWORD) or ""
    if not email or not plain:
        LOGGER.warning("运营端超管未引导：缺少 %s 或 %s，登录接口在补齐前一律拒绝", ENV_EMAIL, ENV_PASSWORD)
        return {"created": False, "reason": RESULT_ENV_MISSING, "email": ""}
    if not _EMAIL_RE.match(email):
        LOGGER.warning("运营端超管未引导：%s 不是合法邮箱格式", ENV_EMAIL)
        return {"created": False, "reason": RESULT_INVALID_EMAIL, "email": email}
    problems = password_tool.password_problems(plain)
    if problems:
        LOGGER.warning("运营端超管未引导：初始口令不满足要求（%s）", "、".join(problems))
        return {"created": False, "reason": RESULT_WEAK_PASSWORD, "email": email}

    created = accounts.create(
        email, plain, role=accounts.ROLE_SUPER, engine=engine, actor="bootstrap"
    )
    if created:
        store.write_audit(
            "bootstrap",
            "admin.account.bootstrap",
            target=email,
            after={"email": email, "must_change_password": True, "totp_enabled": False},
            engine=engine,
        )
        LOGGER.info("运营端超管已引导：%s（首次登录须改密；动态验证器未启用，需要时由超管自行开启）", email)
    return {"created": created, "reason": RESULT_CREATED if created else RESULT_EXISTS, "email": email}


__all__ = [
    "ENV_EMAIL",
    "ENV_PASSWORD",
    "RESULT_CREATED",
    "RESULT_ENV_MISSING",
    "RESULT_EXISTS",
    "RESULT_INVALID_EMAIL",
    "RESULT_WEAK_PASSWORD",
    "seed_from_env",
]
