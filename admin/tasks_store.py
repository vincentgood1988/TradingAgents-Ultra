"""平台任务的时间表、启停、立即执行与执行记录的读写。

任务清单与时间表口径来自 `admin.task_registry`；执行状态仍以调度侧
`fusion_task_state` 为准，本模块只补一层运营端可改的时间表与执行留痕。
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional
from uuid import uuid4

from admin import log_query, ops_schema, ops_store, store, task_registry
from admin.billing_store import InvalidPayload
from fusion import db as fusion_db

RUN_SUCCESS = "success"

RUN_DEGRADED = "degraded"

RUN_ERROR = "error"

RUN_SKIPPED = "skipped"

#: 执行记录的状态取值域：:func:`_outcome_of` 会原样回写上层的非成功状态，
#: 这里不补全，落库的 ``failed`` / ``empty`` / ``partial`` / ``disabled`` / ``closed``
#: 行就既筛不出来，也拿不到中文标签。
RUN_STATUSES = (
    RUN_SUCCESS,
    RUN_DEGRADED,
    RUN_ERROR,
    RUN_SKIPPED,
    "failed",
    "empty",
    "partial",
    "disabled",
    "closed",
)

RUN_STATUS_LABELS = {
    RUN_SUCCESS: "成功",
    RUN_DEGRADED: "降级",
    RUN_ERROR: "失败",
    RUN_SKIPPED: "跳过",
    "running": "运行中",
    "failed": "未成功",
    "empty": "无数据",
    "partial": "部分成功",
    "disabled": "已停用",
    "closed": "已收盘",
}

TASK_STATUS_LABELS = {
    "success": "成功",
    "degraded": "降级",
    "error": "失败",
    "running": "运行中",
    "unregistered": "未登记",
    "skipped": "跳过",
    "failed": "未成功",
    "empty": "无数据",
    "partial": "部分成功",
    "disabled": "已停用",
    "closed": "已收盘",
}

#: 状态 → 前端既有 UI key：新状态一律映射到已有 key，前端 ``statusBadge()`` 不用改。
TASK_STATUS_KEYS = {
    "success": "ok",
    "degraded": "degraded",
    "error": "error",
    "running": "running",
    "unregistered": "idle",
    "skipped": "idle",
    "failed": "error",
    "empty": "idle",
    "partial": "degraded",
    "disabled": "idle",
    "closed": "idle",
}

SCHEDULE_COLUMNS = "task_type, enabled, time_window, interval_sec, trading_day_only, updated_at, updated_by"

RUN_COLUMNS = "id, task_type, status, started_at, finished_at, duration_ms, message"

MIN_INTERVAL_SEC = 1

MAX_INTERVAL_SEC = 7 * 24 * 3600

LOG_SOURCE = "task.runner"


def _run_rows(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> List[Dict[str, Any]]:
    return log_query.rows(sql, params=params, engine=engine)


def require_platform_task(task_type: str) -> str:
    name = str(task_type or "").strip()
    if name in task_registry.USER_LEVEL_TASK_TYPES:
        raise InvalidPayload(f"用户级任务不在平台任务清单里：{name}")
    if name not in task_registry.platform_task_types():
        raise InvalidPayload(f"未知的平台任务：{name}")
    return name


def _schedule_row(task_type: str, engine: Any = None) -> Optional[Dict[str, Any]]:
    fetched = _run_rows(
        f"SELECT {SCHEDULE_COLUMNS} FROM {ops_schema.SCHEDULE_TABLE} WHERE task_type = :task_type",
        params={"task_type": task_type},
        engine=engine,
    )
    return fetched[0] if fetched else None


def _decorate(schedule: Dict[str, Any]) -> Dict[str, Any]:
    body = dict(schedule)
    body["label"] = task_registry.label_of(body["task_type"])
    body["enabled"] = bool(body.get("enabled"))
    body["trading_day_only"] = bool(body.get("trading_day_only"))
    body["windows"] = task_registry.describe_windows(body.get("time_window"))
    body["schedule_text"] = task_registry.human_schedule(body)
    return body


def read_schedule(task_type: str, engine: Any = None) -> Dict[str, Any]:
    """单任务时间表：库里没有自定义行时按派发表的出厂值作答。"""
    name = require_platform_task(task_type)
    defaults = task_registry.default_schedule(name)
    row = _schedule_row(name, engine)
    if row is None:
        return _decorate(defaults)
    merged = dict(defaults)
    merged.update(
        {
            "enabled": bool(row.get("enabled")),
            "time_window": row.get("time_window"),
            "interval_sec": row.get("interval_sec"),
            "trading_day_only": bool(row.get("trading_day_only")),
            "updated_at": row.get("updated_at"),
            "updated_by": row.get("updated_by"),
            "source": "custom",
        }
    )
    return _decorate(merged)


def _validate_interval(value: Any) -> Optional[int]:
    if value is None or str(value).strip() == "":
        return None
    try:
        seconds = int(value)
    except (TypeError, ValueError) as exc:
        raise InvalidPayload("间隔必须是整数秒") from exc
    if seconds < MIN_INTERVAL_SEC or seconds > MAX_INTERVAL_SEC:
        raise InvalidPayload(f"间隔需在 {MIN_INTERVAL_SEC} 到 {MAX_INTERVAL_SEC} 秒之间")
    return seconds


def _upsert(name: str, values: Mapping[str, Any], actor: Optional[str], engine: Any = None) -> None:
    payload = {
        "task_type": name,
        "enabled": 1 if values["enabled"] else 0,
        "time_window": values["time_window"],
        "interval_sec": values["interval_sec"],
        "trading_day_only": 1 if values["trading_day_only"] else 0,
        "updated_at": ops_store.now_utc().isoformat(),
        "updated_by": actor,
    }
    target = ops_schema.ensure_tables(engine)
    store.execute(
        fusion_db.upsert_sql(
            ops_schema.SCHEDULE_TABLE,
            (
                "task_type",
                "enabled",
                "time_window",
                "interval_sec",
                "trading_day_only",
                "updated_at",
                "updated_by",
            ),
            conflict_columns=("task_type",),
            update_columns=(
                "enabled",
                "time_window",
                "interval_sec",
                "trading_day_only",
                "updated_at",
                "updated_by",
            ),
        ),
        payload,
        engine=target,
    )


def save_schedule(
    task_type: str,
    values: Mapping[str, Any],
    *,
    actor: Optional[str] = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """改时间表：未提交的字段沿用当前取值，提交后回读整条时间表。"""
    name = require_platform_task(task_type)
    current = read_schedule(name, engine)
    merged = {
        "enabled": current["enabled"],
        "time_window": current.get("time_window"),
        "interval_sec": current.get("interval_sec"),
        "trading_day_only": current["trading_day_only"],
    }
    if "enabled" in values and values["enabled"] is not None:
        merged["enabled"] = bool(values["enabled"])
    if "time_window" in values:
        text = str(values["time_window"] or "").strip() or None
        task_registry.parse_windows(text)
        merged["time_window"] = text
    if "interval_sec" in values:
        merged["interval_sec"] = _validate_interval(values["interval_sec"])
    if "trading_day_only" in values and values["trading_day_only"] is not None:
        merged["trading_day_only"] = bool(values["trading_day_only"])
    _upsert(name, merged, actor, engine)
    return read_schedule(name, engine)


def set_enabled(task_type: str, enabled: bool, *, actor: Optional[str] = None, engine: Any = None) -> Dict[str, Any]:
    """启停单任务：只动 enabled 一列，时间表其余字段保持不变。"""
    return save_schedule(task_type, {"enabled": bool(enabled)}, actor=actor, engine=engine)


def _last_run(task_type: str, engine: Any = None) -> Optional[Dict[str, Any]]:
    fetched = _run_rows(
        f"SELECT {RUN_COLUMNS} FROM {ops_schema.RUN_TABLE} "
        "WHERE task_type = :task_type ORDER BY started_at DESC, id DESC LIMIT 1",
        params={"task_type": task_type},
        engine=engine,
    )
    return fetched[0] if fetched else None


def _scheduler_states(engine: Any = None) -> Dict[str, Dict[str, Any]]:
    from scheduler import fusion_dispatch

    try:
        return fusion_dispatch.task_states(engine)
    except Exception:
        return {}


def _task_item(task_type: str, states: Mapping[str, Dict[str, Any]], engine: Any = None) -> Dict[str, Any]:
    schedule = read_schedule(task_type, engine)
    state = dict(states.get(task_type) or {})
    last = _last_run(task_type, engine)
    status = str(state.get("last_status") or "")
    if not status and last:
        status = str(last.get("status") or "")
    return {
        "task_type": task_type,
        "label": schedule["label"],
        "schedule": schedule,
        "enabled": schedule["enabled"],
        "last_run_at": task_registry.to_cst(state.get("last_run_at") or (last or {}).get("started_at")),
        "last_status": status or None,
        "last_status_label": TASK_STATUS_LABELS.get(status, "未执行") if status else "未执行",
        "last_status_key": TASK_STATUS_KEYS.get(status, "idle"),
        "last_message": state.get("last_message") or (last or {}).get("message"),
        "last_duration_ms": (last or {}).get("duration_ms"),
        "last_record_at": task_registry.to_cst((last or {}).get("started_at")),
        "next_run_at": task_registry.next_run_at(schedule, state.get("last_run_at")),
    }


def list_tasks(engine: Any = None) -> Dict[str, Any]:
    """平台任务清单：任务名取自派发表，逐个带上时间表与上次执行状态。"""
    states = _scheduler_states(engine)
    names = task_registry.platform_task_types()
    items = [_task_item(name, states, engine) for name in names]
    return {
        "items": items,
        "count": len(items),
        "task_types": names,
        "running": sum(1 for item in items if item["enabled"]),
    }


def task_health(engine: Any = None) -> Dict[str, Any]:
    """任务健康矩阵：上次执行、耗时、下次执行与状态。"""
    body = list_tasks(engine)
    return {
        "items": [
            {
                "task_type": item["task_type"],
                "label": item["label"],
                "last_run_at": item["last_run_at"],
                "duration_ms": item["last_duration_ms"],
                "next_run_at": item["next_run_at"],
                "status": item["last_status"],
                "status_label": item["last_status_label"],
                "status_key": item["last_status_key"],
                "enabled": item["enabled"],
            }
            for item in body["items"]
        ],
        "count": body["count"],
    }


def _outcome_of(outcome: Any) -> tuple:
    """执行结果 → (状态, 摘要)；未登记处理函数按「跳过」记账。"""
    from scheduler.fusion_dispatch import _summary

    if outcome is None:
        return RUN_SKIPPED, "未登记处理函数"
    reported = str(outcome.get("status") or "") if isinstance(outcome, Mapping) else ""
    # 白名单取执行记录自己的取值域，不取标签表：标签表里还有 running / unregistered 这类
    # 非终态，原样写进 platform_task_run.status 之后，这些行在 UI 的筛选枚举里查无此值，筛不出来。
    # 标签表继续管展示文案（:267 那一处），两件事不混用。
    if reported in RUN_STATUSES:
        return reported, _summary(outcome)
    return RUN_SUCCESS, _summary(outcome)


def _write_run(
    task_type: str,
    status: str,
    started_at: datetime,
    finished_at: datetime,
    message: str,
    engine: Any = None,
) -> Dict[str, Any]:
    record = {
        "id": f"RUN-{started_at:%Y%m%d}-{uuid4().hex[:6].upper()}",
        "task_type": task_type,
        "status": status,
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "duration_ms": max(0, int((finished_at - started_at).total_seconds() * 1000)),
        "message": str(message or "")[:500],
    }
    store.execute(
        f"INSERT INTO {ops_schema.RUN_TABLE} ({RUN_COLUMNS}) "
        "VALUES (:id, :task_type, :status, :started_at, :finished_at, :duration_ms, :message)",
        record,
        engine=ops_schema.ensure_tables(engine),
    )
    return record


def run_now(task_type: str, *, runner: Any = None, engine: Any = None) -> Dict[str, Any]:
    """立即执行一次：同步调用任务处理函数，并把这一次执行写进执行记录。"""
    name = require_platform_task(task_type)
    worker = runner if runner is not None else _default_runner()
    started_at = ops_store.now_utc()
    began = time.monotonic()
    try:
        outcome = worker(name)
    except Exception as exc:
        status, message = RUN_ERROR, f"{type(exc).__name__}: {exc}"
    else:
        status, message = _outcome_of(outcome)
    finished_at = ops_store.now_utc()
    record = _write_run(name, status, started_at, finished_at, message, engine)
    record["duration_ms"] = int((time.monotonic() - began) * 1000)
    ops_store.append_system_log(
        _log_level(status),
        LOG_SOURCE,
        f"{task_registry.label_of(name)}执行{RUN_STATUS_LABELS.get(status, status)}：{message}"[:500],
        detail=f"task_type={name}; run_id={record['id']}",
        engine=engine,
    )
    shown = dict(record)
    shown["started_at"] = task_registry.to_cst(record["started_at"])
    shown["finished_at"] = task_registry.to_cst(record["finished_at"])
    shown["label"] = task_registry.label_of(name)
    shown["status_label"] = RUN_STATUS_LABELS.get(status, status)
    return {
        "ok": status in (RUN_SUCCESS, RUN_DEGRADED),
        "message": f"{task_registry.label_of(name)}已执行，结果：{RUN_STATUS_LABELS.get(status, status)}",
        "run": shown,
    }


def _log_level(status: str) -> str:
    # 没跑成要能在日志里一眼看见：``failed`` 记 ERROR，``partial`` 记 WARNING；
    # ``empty`` / ``disabled`` / ``closed`` 是预期内的「没活干」，仍是 INFO。
    if status in (RUN_ERROR, "failed"):
        return "ERROR"
    if status in (RUN_DEGRADED, RUN_SKIPPED, "partial"):
        return "WARNING"
    return "INFO"


def _default_runner() -> Any:
    from scheduler import run_task

    return run_task


def _run_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """执行记录行：补任务显示名、状态中文与交易所时钟的时间串。"""
    return {
        **dict(row),
        "label": task_registry.label_of(row.get("task_type")),
        "started_at": task_registry.to_cst(row.get("started_at")),
        "finished_at": task_registry.to_cst(row.get("finished_at")),
        "status_label": RUN_STATUS_LABELS.get(str(row.get("status")), str(row.get("status") or "")),
    }


def list_runs(criteria: Mapping[str, Any], *, page: int = 1, page_size: int = 20, engine: Any = None) -> Dict[str, Any]:
    """执行记录列表：任务、状态与时间范围都可留空。"""
    body = log_query.paged_rows(
        "run", criteria, page=page, page_size=page_size, engine=engine,
        enums={"status": RUN_STATUSES}, decorate=_run_row,
    )
    body["statuses"] = list(RUN_STATUSES)
    return body


def count_runs(engine: Any = None) -> int:
    return log_query.scalar(f"SELECT COUNT(*) FROM {ops_schema.RUN_TABLE}", engine=engine)


__all__ = [
    "LOG_SOURCE",
    "MAX_INTERVAL_SEC",
    "MIN_INTERVAL_SEC",
    "RUN_COLUMNS",
    "RUN_DEGRADED",
    "RUN_ERROR",
    "RUN_SKIPPED",
    "RUN_STATUSES",
    "RUN_STATUS_LABELS",
    "RUN_SUCCESS",
    "SCHEDULE_COLUMNS",
    "TASK_STATUS_LABELS",
    "count_runs",
    "list_runs",
    "list_tasks",
    "read_schedule",
    "require_platform_task",
    "run_now",
    "save_schedule",
    "set_enabled",
    "task_health",
]
