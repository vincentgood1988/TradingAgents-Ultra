"""回执日期口径统一（D4-FIX26）：早退与成功都写「这一轮对应的快照日」。

改前早退回执写 ``_today()``（今天），成功回执写响应体里的日期 —— 那是 ``resolve_trade_date``
算出来的「最近一个已收盘交易日」。收盘后两者凑巧同一天，盘中与节假日就分叉：同一次运行的两类
回执指向两个日子，运维按回执对账对不上。本轮把三条早退也换成 ``resolve_trade_date(trade_date)``，
并把同一个值显式传给 ``sync``，让「取数用的日子」与「回执写的日子」是同一个变量。

交易日判定仍用 ``_today()``：它问的是「今天开不开市」。快照日永远是交易日，拿它判这一天开不开市
恒为真，跳过分支就成了死代码 —— 这两个问题不是一回事。
"""

from __future__ import annotations

import importlib

from tradingagents.dataflows import trade_calendar

#: 钉死的时间线：不用真实时钟，盘中 / 收盘后 / 休息日三种场景各取一段。
TODAY = "2026-03-04"  # 周三
PREV = "2026-03-03"  # 前一交易日
REST_TODAY = "2026-03-07"  # 周六
REST_PREV = "2026-03-06"  # 周五


def _module():
    return importlib.import_module("fusion.activity.scheduler")


def _pin_calendar(monkeypatch, *, today=TODAY, phase="post_close", previous=PREV, trading=True):
    """把底座交易日历钉成一段可控时间线：今天 / 处在哪个时段 / 前一交易日 / 今天开不开市。"""
    monkeypatch.setattr(trade_calendar, "cn_today_str", lambda: today)
    monkeypatch.setattr(trade_calendar, "cn_market_phase", lambda now=None: phase)
    monkeypatch.setattr(trade_calendar, "previous_cn_trading_day", lambda value: previous)
    monkeypatch.setattr(trade_calendar, "is_cn_trading_day", lambda value: trading)


class _Service:
    """端点替身：记下取数用的日子，回一份成功形状的响应体。

    ``day`` 不传就照 ``sync`` 收到的日子回（与真服务同口径：真服务拿到哪天就落哪天）。
    """

    def __init__(self, day=None, error=None) -> None:
        self.calls = []
        self.day = day
        self.error = error

    def sync(self, trade_date=None):
        self.calls.append(trade_date)
        if self.error is not None:
            raise self.error
        return {
            "status": "ok",
            "stale": False,
            "partial": False,
            "trade_date": self.day if self.day is not None else trade_date,
            "limit_up": {"count": 42},
            "errors": [],
            "message": "",
            "sync": {"requested": True, "live": True, "fetched": 3, "errors": 0},
        }


# ------------------------------------------------- 16:30 定时（已收盘）：就是今天


def test_item_03_post_close_receipts_all_carry_today(monkeypatch):
    """收盘后那一轮：三条早退与成功路径都指向今天，与上一轮的口径不冲突。"""
    module = _module()
    _pin_calendar(monkeypatch, today=TODAY, phase="post_close", previous=PREV, trading=True)

    assert module.run_daily(live=False)["trade_date"] == TODAY
    failed = module.run_daily(live=True, service=_Service(error=RuntimeError("取数通道异常")))
    assert failed["status"] == module.STATUS_ERROR
    assert failed["trade_date"] == TODAY
    receipt = module.run_daily(live=True, service=_Service())
    assert receipt["status"] == module.STATUS_SUCCESS
    assert receipt["trade_date"] == TODAY


# ------------------------------------------------- 盘中：两类回执必须同一个日子（缺陷主证）


def test_item_03_intraday_receipts_agree_with_the_success_path(monkeypatch):
    """盘中那一轮：早退写今天、成功写前一交易日 —— 这就是本轮要消灭的分叉。"""
    module = _module()
    _pin_calendar(monkeypatch, today=TODAY, phase="in_session", previous=PREV, trading=True)
    service = _Service(day=PREV)

    disabled = module.run_daily(live=False, service=service)
    failed = module.run_daily(live=True, service=_Service(error=RuntimeError("取数通道异常")))
    success = module.run_daily(live=True, service=service)

    assert disabled["status"] == module.STATUS_DISABLED
    assert failed["status"] == module.STATUS_ERROR
    assert success["status"] == module.STATUS_SUCCESS
    assert [disabled["trade_date"], failed["trade_date"], success["trade_date"]] == [PREV, PREV, PREV]
    assert service.calls == [PREV], "开关关着那一轮不许取数；真取的那一轮拿的就是回执里那一天"


# ------------------------------------------------- 休息日：跳过那一轮也写快照日


def test_item_03_rest_day_skipped_receipt_carries_the_previous_trading_day(monkeypatch):
    """周六那一轮：回执写前一交易日，跳过说明仍是原文，取数入口一次不碰。"""
    module = _module()
    _pin_calendar(monkeypatch, today=REST_TODAY, phase="closed", previous=REST_PREV, trading=False)
    service = _Service()

    receipt = module.run_daily(live=True, service=service)

    assert receipt["status"] == module.STATUS_SKIPPED
    assert receipt["trade_date"] == REST_PREV
    assert receipt["trade_date"] != REST_TODAY
    assert receipt["message"] == module.CLOSED
    assert service.calls == []


# ------------------------------------------------- 钉住业务日：快照日就是它，不问今天


def test_item_03_pinned_day_never_asks_for_today(monkeypatch):
    """钉了业务日（补录 / 复现）：回执与取数都用那天，``_today()`` 一次都不许被调用。"""
    module = _module()
    pinned = "2026-11-07"

    def _never():
        raise AssertionError("钉了业务日就不该再算今天")

    monkeypatch.setattr(module, "_today", _never)

    assert module.run_daily(trade_date=pinned, live=False)["trade_date"] == pinned
    assert module.run_daily(trade_date=pinned, live=True, service=_Service(error=RuntimeError("x")))["trade_date"] == pinned
    service = _Service(day=pinned)
    receipt = module.run_daily(trade_date=pinned, live=True, service=service)
    assert receipt["status"] == module.STATUS_SUCCESS
    assert receipt["trade_date"] == pinned
    assert service.calls == [pinned]
    # ``skipped`` 早退钉了日期时不可能发生：跳过判据只对「没钉日期」生效（见 ``test_activity_task_runs_a_pinned_day_even_on_a_rest_day``）


# ------------------------------------------------- 一轮只解析一次，取数与回执同源


def test_item_03_resolves_the_snapshot_day_once_and_hands_it_to_sync(monkeypatch):
    """快照日一轮只算一次，并且显式传给 ``sync``：跨过收盘边界也不会各算各的。

    交易日闸门在这里钉成开市：本用例问的是「解析几次、传什么」，不是「今天开不开市」。
    不钉就跟着真时钟走，非交易日先被 ``skipped`` 早退挡掉，取数入口一次都不会被碰。
    """
    module = _module()
    monkeypatch.setattr(module, "is_trade_day", lambda value: True)
    asked = []

    def _resolve(value=None):
        asked.append(value)
        return PREV

    monkeypatch.setattr(module, "resolve_trade_date", _resolve)
    service = _Service(day=PREV)

    receipt = module.run_daily(live=True, service=service)

    assert asked == [None], "一轮只解析一次快照日"
    assert service.calls == [PREV], "取数用的就是回执里那一天，不再让它自己解析"
    assert receipt["trade_date"] == PREV
