"""融合任务派发：实采开关入库、派发表口径、状态持久化与异常隔离。

全部用例注入内存/临时库引擎与替身 runner，不发任何网络请求。
"""

from __future__ import annotations

import importlib
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import scheduler as base_scheduler
from fusion.config import get_config, registry
from scheduler import fusion_dispatch
from tradingagents.dataflows.trade_calendar import is_cn_trading_day

TZ = ZoneInfo("Asia/Shanghai")

#: 三个实采开关（后台可见可改，默认开启）。
LIVE_SWITCHES = ("FUSION_NEWS_LIVE", "FUSION_SECTOR_LIVE", "FUSION_MARKET_LIVE")

#: 2026-03-06 为交易日（周五），2026-03-07 为非交易日（周六）。
TRADING_DAY = "2026-03-06"
REST_DAY = "2026-03-07"


class _Stage:
    """替身 runner：记录收到的任务类型，可指定返回值与必然抛错的任务。"""

    def __init__(self) -> None:
        self.calls = []
        self.answers = {}
        self.failures = set()

    def __call__(self, task_type):
        self.calls.append(task_type)
        if task_type in self.failures:
            raise RuntimeError(f"{task_type} 任务体异常")
        if task_type in self.answers:
            return self.answers[task_type]
        return {"status": "success", "task_type": task_type, "count": 1}


@pytest.fixture
def engine(mysql_scratch):
    return mysql_scratch("fusion-task-state")


@pytest.fixture
def stage():
    return _Stage()


def _at(day: str, hour: int, minute: int = 0) -> datetime:
    year, month, date = (int(part) for part in day.split("-"))
    return datetime(year, month, date, hour, minute, tzinfo=TZ)


def _dispatch(now, stage, engine):
    return fusion_dispatch.dispatch_due_tasks(now, runner=stage, engine=engine)


def _types(results):
    return [item["task_type"] for item in results]


def _statuses(results):
    return {item["task_type"]: item["status"] for item in results}


# ---------------------------------------------------------------------------
# 一、三个实采开关入库：类型、默认值、后台可见
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", LIVE_SWITCHES)
def test_live_switch_registered_as_boolean_default_on(key):
    assert key in registry.CONFIG_ITEMS
    spec = registry.CONFIG_ITEMS[key]
    assert spec["type"] == "boolean"
    assert spec["default"] is True
    assert spec["group"] == "switches"
    assert registry.group_of(key) == "switches"


@pytest.mark.parametrize("key", LIVE_SWITCHES)
def test_live_switch_visible_on_operator_console(key):
    spec = registry.CONFIG_ITEMS[key]
    assert spec["frontend_visible"] is True
    assert registry.GROUPS[-1]["key"] == "switches"
    assert key in registry.keys_of("switches")


@pytest.mark.parametrize("key", LIVE_SWITCHES)
def test_live_switch_default_on_at_runtime(key):
    assert get_config(reload=True).get_bool(key) is True


def test_module_switches_stay_backend_only():
    # 实采开关与 ``FUSION_ENABLE_*`` 是两回事：模块开关仍是后台专属（不下发用户端）。
    for key in registry.keys_of("switches"):
        if key.startswith("FUSION_ENABLE_") or key == "FUSION_AUTO_EXECUTE":
            assert registry.CONFIG_ITEMS[key]["frontend_visible"] is False


# ---------------------------------------------------------------------------
# 二、派发表口径：新闻全天跑，交易时段任务受时段约束
# ---------------------------------------------------------------------------

def test_news_poll_runs_every_thirty_minutes_all_day():
    interval, window = fusion_dispatch.DISPATCH_TABLE["fusion_news_poll"]
    assert interval == 1800
    assert window is None


