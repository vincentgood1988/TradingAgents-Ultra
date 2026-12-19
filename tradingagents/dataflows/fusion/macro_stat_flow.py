"""W3 宏观增强：把当日宏观周期定位装配成 ``macro_analyst`` 的上游上下文。

底座 ``tradingagents/agents/analysts/macro_analyst.py`` 的 prompt、输出结构与
图连接**保持原样**（只读区要求零改动）；本模块只负责产出「一段可前置的
周期上下文」，由调用方按需注入，属纯增量扩展点。

两条约束决定了这里的写法：

1. 架构判据 A1 要求底座命名空间不出现对融合层的静态导入，因此融合侧模块在
   函数体内惰性解析（``import_module``），不写模块级静态导入；
2. 底座没有装配本模块的既有调用点，注入动作由融合侧（``/v1/fusion/macro/cycle``
   与调度任务）完成，本模块只保证上下文文本可独立生成、可单测。
"""

from __future__ import annotations

from importlib import import_module
from typing import Any, Dict, Mapping, Optional

#: 注入到 prompt 的前缀（保持一行，便于报告侧检索）。
CONTEXT_HEADER = "【宏观周期定位】"


def format_cycle_context(snapshot: Mapping[str, Any]) -> str:
    """把一份快照（``fusion.macro.snapshot`` 的行或组帧结果）压成 prompt 上下文。"""
    module = import_module("fusion.macro.snapshot")
    context = module.context_text(snapshot)
    if not context:
        return ""
    return context if context.startswith(CONTEXT_HEADER) else f"{CONTEXT_HEADER}\n{context}"


def load_cycle_context(snapshot_date: Optional[str] = None) -> str:
    """读快照并返回上下文；无快照时返回空串（不编造周期结论）。"""
    module = import_module("fusion.macro.snapshot")
    row: Optional[Dict[str, Any]] = (
        module.load(str(snapshot_date)) if snapshot_date else module.load_latest()
    )
    if not row:
        return ""
    return format_cycle_context(row)


def cycle_snapshot(snapshot_date: Optional[str] = None) -> Dict[str, Any]:
    """只读取出快照的结构化结果，供底座调用方自行决定是否注入。"""
    module = import_module("fusion.macro.snapshot")
    return (module.load(str(snapshot_date)) if snapshot_date else module.load_latest()) or {}
