"""收盘后当日回补：把回补做成可注册的定时任务，并按字段防重入投递。

两条硬约束落在这里：

- **不阻塞本次取数**：:meth:`BackfillScheduler.submit` 只把任务交给执行器就返回；
  任务体失败只写日志与状态，不向调用方抛异常。执行器继续走网络降级链。
- **同一字段同时只允许一个补数任务**：投递按 :attr:`LocalTier.field` 记账，同一字段
  已有任务在跑时直接复用，不重复投递。补完即释放，下一次仍可再投。

时点写死在代码里：每天收盘后 16:30–23:59 是本任务唯一的派发窗口，间隔一天一次；
两项都是模块常量，不开成配置项。:func:`register` 除了登记任务类型，还把这两项交给派发器
（与 ``fusion.monitor.tick`` 同一范式），导入本模块时自动执行一次。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Tuple

from fusion.adapters.field_spec import get_field, registered_fields
from fusion.adapters.local_tier import LocalTier, judge_freshness

logger = logging.getLogger(__name__)

#: 任务类型名（底座任务类型注册表里的键）。
TASK_TYPE = "fusion_market_daily_backfill"

#: 派发间隔：一天一次。写死，不读配置。
DAILY_INTERVAL_SEC = 86400

#: 派发窗口：收盘后 16:30–23:59（含两端，北京时间）。当天只在这一段内可派发。
DAILY_WINDOW: Tuple[Tuple[Tuple[int, int], Tuple[int, int]], ...] = (((16, 30), (23, 59)),)

STATE_IDLE = "idle"
STATE_RUNNING = "running"
STATE_DONE = "done"
STATE_FAILED = "failed"

#: ``submit`` 的三种回执：本次已投递 / 同字段已有任务在跑而复用 / 执行器拒收。
SUBMIT_SUBMITTED = "submitted"
SUBMIT_REUSED = "reuse"
SUBMIT_FAILED = "failed"


def _now_iso() -> str:
    """状态时间统一用 UTC 带时区，与库内其它时刻同口径。"""
    return datetime.now(timezone.utc).isoformat()


@dataclass
class BackfillStatus:
    """一个字段最近一次补数任务的状态；从未投递过的字段是 ``idle``。"""

    field: str
    state: str = STATE_IDLE
    submitted_at: Optional[str] = None
    finished_at: Optional[str] = None
    result: Any = None
    error: Optional[str] = None
    reused: int = 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "field": self.field,
            "state": self.state,
            "submitted_at": self.submitted_at,
            "finished_at": self.finished_at,
            "result": self.result,
            "error": self.error,
            "reused": self.reused,
        }


class _ThreadExecutor:
    """默认执行器：一次投递起一个守护线程，立即返回，不等任务体。"""

    def submit(self, job: Callable[[], None]) -> Any:
        thread = threading.Thread(target=job, name="fusion-backfill", daemon=True)
        thread.start()
        return thread


class BackfillScheduler:
    """按字段键防重入的补数投递器：投递立即返回，状态可查。

    ``executor`` 只需提供 ``submit(job)``；测试与定点复核可注入受控执行器，
    用来断言「投递不执行、执行不阻塞调用方」。
    """

    def __init__(self, executor: Any = None) -> None:
        self._executor = executor if executor is not None else _ThreadExecutor()
        self._lock = threading.Lock()
        self._running: set = set()
        self._status: Dict[str, BackfillStatus] = {}

    def submit(self, tier: LocalTier, start: str, end: str) -> str:
        """投递一次补数，立即返回。

        同一 ``tier.field`` 已有任务在跑时返回 :data:`SUBMIT_REUSED`，不重复投递；
        否则返回 :data:`SUBMIT_SUBMITTED`。执行器拒收时返回 :data:`SUBMIT_FAILED`
        并把失败写进状态——整个过程不向调用方抛异常。
        """
        field = str(tier.field)
        with self._lock:
            if field in self._running:
                current = self._status.get(field) or BackfillStatus(field=field)
                current.reused += 1
                self._status[field] = current
                logger.info("字段 %s 已有补数在跑，本次复用，不重复投递", field)
                return SUBMIT_REUSED
            self._running.add(field)
            self._status[field] = BackfillStatus(
                field=field, state=STATE_RUNNING, submitted_at=_now_iso()
            )
        try:
            self._executor.submit(lambda: self._run(field, tier.backfill, start, end))
        except Exception as exc:  # noqa: BLE001 - 投递失败不许打断本次取数
            self._finish(field, error=exc)
            logger.exception("字段 %s 补数投递失败（不影响本次取数）：%s", field, exc)
            return SUBMIT_FAILED
        return SUBMIT_SUBMITTED

    def status(self, field: str) -> Dict[str, Any]:
        """某字段的任务状态；从未投递过返回 ``idle``。"""
        with self._lock:
            current = self._status.get(field) or BackfillStatus(field=field)
            return current.as_dict()

    def is_running(self, field: str) -> bool:
        """该字段当前是否有任务在跑（供状态查询与测试断言）。"""
        with self._lock:
            return field in self._running

    def _run(self, field: str, worker: Callable[[str, str], Any], start: str, end: str) -> None:
        """任务体：失败只记日志与状态，绝不再抛回去。"""
        try:
            result = worker(start, end)
        except Exception as exc:  # noqa: BLE001 - 后台补数失败不影响本次取数
            logger.exception("字段 %s 当日补数失败（已记录状态）：%s", field, exc)
            self._finish(field, error=exc)
            return
        self._finish(field, result=result)

    def _finish(
        self,
        field: str,
        *,
        result: Any = None,
        error: Optional[BaseException] = None,
    ) -> None:
        with self._lock:
            current = self._status.get(field) or BackfillStatus(field=field)
            current.state = STATE_FAILED if error is not None else STATE_DONE
            current.finished_at = _now_iso()
            current.result = result
            current.error = None if error is None else f"{type(error).__name__}: {error}"
            self._status[field] = current
            self._running.discard(field)


_DEFAULT: Optional[BackfillScheduler] = None
_DEFAULT_LOCK = threading.Lock()


def default_scheduler() -> BackfillScheduler:
    """进程内共享调度器：取数路径与定时任务共用同一份防重入记账。"""
    global _DEFAULT
    with _DEFAULT_LOCK:
        if _DEFAULT is None:
            _DEFAULT = BackfillScheduler()
        return _DEFAULT


def run_daily(scheduler: Any = None) -> Dict[str, Any]:
    """当日回补入口：逐字段比对本地最新键与应有键，当日已有数据的字段跳过。

    已登记字段里没有本地层的（``local_tier is None``）直接跳过——现价、盯盘行情
    这类字段按设计没有本地表。判定或投递失败只记进本轮回执，不拖垮其它字段。
    返回的是本轮投递摘要，不是补数结果：补数在后台跑，写完由状态查询读取。

    回执带 ``status`` 供底座派发落库：没有可投字段为 ``skipped``，有字段判定或投递
    失败为 ``degraded``，其余 ``success``（成功只表示这一轮调度完成，不表示后台补数已完成）。
    """
    active = scheduler if scheduler is not None else default_scheduler()
    summary: Dict[str, Any] = {
        "task_type": TASK_TYPE,
        # 底座派发按回执里的 status 落库；缺了它这一轮会被记成 degraded。
        "status": "skipped",
        "fields": 0,
        "submitted": [],
        "reused": [],
        "fresh": [],
        "no_local_tier": [],
        "failed": [],
        "statuses": {},
    }
    for name in registered_fields():
        try:
            spec = get_field(name)
        except KeyError:  # 注册表在迭代中被清掉：本轮跳过，不中断其它字段
            continue
        tier = getattr(spec, "local_tier", None)
        if tier is None:
            summary["no_local_tier"].append(name)
            continue
        summary["fields"] += 1
        try:
            freshness = judge_freshness(tier)
        except Exception as exc:  # noqa: BLE001 - 单字段判定失败不中断整轮
            logger.exception("字段 %s 判定本地新鲜度失败：%s", name, exc)
            summary["failed"].append({"field": name, "error": f"{type(exc).__name__}: {exc}"})
            continue
        if freshness.state == "fresh":
            summary["fresh"].append(name)
            continue
        start = freshness.local_latest or freshness.expected
        outcome = active.submit(tier, start, freshness.expected)
        if outcome == SUBMIT_SUBMITTED:
            summary["submitted"].append(name)
        elif outcome == SUBMIT_REUSED:
            summary["reused"].append(name)
        else:
            summary["failed"].append({"field": name, "error": "补数投递被执行器拒收"})
        summary["statuses"][str(tier.field)] = active.status(str(tier.field))
    if summary["failed"]:
        summary["status"] = "degraded"
    elif summary["submitted"] or summary["reused"] or summary["fresh"]:
        summary["status"] = "success"
    return summary


def daily_interval() -> int:
    """回补任务的派发间隔（秒）：写死一天一次，不读配置。"""
    return DAILY_INTERVAL_SEC


def daily_windows() -> Tuple[Tuple[Tuple[int, int], Tuple[int, int]], ...]:
    """回补任务的派发窗口：写死收盘后 16:30–23:59，不读配置。"""
    return DAILY_WINDOW


def register(registry: Any = None) -> Any:
    """把 :data:`TASK_TYPE` 登记进底座任务类型注册表（导入本模块时自动执行一次）。

    同时把「派发间隔」与「收盘后窗口」交给派发器：调度包不导入业务模块（依赖方向单一），
    这两项由本侧写死注入，派发器只在派发前调用。
    """
    if registry is None:
        import scheduler as base_scheduler

        registry = base_scheduler
    registry.register_task_handler(TASK_TYPE, run_daily)
    from scheduler import fusion_dispatch

    fusion_dispatch.register_interval_resolver(TASK_TYPE, daily_interval)
    fusion_dispatch.register_window_resolver(TASK_TYPE, daily_windows)
    return registry


register()


__all__ = [
    "BackfillScheduler",
    "BackfillStatus",
    "DAILY_INTERVAL_SEC",
    "DAILY_WINDOW",
    "SUBMIT_FAILED",
    "SUBMIT_REUSED",
    "SUBMIT_SUBMITTED",
    "TASK_TYPE",
    "daily_interval",
    "daily_windows",
    "default_scheduler",
    "register",
    "run_daily",
]
