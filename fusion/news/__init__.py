"""新闻流量模块：23 平台采集、内容去重、加权评分、话题聚合与高置信告警。

子模块职责：
- :mod:`platforms` 平台定义与四类目权重；
- :mod:`collector` 串行限流采集与原文落库；
- :mod:`dedup` 内容摘要去重；
- :mod:`score` 加权热度与情绪打分；
- :mod:`topic` 话题聚合与热度榜；
- :mod:`alert` 七类告警规则与四通道推送；
- :mod:`scheduler` 把采集轮询登记进底座任务类型注册表。
"""

from __future__ import annotations

from typing import Any

from fusion import db

from . import alert, collector, dedup, platforms, scheduler, score, topic
from .scheduler import TASK_TYPE, register as register_scheduler_task, run_daily

__all__ = [
    "TASK_TYPE",
    "alert",
    "collector",
    "db",
    "dedup",
    "platforms",
    "register_scheduler_task",
    "run_daily",
    "scheduler",
    "score",
    "topic",
]


def set_engine(engine: Any) -> None:
    """注入数据库引擎（三张新闻表共用同一个引擎）。"""
    db.set_engine(engine)


def ensure_schema(engine: Any = None) -> None:
    """一次建好三张新闻表。"""
    collector.ensure_schema(engine)
    topic.ensure_schema(engine)
    alert.ensure_schema(engine)
