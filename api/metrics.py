"""Q-08：`/metrics` 端点（Prometheus 文本格式，自拼，不引入第三方依赖）。

安全边界：本端点不做鉴权（Prometheus 抓取方通常不带 token），只输出计数、状态与
时间戳；不输出任何密钥、邮箱、URL 凭据。上线时应在反向代理层限制来源 IP，
这一步不在应用代码里做。

容错：任何一组指标取不到（例如数据库不可用）时，该组数值给 0 并附一行
`# ... unavailable` 注释，端点本身仍返回 200，不因一处失败整体 500。
"""

from __future__ import annotations

import os
import platform
import time
from typing import Any, Iterable, Optional

from fastapi import Response
from sqlalchemy import text

#: Prometheus 文本格式的响应头；分组只是注释，抓取方按标准文本解析。
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_MODULE_START_EPOCH = time.time()


def _process_start_epoch() -> float:
    """进程启动的 Unix 时间戳。

    Linux 上读 `/proc` 拿真实进程启动时刻（含解释器启动前的等待）；读不到时退回
    模块导入时刻，至少保证同一进程内读数单调。
    """
    try:
        with open("/proc/self/stat", encoding="utf-8") as handle:
            fields = handle.read().split()
        ticks = int(fields[21])
        with open("/proc/uptime", encoding="utf-8") as handle:
            uptime = float(handle.read().split()[0])
        return time.time() - (uptime - ticks / os.sysconf("SC_CLK_TCK"))
    except (OSError, ValueError, IndexError):
        return _MODULE_START_EPOCH


PROCESS_START_EPOCH = _process_start_epoch()


