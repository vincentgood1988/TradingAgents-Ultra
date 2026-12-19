"""Q-08：/metrics 的读数必须来自真实结构，数据库不可用时降级为 0 而不是 500。"""

from __future__ import annotations

import os
import platform
from datetime import datetime

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from api import metrics


def _scratch_engine(engine):
    with engine.begin() as conn:
        conn.execute(
            text("CREATE TABLE payment_order (id VARCHAR(191) PRIMARY KEY, status VARCHAR(191) NOT NULL)")
        )
        conn.execute(text("CREATE TABLE wallet_account (user_id VARCHAR(191) PRIMARY KEY)"))
    return engine


def _order(engine, order_id: str, status: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO payment_order (id, status) VALUES (:id, :status)"),
            {"id": order_id, "status": status},
        )


def _wallet(engine, user_id: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO wallet_account (user_id) VALUES (:user_id)"),
            {"user_id": user_id},
        )


@pytest.fixture
def scheduled(monkeypatch):
    """任务清单走运营端口径；这里只注入一条已知的下次触发时刻。"""
    from admin import tasks_store

    monkeypatch.setattr(
        tasks_store,
        "list_tasks",
        lambda engine=None: {
            "items": [{"task_type": "fusion_news_poll", "next_run_at": "2026-11-27T03:15:00+08:00"}]
        },
    )


def test_metrics_has_three_groups_and_real_counts(mysql_scratch, scheduled):
    engine = _scratch_engine(mysql_scratch("metrics"))
    _order(engine, "o1", "paid")
    _order(engine, "o2", "paid")
    _order(engine, "o3", "pending")
    _wallet(engine, "u1")
    _wallet(engine, "u2")

    body = metrics.render_metrics(engine=engine)

    assert "# group: process" in body
    assert "# group: business" in body
    assert "# group: dependency" in body
    assert 'ta_payment_orders{status="paid"} 2' in body
    assert 'ta_payment_orders{status="pending"} 1' in body
    assert "ta_wallet_accounts 2" in body
    assert "ta_db_up 1" in body
    assert f'ta_python_info{{version="{platform.python_version()}"}} 1' in body

    expected = datetime.fromisoformat("2026-11-27T03:15:00+08:00").timestamp()
    assert (
        'ta_scheduled_task_next_run_timestamp_seconds{task="fusion_news_poll"} '
        f"{expected:.3f}" in body
    )
    assert "ta_scheduled_tasks_available 1" in body


def test_order_counts_follow_rows_not_hardcoded(mysql_scratch, scheduled):
    engine = _scratch_engine(mysql_scratch("metrics-count"))
    _order(engine, "o1", "paid")
    before = metrics.render_metrics(engine=engine)

    _order(engine, "o2", "paid")
    after = metrics.render_metrics(engine=engine)

    assert 'ta_payment_orders{status="paid"} 1' in before
    assert 'ta_payment_orders{status="paid"} 2' in after


def test_db_down_degrades_to_zero_without_raising():
    url = make_url(os.environ["MYSQL_TEST_URL"])
    broken = create_engine(url.set(database="c2a_no_such_metrics_db"))

    body = metrics.render_metrics(engine=broken)

    assert "ta_db_up 0" in body
    assert "# ta_db_up unavailable:" in body
    assert 'ta_payment_orders{status="unknown"} 0' in body
    assert "# ta_payment_orders unavailable:" in body
    assert "ta_wallet_accounts 0" in body
    assert "ta_scheduled_tasks_available 0" in body


def test_response_content_type_is_prometheus_text(mysql_scratch, scheduled):
    engine = _scratch_engine(mysql_scratch("metrics-content"))

    response = metrics.metrics_response(engine=engine)

    assert response.headers["content-type"] == metrics.CONTENT_TYPE
    assert response.body.decode("utf-8").startswith("# /metrics")


def test_app_registers_metrics_route():
    from api.main import app

    assert "/metrics" in {getattr(route, "path", "") for route in app.routes}


def test_one_missing_table_does_not_break_other_groups(mysql_scratch, scheduled):
    engine = mysql_scratch("metrics-partial")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE wallet_account (user_id VARCHAR(191) PRIMARY KEY)"))
        conn.execute(text("INSERT INTO wallet_account (user_id) VALUES ('u1')"))

    body = metrics.render_metrics(engine=engine)

    assert "ta_db_up 1" in body
    assert "# ta_payment_orders unavailable:" in body
    assert 'ta_payment_orders{status="unknown"} 0' in body
    assert "ta_wallet_accounts 1" in body
    assert "ta_scheduled_tasks_available 1" in body
