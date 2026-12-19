"""Standalone scheduler package.

底座的调度进程（``scheduler.main``）只认「``user_id + symbol`` 的定时分析任务」。
融合层新增的任务类型（如 ``fusion_sector_daily``）不往 ``scheduled_analyses`` 插行，
而是把处理函数登记到本模块的任务类型注册表：

- 注册表只负责「按任务类型调用处理函数」，不建循环、不做定时判定；
- 定时触发、并发信号量与去重仍归 ``scheduler.main`` 的既有循环；
- 依赖方向单一：业务模块导入本包登记处理函数，本包不导入任何业务模块，
  底座因此对融合层保持零反向依赖。

底座核心（``scheduler.main``）零改动，本文件只追加注册表与分发入口。
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Dict, List, Optional

#: 任务处理函数签名：接受任意关键字参数，返回该任务的结果字典。
TaskHandler = Callable[..., Any]

#: 任务类型 → 处理函数（进程级）。
TASK_HANDLERS: Dict[str, TaskHandler] = {}

_LOCK = threading.Lock()


def register_task_handler(task_type: str, handler: TaskHandler) -> TaskHandler:
    """登记任务类型；同名同函数幂等，同名不同函数视为注册冲突。"""
    name = str(task_type or "").strip()
    if not name:
        raise ValueError("task_type 不能为空")
    if not callable(handler):
        raise ValueError("handler 必须可调用")
    with _LOCK:
        existing = TASK_HANDLERS.get(name)
        if existing is not None and existing is not handler:
            raise ValueError(f"任务类型 {name} 已登记，不可重复登记")
        TASK_HANDLERS[name] = handler
    return handler


def get_task_handler(task_type: str) -> Optional[TaskHandler]:
    """取任务类型的处理函数；未登记返回 ``None``。"""
    return TASK_HANDLERS.get(str(task_type or "").strip())


def registered_task_types() -> List[str]:
    """已登记的任务类型（按名称排序）。"""
    with _LOCK:
        return sorted(TASK_HANDLERS)


def run_task(task_type: str, *args: Any, **kwargs: Any) -> Any:
    """按任务类型调用已登记的处理函数；未登记返回 ``None``，不抛异常打断调用方。"""
    handler = get_task_handler(task_type)
    if handler is None:
        return None
    return handler(*args, **kwargs)
