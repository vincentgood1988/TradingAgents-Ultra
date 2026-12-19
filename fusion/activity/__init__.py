"""W8 资金活跃度：涨跌停 / 融资融券 / 换手率三项指标与当日快照。

只写 ``fusion_activity_snapshot`` 一张表，不回写底座任何表；
底座 ``cn_akshare_provider.get_zt_pool()`` 原样保留，本包另取结构化结果。
快照是全市场一份共享，不按用户分。

``scheduler`` 是本包唯一**急切导入**的子模块：登记必须发生在导入链上，晚一步就没有
``fusion_activity_daily`` 这个任务类型。
"""

from __future__ import annotations

from . import scheduler
from .scheduler import TASK_TYPE, register as register_scheduler_task, run_daily
from .snapshot import (
    FIELDS,
    build,
    empty_view,
    ensure_schema,
    is_stale,
    load_latest,
    message_for,
    migrate,
    set_engine,
    view_for,
)

__all__ = [
    "FIELDS",
    "TASK_TYPE",
    "build",
    "empty_view",
    "ensure_schema",
    "is_stale",
    "load_latest",
    "message_for",
    "migrate",
    "register_scheduler_task",
    "run_daily",
    "scheduler",
    "set_engine",
    "view_for",
]
