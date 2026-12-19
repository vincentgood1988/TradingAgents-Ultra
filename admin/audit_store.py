"""运营操作审计与登录日志的检索、以及三类日志的导出。

审计的 before/after 在返回与导出前统一过掩码，敏感取值不会离开服务端；
导出支持 CSV 与 JSON 两种格式，内容与列表口径一致。
"""

from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from io import StringIO
from typing import Any, Dict, List, Mapping, Optional

from admin import log_query, ops_store, redaction

AUDIT_TABLE = "admin_audit_log"

LOGIN_TABLE = "admin_login_log"

AUDIT_COLUMNS = log_query.PAGE_SPECS["audit"]["columns"]

LOGIN_COLUMNS = log_query.PAGE_SPECS["login"]["columns"]

MASKED_COLUMNS = ("before_json", "after_json")

EXPORT_VIEWS = ("system", "audit", "login")

EXPORT_FORMATS = ("csv", "json")

EXPORT_LIMIT = 5000

LOGIN_RESULTS = {"success": "成功", "fail": "失败"}

#: 每类日志接受的筛选键：多余的键在这里丢掉，避免把不适用的条件带到底层。
FILTER_KEYS: Dict[str, tuple] = {
    "system": ("level", "source", "keyword", "date_from", "date_to"),
    "audit": ("actor", "action", "keyword", "date_from", "date_to"),
    "login": ("email", "result", "keyword", "date_from", "date_to"),
}


def _load_json(text: Any) -> Any:
    if text is None or text == "":
        return None
    if isinstance(text, (dict, list)):
        return text
    try:
        return json.loads(str(text))
    except (TypeError, ValueError):
        return str(text)


def audit_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """审计行：before/after 先掩码，再给出可展开的对象形式；地址只给网段。"""
    masked = redaction.redact_row(dict(row), list(MASKED_COLUMNS))
    masked["before"] = _load_json(masked.get("before_json"))
    masked["after"] = _load_json(masked.get("after_json"))
    masked["ip"] = ops_store.mask_ip_segment(row.get("ip"))
    return masked


def audit_page(criteria: Mapping[str, Any], *, page: int = 1, page_size: int = 20, engine: Any = None) -> Dict[str, Any]:
    """运营操作审计列表：操作者、动作、关键字与时间范围都可留空。"""
    body = log_query.paged_rows("audit", criteria, page=page, page_size=page_size, engine=engine, decorate=audit_row)
    body["masked_fields"] = list(MASKED_COLUMNS)
    body["mask"] = redaction.MASK
    return body


def _login_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """登录行：地址只给网段，结果补中文。"""
    return {
        **dict(row),
        "ip": ops_store.mask_ip_segment(row.get("ip")),
        "result_label": LOGIN_RESULTS.get(str(row.get("result")), str(row.get("result") or "")),
    }


def login_page(criteria: Mapping[str, Any], *, page: int = 1, page_size: int = 20, engine: Any = None) -> Dict[str, Any]:
    """运营端登录日志：账号、结果与时间范围，地址按网段打星后展示。"""
    return log_query.paged_rows(
        "login", criteria, page=page, page_size=page_size, engine=engine,
        enums={"result": tuple(LOGIN_RESULTS)}, decorate=_login_row,
    )


def _flatten(view: str, row: Mapping[str, Any]) -> Dict[str, Any]:
    if view != "audit":
        return dict(row)
    masked = audit_row(row)
    return {
        "id": masked.get("id"),
        "actor": masked.get("actor"),
        "action": masked.get("action"),
        "target": masked.get("target"),
        "before_json": masked.get("before_json"),
        "after_json": masked.get("after_json"),
        "before": masked.get("before"),
        "after": masked.get("after"),
        "ip": masked.get("ip"),
        "created_at": masked.get("created_at"),
    }


LOADERS = {"system": ops_store.log_page, "audit": audit_page, "login": login_page}


def _collect(view: str, filters: Mapping[str, Any], engine: Any = None) -> List[Dict[str, Any]]:
    allowed = FILTER_KEYS[view]
    picked = {key: value for key, value in dict(filters).items() if key in allowed and value}
    body = LOADERS[view](picked, page=1, page_size=EXPORT_LIMIT, engine=engine)
    return body["items"]


def export_logs(
    *,
    view: str = "audit",
    fmt: str = "csv",
    filters: Optional[Mapping[str, Any]] = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """导出三类日志：CSV 逐行、JSON 全量；审计的 before/after 已掩码。"""
    picked_view = str(view or "audit").strip().lower()
    picked_fmt = str(fmt or "csv").strip().lower()
    if picked_view not in EXPORT_VIEWS:
        from admin.billing_store import InvalidPayload

        raise InvalidPayload(f"不支持的日志类型：{view}")
    if picked_fmt not in EXPORT_FORMATS:
        from admin.billing_store import InvalidPayload

        raise InvalidPayload(f"不支持的导出格式：{fmt}")
    items = [_flatten(picked_view, row) for row in _collect(picked_view, filters or {}, engine=engine)]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    file_name = f"ta-{picked_view}-log-{stamp}.{picked_fmt}"
    if picked_fmt == "json":
        content = json.dumps(
            {
                "view": picked_view,
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "rows": len(items),
                "items": items,
            },
            ensure_ascii=False,
            indent=2,
        )
    else:
        content = _to_csv(picked_view, items)
    return {
        "ok": True,
        "view": picked_view,
        "format": picked_fmt,
        "file_name": file_name,
        "rows": len(items),
        "content": content,
        "masked_fields": list(MASKED_COLUMNS) if picked_view == "audit" else [],
        "mask": redaction.MASK,
    }


def _to_csv(view: str, items: List[Mapping[str, Any]]) -> str:
    buffer = StringIO()
    headers = {
        "system": ["created_at", "level", "source", "message", "detail"],
        "audit": ["created_at", "actor", "action", "target", "before_json", "after_json", "ip"],
        "login": ["created_at", "email", "ip", "result", "reason", "ua"],
    }[view]
    writer = csv.DictWriter(buffer, fieldnames=headers, extrasaction="ignore")
    writer.writeheader()
    for row in items:
        writer.writerow({key: row.get(key) for key in headers})
    return buffer.getvalue()


__all__ = [
    "AUDIT_COLUMNS",
    "AUDIT_TABLE",
    "EXPORT_FORMATS",
    "EXPORT_VIEWS",
    "FILTER_KEYS",
    "LOADERS",
    "LOGIN_COLUMNS",
    "LOGIN_TABLE",
    "LOGIN_RESULTS",
    "MASKED_COLUMNS",
    "audit_page",
    "audit_row",
    "export_logs",
    "login_page",
]
