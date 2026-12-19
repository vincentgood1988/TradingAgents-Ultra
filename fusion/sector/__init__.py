"""板块轮动（M3）：热度计算、轮动判定、调度归并与两个端点共用一条链路。

- :mod:`fusion.sector.heat`：横截面取数、四因子热度与 ``fusion_sector_signal`` 落库；
- :mod:`fusion.sector.rotation`：轮动打分 / 方向 / 趋势条 / 资金榜 / 信号与 ``SectorService``；
- :mod:`fusion.sector.scheduler`：把日更任务登记进底座 ``scheduler/`` 的任务类型注册表。
"""

from __future__ import annotations

from . import heat, rotation, scheduler
from .heat import (
    WEIGHTS,
    build_registry,
    compute_heat,
    heat_level,
    load_day,
    load_recent,
    merge_cross_section,
    replace_day,
    resolve_trade_date,
)
from .rotation import (
    DIRECTION_BEAR,
    DIRECTION_BULL,
    DIRECTION_NEUTRAL,
    SectorService,
    analyze_payload,
    build_payload,
    demo_payload,
    direction_of,
    rotation_score,
    rotation_state,
    signals,
    summarize,
    trend_rows,
)
from .scheduler import TASK_TYPE, register as register_scheduler_task, run_daily

__all__ = [
    "DIRECTION_BEAR",
    "DIRECTION_BULL",
    "DIRECTION_NEUTRAL",
    "SectorService",
    "TASK_TYPE",
    "WEIGHTS",
    "analyze_payload",
    "build_payload",
    "build_registry",
    "compute_heat",
    "demo_payload",
    "direction_of",
    "heat",
    "heat_level",
    "load_day",
    "load_recent",
    "merge_cross_section",
    "register_scheduler_task",
    "replace_day",
    "resolve_trade_date",
    "rotation",
    "rotation_score",
    "rotation_state",
    "run_daily",
    "scheduler",
    "signals",
    "summarize",
    "trend_rows",
]