def test_every_other_task_keeps_its_interval_and_single_window():
    # N5/N6 只动盯盘一项：其余各项的间隔与时段（单段）保持原值。
    expected = {
        "fusion_news_poll": (1800, None),
        "fusion_sector_daily": (86400, (((15, 30), (23, 59)),)),
        "fusion_picker_daily": (86400, (((15, 30), (23, 59)),)),
        "picker_snapshot_sync": (86400, (((15, 30), (23, 59)),)),
        "fusion_picker_pool_cleanup": (86400, (((3, 0), (3, 59)),)),
        "fusion_longhubang_daily": (86400, (((17, 0), (23, 59)),)),
        "fusion_activity_daily": (86400, (((16, 30), (23, 59)),)),
        "fusion_market_daily_backfill": (None, fusion_dispatch.WINDOW_FROM_CONFIG),
        "fusion_macro_poll": (1800, None),
        "fusion_review_daily": (86400, (((15, 30), (23, 59)),)),
        "fusion_portfolio_daily": (86400, (((15, 30), (23, 59)),)),
    }
    actual = {
        task_type: entry
        for task_type, entry in fusion_dispatch.DISPATCH_TABLE.items()
        if task_type != "fusion_monitor_tick"
    }
    assert actual == expected


def test_monitor_tick_interval_is_resolved_from_config():
    """N5：间隔不写死；派发前读 FUSION_MONITOR_INTERVAL_SEC（配置页落库即生效）。"""
    from fusion.config import registry, reload_config
    from fusion.monitor import tick as monitor_tick

    monitor_tick.register()  # 导入即登记取数函数，与真实导入链上的行为一致
    raw_interval = fusion_dispatch.DISPATCH_TABLE["fusion_monitor_tick"][0]
    assert raw_interval is None
    try:
        registry.clear_overrides()
        reload_config()
        assert fusion_dispatch.resolve_interval("fusion_monitor_tick", raw_interval) == 60
        for configured in ("120", "300"):
            registry.save_overrides({"FUSION_MONITOR_INTERVAL_SEC": configured})
            reload_config()
            assert (
                fusion_dispatch.resolve_interval("fusion_monitor_tick", raw_interval)
                == int(configured)
            )
    finally:
        registry.clear_overrides()
        reload_config()


def test_dispatch_cadence_follows_the_configured_interval(stage, engine):
    """间隔读配置的效果：120 秒时，隔 60 秒不派发，隔 120 秒才派发。"""
    from fusion.config import registry, reload_config
    from fusion.monitor import tick as monitor_tick

    monitor_tick.register()
    registry.save_overrides({"FUSION_MONITOR_INTERVAL_SEC": "120"})
    reload_config()
    start = _at(TRADING_DAY, 10)
    try:
        assert "fusion_monitor_tick" in _types(_dispatch(start, stage, engine))
        stage.calls.clear()
        assert "fusion_monitor_tick" not in _types(
            _dispatch(start + timedelta(seconds=60), stage, engine)
        )
        stage.calls.clear()
        assert "fusion_monitor_tick" in _types(
            _dispatch(start + timedelta(seconds=120), stage, engine)
        )
    finally:
        registry.clear_overrides()
        reload_config()


def test_monitor_tick_window_excludes_the_lunch_break():
    """N6/N7：派发窗口分两段（上午从 09:15 起），12:00 不在窗口内。"""
    from fusion.monitor import tick as monitor_tick

    monitor_tick.register()
    interval, raw_windows = fusion_dispatch.DISPATCH_TABLE["fusion_monitor_tick"]
    assert interval is None
    assert raw_windows is fusion_dispatch.WINDOW_FROM_CONFIG
    windows = fusion_dispatch.resolve_windows("fusion_monitor_tick", raw_windows)
    assert windows == (((9, 15), (11, 30)), ((13, 0), (15, 0)))
    assert fusion_dispatch.in_window(_at(TRADING_DAY, 12, 0), windows) is False
    assert fusion_dispatch.in_window(_at(TRADING_DAY, 9, 14), windows) is False
    for hour, minute in ((9, 15), (9, 30), (11, 30), (13, 0), (15, 0)):
        assert fusion_dispatch.in_window(_at(TRADING_DAY, hour, minute), windows) is True


def test_monitor_tick_is_due_during_the_call_auction(stage, engine):
    """N7：09:20 落在集合竞价里，派发器判为可派发；09:10 仍不在时段内。"""
    from fusion.monitor import tick as monitor_tick

    monitor_tick.register()
    assert "fusion_monitor_tick" in _types(_dispatch(_at(TRADING_DAY, 9, 20), stage, engine))
    stage.calls.clear()
    assert "fusion_monitor_tick" not in _types(_dispatch(_at(TRADING_DAY, 9, 10), stage, engine))


