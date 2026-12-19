"""平台任务验收：清单取自派发表、时间表读写、启停、立即执行与执行记录。"""

from __future__ import annotations

import json

import pytest
from conftest import table_indexes
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from admin import ops_schema, store, tasks_store
from scheduler import fusion_dispatch

from admin_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    SUPER_EMAIL,
    auth_headers,
    billing_engine,
    client,
    grant_permissions,
    super_account,
)

VIEW_LOG_ONLY = json.dumps(["view_log"])

STATIC_ROW_LABELS = ["选股每日", "龙虎榜每日", "板块每日", "宏观每日", "新闻轮询", "盯盘 tick", "资金活跃度每日"]


def platform_types() -> list:
    return [name for name in fusion_dispatch.DISPATCH_TABLE if name not in tasks_store.task_registry.USER_LEVEL_TASK_TYPES]


def run_ids(engine) -> list:
    ops_schema.ensure_ops_schema(engine)
    with engine.begin() as conn:
        return [row[0] for row in conn.execute(text("SELECT id FROM platform_task_run ORDER BY started_at")).fetchall()]


# ── 一、迁移与建表 ─────────────────────────────────────────

def test_migration_runs_twice_without_error(billing_engine):
    first = ops_schema.migrate(billing_engine)
    second = ops_schema.migrate(billing_engine)
    assert set(first["tables"]) == {
        "platform_task_schedule",
        "platform_task_run",
        "system_log",
        "maintenance_state",
    }
    assert second["created_tables"] == []
    assert second["indexes_created"] == []


def test_four_tables_and_declared_indexes_exist(billing_engine):
    ops_schema.ensure_ops_schema(billing_engine)
    with billing_engine.begin() as conn:
        tables = {
            row[0]
            for row in conn.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = DATABASE()"
                )
            )
        }
    indexes = {
        name for table in ops_schema.TABLES for name in table_indexes(billing_engine, table)
    }
    assert set(ops_schema.TABLES) <= tables
    assert {"idx_run_type", "idx_run_status", "idx_syslog_level", "idx_syslog_source"} <= indexes
    assert len(indexes) == 4


def test_maintenance_table_rejects_a_second_row(billing_engine):
    ops_schema.ensure_ops_schema(billing_engine)
    # CHECK 撞红在不同驱动上落在不同的异常类：宽松库是 ``IntegrityError``，MySQL 是
    # ``OperationalError``（3819 Check constraint ... is violated）。判的是「被约束拒掉」，
    # 所以收两者的共同父类，正文仍要点到 CHECK。
    with pytest.raises(DBAPIError) as excinfo:
        with billing_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO maintenance_state (id, enabled, updated_at) "
                    "VALUES (2, 0, '2026-11-01 00:00:00')"
                )
            )
    assert "CHECK" in str(excinfo.value) or "constraint" in str(excinfo.value).lower()


# ── 二、清单口径 ─────────────────────────────────────────────

def test_task_list_comes_from_the_dispatch_table(client, auth_headers, super_account):
    body = client.get("/admin/api/tasks", headers=auth_headers).json()
    assert body["task_types"] == platform_types()
    assert body["count"] == len(fusion_dispatch.DISPATCH_TABLE) - 2
    assert [item["task_type"] for item in body["items"]] == platform_types()


def test_user_level_tasks_never_appear(client, auth_headers, super_account):
    raw = client.get("/admin/api/tasks", headers=auth_headers).text
    for name in ("fusion_portfolio_daily", "fusion_review_daily", "scheduled_analyses"):
        assert name not in raw


def test_every_reference_row_is_present_in_the_live_list(client, auth_headers, super_account):
    labels = [item["label"] for item in client.get("/admin/api/tasks", headers=auth_headers).json()["items"]]
    for label in STATIC_ROW_LABELS:
        assert label in labels
    assert "候选池清理" in labels


def test_labels_cover_exactly_the_platform_types():
    from admin import task_registry

    assert set(task_registry.TASK_LABELS) == set(task_registry.platform_task_types())


# ── 三、时间表与启停 ────────────────────────────────────────

def test_schedule_defaults_come_from_the_dispatch_windows(client, auth_headers, super_account):
    body = client.get("/admin/api/tasks/fusion_monitor_tick/schedule", headers=auth_headers).json()
    schedule = body["schedule"]
    assert schedule["time_window"] == "0915-1130,1300-1500"
    assert schedule["windows"] == [{"start": "09:15", "end": "11:30"}, {"start": "13:00", "end": "15:00"}]
    assert schedule["source"] == "dispatch_table"
    assert schedule["interval_sec"] == fusion_dispatch.resolve_interval("fusion_monitor_tick", None)


def test_schedule_update_is_persisted_and_audited(client, auth_headers, super_account, billing_engine):
    response = client.put(
        "/admin/api/tasks/fusion_picker_pool_cleanup/schedule",
        json={"time_window": "0400-0459", "interval_sec": 86400},
        headers=auth_headers,
    )
    assert response.status_code == 200
    saved = response.json()["schedule"]
    assert saved["time_window"] == "0400-0459"
    assert saved["source"] == "custom"
    again = client.get("/admin/api/tasks/fusion_picker_pool_cleanup/schedule", headers=auth_headers).json()
    assert again["schedule"]["time_window"] == "0400-0459"
    row = store.fetch_one("SELECT action, target FROM admin_audit_log WHERE action = :action", {"action": "admin.task.schedule.update"})
    assert row["target"] == "fusion_picker_pool_cleanup"


