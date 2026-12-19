"""资金活跃度任务体的两处降级缺口（D4-FIX25）。

缺陷 1：``_live_enabled()`` 与 ``_service()`` 在 ``try`` 之外，导入或配置期异常会抛穿
``run_daily`` 进底座调度循环，与「取数异常一律降级成回执」相反。
缺陷 2：三条早退回执（disabled / skipped / error）的 ``trade_date`` 恒为 ``None``，
失败那一轮看不出是哪天的。

两条都不许靠「再加点什么」收口：兜底只包住真正会抛的动作，回执只补本轮业务日。

D4-FIX26 起早退回执写的是「这一轮对应的快照日」而不是今天：盘中与节假日它指向前一交易日，
与成功回执同源。本文件里钉住日期的断言随之改成快照日口径，并把交易日历钉死，不读真实时钟
（否则这些用例只在收盘后成立，换到盘中就红）。
"""

from __future__ import annotations

import importlib

from tradingagents.dataflows import trade_calendar

#: 钉死的时间线：周三盘中那一轮 —— 今天与前一交易日是两个日子，口径分叉在这里才看得见。
TODAY = "2026-03-04"
SNAPSHOT_DAY = "2026-03-03"


def _pin_calendar(monkeypatch, *, today=TODAY, phase="in_session", previous=SNAPSHOT_DAY, trading=True):
    """把底座交易日历钉成一段可控时间线：今天 / 处在哪个时段 / 前一交易日 / 今天开不开市。"""
    monkeypatch.setattr(trade_calendar, "cn_today_str", lambda: today)
    monkeypatch.setattr(trade_calendar, "cn_market_phase", lambda now=None: phase)
    monkeypatch.setattr(trade_calendar, "previous_cn_trading_day", lambda value: previous)
    monkeypatch.setattr(trade_calendar, "is_cn_trading_day", lambda value: trading)


def _module():
    return importlib.import_module("fusion.activity.scheduler")


class _Service:
    """端点替身：回一份成功形状的响应体，业务日故意与钉住的那天不同。"""

    def __init__(self, body=None, error=None) -> None:
        self.calls = []
        self.error = error
        self.body = body if body is not None else {
            "status": "ok",
            "stale": False,
            "partial": False,
            "trade_date": "2026-11-05",
            "limit_up": {"count": 42},
            "errors": [],
            "message": "",
            "sync": {"requested": True, "live": True, "fetched": 3, "errors": 0},
        }

    def sync(self, trade_date=None):
        self.calls.append(trade_date)
        if self.error is not None:
            raise self.error
        return dict(self.body)


class _Switch:
    """实采开关替身：读不动就抛，模拟配置中心不可用。"""

    def __init__(self, error) -> None:
        self.error = error
        self.calls = 0

    def __call__(self) -> bool:
        self.calls += 1
        raise self.error


class _Counter:
    """``_today()`` 的调用计数器：同一轮里算两次就是回归。"""

    def __init__(self, value: str) -> None:
        self.value = value
        self.calls = 0

    def __call__(self) -> str:
        self.calls += 1
        return self.value


# ---------------------------------------------------------------- 缺陷 1：不许抛穿


def test_item_01_service_construction_failure_does_not_escape_the_task_body(monkeypatch):
    """``_service()`` 里的 API 导入失败：降级成回执，不抛给调度循环。"""
    module = _module()

    def _broken_service(engine=None, fetchers=None):
        raise ImportError("cannot import name 'ActivityService' from 'api.fusion.activity'")

    monkeypatch.setattr(module, "_service", _broken_service)
    receipt = module.run_daily(trade_date="2026-11-06", live=True)
    assert receipt["status"] == module.STATUS_ERROR
    assert "ImportError" in receipt["message"]
    assert "ActivityService" in receipt["message"]
    assert receipt["stored"] == 0
    assert receipt["trade_date"] == "2026-11-06"
    assert sorted(receipt) == sorted(module.RECEIPT), "降级回执也要给全模板里的每一项"


def test_item_01_live_switch_failure_does_not_escape_the_task_body(monkeypatch):
    """开关读取本身抛错（配置期异常）与取数失败同一后果：回执 + 不抛。"""
    module = _module()
    _pin_calendar(monkeypatch)
    switch = _Switch(RuntimeError("配置中心不可用"))
    monkeypatch.setattr(module, "_live_enabled", switch)
    receipt = module.run_daily()
    assert switch.calls == 1
    assert receipt["status"] == module.STATUS_ERROR
    assert "配置中心不可用" in receipt["message"]
    assert receipt["trade_date"] == SNAPSHOT_DAY, "没有钉日期时，回执要带这一轮的快照日"