def test_monitor_tick_is_not_due_during_the_lunch_break(stage, engine):
    for hour, minute in ((11, 45), (12, 0), (12, 59)):
        assert "fusion_monitor_tick" not in _types(
            _dispatch(_at(TRADING_DAY, hour, minute), stage, engine)
        ), (hour, minute)
        stage.calls.clear()
    assert "fusion_monitor_tick" in _types(_dispatch(_at(TRADING_DAY, 13, 0), stage, engine))


def test_monitor_tick_window_keeps_the_closed_close(stage, engine):
    """14:59 与 15:00（闭区间）可派发，15:01 收盘后不派发。"""
    from fusion.monitor import tick as monitor_tick

    monitor_tick.register()
    assert "fusion_monitor_tick" in _types(_dispatch(_at(TRADING_DAY, 14, 59), stage, engine))
    stage.calls.clear()
    assert "fusion_monitor_tick" in _types(_dispatch(_at(TRADING_DAY, 15, 0), stage, engine))
    stage.calls.clear()
    assert "fusion_monitor_tick" not in _types(_dispatch(_at(TRADING_DAY, 15, 1), stage, engine))


def test_monitor_window_has_a_single_source(stage, engine):
    """只改配置一处，业务侧判定与派发窗口同时跟着走。"""
    from fusion.config import registry, reload_config
    from fusion.monitor import tick as monitor_tick

    monitor_tick.register()
    registry.clear_overrides()
    reload_config()
    try:
        assert fusion_dispatch.is_due("fusion_monitor_tick", _at(TRADING_DAY, 9, 20)) is True
        registry.save_overrides({"FUSION_MONITOR_SESSION": "1015-1045"})
        reload_config()
        assert (
            monitor_tick.session_state(
                _at(TRADING_DAY, 10, 30), monitor_tick.configured_sessions()
            )["in_session"]
            is True
        )
        assert fusion_dispatch.is_due("fusion_monitor_tick", _at(TRADING_DAY, 10, 30)) is True
        assert "fusion_monitor_tick" in _types(_dispatch(_at(TRADING_DAY, 10, 30), stage, engine))
        # 同一个入参、只改了配置：09:20 从「在窗口内」变成「不在窗口内」。
        assert fusion_dispatch.is_due("fusion_monitor_tick", _at(TRADING_DAY, 9, 20)) is False
    finally:
        registry.clear_overrides()
        reload_config()
    assert fusion_dispatch.is_due("fusion_monitor_tick", _at(TRADING_DAY, 9, 20)) is True


def test_window_placeholder_without_resolver_passes_all_day():
    """时段取数函数未登记时按全天放行：任务体自己会判时段，不静默停掉盯盘。"""
    saved = fusion_dispatch.WINDOW_RESOLVERS.pop("fusion_monitor_tick", None)
    try:
        assert (
            fusion_dispatch.resolve_windows(
                "fusion_monitor_tick", fusion_dispatch.WINDOW_FROM_CONFIG
            )
            is None
        )
    finally:
        if saved is not None:
            fusion_dispatch.WINDOW_RESOLVERS["fusion_monitor_tick"] = saved
    # 非占位的行原样返回，不受取数函数影响。
    assert fusion_dispatch.resolve_windows("fusion_news_poll", None) is None
    assert (
        fusion_dispatch.resolve_windows("fusion_sector_daily", (((15, 30), (23, 59)),))
        == (((15, 30), (23, 59)),)
    )


def test_multi_window_hits_any_segment():
    windows = (((9, 30), (11, 30)), ((13, 0), (15, 0)))
    assert fusion_dispatch.in_window(_at(TRADING_DAY, 10, 0), windows) is True
    assert fusion_dispatch.in_window(_at(TRADING_DAY, 14, 0), windows) is True
    assert fusion_dispatch.in_window(_at(TRADING_DAY, 11, 45), windows) is False
    assert fusion_dispatch.in_window(_at(TRADING_DAY, 20, 0), windows) is False


