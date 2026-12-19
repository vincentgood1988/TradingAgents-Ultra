"""运行状态与系统日志的读写：服务、库、数据源、通知通道、失败分类与版本分布。

只读既有业务表，不写不改任何既有行；新写入只落在 `system_log`
（执行记录由 `admin.tasks_store` 负责）。响应体里默认不出现用户标识与令牌内容；
唯一例外是失败明细 `failure_details`——它按裁定带 user_id 与邮箱，供运营定位个别用户。
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional
from uuid import uuid4

from fusion import db as fusion_db

from admin import log_query, ops_schema, store

LEVELS: tuple = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

LEVEL_ALIASES = {"WARN": "WARNING", "ERR": "ERROR", "FATAL": "CRITICAL"}

ALERT_LEVELS = ("WARNING", "ERROR", "CRITICAL")

STATUS_WINDOW_HOURS = 24

#: 失败明细默认最多回多少组「原文 × 用户」：与 `recent_alerts` 的默认条数同一量级。
FAILURE_DETAIL_LIMIT = 50

#: 明细查询最多保留多少行原始失败记录：与 `version_stats` 的 5000 行上限同一口径，
#: 7 天窗口也不会把整表拉进内存；归并成 `items` 之后再按 `limit` 截断。
#: SQL 取 `FAILURE_DETAIL_SCAN_MAX + 1` 行只为看清「后面还有没有」，多出来那行不参与归并。
FAILURE_DETAIL_SCAN_MAX = 5000

CATEGORY_TIMEOUT = "数据源超时"

CATEGORY_AUTH = "模型鉴权失败"

CATEGORY_CONFIG = "用户配置错误"

CATEGORY_OTHER = "其他原因"

CATEGORY_RULES = (
    (CATEGORY_TIMEOUT, ("timeout", "timed out", "超时", "read timed out")),
    (CATEGORY_AUTH, ("401", "403", "unauthorized", "鉴权", "api key", "authentication", "invalid token")),
    (CATEGORY_CONFIG, ("config", "配置", "not set", "not configured", "missing", "invalid model")),
)

_started_at = datetime.now(timezone.utc)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _rows(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> List[Dict[str, Any]]:
    return log_query.rows(sql, params=params, engine=engine)


def _value(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> int:
    return log_query.scalar(sql, params=params, engine=engine)


def append_system_log(
    level: str,
    source: str,
    message: str,
    detail: Optional[str] = None,
    *,
    engine: Any = None,
) -> str:
    """追加一条系统日志；只插入，不改既有行。"""
    target = ops_schema.ensure_tables(engine)
    stamp = now_utc()
    log_id = f"LOG-{stamp:%Y%m%d}-{uuid4().hex[:8].upper()}"
    store.execute(
        f"INSERT INTO {ops_schema.LOG_TABLE} (id, level, source, message, detail, created_at) "
        "VALUES (:id, :level, :source, :message, :detail, :created_at)",
        {
            "id": log_id,
            "level": normalize_level(level) or "INFO",
            "source": str(source or "unknown")[:100],
            "message": str(message or "")[:1000],
            "detail": None if detail is None else str(detail)[:2000],
            "created_at": stamp.isoformat(),
        },
        engine=target,
    )
    return log_id


def normalize_level(raw: Any) -> Optional[str]:
    text = str(raw or "").strip().upper()
    if not text:
        return None
    text = LEVEL_ALIASES.get(text, text)
    return text if text in LEVELS else None


def log_page(
    criteria: Mapping[str, Any],
    *,
    page: int = 1,
    page_size: int = 20,
    engine: Any = None,
) -> Dict[str, Any]:
    """系统日志检索：级别、来源、关键字与时间范围都可留空。"""
    values = dict(criteria)
    values["level"] = normalize_level(values.get("level"))
    body = log_query.paged("system", values, page=page, page_size=page_size, engine=engine)
    body["summary"] = level_summary(engine=engine)
    return body


def level_summary(engine: Any = None) -> Dict[str, int]:
    rows = _rows(f"SELECT level, COUNT(*) AS hits FROM {ops_schema.LOG_TABLE} GROUP BY level", engine=engine)
    counted = {str(row["level"]): int(row["hits"] or 0) for row in rows}
    return {level: counted.get(level, 0) for level in LEVELS}


def recent_alerts(hours: int = STATUS_WINDOW_HOURS, limit: int = 50, engine: Any = None) -> List[Dict[str, Any]]:
    """最近若干小时的告警明细；按时间倒序，界面上按「时间 / 级别 / 类型」展示。"""
    cutoff = (now_utc() - timedelta(hours=hours)).isoformat()
    placeholders = ", ".join(f":level{i}" for i in range(len(ALERT_LEVELS)))
    params: Dict[str, Any] = {f"level{i}": name for i, name in enumerate(ALERT_LEVELS)}
    params.update({"cutoff": cutoff, "limit": limit})
    return _rows(
        f"SELECT id, level, source, message, created_at FROM {ops_schema.LOG_TABLE} "
        f"WHERE level IN ({placeholders}) AND created_at >= :cutoff "
        "ORDER BY created_at DESC, id DESC LIMIT :limit",
        params=params,
        engine=engine,
    )


def _database_block(engine: Any = None) -> Dict[str, Any]:
    target = ops_schema.ensure_tables(engine)
    pool = getattr(target, "pool", None)
    block: Dict[str, Any] = {"status": "ok", "pool": {"size": None, "checked_out": None, "overflow": None}}
    for name, reader in (("size", "size"), ("checked_out", "checkedout"), ("overflow", "overflow")):
        try:
            block["pool"][name] = int(getattr(pool, reader)())
        except Exception:
            block["pool"][name] = None
    with target.begin() as conn:
        tables = len(fusion_db.table_names(conn))
    size_bytes = fusion_db.database_size_bytes(target)
    block.update(
        {
            "tables": tables,
            "size_bytes": size_bytes,
            "size_mb": round(size_bytes / 1024 / 1024, 2),
            "slow_queries": _value(
                "SELECT COUNT(*) FROM system_log WHERE source = :source AND level = 'WARNING'",
                params={"source": "db.slow"},
                engine=target,
            ),
        }
    )
    pool_size = block["pool"].get("size")
    checked_out = block["pool"].get("checked_out")
    if pool_size and checked_out is not None and checked_out >= pool_size:
        block["status"] = "degraded"
    return block


def _security_block(engine: Any = None) -> Dict[str, Any]:
    cutoff = (now_utc() - timedelta(hours=STATUS_WINDOW_HOURS)).isoformat()
    return {
        "login_failures": _value(
            "SELECT COUNT(*) FROM admin_login_log WHERE result = 'fail' AND created_at >= :cutoff",
            params={"cutoff": cutoff},
            engine=engine,
        ),
        "locked": _value(
            "SELECT COUNT(*) FROM admin_login_log WHERE reason = 'locked' AND created_at >= :cutoff",
            params={"cutoff": cutoff},
            engine=engine,
        ),
        "alerts": _value(
            "SELECT COUNT(*) FROM system_log WHERE level IN ('ERROR', 'CRITICAL') AND created_at >= :cutoff",
            params={"cutoff": cutoff},
            engine=engine,
        ),
    }


def status_snapshot(engine: Any = None) -> Dict[str, Any]:
    """服务存活、库连接池与体积、最近 24 小时的登录失败与告警计数。"""
    moment = now_utc()
    uptime = int((moment - _started_at).total_seconds())
    return {
        "service": {
            "status": "ok",
            "version": app_version(),
            "pid": os.getpid(),
            "started_at": _started_at.isoformat(),
            "uptime_sec": uptime,
        },
        "database": _database_block(engine=engine),
        "security": _security_block(engine=engine),
        "alerts": recent_alerts(engine=engine),
        "generated_at": moment.isoformat(),
    }


def app_version() -> str:
    version = os.getenv("APP_VERSION")
    if version:
        return version
    try:
        from importlib.metadata import version as package_version

        return package_version("tradingagents")
    except Exception:
        return "dev"


def datasource_health() -> Dict[str, Any]:
    """数据源自检：直接复用融合层健康检查的同一份判定，只补一层汇总。"""
    from importlib import import_module

    sources = import_module("api.fusion.router").data_source_health()
    items = [
        {
            "name": name,
            "configured": bool(item.get("configured")),
            "priority": item.get("priority"),
            "healthy": bool(item.get("healthy")),
            "degraded": bool(item.get("configured")) and not bool(item.get("healthy")),
        }
        for name, item in sources.items()
    ]
    broken = [item["name"] for item in items if item["degraded"]]
    return {
        "status": "degraded" if broken else "ok",
        "items": items,
        "degraded": broken,
        "note": "未配置的数据源不参与判定",
    }


def notify_health() -> Dict[str, Any]:
    """通知通道状态三列：运营是否开放、凭据是否配全、是否真正启用；不回显任何凭据。

    ``degraded`` 的口径是「运营开了但凭据没配全」——这种通道一个字节都发不出去，
    却又不像「运营没开」那样本就该静默，是运维真要处理的那一类。
    """
    from fusion.adapters.notify_router import NotificationRouter

    states = NotificationRouter.from_env().channel_states()
    channels = [
        {
            "name": name,
            "switched_on": bool(item["switched_on"]),
            "configured": bool(item["configured"]),
            "enabled": bool(item["enabled"]),
            "degraded": bool(item["switched_on"]) and not bool(item["configured"]),
        }
        for name, item in states.items()
    ]
    broken = [item["name"] for item in channels if item["degraded"]]
    return {
        "status": "degraded" if broken else "ok",
        "channels": channels,
        "enabled": [item["name"] for item in channels if item["enabled"]],
        "degraded": broken,
    }


def classify_failure(reason: Any) -> str:
    text = str(reason or "").strip().lower()
    if not text:
        return CATEGORY_OTHER
    for category, words in CATEGORY_RULES:
        if any(word in text for word in words):
            return category
    return CATEGORY_OTHER


def _failure_counts(hours: int, engine: Any = None) -> Dict[str, int]:
    """窗口内按失败原因归并的次数：聚合与明细都取这一份，分类判据只此一处。

    行按 `error` 原文分组数，分类在 Python 侧用 `classify_failure` 做——不另写一套 SQL 分类，
    否则聚合和明细会各判一遍，两边对不上时最难查。这条查询不受明细的扫描上限影响，
    所以它数出来的是窗口内的真实次数，不是明细扫到了多少行。
    """
    cutoff = now_utc() - timedelta(hours=hours)
    rows = _rows(
        "SELECT error, COUNT(*) AS hits FROM reports "
        "WHERE status = 'failed' AND created_at >= :cutoff GROUP BY error",
        params={"cutoff": cutoff},
        engine=engine,
    )
    counts: Dict[str, int] = {}
    for row in rows:
        key = classify_failure(row.get("error"))
        counts[key] = counts.get(key, 0) + int(row.get("hits") or 0)
    return counts


def failure_categories(hours: int = STATUS_WINDOW_HOURS, engine: Any = None) -> Dict[str, Any]:
    """用户级任务的失败原因分类：只有分类与次数，不含用户标识与报告内容。"""
    counts = _failure_counts(hours, engine=engine)
    total = sum(counts.values())
    categories = [
        {"reason": reason, "count": count, "share": round(count / total, 4) if total else 0.0}
        for reason, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]
    scheduled = _value(
        "SELECT COUNT(*) FROM scheduled_analyses WHERE last_run_status = 'failed'", engine=engine
    )
    return {
        "window_hours": hours,
        "total": total,
        "categories": categories,
        "sources": {"reports": total, "scheduled_analyses": scheduled},
    }


def _failure_owner(value: Any) -> Any:
    """把「无主」收敛成 None：None、空串、纯空白一律记成 None，其余值原样保留。

    分组键也按收敛后的值取，所以 NULL 与空串算同一类无主记录、落在同一组；组上展示的
    `user_id` 只在建组时取一次，同组后续行的 owner 与该组相同，改不动它。
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value if value.strip() else None
    return value


