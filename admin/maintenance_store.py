"""维护模式的单行状态：开关、公告、影响范围与放行白名单。

表里固定只有 id=1 那一行；写入走 upsert，读取时缺行自动补一行，
所以任何时刻读到的都是一条完整状态，不会出现「多行取哪行」的问题。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional

from admin import log_query, ops_schema, ops_store, store
from admin.billing_store import InvalidPayload
from fusion import db as fusion_db

SCOPE_ALL = "all"

SCOPE_ANALYSIS = "analysis"

SCOPE_TRADING = "trading"

SCOPES: Dict[str, str] = {
    SCOPE_ALL: "用户端业务接口（全部）",
    SCOPE_ANALYSIS: "仅分析类接口",
    SCOPE_TRADING: "仅交易类接口",
}

DEFAULT_SCOPE = SCOPE_ALL

MAX_NOTICE_CHARS = 300

MAX_ALLOW_IDS = 500

DEFAULT_NOTICE = "系统正在维护，期间部分功能暂停使用，请稍后再试。"

STATE_COLUMNS = "id, enabled, started_at, expected_end, scope, allow_list, notice, updated_at, updated_by"


def normalize_scope(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if not text:
        return DEFAULT_SCOPE
    if text not in SCOPES:
        raise InvalidPayload(f"不支持的影响范围：{raw}")
    return text


def parse_allow_list(raw: Any) -> List[str]:
    """白名单统一存 JSON 数组；也接受逗号分隔文本，落库前归一成数组。"""
    values: Iterable[Any]
    if raw is None or raw == "":
        return []
    if isinstance(raw, (list, tuple, set)):
        values = raw
    else:
        text = str(raw).strip()
        try:
            decoded = json.loads(text)
        except (TypeError, ValueError):
            decoded = text.split(",")
        values = decoded if isinstance(decoded, (list, tuple, set)) else [decoded]
    picked: List[str] = []
    for item in values:
        token = str(item or "").strip()
        if token and token not in picked:
            picked.append(token)
    if len(picked) > MAX_ALLOW_IDS:
        raise InvalidPayload(f"放行白名单最多 {MAX_ALLOW_IDS} 个账号")
    return picked


def _dump_allow_list(ids: List[str]) -> Optional[str]:
    return json.dumps(list(ids), ensure_ascii=False) if ids else None


def _normalize_time(raw: Any, label: str) -> Optional[str]:
    text = str(raw or "").strip()
    if not text:
        return None
    probe = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        datetime.fromisoformat(probe)
        return text
    except ValueError:
        pass
    try:
        date.fromisoformat(text)
        return text
    except ValueError as exc:
        raise InvalidPayload(f"{label}需要 ISO 时间或 YYYY-MM-DD：{raw}") from exc


def _normalize_notice(raw: Any) -> Optional[str]:
    text = str(raw or "").strip()
    if not text:
        return None
    if len(text) > MAX_NOTICE_CHARS:
        raise InvalidPayload(f"公告最多 {MAX_NOTICE_CHARS} 字")
    return text


def _row(engine: Any = None) -> Dict[str, Any]:
    fetched = log_query.rows(
        f"SELECT {STATE_COLUMNS} FROM {ops_schema.MAINTENANCE_TABLE} WHERE id = :id",
        params={"id": ops_schema.MAINTENANCE_ROW_ID},
        engine=engine,
    )
    if not fetched:
        ops_schema.seed_maintenance_row(ops_schema.ensure_tables(engine))
        fetched = log_query.rows(
            f"SELECT {STATE_COLUMNS} FROM {ops_schema.MAINTENANCE_TABLE} WHERE id = :id",
            params={"id": ops_schema.MAINTENANCE_ROW_ID},
            engine=engine,
        )
    return fetched[0] if fetched else {}


def read_state(engine: Any = None) -> Dict[str, Any]:
    row = _row(engine)
    scope = str(row.get("scope") or DEFAULT_SCOPE)
    allow = parse_allow_list(row.get("allow_list"))
    return {
        "enabled": bool(row.get("enabled")),
        "started_at": row.get("started_at"),
        "expected_end": row.get("expected_end"),
        "scope": scope if scope in SCOPES else DEFAULT_SCOPE,
        "scope_label": SCOPES.get(scope, SCOPES[DEFAULT_SCOPE]),
        "scopes": [{"value": key, "label": label} for key, label in SCOPES.items()],
        "allow_list": allow,
        "allow_count": len(allow),
        "notice": row.get("notice") or "",
        "max_notice": MAX_NOTICE_CHARS,
        "updated_at": row.get("updated_at"),
        "updated_by": row.get("updated_by"),
        "default_notice": DEFAULT_NOTICE,
    }


def save_state(
    values: Mapping[str, Any],
    *,
    actor: Optional[str] = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """改维护状态：未提交的字段沿用当前值，只 upsert 固定那一行。"""
    current = read_state(engine)
    merged = {
        "enabled": current["enabled"],
        "started_at": current["started_at"],
        "expected_end": current["expected_end"],
        "scope": current["scope"],
        "allow_list": current["allow_list"],
        "notice": current["notice"] or None,
    }
    if "enabled" in values and values["enabled"] is not None:
        merged["enabled"] = bool(values["enabled"])
    if "started_at" in values:
        merged["started_at"] = _normalize_time(values["started_at"], "维护开始时间")
    if "expected_end" in values:
        merged["expected_end"] = _normalize_time(values["expected_end"], "预计恢复时间")
    if "scope" in values:
        merged["scope"] = normalize_scope(values["scope"])
    if "allow_list" in values:
        merged["allow_list"] = parse_allow_list(values["allow_list"])
    if "notice" in values:
        merged["notice"] = _normalize_notice(values["notice"])
    target = ops_schema.ensure_tables(engine)
    store.execute(
        fusion_db.upsert_sql(
            ops_schema.MAINTENANCE_TABLE,
            (
                "id",
                "enabled",
                "started_at",
                "expected_end",
                "scope",
                "allow_list",
                "notice",
                "updated_at",
                "updated_by",
            ),
            conflict_columns=("id",),
            update_columns=(
                "enabled",
                "started_at",
                "expected_end",
                "scope",
                "allow_list",
                "notice",
                "updated_at",
                "updated_by",
            ),
        ),
        {
            "id": ops_schema.MAINTENANCE_ROW_ID,
            "enabled": 1 if merged["enabled"] else 0,
            "started_at": merged["started_at"],
            "expected_end": merged["expected_end"],
            "scope": merged["scope"],
            "allow_list": _dump_allow_list(merged["allow_list"]),
            "notice": merged["notice"],
            "updated_at": ops_store.now_utc().isoformat(),
            "updated_by": actor,
        },
        engine=target,
    )
    return read_state(engine)


def is_enabled(engine: Any = None) -> bool:
    return bool(read_state(engine)["enabled"])


def allow_ids(engine: Any = None) -> List[str]:
    return list(read_state(engine)["allow_list"])


def notice_text(engine: Any = None) -> str:
    state = read_state(engine)
    return state["notice"] or state["default_notice"]


def public_payload(engine: Any = None) -> Dict[str, Any]:
    """未登录也能取到的部分：是否在维护、公告与预计恢复时间，不含白名单。"""
    state = read_state(engine)
    return {
        "enabled": state["enabled"],
        "notice": state["notice"] or state["default_notice"],
        "started_at": state["started_at"],
        "expected_end": state["expected_end"],
        "scope": state["scope"],
        "scope_label": state["scope_label"],
        "updated_at": state["updated_at"],
    }


__all__ = [
    "DEFAULT_NOTICE",
    "DEFAULT_SCOPE",
    "MAX_ALLOW_IDS",
    "MAX_NOTICE_CHARS",
    "SCOPES",
    "SCOPE_ALL",
    "SCOPE_ANALYSIS",
    "SCOPE_TRADING",
    "STATE_COLUMNS",
    "allow_ids",
    "is_enabled",
    "normalize_scope",
    "notice_text",
    "parse_allow_list",
    "public_payload",
    "read_state",
    "save_state",
]