def test_item_01_service_failure_is_still_reported_as_a_sync_error(monkeypatch):
    """兜底只包住构造与取数，真取数失败仍是 error 回执（既有口径不变）。"""
    module = _module()
    _pin_calendar(monkeypatch)
    receipt = module.run_daily(live=True, service=_Service(error=RuntimeError("取数通道异常")))
    assert receipt["status"] == module.STATUS_ERROR
    assert "取数通道异常" in receipt["message"]
    assert receipt["trade_date"] == SNAPSHOT_DAY


# ---------------------------------------------------------------- 缺陷 2：早退带业务日


def test_item_02_disabled_receipt_carries_the_business_day(monkeypatch):
    module = _module()
    _pin_calendar(monkeypatch)
    service = _Service()
    receipt = module.run_daily(live=False, service=service)
    assert receipt["status"] == module.STATUS_DISABLED
    assert receipt["trade_date"] is not None
    assert receipt["trade_date"] == SNAPSHOT_DAY, "盘中这一轮的快照日是前一交易日，不是今天"
    assert service.calls == [], "开关关着时不许调取数入口"


def test_item_02_skipped_receipt_carries_the_business_day(monkeypatch):
    module = _module()
    _pin_calendar(monkeypatch)
    monkeypatch.setattr(module, "_today", lambda: TODAY)
    asked = []
    monkeypatch.setattr(module, "is_trade_day", lambda value: asked.append(value) or False)
    service = _Service()
    receipt = module.run_daily(live=True, service=service)
    assert receipt["status"] == module.STATUS_SKIPPED
    assert receipt["trade_date"] is not None
    assert receipt["trade_date"] == SNAPSHOT_DAY
    assert asked == [TODAY], "开不开市问的是今天，回执写的是快照日：两个问题，两个值"
    assert service.calls == []


def test_item_02_error_receipt_carries_the_business_day(monkeypatch):
    module = _module()
    _pin_calendar(monkeypatch)
    receipt = module.run_daily(live=True, service=_Service(error=RuntimeError("取数通道异常")))
    assert receipt["status"] == module.STATUS_ERROR
    assert receipt["trade_date"] is not None
    assert receipt["trade_date"] == SNAPSHOT_DAY


def test_item_02_pinned_day_wins_over_today_on_the_early_exits(monkeypatch):
    """钉了业务日（补录 / 复现）时，早退也不许回今天。"""
    module = _module()
    pinned = "2026-11-07"

    def _never() -> str:
        raise AssertionError("钉了业务日就不该再算今天")

    monkeypatch.setattr(module, "_today", _never)
    assert module.run_daily(trade_date=pinned, live=False)["trade_date"] == pinned
    assert module.run_daily(trade_date=pinned, live=True, service=_Service(error=RuntimeError("x")))["trade_date"] == pinned


def test_item_02_today_is_computed_once_per_run(monkeypatch):
    """``_today()`` 只回答「今天开不开市」，一轮最多算一次；不需要它的分支一次都不算。"""
    module = _module()
    counter = _Counter(TODAY)
    monkeypatch.setattr(module, "_today", counter)
    monkeypatch.setattr(module, "is_trade_day", lambda value: False)
    module.run_daily(live=True, service=_Service())
    assert counter.calls == 1, "跳过这一轮只算一次今天"

    counter.calls = 0
    module.run_daily(live=False, service=_Service())
    assert counter.calls == 0, "开关关着这一轮不判交易日，也就没理由算今天"

    counter.calls = 0
    monkeypatch.setattr(module, "is_trade_day", lambda value: True)
    module.run_daily(live=True, service=_Service(error=RuntimeError("取数通道异常")))
    assert counter.calls == 1, "异常这一轮只算一次今天"


def test_item_02_success_receipt_keeps_the_day_from_the_body():
    """反向断言：成功路径的业务日仍取自响应体，不许被本轮业务日覆盖。"""
    module = _module()
    receipt = module.run_daily(trade_date="2026-11-06", live=True, service=_Service())
    assert receipt["status"] == module.STATUS_SUCCESS
    assert receipt["trade_date"] == "2026-11-05", "成功回执的日期是这份数据的日期，不是本轮派发日"
