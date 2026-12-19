"""策略注册表与工厂：把策略标识映射到实现类。"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Type

from .base import SelectionStrategy, StrategySpec, load_strategy_specs
from .strategies.low_price_bull import LowPriceBullStrategy
from .strategies.main_force import MainForceStrategy
from .strategies.profit_growth import ProfitGrowthStrategy
from .strategies.small_cap import SmallCapStrategy
from .strategies.value_low_pe import ValueLowPeStrategy

FACTORIES: Dict[str, Type[SelectionStrategy]] = {
    "main_force": MainForceStrategy,
    "low_price_bull": LowPriceBullStrategy,
    "small_cap": SmallCapStrategy,
    "value_low_pe": ValueLowPeStrategy,
    "profit_growth": ProfitGrowthStrategy,
}

ALIASES: Dict[str, str] = {"value_stock": "value_low_pe"}


def canonical_id(strategy_id: str) -> str:
    key = str(strategy_id or "").strip()
    return ALIASES.get(key, key)


def build_strategy(
    strategy_id: str,
    source: Any = None,
    fallback: Any = None,
    specs: Optional[Mapping[str, StrategySpec]] = None,
) -> SelectionStrategy:
    key = canonical_id(strategy_id)
    table = specs if specs is not None else load_strategy_specs()
    if key not in table:
        raise KeyError(f"未知策略：{strategy_id}")
    factory = FACTORIES.get(key)
    if factory is None:
        raise KeyError(f"策略 {key} 未登记实现类")
    return factory(table[key], source=source, fallback=fallback)


def build_all_strategies(
    source: Any = None,
    fallback: Any = None,
    specs: Optional[Mapping[str, StrategySpec]] = None,
) -> Dict[str, SelectionStrategy]:
    table = specs if specs is not None else load_strategy_specs()
    return {
        key: factory(table[key], source=source, fallback=fallback)
        for key, factory in FACTORIES.items()
        if key in table
    }
