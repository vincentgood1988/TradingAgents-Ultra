"""调度归并：任务类型登记进底座注册表、任务体不自建循环、失败只降级。"""

from __future__ import annotations

from pathlib import Path

import pytest

import scheduler as base_scheduler
from fusion.sector import heat, scheduler as sector_scheduler
from fusion.sector.rotation import SectorService

SECTOR_DIR = Path(__file__).resolve().parents[2] / "fusion" / "sector"


class _StubService:
    def __init__(self, result=None) -> None:
        self.result = result or {"status": "success", "trade_date": "2026-03-03", "summary": {"up": 12, "down": 6, "average_heat": 50.6}}
        self.calls = 0

    def refresh(self, trade_date=None, persist=True):
        self.calls += 1
        return dict(self.result)


class _Router:
    def __init__(self, enabled=None, fail=False) -> None:
        self.enabled_channels = list(enabled or [])
        self.sent = []
        self._fail = fail

    def send(self, title, content, channels=None):
        if self._fail:
            raise RuntimeError("通道异常")
        self.sent.append((title, content))
        return {channel: True for channel in (channels or self.enabled_channels)}


def test_task_type_registered_in_base_scheduler():
    sector_scheduler.register()
    assert sector_scheduler.TASK_TYPE == "fusion_sector_daily"
    assert "fusion_sector_daily" in base_scheduler.registered_task_types()
    assert base_scheduler.get_task_handler("fusion_sector_daily") is sector_scheduler.run_daily


def test_base_scheduler_dispatch_runs_sector_task():
    service = _StubService()
    result = base_scheduler.run_task(
        sector_scheduler.TASK_TYPE, trade_date="2026-03-03", service=service, notify=False
    )
    assert result["status"] == "success"
    assert result["notify"] == {}
    assert service.calls == 1


def test_unknown_task_type_is_ignored():
    assert base_scheduler.run_task("fusion_unknown_task") is None


def test_run_daily_never_notifies_even_with_an_enabled_channel():
    """板块只落站内：通道开着也不发信（裁定第 6 行：仅监控私发）。

    甲口径「三类都私发」已按裁定改成「仅监控私发」——板块是系统级触发、没有 ``user_id``，
    没有「发给谁」的答案。这条用例因此由「开着就发」改为「开着也不发」。
    """
    router = _Router(enabled=["email"])
    result = sector_scheduler.run_daily(service=_StubService(), router=router, notify=True)
    assert result["notify"] == {}
    assert router.sent == []


def test_run_daily_silent_when_no_channel_enabled():
    router = _Router(enabled=[])
    result = sector_scheduler.run_daily(service=_StubService(), router=router, notify=True)
    assert result["notify"] == {}
    assert router.sent == []


def test_run_daily_notification_failure_keeps_result():
    """路由抛异常也不影响任务结果；该路径根本不再发信，故连调用都不该发生。"""
    router = _Router(enabled=["email"], fail=True)
    result = sector_scheduler.run_daily(service=_StubService(), router=router, notify=True)
    assert result["status"] == "success"
    assert result["notify"] == {}
    assert router.sent == []


def test_run_daily_skips_notification_on_disabled_task():
    router = _Router(enabled=["email"])
    result = sector_scheduler.run_daily(
        service=_StubService({"status": heat.STATUS_DISABLED, "trade_date": "2026-03-03"}), router=router
    )
    assert result["status"] == heat.STATUS_DISABLED
    assert result["notify"] == {}
    assert router.sent == []


def test_sector_module_builds_no_scheduler_of_its_own():
    banned = ("APScheduler", "BackgroundScheduler", "while True", "schedule.every", "threading.Timer")
    for path in sorted(SECTOR_DIR.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        for token in banned:
            assert token not in source, f"{path.name} 出现自建调度痕迹：{token}"


def test_sector_module_does_not_touch_base_scheduling_tables():
    forbidden = ("scheduled_analyses", "ScheduledAnalysisDB", "scheduler.main")
    for path in sorted(SECTOR_DIR.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in source, f"{path.name} 不得改写底座调度表/核心：{token}"


def test_registration_is_idempotent():
    sector_scheduler.register()
    sector_scheduler.register()
    assert base_scheduler.registered_task_types().count("fusion_sector_daily") == 1


def test_registry_rejects_conflicting_handler():
    with pytest.raises(ValueError):
        base_scheduler.register_task_handler(sector_scheduler.TASK_TYPE, lambda **_: None)


def test_refresh_without_switch_returns_disabled(sector_engine):
    # 实采开关默认开启，这里显式关掉，验「关闭时只回占位、不发起取数」这一条口径。
    from fusion.config import registry, reload_config

    registry.save_overrides({"FUSION_SECTOR_LIVE": "false"})
    reload_config()
    try:
        result = SectorService(engine=sector_engine).refresh("2026-03-03")
    finally:
        registry.clear_overrides()
        reload_config()
    assert result["status"] == heat.STATUS_DISABLED
    assert result["count"] == 0