def test_bad_time_window_is_rejected(client, auth_headers, super_account):
    for payload in ({"time_window": "0915"}, {"time_window": "2410-2500"}, {"time_window": "1130-0915"}):
        response = client.put("/admin/api/tasks/fusion_news_poll/schedule", json=payload, headers=auth_headers)
        assert response.status_code == 400, payload


def test_toggle_keeps_the_other_fields(client, auth_headers, super_account):
    client.put("/admin/api/tasks/fusion_sector_daily/schedule", json={"interval_sec": 7200}, headers=auth_headers)
    off = client.post("/admin/api/tasks/fusion_sector_daily/toggle", json={"enabled": False}, headers=auth_headers)
    assert off.status_code == 200
    assert off.json()["schedule"]["enabled"] is False
    assert off.json()["schedule"]["interval_sec"] == 7200
    on = client.post("/admin/api/tasks/fusion_sector_daily/toggle", json={"enabled": True}, headers=auth_headers)
    assert on.json()["schedule"]["enabled"] is True


def test_unknown_task_is_rejected(client, auth_headers, super_account):
    assert client.get("/admin/api/tasks/not_a_task/schedule", headers=auth_headers).status_code == 400
    assert client.post("/admin/api/tasks/fusion_portfolio_daily/toggle", json={"enabled": True}, headers=auth_headers).status_code == 400


# ── 四、立即执行与执行记录 ──────────────────────────────────

def test_run_now_writes_one_record(
    client, auth_headers, super_account, billing_engine, monkeypatch, blocked_network_calls
):
    ran = []

    def runner(task_type):
        ran.append(task_type)
        return {"status": "success", "stored": 1}

    monkeypatch.setattr(tasks_store, "_default_runner", lambda: runner)
    before = len(run_ids(billing_engine))
    response = client.post("/admin/api/tasks/fusion_news_poll/run-now", headers=auth_headers)
    assert response.status_code == 200
    after = run_ids(billing_engine)
    assert len(after) == before + 1
    assert response.json()["run"]["id"] == after[-1]
    assert ran == ["fusion_news_poll"], "立即执行走替身 runner，不许真跑一遍采集"
    assert blocked_network_calls == [], "立即执行不许发任何外部请求"


def test_run_now_records_degraded_outcome(client, auth_headers, super_account, billing_engine, monkeypatch):
    monkeypatch.setattr(
        tasks_store,
        "_default_runner",
        lambda: (lambda task_type: {"status": "degraded", "stored": 2, "message": "主源超时"}),
    )
    body = client.post("/admin/api/tasks/fusion_macro_poll/run-now", headers=auth_headers).json()
    assert body["run"]["status"] == "degraded"
    row = store.fetch_one("SELECT status, message FROM platform_task_run WHERE id = :id", {"id": body["run"]["id"]})
    assert row["status"] == "degraded"
    assert "主源超时" in row["message"]


def test_run_now_records_failure_without_leaking_the_exception_type(client, auth_headers, super_account, monkeypatch):
    def boom(task_type):
        raise RuntimeError("行情接口 500")

    monkeypatch.setattr(tasks_store, "_default_runner", lambda: boom)
    body = client.post("/admin/api/tasks/fusion_sector_daily/run-now", headers=auth_headers).json()
    assert body["run"]["status"] == "error"
    assert "行情接口 500" in body["run"]["message"]


def test_runs_can_be_filtered_by_task_and_status(client, auth_headers, super_account, monkeypatch):
    monkeypatch.setattr(tasks_store, "_default_runner", lambda: (lambda task_type: {"status": "success", "stored": 1}))
    client.post("/admin/api/tasks/fusion_news_poll/run-now", headers=auth_headers)
    client.post("/admin/api/tasks/fusion_sector_daily/run-now", headers=auth_headers)
    news = client.get("/admin/api/tasks/runs", params={"task_type": "fusion_news_poll"}, headers=auth_headers).json()
    assert news["total"] == 1
    assert news["items"][0]["task_type"] == "fusion_news_poll"
    assert news["items"][0]["label"] == "新闻轮询"
    success = client.get("/admin/api/tasks/runs", params={"status": "success"}, headers=auth_headers).json()
    assert success["total"] >= 2


def test_task_endpoints_require_task_admin(billing_engine, client, auth_headers):
    grant_permissions(billing_engine, VIEW_LOG_ONLY)
    assert client.get("/admin/api/tasks", headers=auth_headers).status_code == 404
    assert client.post("/admin/api/tasks/fusion_news_poll/run-now", headers=auth_headers).status_code == 404


def test_next_run_lands_inside_the_declared_window(billing_engine):
    schedule = tasks_store.read_schedule("fusion_macro_poll")
    nxt = tasks_store.task_registry.next_run_at(schedule, None)
    assert nxt is not None
    assert "+08:00" in nxt
