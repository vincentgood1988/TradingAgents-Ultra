"""总览看板验收：四项指标、七日趋势、北京时间边界与空库读数。"""

from __future__ import annotations

import os

from datetime import datetime, time
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from admin import dashboard_store, rbac, realname_store, wallet_schema
from admin.dashboard_store import CST
from api.services import auth_service
from fusion import db as fusion_db
from fusion.macro import nbs_api, scheduler

from admin_account_fixture import insert_row, insert_user  # noqa: F401 - 夹具在同名模块里复用
from admin_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    SUPER_EMAIL,
    auth_headers,
    billing_engine,
    client,
    grant_permissions,
    insert_order,
    insert_plan,
    insert_subscription,
    stamp,
    super_account,
)


@pytest.fixture
def dash_engine(billing_engine):
    """看板要读提现与实名两处待办，测试库里先把这两张表建出来。"""
    wallet_schema.migrate(billing_engine)
    return billing_engine


def bj_text(day, hour, minute=0):
    """北京时间某个时刻在库里的写法：时间列一律存 UTC。"""
    return dashboard_store.utc_stamp(datetime.combine(day, time(hour, minute), tzinfo=CST))


def dashboard_body(client, auth_headers):
    return client.get("/admin/api/dashboard", headers=auth_headers).json()


def seed_withdraw(engine, status="pending", amount=120000):
    insert_row(
        engine,
        "withdraw_request",
        {
            "id": f"WD-{uuid4().hex[:8].upper()}",
            "user_id": str(uuid4()),
            "amount_cents": amount,
            "card_id": "CARD-1",
            "status": status,
            "created_at": stamp(),
        },
    )


def seed_realname(engine, status="pending"):
    id_card = "11010119900307" + "".join(ch for ch in uuid4().hex if ch.isdigit())[:4]
    row = realname_store.create(str(uuid4()), "张三", id_card)
    if status != realname_store.STATUS_PENDING:
        realname_store.approve(row["id"], SUPER_EMAIL)
    return row["id"]


# ── 一、注册用户口径 ────────────────────────────────────────

def test_soft_deleted_accounts_are_not_counted(client, auth_headers, dash_engine):
    for _ in range(2):
        insert_user(dash_engine)
    insert_user(dash_engine, is_deleted=1, is_active=0)
    body = dashboard_body(client, auth_headers)["metrics"]["users"]
    assert body["total"] == 2


def test_operator_accounts_are_not_counted_as_registered_users(client, auth_headers, dash_engine):
    """运营账号归「账号管理」：注册用户数、今日新增与趋势都只数普通用户。"""
    today = dashboard_store.bj_today()
    insert_user(dash_engine, created_at=bj_text(today, 9))
    insert_user(dash_engine, role=rbac.ROLE_OPERATOR, created_at=bj_text(today, 9))
    insert_user(dash_engine, role=rbac.ROLE_SUPER, created_at=bj_text(today, 9))
    body = dashboard_body(client, auth_headers)
    users = body["metrics"]["users"]
    assert (users["total"], users["today"], users["week"]) == (1, 1, 1)
    assert body["trend"]["items"][-1]["users"] == 1


def test_registered_users_match_the_default_user_list(client, auth_headers, dash_engine):
    """看板注册用户数 == 用户列表默认总数：软删与运营账号两边都不算。"""
    for _ in range(2):
        insert_user(dash_engine)
    insert_user(dash_engine, role=rbac.ROLE_OPERATOR)
    insert_user(dash_engine, is_active=0, is_deleted=1)
    dashboard_total = dashboard_body(client, auth_headers)["metrics"]["users"]["total"]
    listed = client.get("/admin/api/users", headers=auth_headers).json()
    assert dashboard_total == listed["total"] == 2


def test_today_new_users_follows_the_beijing_midnight(client, auth_headers, dash_engine):
    today = dashboard_store.bj_today()
    insert_user(dash_engine, created_at=bj_text(today, 7, 30))
    insert_user(dash_engine, created_at=bj_text(today - timedelta(days=1), 23, 30))
    body = dashboard_body(client, auth_headers)["metrics"]["users"]
    assert body["today"] == 1
    assert body["total"] == 2