def test_news_poll_is_due_on_a_non_trading_day_morning(stage, engine):
    now = _at(REST_DAY, 10)
    assert is_cn_trading_day(REST_DAY) is False
    results = _dispatch(now, stage, engine)
    assert "fusion_news_poll" in _types(results)
    assert "fusion_news_poll" in stage.calls
    assert _statuses(results)["fusion_news_poll"] == fusion_dispatch.STATUS_SUCCESS


def test_dispatch_table_covers_every_registered_task_type():
    importlib.import_module("api.fusion.router")
    assert set(fusion_dispatch.DISPATCH_TABLE) == set(base_scheduler.registered_task_types())


def test_monitor_tick_follows_the_session_window(stage, engine):
    assert "fusion_monitor_tick" in _types(_dispatch(_at(TRADING_DAY, 10), stage, engine))
    stage.calls.clear()
    assert "fusion_monitor_tick" not in _types(_dispatch(_at(TRADING_DAY, 20), stage, engine))


def test_daily_task_window_blocks_the_early_afternoon(stage, engine):
    assert "fusion_sector_daily" not in _types(_dispatch(_at(TRADING_DAY, 14), stage, engine))
    assert "fusion_sector_daily" in _types(_dispatch(_at(TRADING_DAY, 16), stage, engine))


def test_longhubang_window_opens_at_seventeen(stage, engine):
    assert "fusion_longhubang_daily" not in _types(_dispatch(_at(TRADING_DAY, 16), stage, engine))
    assert "fusion_longhubang_daily" in _types(_dispatch(_at(TRADING_DAY, 17), stage, engine))


def test_activity_window_opens_at_half_past_four(stage, engine):
    """资金活跃度 16:30 起跑（收盘后半小时）：16:00 不在窗口内，16:30 才派发。"""
    assert "fusion_activity_daily" not in _types(_dispatch(_at(TRADING_DAY, 16), stage, engine))
    assert "fusion_activity_daily" in _types(_dispatch(_at(TRADING_DAY, 16, 30), stage, engine))


# ---------------------------------------------------------------------------
# 三、状态持久化：间隔未到不重跑，重启后每日任务不重跑
# ---------------------------------------------------------------------------

def test_completed_task_is_not_rerun_before_its_interval(stage, engine):
    start = _at(TRADING_DAY, 10)
    assert "fusion_news_poll" in _types(_dispatch(start, stage, engine))
    stage.calls.clear()
    assert "fusion_news_poll" not in _types(
        _dispatch(start + timedelta(minutes=5), stage, engine)
    )
    stage.calls.clear()
    assert "fusion_news_poll" in _types(_dispatch(start + timedelta(minutes=30), stage, engine))


def test_daily_task_is_not_repeated_after_a_restart(engine):
    stamp = _at(TRADING_DAY, 16)
    fusion_dispatch.record_task_state(
        "fusion_sector_daily", stamp, fusion_dispatch.STATUS_SUCCESS, "count=3", engine=engine
    )
    stage = _Stage()
    results = _dispatch(_at(TRADING_DAY, 20), stage, engine)
    assert "fusion_sector_daily" not in _types(results)
    assert "fusion_sector_daily" not in stage.calls
    row = fusion_dispatch.task_states(engine)["fusion_sector_daily"]
    assert row["last_run_at"] == stamp.isoformat()
    assert row["last_status"] == fusion_dispatch.STATUS_SUCCESS


def test_daily_task_runs_again_on_the_next_day(stage, engine):
    stamp = _at(TRADING_DAY, 16)
    fusion_dispatch.record_task_state(
        "fusion_sector_daily", stamp, fusion_dispatch.STATUS_SUCCESS, "", engine=engine
    )
    assert "fusion_sector_daily" in _types(
        _dispatch(datetime.fromisoformat(stamp.isoformat()) + timedelta(days=1), stage, engine)
    )


def test_state_row_records_run_time_and_status(stage, engine):
    now = _at(TRADING_DAY, 10)
    _dispatch(now, stage, engine)
    row = fusion_dispatch.task_states(engine)["fusion_news_poll"]
    assert row["last_run_at"] == now.isoformat()
    assert row["last_status"] == fusion_dispatch.STATUS_SUCCESS
    assert row["last_message"] == "status=success,count=1"
    assert row["updated_at"] == now.isoformat()


