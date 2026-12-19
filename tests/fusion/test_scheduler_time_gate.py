"""T-06：底座调度时段闸门按文档语义判定，09:15–15:00（含两端）跳过，其余放行。"""

from __future__ import annotations

import inspect
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from scheduler import main as scheduler_main

SHANGHAI = ZoneInfo("Asia/Shanghai")


def at(hhmm: str) -> datetime:
    hour, minute = (int(part) for part in hhmm.split(":"))
    return datetime(2026, 11, 26, hour, minute, tzinfo=SHANGHAI)


@pytest.mark.parametrize(
    "hhmm, skipped, reason",
    [
        ("08:00", False, "开盘前，放行"),
        ("09:00", False, "早于 09:15，放行"),
        ("09:14", False, "闸门前一分钟，放行"),
        ("09:15", True, "闸门起点（含），跳过"),
        ("15:00", True, "闸门终点（含），跳过"),
        ("15:01", False, "闸门后一分钟，放行"),
        ("15:30", False, "收盘后，放行"),
        ("20:00", False, "夜间，放行"),
    ],
)
def test_trading_gate_points(hhmm, skipped, reason):
    assert scheduler_main.in_trading_gate(at(hhmm)) is skipped, f"{hhmm}：{reason}"


def test_fusion_dispatch_stays_before_the_trading_gate():
    """融合层派发在闸门之前：把闸门挪到它前面会连带停掉融合任务，本卡不许。"""
    source = inspect.getsource(scheduler_main._scheduler_loop)
    assert source.index("dispatch_due_tasks") < source.index("in_trading_gate")
