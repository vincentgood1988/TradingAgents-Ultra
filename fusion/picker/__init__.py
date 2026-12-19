"""选股引擎（M1）：五套策略、自然语言入口、候选池读写。"""

from __future__ import annotations

from . import scheduler
from .base import (
    PickerUnavailable,
    SelectionResult,
    SelectionStrategy,
    StrategyError,
    StrategySpec,
    load_strategy_specs,
)
from .registry import FACTORIES, build_all_strategies, build_strategy, canonical_id
from .scheduler import (
    POOL_CLEANUP_TASK_TYPE,
    TASK_TYPE,
    register as register_scheduler_task,
    run_cleanup,
    run_daily,
)
from .service import NL_STRATEGY_ID, StockPickerService

__all__ = [
    "FACTORIES",
    "NL_STRATEGY_ID",
    "POOL_CLEANUP_TASK_TYPE",
    "TASK_TYPE",
    "PickerUnavailable",
    "SelectionResult",
    "SelectionStrategy",
    "StockPickerService",
    "StrategyError",
    "StrategySpec",
    "build_all_strategies",
    "build_strategy",
    "canonical_id",
    "load_strategy_specs",
    "register_scheduler_task",
    "run_cleanup",
    "run_daily",
    "scheduler",
]