def test_naive_timestamp_in_state_is_read_in_now_timezone(engine):
    fusion_dispatch.record_task_state(
        "fusion_sector_daily", datetime(2026, 3, 6, 16, 0), fusion_dispatch.STATUS_SUCCESS, "",
        engine=engine,
    )
    stage = _Stage()
    assert "fusion_sector_daily" not in _types(_dispatch(_at(TRADING_DAY, 20), stage, engine))


# ---------------------------------------------------------------------------
# 四、异常隔离与未登记跳过
# ---------------------------------------------------------------------------

def test_single_task_failure_does_not_block_other_tasks(stage, engine):
    stage.failures = {"fusion_monitor_tick"}
    results = _dispatch(_at(TRADING_DAY, 10), stage, engine)
    statuses = _statuses(results)
    assert statuses["fusion_monitor_tick"] == fusion_dispatch.STATUS_ERROR
    assert statuses["fusion_news_poll"] == fusion_dispatch.STATUS_SUCCESS
    assert statuses["fusion_macro_poll"] == fusion_dispatch.STATUS_SUCCESS
    states = fusion_dispatch.task_states(engine)
    assert states["fusion_monitor_tick"]["last_status"] == fusion_dispatch.STATUS_ERROR
    assert "任务体异常" in states["fusion_monitor_tick"]["last_message"]
    assert states["fusion_news_poll"]["last_status"] == fusion_dispatch.STATUS_SUCCESS


def test_unregistered_task_type_is_skipped_without_error(stage, engine):
    stage.answers = {task_type: None for task_type in fusion_dispatch.DISPATCH_TABLE}
    results = _dispatch(_at(TRADING_DAY, 10), stage, engine)
    assert results
    assert set(_statuses(results).values()) == {fusion_dispatch.STATUS_UNREGISTERED}
    assert all(
        row["last_status"] == fusion_dispatch.STATUS_UNREGISTERED
        for row in fusion_dispatch.task_states(engine).values()
    )


def test_dispatcher_returns_one_entry_per_due_task(stage, engine):
    results = _dispatch(_at(TRADING_DAY, 10), stage, engine)
    assert [item["task_type"] for item in results] == stage.calls
    assert all(set(item) >= {"task_type", "status", "message", "run_at"} for item in results)


# ---------------------------------------------------------------------------
# 五、摘要口径：降级原因必须上屏，成功不多话
# ---------------------------------------------------------------------------

def test_summary_keeps_degraded_reason():
    """降级不是静默：``message`` 必须跟着 ``status=degraded`` 一起进摘要。"""
    summary = fusion_dispatch._summary(
        {"status": "degraded", "count": 0, "message": "抓取异常：TimeoutError"}
    )
    assert summary.startswith("status=degraded,count=0")
    assert "抓取异常：TimeoutError" in summary


def test_summary_keeps_error_reason():
    summary = fusion_dispatch._summary(
        {"status": "error", "count": 0, "message": "上游 502"}
    )
    assert "上游 502" in summary


def test_summary_drops_success_message():
    """成功不啰嗦：``message`` 不进摘要，行为与改动前一致。"""
    assert fusion_dispatch._summary(
        {"status": "success", "count": 1, "message": "抓取完成"}
    ) == "status=success,count=1"


def test_summary_length_capped_for_degraded():
    summary = fusion_dispatch._summary(
        {"status": "degraded", "count": 0, "message": "原" * 400}
    )
    assert len(summary) <= 500


def test_dispatch_records_degraded_reason_in_state(stage, engine):
    """派发层：降级任务的 ``last_message`` 带原因，运营端看得到为什么降级。"""
    stage.answers = {
        "fusion_longhubang_daily": {
            "status": "degraded",
            "count": 0,
            "message": "数据源链 tushare 全部失败",
        }
    }
    _dispatch(_at(TRADING_DAY, 20), stage, engine)
    row = fusion_dispatch.task_states(engine)["fusion_longhubang_daily"]
    assert "status=degraded" in row["last_message"]
    assert "数据源链 tushare 全部失败" in row["last_message"]