def _failure_stamp(value: Any) -> Optional[str]:
    """把 `created_at` 收敛成 ISO 串：驱动回 datetime 就转串，回串就原样，空值留 None。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    text = str(value).strip()
    return text or None


def failure_details(
    reason: str,
    hours: int = STATUS_WINDOW_HOURS,
    limit: int = FAILURE_DETAIL_LIMIT,
    engine: Any = None,
) -> Dict[str, Any]:
    """某个失败分类下的明细：逐条 error 原文配上次数、首末时间与触发用户。

    分类判据与 `failure_categories` 同用 `classify_failure`，窗口与状态过滤也同一份，
    所以 `count` 恒等于该分类在聚合接口里的 `count`：它是窗口内的真实次数，由 `_failure_counts`
    单独数出来，不受下面那条明细查询的扫描上限影响。明细把这份次数摊开到「原文 × 用户」两列；
    用户关联不上（user_id 为空或 users 里没有这行）时行照样返回，`user_email` 给 None，
    不因为缺邮箱把故障记录丢掉。user_id 是 NULL、空串或纯空白的行都算无主：`user_id` 回 None
    （前端按 None 显示「无」），并与 NULL 落在同一组——空值不会被当成一个账号 ID 展示。

    行数有界：SQL 按时间倒序取回最近 `FAILURE_DETAIL_SCAN_MAX` 行原始失败记录（多取一行只为
    判断「后面还有没有」——正好等于上限时不算截断），归并成 `items` 后只回前 `limit` 组。
    `scanned` 是这批行里属于本分类的条数：扫描上限咬住时它小于 `count`，组数超过 `limit` 时
    它仍等于扫描行数。`truncated` 说的是「明细没铺满这一类」，两个方向的少行都算：`count` 比
    `scanned` 多，或组数比 `limit` 多；前端据 `items` 的实际条数说「仅显示前 N 条」。
    """
    total = _failure_counts(hours, engine=engine).get(reason, 0)
    cutoff = now_utc() - timedelta(hours=hours)
    rows = _rows(
        "SELECT r.error AS error, r.user_id AS user_id, r.created_at AS created_at, u.email AS user_email "
        "FROM reports AS r LEFT JOIN users AS u ON u.id = r.user_id "
        "WHERE r.status = 'failed' AND r.created_at >= :cutoff "
        "ORDER BY r.created_at DESC LIMIT :scan_limit",
        params={"cutoff": cutoff, "scan_limit": FAILURE_DETAIL_SCAN_MAX + 1},
        engine=engine,
    )
    if len(rows) > FAILURE_DETAIL_SCAN_MAX:
        rows = rows[:FAILURE_DETAIL_SCAN_MAX]
    groups: Dict[tuple, Dict[str, Any]] = {}
    for row in rows:
        error = row.get("error")
        if classify_failure(error) != reason:
            continue
        user_id = _failure_owner(row.get("user_id"))
        key = (str(error or ""), str(user_id or ""))
        seen = _failure_stamp(row.get("created_at"))
        group = groups.get(key)
        if group is None:
            groups[key] = {
                "error": error,
                "count": 1,
                "first_seen": seen,
                "last_seen": seen,
                "user_id": user_id,
                "user_email": row.get("user_email"),
            }
            continue
        group["count"] += 1
        if seen is not None and (group["first_seen"] is None or seen < group["first_seen"]):
            group["first_seen"] = seen
        if seen is not None and (group["last_seen"] is None or seen > group["last_seen"]):
            group["last_seen"] = seen
    items = sorted(groups.values(), key=lambda item: (str(item["error"] or ""), str(item["user_id"] or "")))
    items.sort(key=lambda item: item["last_seen"] or "", reverse=True)
    scanned = sum(int(item["count"]) for item in items)
    return {
        "window_hours": hours,
        "reason": reason,
        "count": total,
        "scanned": scanned,
        "limit": limit,
        "truncated": total > scanned or len(items) > limit,
        "items": items[:limit],
    }


def mask_ip_segment(raw: Any) -> str:
    """只露前两段网段，后两段一律打星；非 IPv4 文本原样返回。"""
    text = str(raw or "").strip()
    parts = text.split(".")
    if len(parts) == 4 and all(part.isdigit() for part in parts):
        return f"{parts[0]}.{parts[1]}.**.*"
    return text or "未知"


def version_stats(hours: int = STATUS_WINDOW_HOURS, limit: int = 5, engine: Any = None) -> Dict[str, Any]:
    """版本分布与活跃网段：只统计计数，不返回任何地址原文。"""
    cutoff = now_utc() - timedelta(hours=hours)
    rows = _rows(
        "SELECT version, remote_ip FROM version_stats WHERE created_at >= :cutoff "
        "ORDER BY created_at DESC LIMIT :limit",
        params={"cutoff": cutoff, "limit": 5000},
        engine=engine,
    )
    versions: Dict[str, int] = {}
    segments: Dict[str, int] = {}
    for row in rows:
        name = str(row.get("version") or "未知")
        versions[name] = versions.get(name, 0) + 1
        segment = mask_ip_segment(row.get("remote_ip"))
        segments[segment] = segments.get(segment, 0) + 1
    total = len(rows)
    ranked = sorted(versions.items(), key=lambda item: (-item[1], item[0]))[:limit]
    return {
        "window_hours": hours,
        "total": total,
        "versions": [
            {"version": name, "count": count, "share": round(count / total, 4) if total else 0.0}
            for name, count in ranked
        ],
        "ip_segments": [
            {"segment": name, "count": count}
            for name, count in sorted(segments.items(), key=lambda item: (-item[1], item[0]))[:limit]
        ],
        "active_ips": len(segments),
    }


__all__ = [
    "ALERT_LEVELS",
    "CATEGORY_AUTH",
    "CATEGORY_CONFIG",
    "CATEGORY_OTHER",
    "CATEGORY_TIMEOUT",
    "LEVELS",
    "STATUS_WINDOW_HOURS",
    "append_system_log",
    "app_version",
    "classify_failure",
    "datasource_health",
    "failure_categories",
    "level_summary",
    "log_page",
    "mask_ip_segment",
    "normalize_level",
    "notify_health",
    "now_utc",
    "recent_alerts",
    "status_snapshot",
    "version_stats",
]
