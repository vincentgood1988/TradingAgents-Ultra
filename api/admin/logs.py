"""运营端日志与审计：系统日志、操作审计、登录日志三类检索与导出。

审计的 before/after 一律掩码后返回与导出；导出只做检索结果的序列化，不改任何表。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query, Request

from admin import audit_store, ops_store
from admin.accounts import AdminAccount
from api.admin import support
from api.admin.deps import require_view_log

router = APIRouter(tags=["admin-logs"])

EXPORT_ACTION = "admin.logs.export"


@router.get("/logs/system")
def system_logs(
    level: Optional[str] = Query(default=None),
    source: Optional[str] = Query(default=None),
    keyword: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20),
    current: AdminAccount = Depends(require_view_log),
) -> Dict[str, Any]:
    """系统日志检索：级别、来源、关键字与时间范围。"""
    return support.guarded_page(
        current,
        lambda current_page, size: ops_store.log_page(
            {"level": level, "source": source, "keyword": keyword, "date_from": date_from, "date_to": date_to},
            page=current_page,
            page_size=size,
        ),
        page=page,
        page_size=page_size,
        extra=lambda: {"levels": list(ops_store.LEVELS)},
    )


@router.get("/logs/audit")
def audit_logs(
    actor: Optional[str] = Query(default=None),
    action: Optional[str] = Query(default=None),
    keyword: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20),
    current: AdminAccount = Depends(require_view_log),
) -> Dict[str, Any]:
    """运营操作审计：含 before/after，敏感取值已掩码。"""
    return support.guarded_page(
        current,
        lambda current_page, size: audit_store.audit_page(
            {"actor": actor, "action": action, "keyword": keyword, "date_from": date_from, "date_to": date_to},
            page=current_page,
            page_size=size,
        ),
        page=page,
        page_size=page_size,
    )


@router.get("/logs/login")
def login_logs(
    email: Optional[str] = Query(default=None),
    result: Optional[str] = Query(default=None),
    keyword: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20),
    current: AdminAccount = Depends(require_view_log),
) -> Dict[str, Any]:
    """运营端登录日志；地址只给网段。"""
    return support.guarded_page(
        current,
        lambda current_page, size: audit_store.login_page(
            {"email": email, "result": result, "keyword": keyword, "date_from": date_from, "date_to": date_to},
            page=current_page,
            page_size=size,
        ),
        page=page,
        page_size=page_size,
        extra=lambda: {"results": [{"value": key, "label": label} for key, label in audit_store.LOGIN_RESULTS.items()]},
    )


@router.get("/logs/export")
def export_logs(
    request: Request,
    view: str = Query(default="audit"),
    format: str = Query(default="csv"),
    actor: Optional[str] = Query(default=None),
    action: Optional[str] = Query(default=None),
    level: Optional[str] = Query(default=None),
    source: Optional[str] = Query(default=None),
    email: Optional[str] = Query(default=None),
    result: Optional[str] = Query(default=None),
    keyword: Optional[str] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    current: AdminAccount = Depends(require_view_log),
) -> Dict[str, Any]:
    """导出 CSV / JSON；审计里的 secret 字段在导出内容里已是掩码。"""
    filters = {
        "actor": actor,
        "action": action,
        "level": level,
        "source": source,
        "email": email,
        "result": result,
        "keyword": keyword,
        "date_from": date_from,
        "date_to": date_to,
    }
    body = support.call_guarded(
        lambda: audit_store.export_logs(
            view=view, fmt=format, filters={key: value for key, value in filters.items() if value}
        )
    )
    support.audit(
        current,
        EXPORT_ACTION,
        target=view,
        request=request,
        after={"format": body["format"], "rows": body["rows"]},
    )
    body.update(support.viewer_payload(current))
    return body