@pytest.mark.parametrize(
    "answer,expected",
    [
        ({"status": "success", "count": 1}, fusion_dispatch.STATUS_SUCCESS),
        ({"status": "degraded", "count": 0, "message": "数据源链 tushare 全部失败"}, fusion_dispatch.STATUS_DEGRADED),
        ({"status": "error", "message": "上游 502"}, fusion_dispatch.STATUS_ERROR),
    ],
)
def test_state_keeps_the_reported_status(stage, engine, answer, expected):
    """状态列如实落库：``degraded`` 原样保留，``success`` / ``error`` 口径不变。"""
    stage.answers = {"fusion_longhubang_daily": answer}
    results = _dispatch(_at(TRADING_DAY, 20), stage, engine)
    assert _statuses(results)["fusion_longhubang_daily"] == expected
    assert fusion_dispatch.task_states(engine)["fusion_longhubang_daily"]["last_status"] == expected


def test_dispatch_does_not_fold_degraded_into_success(stage, engine):
    """回归：派发层不许把降级说成成功，原因仍留在 ``last_message`` 里。"""
    stage.answers = {
        "fusion_macro_poll": {
            "status": "degraded",
            "count": 0,
            "message": "宏观直连失败：TimeoutError",
        }
    }
    _dispatch(_at(TRADING_DAY, 10), stage, engine)
    row = fusion_dispatch.task_states(engine)["fusion_macro_poll"]
    assert row["last_status"] == "degraded"
    assert row["last_status"] != fusion_dispatch.STATUS_SUCCESS
    assert "宏观直连失败：TimeoutError" in row["last_message"]


#: 状态写入语句：底座调度侧不导入 fusion，所以这一处的口径要自己守住。
#: 三条断言对齐 ``fusion/db.py::upsert_sql`` 的约定：MySQL 只覆盖冲突列、列名一律加反引号，
#: 不出现行级 upsert 的 ``ON CONFLICT`` 写法。
def test_upsert_statement_quotes_every_column():
    statement = fusion_dispatch._upsert_statement()
    assert statement.startswith("INSERT INTO fusion_task_state (")
    for column in ("task_type", "last_run_at", "last_status", "last_message", "updated_at"):
        assert f"`{column}`" in statement


def test_upsert_statement_only_overwrites_the_non_key_columns():
    """冲突时只覆盖状态列，主键 ``task_type`` 不在覆盖清单里。"""
    statement = fusion_dispatch._upsert_statement()
    assert "ON DUPLICATE KEY UPDATE `last_run_at` = VALUES(`last_run_at`)" in statement
    assert "ON CONFLICT" not in statement


def test_state_write_replaces_the_row_on_duplicate_key(engine):
    """同一任务类型写两次只留一行：冲突时覆盖状态，而不是再插一行。"""
    from sqlalchemy import text

    fusion_dispatch.record_task_state(
        "fusion_probe", _at(TRADING_DAY, 10), "failed", "boom", engine=engine
    )
    fusion_dispatch.record_task_state(
        "fusion_probe", _at(TRADING_DAY, 11), "success", "", engine=engine
    )
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT task_type, last_status FROM fusion_task_state "
                "WHERE task_type = 'fusion_probe'"
            )
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][1] == "success"


def test_upsert_statement_carries_no_legacy_source_branch():
    """语句只有 MySQL 一种形态：不再有按方言分流的第二支。"""
    import inspect

    source = inspect.getsource(fusion_dispatch._upsert_statement)
    assert "ON DUPLICATE KEY UPDATE" in source
    assert "INSERT OR REPLACE" not in source
    assert "ON CONFLICT" not in source


def test_state_write_lists_every_column_of_the_table(engine):
    """语句必须把这张表的全部列都写进来，少一列就会在写入时被漏掉。"""
    from sqlalchemy import text

    with engine.begin() as conn:
        described = [
            row[0]
            for row in conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name = 'fusion_task_state' "
                    "ORDER BY ordinal_position"
                )
            )
        ]
    statement = fusion_dispatch._upsert_statement()
    for column in described:
        assert f"`{column}`" in statement
