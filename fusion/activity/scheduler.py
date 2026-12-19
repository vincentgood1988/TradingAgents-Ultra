"""调度归并：把资金活跃度日更登记进底座 ``scheduler/`` 的任务类型注册表。

取数、落库、回落与缺项点名都在 :mod:`fusion.activity.snapshot` 与端点的
``ActivityService``，本文件只做编排：按交易日跑一轮全市场同步，把结果整理成调度回执。

三条边界：

- 不建循环、不建线程、不自带定时：触发归底座派发表与调度进程；
- 实采开关（``FUSION_ACTIVITY_LIVE``）关着时直接回 ``disabled``，不发任何外部请求；
- 没钉日期时**只在交易日跑**：派发表只能表达「每日某个时段起跑一次」，节假日与周末由
  任务体按交易日历挡掉，挡掉的那一轮不发请求、不写库。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

from fusion.trading_days import is_trade_day, resolve_trade_date

logger = logging.getLogger(__name__)

#: 任务类型名（底座任务类型注册表里的键）。
TASK_TYPE = "fusion_activity_daily"

#: 业务时区：交易日与「今天」都按交易所时钟算，不按 UTC 裸日期。
BUSINESS_TZ = ZoneInfo("Asia/Shanghai")

#: 任务回执的键与缺省值：调度侧只按这一组键读摘要，缺省的项也照实给出来。
RECEIPT: Dict[str, Any] = {
    "task_type": TASK_TYPE,
    "status": "",
    "trade_date": None,
    "stored": 0,
    "count": None,
    "fetched": 0,
    "errors": 0,
    "stale": False,
    "message": "",
}

STATUS_SUCCESS = "success"
STATUS_PARTIAL = "partial"
STATUS_DEGRADED = "degraded"
STATUS_EMPTY = "empty"
STATUS_DISABLED = "disabled"
STATUS_SKIPPED = "skipped"
STATUS_ERROR = "error"

LIVE_OFF = "实采开关未开启，未发起任何外部请求"
CLOSED = "今天不是交易日，未取数"


def _live_enabled() -> bool:
    """实采开关：读的就是端点那一个（同一份配置、同一个默认值）。"""
    from api.fusion.activity import live_enabled

    return bool(live_enabled())


def _service(engine: Any = None, fetchers: Any = None) -> Any:
    """端点背后的读写封装：与 ``sync=true`` 走同一个入口。"""
    from api.fusion.activity import ActivityService

    return ActivityService(engine=engine, fetchers=fetchers)


def _today() -> str:
    return datetime.now(BUSINESS_TZ).date().isoformat()


def run_daily(
    trade_date: Any = None,
    live: Optional[bool] = None,
    service: Any = None,
    engine: Any = None,
    fetchers: Any = None,
) -> Dict[str, Any]:
    """任务体：按交易日同步一轮全市场资金活跃度快照。

    ``trade_date`` 钉住业务日（补录、复现用）；不传就按今天判交易日，非交易日这一轮直接跳过。

    回执里的 ``trade_date`` 一律是**这一轮对应的快照日** ``resolve_trade_date(trade_date)``，
    与 ``snapshot.build`` 同一个函数：盘中与节假日它指向前一交易日，收盘后才指向今天。
    这个值一轮只解析一次，并且显式传给 ``sync`` —— 取数用的日子与回执写的日子是同一个变量。
    交易日判定仍用 ``_today()``：它问的是「今天开不开市」，而快照日永远是交易日，判不出这件事。

    开关读取、服务构造、取数三处异常一律降级成回执，不抛给调度循环。
    """
    snapshot_day = resolve_trade_date(trade_date)
    try:
        is_live = _live_enabled() if live is None else bool(live)
        if not is_live:
            return _blank(STATUS_DISABLED, trade_date=snapshot_day, message=LIVE_OFF)
        if trade_date is None and not is_trade_day(_today()):
            return _blank(STATUS_SKIPPED, trade_date=snapshot_day, message=CLOSED)
        worker = service if service is not None else _service(engine=engine, fetchers=fetchers)
        body = dict(worker.sync(trade_date=snapshot_day) or {})
    except Exception as exc:
        logger.warning("资金活跃度同步失败（已降级）：%s: %s", type(exc).__name__, exc)
        return _blank(STATUS_ERROR, trade_date=snapshot_day, message=f"同步异常：{type(exc).__name__}: {exc}")
    return _receipt(body)


def _receipt(body: Dict[str, Any]) -> Dict[str, Any]:
    """把端点响应体收成调度回执：状态、交易日、落库行数、读数与失败条数。

    状态按「这一轮到底发生了什么」判，不按 HTTP 是否 200：一份数据都没取到是 ``empty``，
    回落上一份是 ``degraded``（读数在但不新鲜），部分指标缺是 ``partial``。
    """
    status = _status_of(body)
    errors = body.get("errors") or []
    limit_up = body.get("limit_up") or {}
    return _blank(
        status,
        trade_date=body.get("trade_date"),
        count=limit_up.get("count"),
        stale=bool(body.get("stale")),
        stored=1 if status in (STATUS_SUCCESS, STATUS_PARTIAL) else 0,
        fetched=int((body.get("sync") or {}).get("fetched") or 0),
        errors=len(errors),
        message=str(body.get("message") or ""),
    )


def _status_of(body: Dict[str, Any]) -> str:
    """一轮同步的结果状态：空 → 回落 → 部分 → 成功，按严重度从高到低判。"""
    if str(body.get("status") or "") == "empty":
        return STATUS_EMPTY
    if body.get("stale"):
        return STATUS_DEGRADED
    if body.get("partial"):
        return STATUS_PARTIAL
    return STATUS_SUCCESS


def _blank(status: str, **fields: Any) -> Dict[str, Any]:
    """一条回执：模板 + 本轮实读的几项。缺省值一律照实给出来，不留半份形状。"""
    return {**RECEIPT, "status": status, **fields}


def register(registry: Any = None) -> Any:
    """把 :data:`TASK_TYPE` 登记进底座任务类型注册表（导入本包时自动执行一次）。"""
    if registry is None:
        import scheduler as base_scheduler

        registry = base_scheduler
    try:
        registry.register_task_handler(TASK_TYPE, run_daily)
    except ValueError:
        # 同源的重复导入与 importlib.reload 视为幂等：重载会重新定义 run_daily，
        # 底座按对象同一性判会当成注册冲突。
        # 同源判据与底座 dispatch 侧一致：__module__ 与 __qualname__ 双双相等；
        # 拿不到登记表、或者要写进去的值本身不可调用，都无从判别，按冲突抛出
        # （可调用是底座对登记项的要求，本支路自己写表，这条要求也要带上）。
        # 真冲突（别的模块登记了同名任务类型）仍要抛，不许一并吞掉。
        handlers = getattr(registry, "TASK_HANDLERS", None)
        current = registry.get_task_handler(TASK_TYPE) if hasattr(registry, "get_task_handler") else None
        same_source = (
            handlers is not None
            and callable(run_daily)
            and current is not None
            and getattr(current, "__module__", None) == getattr(run_daily, "__module__", None)
            and getattr(current, "__qualname__", None) == getattr(run_daily, "__qualname__", None)
        )
        if not same_source:
            raise
        # 同源就把登记项改指重载后的新函数：留着旧对象等于重载后仍在跑旧代码。
        # 写表必须与底座同锁：register_task_handler 与 registered_task_types 都在
        # registry 的 _LOCK 内读写这张表，这里裸写会让派发循环读到半改状态。
        # 拿不到锁属性时（测试里的假 registry）退化为直接写，不因此让登记失败。
        lock = getattr(registry, "_LOCK", None)
        if lock is None:
            handlers[TASK_TYPE] = run_daily
        else:
            with lock:
                handlers[TASK_TYPE] = run_daily
    return registry


register()