def _label(value: Any) -> str:
    """Prometheus 标签值转义：反斜杠、双引号、换行。"""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _number(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(int(value))


def _error_text(exc: BaseException) -> str:
    """注释里的错误原因：只留类型与一句话，不带连接串。"""
    detail = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
    return f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__


def _scalar(conn: Any, sql: str) -> Any:
    return conn.execute(text(sql)).scalar()


def _order_counts(conn: Any) -> list[tuple[str, int]]:
    rows = conn.execute(
        text("SELECT status, COUNT(*) AS n FROM payment_order GROUP BY status")
    ).all()
    return [(str(row[0]), int(row[1])) for row in rows]


def _wallet_count(conn: Any) -> int:
    return int(_scalar(conn, "SELECT COUNT(*) FROM wallet_account") or 0)


def _backtest_cache_count() -> int:
    """回测作业缓存条数：走服务层公开的 ``list_jobs``，不直接碰私有字典。"""
    from api.services import backtest_service

    return len(backtest_service.list_jobs())


def _iso_to_epoch(value: Any) -> Optional[float]:
    from datetime import datetime

    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return moment.timestamp()


def _scheduled_next_runs(engine: Any) -> list[tuple[str, float]]:
    """平台任务的下次触发时刻；口径复用运营端任务清单，不另写一份估算。"""
    from admin import tasks_store

    body = tasks_store.list_tasks(engine=engine)
    items: Iterable[dict] = body.get("items") or []
    runs: list[tuple[str, float]] = []
    for item in items:
        moment = _iso_to_epoch(item.get("next_run_at"))
        if moment is None:
            continue
        runs.append((str(item.get("task_type") or ""), moment))
    return runs


def render_metrics(engine: Any = None) -> str:
    """渲染 Prometheus 文本；``engine`` 为空时用应用默认引擎。"""
    if engine is None:
        from api.database import engine as default_engine

        engine = default_engine

    lines: list[str] = []
    lines.append("# /metrics：仅计数、状态与时间戳；不含密钥、邮箱、URL 凭据。")

    # ── 进程 ───────────────────────────────────────────────
    lines.append("# group: process")
    lines.append("# HELP ta_process_start_time_seconds 进程启动的 Unix 时间戳")
    lines.append("# TYPE ta_process_start_time_seconds gauge")
    lines.append(f"ta_process_start_time_seconds {_number(PROCESS_START_EPOCH)}")
    lines.append("# HELP ta_process_uptime_seconds 进程已运行秒数")
    lines.append("# TYPE ta_process_uptime_seconds gauge")
    lines.append(
        f"ta_process_uptime_seconds {_number(max(0.0, time.time() - PROCESS_START_EPOCH))}"
    )
    lines.append("# HELP ta_python_info Python 版本（固定为 1，版本在标签里）")
    lines.append("# TYPE ta_python_info gauge")
    lines.append(f'ta_python_info{{version="{_label(platform.python_version())}"}} 1')

    # ── 业务 + 依赖：共用一次数据库连接；任一条查询失败只影响自己那一组 ──
    lines.append("# group: business")
    lines.append("# HELP ta_payment_orders 支付订单数（按状态）")
    lines.append("# TYPE ta_payment_orders gauge")
    lines.append("# HELP ta_wallet_accounts 钱包账户数")
    lines.append("# TYPE ta_wallet_accounts gauge")
    lines.append("# HELP ta_backtest_cache_jobs 回测作业缓存条数")
    lines.append("# TYPE ta_backtest_cache_jobs gauge")
    lines.append(
        "# HELP ta_scheduled_task_next_run_timestamp_seconds 平台任务下次触发时刻（Unix 秒）"
    )
    lines.append("# TYPE ta_scheduled_task_next_run_timestamp_seconds gauge")
    lines.append("# HELP ta_scheduled_tasks_available 任务清单是否读成功（1/0）")
    lines.append("# TYPE ta_scheduled_tasks_available gauge")

    orders: list[tuple[str, int]] = []
    orders_error: Optional[str] = None
    wallets: Optional[int] = None
    wallets_error: Optional[str] = None
    db_up = 0
    db_error: Optional[str] = None

    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            db_up = 1
            try:
                orders = _order_counts(conn)
            except Exception as exc:  # noqa: BLE001 - 单组失败不影响端点
                orders_error = _error_text(exc)
            try:
                wallets = _wallet_count(conn)
            except Exception as exc:  # noqa: BLE001 - 单组失败不影响端点
                wallets_error = _error_text(exc)
    except Exception as exc:  # noqa: BLE001 - 数据库不可用时整段降级，不抛 500
        db_error = _error_text(exc)
        orders_error = db_error
        wallets_error = db_error

    if orders_error is None:
        for status, count in sorted(orders):
            lines.append(f'ta_payment_orders{{status="{_label(status)}"}} {count}')
    else:
        lines.append("# ta_payment_orders unavailable: " + orders_error)
        lines.append('ta_payment_orders{status="unknown"} 0')

    if wallets_error is None:
        lines.append(f"ta_wallet_accounts {wallets or 0}")
    else:
        lines.append("# ta_wallet_accounts unavailable: " + wallets_error)
        lines.append("ta_wallet_accounts 0")

    try:
        lines.append(f"ta_backtest_cache_jobs {_backtest_cache_count()}")
    except Exception as exc:  # noqa: BLE001 - 缓存读不到按 0 报
        lines.append("# ta_backtest_cache_jobs unavailable: " + _error_text(exc))
        lines.append("ta_backtest_cache_jobs 0")

    try:
        runs = _scheduled_next_runs(engine)
    except Exception as exc:  # noqa: BLE001 - 任务清单读不到只降级这一组
        lines.append("# ta_scheduled_tasks unavailable: " + _error_text(exc))
        lines.append("ta_scheduled_tasks_available 0")
    else:
        for task_type, moment in sorted(runs):
            lines.append(
                "ta_scheduled_task_next_run_timestamp_seconds"
                f'{{task="{_label(task_type)}"}} {_number(moment)}'
            )
        lines.append("ta_scheduled_tasks_available 1")

    lines.append("# group: dependency")
    lines.append("# HELP ta_db_up 数据库连通性（SELECT 1 成功为 1，否则 0）")
    lines.append("# TYPE ta_db_up gauge")
    lines.append(f"ta_db_up {db_up}")
    if db_error is not None:
        lines.append("# ta_db_up unavailable: " + db_error)

    return "\n".join(lines) + "\n"


def metrics_response(engine: Any = None) -> Response:
    """`/metrics` 的响应体；鉴权与来源 IP 限制按需求放在反代层。"""
    return Response(content=render_metrics(engine), media_type=CONTENT_TYPE)


__all__ = ["CONTENT_TYPE", "PROCESS_START_EPOCH", "metrics_response", "render_metrics"]
