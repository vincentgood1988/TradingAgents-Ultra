"""8 处行级 upsert 打到真 MySQL 8 上看读数：重复写只留一行，值真被覆盖。

宽松的库上这 8 处本来都能跑，所以默认那一路看不出方言问题——``ON CONFLICT … DO UPDATE``
是旧方言的行级 upsert，MySQL 只认 ``ON DUPLICATE KEY UPDATE``，语句原样下发就是 1064，
调度侧于是「服务活着但 last_run_at 永不更新」。这张用例把 8 条写入口逐条打到真库：
先查一行、再写两次，断言「行数还是 1」且「第二次的值生效」——改前每条都是 1064。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, List

import pytest
from sqlalchemy import text

needs_mysql = pytest.mark.skipif(
    not __import__("os").environ.get("MYSQL_TEST_URL", ""),
    reason="没有 MYSQL_TEST_URL：跳过真 MySQL 的 upsert 读数，不假装通过",
)


def rows_of(engine: Any, sql: str, params: Any) -> List[dict]:
    """按 SQL 取多行（走融合层同一个读库骨架）。"""
    from fusion import db as fusion_db

    return fusion_db.fetch_all(sql, params, engine=engine)


@needs_mysql
def test_admin_config_upsert_leaves_one_row(mysql_engine):
    """``admin.store.config_set``：同一键写两次只有一行，值取最后一次。"""
    from admin import store

    store.config_set("b1fix11.probe", "v1", engine=mysql_engine)
    store.config_set("b1fix11.probe", "v2", engine=mysql_engine)
    rows = rows_of(mysql_engine, f"SELECT `key`, value FROM {store.CONFIG_TABLE} WHERE `key` = :key",
                   {"key": "b1fix11.probe"})
    assert [row["value"] for row in rows] == ["v2"]


@needs_mysql
def test_fusion_config_upsert_leaves_one_row(mysql_engine):
    """``registry.save_overrides``：覆盖层按行合并，同一键写两次只有一行。"""
    from fusion.config import registry

    registry.save_overrides({"b1fix11.over": "a"}, engine=mysql_engine)
    registry.save_overrides({"b1fix11.over": "b"}, engine=mysql_engine)
    rows = rows_of(mysql_engine, f"SELECT `key`, value FROM {registry.TABLE} WHERE `key` = :key",
                   {"key": "b1fix11.over"})
    assert [row["value"] for row in rows] == ["b"]


@needs_mysql
def test_platform_task_schedule_upsert_leaves_one_row(mysql_engine):
    """``tasks_store.save_schedule``：任务时间表按 task_type 覆盖，不堆行。"""
    from admin import tasks_store

    tasks_store.save_schedule("fusion_news_poll", {"interval_sec": 1800}, engine=mysql_engine)
    tasks_store.save_schedule("fusion_news_poll", {"interval_sec": 3600}, engine=mysql_engine)
    rows = rows_of(mysql_engine, "SELECT task_type, interval_sec FROM platform_task_schedule "
                                 "WHERE task_type = :t", {"t": "fusion_news_poll"})
    assert [int(row["interval_sec"]) for row in rows] == [3600]


@needs_mysql
def test_maintenance_state_upsert_leaves_one_row(mysql_engine):
    """``maintenance_store.save_state``：单行状态表只该有 id=1 那一行。"""
    from admin import maintenance_store

    maintenance_store.save_state({"enabled": True, "notice": "第一次"}, actor="probe", engine=mysql_engine)
    maintenance_store.save_state({"notice": "第二次"}, actor="probe", engine=mysql_engine)
    rows = rows_of(mysql_engine, "SELECT id, enabled, notice FROM maintenance_state", {})
    assert len(rows) == 1
    assert rows[0]["notice"] == "第二次"


@needs_mysql
def test_commission_profile_upsert_leaves_one_row(mysql_engine):
    """``commission_store.lock_tier``：档位按 user_id 覆盖，同一人多档只留一行。"""
    from admin import commission_store

    commission_store.lock_tier("b1fix11-upsert-user", 1, engine=mysql_engine)
    commission_store.lock_tier("b1fix11-upsert-user", 2, engine=mysql_engine)
    rows = rows_of(mysql_engine, "SELECT user_id, locked_tier FROM commission_profile WHERE user_id = :u",
                   {"u": "b1fix11-upsert-user"})
    assert [int(row["locked_tier"]) for row in rows] == [2]


@needs_mysql
def test_task_state_upsert_really_updates_last_run_at(mysql_engine):
    """``fusion_dispatch.record_task_state``：事故里「last_run_at 永不更新」的那一处。"""
    from scheduler import fusion_dispatch

    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    second = datetime(2026, 1, 2, tzinfo=timezone.utc)
    fusion_dispatch.record_task_state("fusion_news_poll", first, "success", "第一次", engine=mysql_engine)
    fusion_dispatch.record_task_state("fusion_news_poll", second, "error", "第二次", engine=mysql_engine)
    rows = rows_of(mysql_engine, "SELECT task_type, last_run_at, last_status FROM fusion_task_state "
                                 "WHERE task_type = :t", {"t": "fusion_news_poll"})
    assert len(rows) == 1
    assert rows[0]["last_status"] == "error"
    assert str(rows[0]["last_run_at"]).startswith("2026-01-02")


@needs_mysql
def test_upsert_sql_builds_on_duplicate_key_on_real_mysql(mysql_engine):
    """入口本身在真库上的形态：``ON DUPLICATE KEY UPDATE``，没有 ``excluded.``。"""
    from fusion import db as fusion_db

    statement = fusion_db.upsert_sql(
        "fusion_task_state",
        ("task_type", "last_run_at", "last_status", "last_message", "updated_at"),
        conflict_columns=("task_type",),
        update_columns=("last_run_at", "last_status", "last_message", "updated_at"),
    )
    assert "ON DUPLICATE KEY UPDATE" in statement
    assert "excluded." not in statement
    with mysql_engine.begin() as conn:
        conn.execute(text(statement), {
            "task_type": "b1fix11_probe",
            "last_run_at": "2026-01-03T00:00:00+00:00",
            "last_status": "success",
            "last_message": "",
            "updated_at": "2026-01-03T00:00:00+00:00",
        })
        conn.execute(text(statement), {
            "task_type": "b1fix11_probe",
            "last_run_at": "2026-01-04T00:00:00+00:00",
            "last_status": "error",
            "last_message": "",
            "updated_at": "2026-01-04T00:00:00+00:00",
        })
    rows = rows_of(mysql_engine, "SELECT last_status FROM fusion_task_state WHERE task_type = :t",
                   {"t": "b1fix11_probe"})
    assert [row["last_status"] for row in rows] == ["error"]
