"""候选池定时清理：自然日边界、真实计数、调度登记与留痕。

全部用例走临时库引擎并固定北京时间，不读真实当前时间、不发网络请求。
"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

from fusion.picker import POOL_CLEANUP_TASK_TYPE, repository, run_cleanup
from scheduler import fusion_dispatch

BJ = ZoneInfo("Asia/Shanghai")

#: 固定执行时刻：2026-03-06 03:00（北京时间），今天 / 昨天 / 前天 = 06 / 05 / 04 日。
RUN_AT = datetime(2026, 3, 6, 3, 0, tzinfo=BJ)

TODAY = (2026, 3, 6)
YESTERDAY = (2026, 3, 5)
BEFORE_YESTERDAY = (2026, 3, 4)


def _bj(day, hour=0, minute=0, second=0):
    year, month, date = day
    return datetime(year, month, date, hour, minute, second, tzinfo=BJ)


def _utc_iso(stamp):
    """落库形态：``created_at`` 存的是带时区的 UTC 时间串。"""
    return stamp.astimezone(timezone.utc).isoformat()


def _seed(engine, rows):
    """按 (symbol, 北京时间) 造行；name 兼作标签，方便断言留下的是哪些。"""
    repository.ensure_schema(engine)
    with engine.begin() as conn:
        for symbol, stamp in rows:
            conn.execute(
                text(
                    "INSERT INTO fusion_stock_pool (strategy_id, symbol, name, score, created_at) "
                    "VALUES ('main_force', :symbol, :name, 0.0, :created_at)"
                ),
                {"symbol": symbol, "name": symbol, "created_at": _utc_iso(stamp)},
            )


def _symbols(engine):
    with engine.begin() as conn:
        rows = conn.execute(text("SELECT symbol FROM fusion_stock_pool ORDER BY symbol")).fetchall()
    return [row[0] for row in rows]


@pytest.fixture
def fixed_now(monkeypatch):
    """把清理边界钉在 RUN_AT，不依赖真实当前时间。"""
    monkeypatch.setattr(repository, "_now_beijing", lambda: RUN_AT)
    return RUN_AT


def test_three_days_data_keeps_today_and_yesterday(isolated_pool_engine, fixed_now):
    _seed(
        isolated_pool_engine,
        [
            ("BFD1", _bj(BEFORE_YESTERDAY, 10, 30)),
            ("BFD2", _bj(BEFORE_YESTERDAY, 23, 59, 59)),
            ("BFD3", _bj(BEFORE_YESTERDAY, 0, 0, 1)),
            ("YES1", _bj(YESTERDAY, 9, 0)),
            ("YES2", _bj(YESTERDAY, 23, 59, 59)),
            ("TD1", _bj(TODAY, 1, 0)),
            ("TD2", _bj(TODAY, 2, 59)),
        ],
    )
    stats = repository.purge_old_pool(keep_days=1, engine=isolated_pool_engine)
    assert stats == {"deleted": 3, "kept": 4}
    assert _symbols(isolated_pool_engine) == ["TD1", "TD2", "YES1", "YES2"]


def test_counts_match_rows_before_and_after(isolated_pool_engine, fixed_now):
    _seed(
        isolated_pool_engine,
        [("OLD-%d" % index, _bj(BEFORE_YESTERDAY, 8, index)) for index in range(5)]
        + [("NEW-%d" % index, _bj(TODAY, 8, index)) for index in range(2)],
    )
    before = len(_symbols(isolated_pool_engine))
    stats = repository.purge_old_pool(keep_days=1, engine=isolated_pool_engine)
    after = len(_symbols(isolated_pool_engine))
    assert stats["deleted"] == 5
    assert stats["kept"] == after == 2
    assert stats["deleted"] + stats["kept"] == before


def test_empty_pool_returns_zero_without_raising(isolated_pool_engine, fixed_now):
    repository.ensure_schema(isolated_pool_engine)
    assert repository.purge_old_pool(keep_days=1, engine=isolated_pool_engine) == {
        "deleted": 0,
        "kept": 0,
    }


def test_boundary_follows_beijing_calendar_days(isolated_pool_engine, fixed_now):
    _seed(
        isolated_pool_engine,
        [
            ("EDGE_YES_START", _bj(YESTERDAY, 0, 0, 0)),
            ("EDGE_YES_END", _bj(YESTERDAY, 23, 59, 59)),
            ("EDGE_BFD_END", _bj(BEFORE_YESTERDAY, 23, 59, 59)),
        ],
    )
    stats = repository.purge_old_pool(keep_days=1, engine=isolated_pool_engine)
    assert stats == {"deleted": 1, "kept": 2}
    assert _symbols(isolated_pool_engine) == ["EDGE_YES_END", "EDGE_YES_START"]


def test_naive_created_at_is_read_as_utc(isolated_pool_engine, fixed_now):
    """不带时区的串按 UTC 解释：北京 18:00 的前天仍属前天，必须删。"""
    repository.ensure_schema(isolated_pool_engine)
    with isolated_pool_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO fusion_stock_pool (strategy_id, symbol, name, score, created_at) "
                "VALUES ('main_force', 'NAIVE_OLD', 'NAIVE_OLD', 0.0, '2026-03-04T10:00:00')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO fusion_stock_pool (strategy_id, symbol, name, score, created_at) "
                "VALUES ('main_force', 'NAIVE_NEW', 'NAIVE_NEW', 0.0, '2026-03-05T20:00:00')"
            )
        )
    stats = repository.purge_old_pool(keep_days=1, engine=isolated_pool_engine)
    assert stats == {"deleted": 1, "kept": 1}
    assert _symbols(isolated_pool_engine) == ["NAIVE_NEW"]


def test_unparsable_created_at_is_kept(isolated_pool_engine, fixed_now):
    """判不出日期的行一律保留：空值走真库整条链路，解析不出的串走同一个判定函数。

    ``created_at`` 在 MySQL 上是 ``TIMESTAMP``：严格模式下 ``'not-a-time'`` 连插入都过不去
    （1292），这条库里造不出「存了坏串」的行，故坏串那半条按判定函数核实，计数口径不变。
    """
    repository.ensure_schema(isolated_pool_engine)
    with isolated_pool_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO fusion_stock_pool (strategy_id, symbol, name, score, created_at) "
                "VALUES ('main_force', 'BAD', 'BAD', 0.0, NULL)"
            )
        )
    assert repository.purge_old_pool(keep_days=1, engine=isolated_pool_engine) == {
        "deleted": 0,
        "kept": 1,
    }
    assert repository._parse_created_at("not-a-time") is None
    assert repository._parse_created_at("") is None
    assert repository._is_before("not-a-time", repository._cleanup_cutoff(1)) is False


def test_dispatch_table_registers_cleanup_at_three_am():
    interval, windows = fusion_dispatch.DISPATCH_TABLE[POOL_CLEANUP_TASK_TYPE]
    assert interval == 86400
    # N6：允许时段改成「段列表」，本项仍是单段，值一个未变。
    assert windows == (((3, 0), (3, 59)),)
    assert fusion_dispatch.in_window(datetime(2026, 3, 6, 3, 0), windows) is True
    assert fusion_dispatch.in_window(datetime(2026, 3, 6, 3, 59), windows) is True
    assert fusion_dispatch.in_window(datetime(2026, 3, 6, 2, 59), windows) is False


def test_cleanup_task_is_registered_on_base_registry():
    import importlib

    import scheduler as base_scheduler

    importlib.import_module("api.fusion.router")
    assert base_scheduler.get_task_handler(POOL_CLEANUP_TASK_TYPE) is run_cleanup


def test_run_cleanup_reports_real_counts(isolated_pool_engine, fixed_now):
    _seed(
        isolated_pool_engine,
        [("OLD", _bj(BEFORE_YESTERDAY, 12)), ("NEW", _bj(YESTERDAY, 12))],
    )
    result = run_cleanup(engine=isolated_pool_engine)
    assert result["task_type"] == POOL_CLEANUP_TASK_TYPE
    assert result["status"] == "success"
    assert result["deleted"] == 1
    assert result["kept"] == 1
    assert result["message"] == "deleted=1 kept=1"


def test_dispatch_writes_deleted_and_kept_into_task_state(isolated_pool_engine, fixed_now):
    _seed(
        isolated_pool_engine,
        [("OLD", _bj(BEFORE_YESTERDAY, 12)), ("NEW", _bj(YESTERDAY, 12)), ("NEW2", _bj(TODAY, 1))],
    )

    def _runner(task_type):
        if task_type == POOL_CLEANUP_TASK_TYPE:
            return run_cleanup(engine=isolated_pool_engine)
        return {"status": "success"}

    fusion_dispatch.dispatch_due_tasks(RUN_AT, runner=_runner, engine=isolated_pool_engine)
    row = fusion_dispatch.task_states(isolated_pool_engine)[POOL_CLEANUP_TASK_TYPE]
    assert row["last_status"] == fusion_dispatch.STATUS_SUCCESS
    assert row["last_run_at"] == RUN_AT.isoformat()
    assert "deleted=1" in row["last_message"]
    assert "kept=2" in row["last_message"]


def test_real_registry_handler_cleans_pool_end_to_end(isolated_pool_engine, fixed_now):
    """走真实导入链与缺省 runner：派发表 → 底座注册表 → 任务体 → 留痕全打通。"""
    import importlib

    _seed(
        isolated_pool_engine,
        [
            ("OLD1", _bj(BEFORE_YESTERDAY, 10)),
            ("OLD2", _bj(BEFORE_YESTERDAY, 23, 59, 59)),
            ("YES1", _bj(YESTERDAY, 0, 0, 0)),
            ("YES2", _bj(YESTERDAY, 23, 59, 59)),
            ("TOD1", _bj(TODAY, 2, 30)),
        ],
    )
    importlib.import_module("api.fusion.router")
    # 其它任务先记一次「刚跑过」，本轮只留清理任务到期，避免真去取数
    for task_type in fusion_dispatch.DISPATCH_TABLE:
        if task_type != POOL_CLEANUP_TASK_TYPE:
            fusion_dispatch.record_task_state(
                task_type, fixed_now, "success", "已就位", engine=isolated_pool_engine
            )

    results = fusion_dispatch.dispatch_due_tasks(fixed_now, engine=isolated_pool_engine)

    assert [item["task_type"] for item in results] == [POOL_CLEANUP_TASK_TYPE]
    assert results[0]["status"] == fusion_dispatch.STATUS_SUCCESS
    assert _symbols(isolated_pool_engine) == ["TOD1", "YES1", "YES2"]
    row = fusion_dispatch.task_states(isolated_pool_engine)[POOL_CLEANUP_TASK_TYPE]
    assert row["last_message"] == "status=success,deleted=2,kept=3"


def test_failure_is_recorded_as_error_with_summary(isolated_pool_engine, monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("库锁住了")

    monkeypatch.setattr("fusion.picker.scheduler.purge_old_pool", _boom)
    result = run_cleanup(engine=isolated_pool_engine)
    assert result["status"] == "error"
    assert result["deleted"] == 0 and result["kept"] == 0
    assert "库锁住了" in result["message"]

    fusion_dispatch.dispatch_due_tasks(
        RUN_AT, runner=lambda task_type: result if task_type == POOL_CLEANUP_TASK_TYPE else None,
        engine=isolated_pool_engine,
    )
    row = fusion_dispatch.task_states(isolated_pool_engine)[POOL_CLEANUP_TASK_TYPE]
    assert row["last_status"] == fusion_dispatch.STATUS_ERROR
    assert "库锁住了" in row["last_message"]


def test_second_run_deletes_nothing(isolated_pool_engine, fixed_now):
    """重跑同一时刻：删空之后再来一次，只报 kept=0 之外的真实剩余，不报错。"""
    _seed(
        isolated_pool_engine,
        [("OLD", _bj(BEFORE_YESTERDAY, 12)), ("YES", _bj(YESTERDAY, 12))],
    )
    first = repository.purge_old_pool(keep_days=1, engine=isolated_pool_engine)
    second = repository.purge_old_pool(keep_days=1, engine=isolated_pool_engine)
    assert first == {"deleted": 1, "kept": 1}
    assert second == {"deleted": 0, "kept": 1}


def test_keep_days_widens_the_window(isolated_pool_engine, fixed_now):
    """keep_days=3 时保留今天与往前三天，四天前的行才走。"""
    _seed(
        isolated_pool_engine,
        [
            ("D3", _bj((2026, 3, 3), 0, 0, 0)),
            ("D2", _bj((2026, 3, 2), 23, 59, 59)),
            ("D1", _bj((2026, 3, 1), 9, 0)),
        ],
    )
    assert repository.purge_old_pool(keep_days=3, engine=isolated_pool_engine) == {
        "deleted": 2,
        "kept": 1,
    }
    assert _symbols(isolated_pool_engine) == ["D3"]


def test_rows_of_a_missed_day_are_purged_on_the_catch_up(isolated_pool_engine, monkeypatch):
    """漏跑一天不会把旧行永久留下：次日补跑时，漏掉那天的行已过期，一并清走。"""
    _seed(
        isolated_pool_engine,
        [
            ("MISSED_DAY", _bj((2026, 3, 5), 20, 0)),
            ("TWO_DAYS_OLD", _bj((2026, 3, 4), 20, 0)),
            ("CATCH_UP_DAY", _bj((2026, 3, 6), 20, 0)),
        ],
    )
    monkeypatch.setattr(repository, "_now_beijing", lambda: datetime(2026, 3, 7, 3, 0, tzinfo=BJ))
    stats = repository.purge_old_pool(keep_days=1, engine=isolated_pool_engine)
    assert stats == {"deleted": 2, "kept": 1}
    assert _symbols(isolated_pool_engine) == ["CATCH_UP_DAY"]


# ---------------------------------------------------------------- 无时区时间串按北京时间解释


def test_naive_created_at_is_read_as_beijing_time(isolated_pool_engine, fixed_now):
    """无时区时间串按北京时间解释：8 天前（边界 7 天）判过期，6 天前判不过期。

    ``created_at`` 是 ``TIMESTAMP``：存 UTC、读出来按会话时区（CST）换算，
    驱动拿到的无时区值本来就是东八区墙上时间。按 UTC 解释会把每一行记晚 8 小时，
    连带的后果是过期行多留 8 小时；这里一次钉住「8 天前该删」与「6 天前该留」两头。
    """
    _seed(
        isolated_pool_engine,
        [
            ("EIGHT_DAYS_AGO", _bj((2026, 2, 26), 12, 0)),
            ("SIX_DAYS_AGO", _bj((2026, 2, 28), 12, 0)),
        ],
    )
    stats = repository.purge_old_pool(keep_days=7, engine=isolated_pool_engine)
    assert stats == {"deleted": 1, "kept": 1}
    assert _symbols(isolated_pool_engine) == ["SIX_DAYS_AGO"]


def test_rows_within_eight_hours_before_the_boundary_are_purged(isolated_pool_engine, fixed_now):
    """判别用例：边界前 4 小时的行必须删掉，按 UTC 解释时它会被多留 8 小时。

    无时区值按 UTC 解释 = 把这一行的时刻记晚 8 小时，于是落在边界前 8 小时窗口里的
    过期行会被判成「还没过期」：这里用北京 2026-02-26 20:00（边界前 4 小时）钉住它。
    窗口外的一行（边界之后当天傍晚）两种解释都保留，用来证明不是一刀切乱删。
    """
    _seed(
        isolated_pool_engine,
        [
            ("FOUR_HOURS_BEFORE_BOUNDARY", _bj((2026, 2, 26), 20, 0)),
            ("BOUNDARY_DAY_EVENING", _bj((2026, 2, 27), 20, 0)),
        ],
    )
    stats = repository.purge_old_pool(keep_days=7, engine=isolated_pool_engine)
    assert stats == {"deleted": 1, "kept": 1}
    assert _symbols(isolated_pool_engine) == ["BOUNDARY_DAY_EVENING"]


def test_exact_seven_day_boundary_is_unchanged(isolated_pool_engine, fixed_now):
    """边界那一刻（北京时间 7 天前 00:00:00）行为与改之前一致：不算过期，保留。"""
    boundary = repository._cleanup_cutoff(7)
    assert boundary == datetime(2026, 2, 27, 0, 0, tzinfo=BJ)
    # 边界那一刻本身不算「早于边界」：这条判定前后两版一致，时区修法不许把它挪走。
    assert repository._is_before("2026-02-27T00:00:00", boundary) is False
    assert repository._is_before("2026-02-26T23:59:59", boundary) is True
    _seed(
        isolated_pool_engine,
        [
            ("EXACTLY_AT_CUTOFF", _bj((2026, 2, 27), 0, 0, 0)),
            ("ONE_SECOND_BEFORE", _bj((2026, 2, 26), 23, 59, 59)),
        ],
    )
    stats = repository.purge_old_pool(keep_days=7, engine=isolated_pool_engine)
    assert stats == {"deleted": 1, "kept": 1}
    assert _symbols(isolated_pool_engine) == ["EXACTLY_AT_CUTOFF"]


def test_explicit_utc_created_at_is_still_read_as_utc(isolated_pool_engine, fixed_now):
    """带显式 ``+00:00`` 的串按 UTC 解释：不能被「无时区按北京时间」这条改动带偏。"""
    repository.ensure_schema(isolated_pool_engine)
    with isolated_pool_engine.begin() as conn:
        # 北京 2026-02-27 04:00（= UTC 2026-02-26 20:00）：在边界之后，必须保留。
        conn.execute(
            text(
                "INSERT INTO fusion_stock_pool (strategy_id, symbol, name, score, created_at) "
                "VALUES ('main_force', 'UTC_KEEP', 'UTC_KEEP', 0.0, '2026-02-26T20:00:00+00:00')"
            )
        )
        # 北京 2026-02-26 20:00（= UTC 2026-02-26 12:00）：在边界之前，必须删。
        conn.execute(
            text(
                "INSERT INTO fusion_stock_pool (strategy_id, symbol, name, score, created_at) "
                "VALUES ('main_force', 'UTC_DROP', 'UTC_DROP', 0.0, '2026-02-26T12:00:00+00:00')"
            )
        )
    stats = repository.purge_old_pool(keep_days=7, engine=isolated_pool_engine)
    assert stats == {"deleted": 1, "kept": 1}
    assert _symbols(isolated_pool_engine) == ["UTC_KEEP"]


def test_parse_created_at_attaches_the_right_zone():
    """判定函数本身：无时区挂北京时间，带偏移按自带偏移，坏值仍是 ``None``。"""
    naive = repository._parse_created_at("2026-02-26T20:00:00")
    assert naive == datetime(2026, 2, 26, 20, 0, tzinfo=BJ)
    utc = repository._parse_created_at("2026-02-26T20:00:00+00:00")
    assert utc == datetime(2026, 2, 26, 20, 0, tzinfo=timezone.utc)
    zulu = repository._parse_created_at("2026-02-26T20:00:00Z")
    assert zulu == datetime(2026, 2, 26, 20, 0, tzinfo=timezone.utc)
    assert repository._parse_created_at("not-a-time") is None
    assert repository._parse_created_at("") is None