def test_week_new_users_counts_from_monday_in_beijing(client, auth_headers, dash_engine):
    today = dashboard_store.bj_today()
    monday = dashboard_store.week_start(today)
    insert_user(dash_engine, created_at=bj_text(monday, 1, 0))
    insert_user(dash_engine, created_at=bj_text(monday - timedelta(days=1), 23, 0))
    body = dashboard_body(client, auth_headers)["metrics"]["users"]
    assert body["week"] == 1


# ── 二、订阅与收入口径 ──────────────────────────────────────

def test_active_subscriptions_require_active_status_and_future_expiry(client, auth_headers, dash_engine):
    plan = insert_plan(dash_engine)
    user_id = insert_user(dash_engine)
    insert_subscription(dash_engine, user_id=user_id, plan_id=plan, status="active", expires_at=stamp(10))
    insert_subscription(dash_engine, user_id=user_id, plan_id=plan, status="active", expires_at=stamp(-2))
    insert_subscription(dash_engine, user_id=user_id, plan_id=plan, status="revoked", expires_at=stamp(10))
    body = dashboard_body(client, auth_headers)["metrics"]["subscriptions"]
    assert body["active"] == 1
    assert body["paid"] == 1
    assert body["granted"] == 0


def test_today_revenue_only_counts_paid_orders(client, auth_headers, dash_engine):
    today = dashboard_store.bj_today()
    user_id = insert_user(dash_engine)
    insert_order(dash_engine, user_id=user_id, amount_cents=5559900, status="paid", paid_at=bj_text(today, 10))
    insert_order(dash_engine, user_id=user_id, amount_cents=99900, status="pending", paid_at=None)
    insert_order(dash_engine, user_id=user_id, amount_cents=100000, status="paid", paid_at=bj_text(today - timedelta(days=3), 10))
    body = dashboard_body(client, auth_headers)["metrics"]["revenue"]
    assert body["today_cents"] == 5559900
    assert body["orders"] == 1


def test_revenue_compares_with_yesterday(client, auth_headers, dash_engine):
    today = dashboard_store.bj_today()
    user_id = insert_user(dash_engine)
    insert_order(dash_engine, user_id=user_id, amount_cents=108200, status="paid", paid_at=bj_text(today, 10))
    insert_order(
        dash_engine,
        user_id=user_id,
        amount_cents=100000,
        status="paid",
        paid_at=bj_text(today - timedelta(days=1), 10),
    )
    body = dashboard_body(client, auth_headers)["metrics"]["revenue"]
    assert body["yesterday_cents"] == 100000
    assert round(body["delta_ratio"], 4) == 0.082


# ── 三、待审批口径 ──────────────────────────────────────────

def test_pending_counts_add_withdrawals_and_realname(client, auth_headers, dash_engine):
    seed_withdraw(dash_engine, status="pending")
    seed_withdraw(dash_engine, status="reviewing")
    seed_withdraw(dash_engine, status="paid")
    seed_realname(dash_engine, status="pending")
    seed_realname(dash_engine, status="approved")
    body = dashboard_body(client, auth_headers)["metrics"]["pending"]
    assert body["withdraw"] == 2
    assert body["realname"] == 1
    assert body["total"] == 3


# ── 四、空库与趋势 ──────────────────────────────────────────

