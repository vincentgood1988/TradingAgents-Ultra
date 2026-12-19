"""批量分析（W6）：在底座作业链路之上做并发编排。"""

from __future__ import annotations

from .runner import (
    BatchAnalysisRunner,
    BatchOutcome,
    BatchSummary,
    BatchTarget,
    extract_report_id,
    resolve_max_concurrent,
)

__all__ = [
    "BatchAnalysisRunner",
    "BatchOutcome",
    "BatchSummary",
    "BatchTarget",
    "extract_report_id",
    "resolve_max_concurrent",
]
