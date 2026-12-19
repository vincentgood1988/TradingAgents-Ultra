"""调度归并：把板块日更任务登记进底座 ``scheduler/`` 的任务类型注册表。

补强源 ``sector_strategy_scheduler.py``（626 行）自带第三方定时自循环、
自带一套本地库与推送，三样都与底座重复，因此**整文件丢弃**：

- 定时触发、并发信号量与去重留在底座调度进程，本文件不建循环、不建线程；
- 本文件只做两件事：把 ``fusion_sector_daily`` 登记进底座任务类型注册表，以及给出单个任务体；
- **不外发**：板块结论只落站内（``fusion_sector_signal``）。板块是系统级触发，没有
  ``user_id``，也就没有「发给谁」的答案（裁定第 6 行），故本文件不再接通知路由；
- 触发结果落 ``fusion_sector_signal``（``created_at`` 即本轮刷新时间），
  **不往底座定时分析任务表插行**——该表语义是「``user_id + symbol`` 的单标的报告任务」。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from .rotation import SectorService

#: 任务类型名（底座 ``scheduler`` 分发表里的键，不新增表、不改既有分支）。
TASK_TYPE = "fusion_sector_daily"

#: 收盘后触发时间（与视觉稿「收盘后已更新」口径一致，具体触发由底座循环决定）。
TRIGGER_TIME = "15:30"


def run_daily(
    trade_date: Any = None,
    service: Optional[SectorService] = None,
    notify: bool = True,
    router: Any = None,
) -> Dict[str, Any]:
    """单个任务体：刷新当日板块信号并回结果，不外发任何通知。

    开关未开启或整链失败时返回 ``status=disabled / degraded``，不抛异常、不写脏数据，
    也不阻塞同一进程里的其它任务。
    """
    worker = service if service is not None else SectorService()
    result = worker.refresh(trade_date)
    # 板块结论只落站内（``fusion_sector_signal`` 即站点侧的结果），不外发任何通道。
    # ``notify`` / ``router`` 两个形参为不改动派发调用点而保留，本任务体不再使用它们。
    result["notify"] = {}
    return result


def register(registry: Any = None) -> Any:
    """把 :data:`TASK_TYPE` 登记进底座任务类型注册表（导入本模块时自动执行一次）。"""
    if registry is None:
        import scheduler as base_scheduler

        registry = base_scheduler
    registry.register_task_handler(TASK_TYPE, run_daily)
    return registry


register()