def test_empty_database_returns_zeroes_and_seven_days(client, auth_headers, dash_engine):
    response = client.get("/admin/api/dashboard", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["metrics"]["users"] == {"total": 0, "today": 0, "week": 0}
    assert body["metrics"]["subscriptions"]["active"] == 0
    assert body["metrics"]["revenue"]["today_cents"] == 0
    assert body["metrics"]["revenue"]["delta_ratio"] is None
    assert body["metrics"]["pending"]["total"] == 0
    assert body["warnings"] == []
    items = body["trend"]["items"]
    assert len(items) == 7
    assert [item["users"] for item in items] == [0] * 7
    assert [item["subscriptions"] for item in items] == [0] * 7


def test_trend_ends_today_and_each_day_is_counted_once(client, auth_headers, dash_engine):
    today = dashboard_store.bj_today()
    insert_user(dash_engine, created_at=bj_text(today, 1, 0))
    insert_user(dash_engine, created_at=bj_text(today - timedelta(days=1), 23, 30))
    insert_user(dash_engine, created_at=bj_text(today - timedelta(days=9), 12, 0))
    items = dashboard_body(client, auth_headers)["trend"]["items"]
    assert items[-1]["date"] == today.isoformat()
    assert items[-1]["label"] == today.strftime("%m-%d")
    assert [item["users"] for item in items] == [0, 0, 0, 0, 0, 1, 1]


# ── 五、权限与降级 ──────────────────────────────────────────

def test_dashboard_needs_view_log(client, auth_headers, super_account, dash_engine):
    grant_permissions(dash_engine, '["task_admin"]')
    response = client.get("/admin/api/dashboard", headers=auth_headers)
    assert response.status_code == 404


def test_unreadable_table_degrades_with_a_reason(client, auth_headers, billing_engine):
    with billing_engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE users")
    body = client.get("/admin/api/dashboard", headers=auth_headers).json()
    assert body["metrics"]["users"]["total"] == 0
    assert any("注册用户" in item for item in body["warnings"])


# ── 六、真 MySQL 方言 ───────────────────────────────────────

#: ``datetime(...)`` 在宽松的库上合法、在 MySQL 上 1064（无此函数）：
#: 只有宽松库上的用例永远测不出这条，线上库换 MySQL 后四段读数全被吞成红条。
needs_mysql = pytest.mark.skipif(
    not os.environ.get("MYSQL_TEST_URL", ""),
    reason="没有 MYSQL_TEST_URL：跳过真 MySQL 的看板读数，不假装通过",
)


@needs_mysql
def test_payload_reads_every_segment_on_mysql(mysql_engine):
    """真库上四段指标与七日趋势都要读到数，且没有一条降级原因。"""
    insert_user(mysql_engine)
    insert_user(mysql_engine)
    insert_user(mysql_engine, is_deleted=1, is_active=0)
    body = dashboard_store.payload(engine=mysql_engine)
    assert body["warnings"] == []
    assert body["metrics"]["users"]["total"] == 2
    assert len(body["trend"]["items"]) == 7


# ── 七、宏观数据同步状态（V4-16 从用户端迁到运营端）─────────────

MACRO_PATH = "/admin/api/macro/datasets"


@pytest.fixture
def macro_stat_engine(macro_engine):
    """把融合层全局引擎钉到宏观专用库：接口在生产上读的就是这一个全局引擎。

    若干 autouse 夹具都会写同一个全局句柄（``fusion.picker.repository`` 与宏观共用
    ``fusion.db``），谁最后生效取决于夹具顺序；这里显式绑定，读完再还回去。
    """
    previous = fusion_db.get_engine()
    fusion_db.set_engine(macro_engine)
    try:
        yield macro_engine
    finally:
        fusion_db.set_engine(previous)


def seed_macro_stat(engine, *, periods=None, counts=None, errors=None):
    """按 ``/macro/stat`` 响应体的形状写一条统计快照：看板这一块只回放这一行。"""
    keys = [item["key"] for item in nbs_api.DATASETS]
    period_map = {key: None for key in keys}
    period_map.update(periods or {})
    count_map = {key: 0 for key in keys}
    count_map.update(counts or {})
    datasets = [
        {
            "key": item["key"],
            "name": item["name"],
            "path": item["path"],
            "status": "synced" if count_map[item["key"]] else "pending",
            "status_label": "已同步" if count_map[item["key"]] else "待同步",
            "tone": "emerald" if count_map[item["key"]] else "amber",
            "count": count_map[item["key"]],
        }
        for item in nbs_api.DATASETS
    ]
    series = [
        {"dataset": key, "period_code": "202610"}
        for key, count in count_map.items()
        for _ in range(count)
    ]
    body = {
        "status": "ok",
        "data_date": "2026-10",
        "dataset_periods": period_map,
        "datasets": datasets,
        "total_rows": sum(count_map.values()),
        "series": series,
        "indicators": [{"key": "pmi"}],
        "errors": list(errors or []),
    }
    assert scheduler.record_stat_snapshot(body, trade_date="2026-10", engine=engine) is not None
    return body


def test_macro_datasets_lists_the_five_snapshot_rows(client, auth_headers, macro_stat_engine):
    seed_macro_stat(
        macro_stat_engine,
        periods={"pmi": "2026-10", "cpi_ppi": "2026-09", "gdp": "2026Q3"},
        counts={"pmi": 46, "cpi_ppi": 62, "gdp": 7},
        errors=[{"series": "export_yoy", "error": "HTTPError", "message": "统计局接口 403"}],
    )
    response = client.get(MACRO_PATH, headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert [row["key"] for row in body["datasets"]] == [item["key"] for item in nbs_api.DATASETS]
    assert len(body["datasets"]) == len(nbs_api.DATASETS) == 5

    by_key = {row["key"]: row for row in body["datasets"]}
    assert by_key["pmi"]["period"] == "2026-10"
    assert by_key["pmi"]["count"] == 46
    assert by_key["pmi"]["collected"] is True
    assert by_key["pmi"]["last_sync"] == body["computed_at"]
    assert by_key["gdp"]["period"] == "2026Q3"

    # 没采到的数据集：期与同步时刻都为空，不许拿批次时刻伪造一条同步记录。
    assert by_key["social_financing_m2"]["period"] is None
    assert by_key["social_financing_m2"]["collected"] is False
    assert by_key["social_financing_m2"]["last_sync"] is None
    assert by_key["trade"]["last_sync"] is None

    # 失败原因按 series → 数据集归位，先取人读的 message，不把异常类名当原因。
    assert by_key["trade"]["error"] == "统计局接口 403"
    assert "HTTPError" not in by_key["trade"]["error"]
    assert by_key["pmi"]["error"] == ""


def test_macro_datasets_without_snapshot_reports_empty(client, auth_headers):
    body = client.get(MACRO_PATH, headers=auth_headers).json()
    assert body["status"] == "empty"
    assert body["computed_at"] is None
    assert len(body["datasets"]) == 5
    assert all(
        row["period"] is None and row["last_sync"] is None and row["collected"] is False
        for row in body["datasets"]
    )
    assert "宏观每日" in body["message"]


def test_macro_datasets_never_starts_a_sync(client, auth_headers, macro_stat_engine, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("只读接口不许触发取数")

    monkeypatch.setattr(scheduler, "collect_chain", refuse)
    monkeypatch.setattr(scheduler, "run_daily", refuse)
    monkeypatch.setattr(nbs_api, "fetch_all", refuse)
    seed_macro_stat(macro_stat_engine, counts={"pmi": 1})

    response = client.get(MACRO_PATH, headers=auth_headers)
    assert response.status_code == 200
    assert response.json()["datasets"][0]["collected"] is True


def test_macro_datasets_needs_view_log(client, auth_headers, super_account, dash_engine):
    grant_permissions(dash_engine, '["task_admin"]')
    assert client.get(MACRO_PATH, headers=auth_headers).status_code == 404


def test_macro_datasets_rejects_user_token(client, super_account):
    token = auth_service.create_access_token(SimpleNamespace(id="u-1", email="user@example.com"))
    response = client.get(MACRO_PATH, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401


def test_macro_datasets_counts_legacy_series_without_dataset_field(client, auth_headers, macro_stat_engine):
    """老快照的序列行只有 ``series_code``：按同一份 NBS_SERIES 反查数据集，不误报未采到。"""
    body = {
        "status": "ok",
        "data_date": "2026-10",
        "dataset_periods": {item["key"]: None for item in nbs_api.DATASETS},
        "datasets": [],
        "total_rows": 1,
        "series": [{"series_code": "pmi", "period_code": "202610"}],
        "indicators": [{"key": "pmi"}],
        "errors": [],
    }
    assert scheduler.record_stat_snapshot(body, engine=macro_stat_engine) is not None

    rows = {row["key"]: row for row in client.get(MACRO_PATH, headers=auth_headers).json()["datasets"]}
    assert rows["pmi"]["count"] == 1
    assert rows["pmi"]["collected"] is True
    assert rows["cpi_ppi"]["count"] == 0
