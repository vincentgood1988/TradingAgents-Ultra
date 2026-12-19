"""运行状态与维护模式验收：健康读数、失败分类、令牌计数与维护开关。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import event, text

from admin import filters, maintenance_store, ops_store, store

from admin_account_fixture import insert_row, insert_user
from admin_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    SUPER_EMAIL,
    auth_headers,
    billing_engine,
    client,
    grant_permissions,
    insert_order,
    stamp,
    super_account,
)

TASK_ADMIN_ONLY = json.dumps(["task_admin"])

SYS_CONFIG_ONLY = json.dumps(["sys_config"])

REPORT_DDL = (
    "INSERT INTO reports (id, user_id, symbol, trade_date, status, error, created_at) "
    "VALUES (:id, :user_id, :symbol, :trade_date, :status, :error, :created_at)"
)


#: 不传 ``user_id`` 时自动配一个随机账号 ID；显式传 ``None`` 才落成「查不到用户」的行。
AUTO_USER = object()


def insert_report(
    engine,
    *,
    status: str,
    error=None,
    user_id: Any = AUTO_USER,
    created_at: Any = None,
) -> str:
    report_id = f"RPT-{uuid4().hex[:10]}"
    row = {
        "id": report_id,
        "user_id": f"U-{uuid4().hex[:6]}",
        "symbol": "600519.SH",
        "trade_date": "2026-10-26",
        "status": status,
        "error": error,
        "created_at": created_at or datetime.now(timezone.utc),
    }
    if user_id is not AUTO_USER:
        row["user_id"] = user_id
    insert_row(engine, "reports", row)
    return report_id


def insert_version(engine, *, version: str, remote_ip: str) -> None:
    insert_row(
        engine,
        "version_stats",
        {
            "version": version,
            "nonce": uuid4().hex[:12],
            "remote_ip": remote_ip,
            "created_at": datetime.now(timezone.utc),
        },
    )


# ── 一、运行状态读数 ────────────────────────────────────────

def test_status_reports_service_database_and_security(client, auth_headers, super_account):
    body = client.get("/admin/api/ops/status", headers=auth_headers).json()
    assert body["service"]["status"] == "ok"
    assert body["service"]["uptime_sec"] >= 0
    assert body["database"]["tables"] > 0
    assert set(body["database"]["pool"]) == {"size", "checked_out", "overflow"}
    assert set(body["security"]) == {"login_failures", "locked", "alerts"}
    assert isinstance(body["alerts"], list)


def test_datasource_health_lists_the_three_registered_sources(client, auth_headers, super_account):
    body = client.get("/admin/api/ops/datasource-health", headers=auth_headers).json()
    assert [item["name"] for item in body["items"]] == ["tdx", "tushare", "wencai"]
    assert body["status"] in ("ok", "degraded")
    assert all("configured" in item and "healthy" in item for item in body["items"])


def test_notify_health_reports_every_channel(client, auth_headers, super_account):
    body = client.get("/admin/api/ops/notify-health", headers=auth_headers).json()
    names = [item["name"] for item in body["channels"]]
    assert names == ["email", "wecom", "dingtalk", "feishu", "sms"]
    assert body["status"] in ("ok", "degraded")
    assert all("configured" in item for item in body["channels"])


def test_failures_group_by_reason_and_carry_no_user_marker(client, auth_headers, super_account, billing_engine):
    insert_report(billing_engine, status="failed", error="数据源超时：read timed out")
    insert_report(billing_engine, status="failed", error="数据源超时：timeout")
    insert_report(billing_engine, status="failed", error="模型鉴权失败 401")
    insert_report(billing_engine, status="failed", error="未配置模型，请检查配置")
    insert_report(billing_engine, status="completed", error=None)
    response = client.get("/admin/api/ops/failures", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    counts = {item["reason"]: item["count"] for item in body["categories"]}
    assert counts == {ops_store.CATEGORY_TIMEOUT: 2, ops_store.CATEGORY_AUTH: 1, ops_store.CATEGORY_CONFIG: 1}
    assert body["total"] == 4
    assert body["categories"][0]["reason"] == ops_store.CATEGORY_TIMEOUT
    assert "user_id" not in response.text
    assert "600519" not in response.text


def test_failure_detail_count_matches_the_aggregate(client, auth_headers, super_account, billing_engine):
    for _ in range(6):
        insert_report(billing_engine, status="failed", error="数据源超时：read timed out", user_id="U-DETAIL-01")
    insert_report(billing_engine, status="failed", error="模型鉴权失败 401")
    insert_report(
        billing_engine,
        status="failed",
        error="数据源超时：read timed out",
        user_id="U-DETAIL-01",
        created_at=datetime.now(timezone.utc) - timedelta(hours=30),
    )
    aggregate = client.get("/admin/api/ops/failures", headers=auth_headers).json()
    timeout = next(item for item in aggregate["categories"] if item["reason"] == ops_store.CATEGORY_TIMEOUT)
    response = client.get(
        "/admin/api/ops/failures/detail",
        params={"reason": ops_store.CATEGORY_TIMEOUT, "hours": 24},
        headers=auth_headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert timeout["count"] == 6
    assert body["count"] == timeout["count"]
    # 没超扫描上限：扫到的就是窗口内的全部，总数字段与实际扫到的条数必须对得上，也不许自称被截断
    assert body["scanned"] == body["count"]
    assert body["truncated"] is False
    assert body["reason"] == ops_store.CATEGORY_TIMEOUT
    assert body["window_hours"] == 24
    assert body["viewer"]["email"] == SUPER_EMAIL
    assert len(body["items"]) == 1
    item = body["items"][0]
    assert item["error"] == "数据源超时：read timed out"
    assert item["count"] == 6
    assert item["user_id"] == "U-DETAIL-01"
    assert item["first_seen"] and item["last_seen"]
    assert item["first_seen"] <= item["last_seen"]


def test_failure_detail_keeps_rows_whose_user_is_unknown(client, auth_headers, super_account, billing_engine):
    insert_user(billing_engine, id="U-KNOWN-01", email="known@example.com")
    insert_report(billing_engine, status="failed", error="数据源超时：timeout", user_id="U-KNOWN-01")
    insert_report(billing_engine, status="failed", error="数据源超时：timeout", user_id="U-GHOST-99")
    insert_report(billing_engine, status="failed", error="数据源超时：超时", user_id=None)
    body = client.get(
        "/admin/api/ops/failures/detail",
        params={"reason": ops_store.CATEGORY_TIMEOUT},
        headers=auth_headers,
    ).json()
    assert body["count"] == 3
    by_user = {item["user_id"]: item for item in body["items"]}
    assert by_user["U-KNOWN-01"]["user_email"] == "known@example.com"
    assert by_user["U-GHOST-99"]["user_email"] is None
    assert by_user["U-GHOST-99"]["error"] == "数据源超时：timeout"
    assert by_user[None]["user_email"] is None
    assert by_user[None]["error"] == "数据源超时：超时"


def test_failure_detail_folds_blank_owner_into_one_orphan_group(
    client, auth_headers, super_account, billing_engine
):
    """无主行（NULL / 空串 / 纯空白）归成一组，且组上的 user_id 回 None——空值不许当账号 ID 展示。

    明细按 created_at 倒序扫，这里把纯空白与空串两行放在最新：先被扫到的正是空值行，
    旧实现会把组上的 user_id 记成先扫到的那一个空值（空串），前端于是把无主行印成有 ID。
    """
    now = datetime.now(timezone.utc)
    for blank, minutes in (("   ", 0), ("", 5), (None, 10)):
        insert_report(
            billing_engine,
            status="failed",
            error="数据源超时：无主",
            user_id=blank,
            created_at=now - timedelta(minutes=minutes),
        )
    insert_report(
        billing_engine,
        status="failed",
        error="数据源超时：无主",
        user_id="U-H2-01",
        created_at=now - timedelta(minutes=15),
    )
    body = client.get(
        "/admin/api/ops/failures/detail",
        params={"reason": ops_store.CATEGORY_TIMEOUT},
        headers=auth_headers,
    ).json()
    assert body["count"] == 4
    # 无主合一、有主单独：三类空值不各占一组
    assert len(body["items"]) == 2
    orphan = [item for item in body["items"] if item["user_id"] is None]
    assert len(orphan) == 1
    assert orphan[0]["error"] == "数据源超时：无主"
    assert orphan[0]["count"] == 3
    assert orphan[0]["user_email"] is None
    owned = [item for item in body["items"] if item["user_id"] is not None]
    assert [item["user_id"] for item in owned] == ["U-H2-01"]
    assert owned[0]["count"] == 1


def _utc(moment: datetime) -> datetime:
    """接口回的是库里那份时间：MySQL 的 ``DATETIME`` 不存时区，读回来是裸时间（按 UTC 写入）。

    这里补上 UTC 再比：判的仍是「两次相差不到 60 秒」，不因驱动有没有保留 ``+00:00`` 后缀而变。
    """
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def test_failure_detail_reports_first_and_last_seen(client, auth_headers, super_account, billing_engine):
    now = datetime.now(timezone.utc)
    for hours_ago in (5, 3, 1):
        insert_report(
            billing_engine,
            status="failed",
            error="模型鉴权失败 401",
            user_id="U-SPAN-01",
            created_at=now - timedelta(hours=hours_ago),
        )
    body = client.get(
        "/admin/api/ops/failures/detail",
        params={"reason": ops_store.CATEGORY_AUTH},
        headers=auth_headers,
    ).json()
    item = body["items"][0]
    assert item["count"] == 3
    first_seen = _utc(datetime.fromisoformat(item["first_seen"]))
    last_seen = _utc(datetime.fromisoformat(item["last_seen"]))
    assert abs((first_seen - (now - timedelta(hours=5))).total_seconds()) < 60
    assert abs((last_seen - (now - timedelta(hours=1))).total_seconds()) < 60


def test_failure_detail_only_carries_the_reason_it_was_asked_for(client, auth_headers, super_account, billing_engine):
    insert_report(billing_engine, status="failed", error="数据源超时：timeout")
    insert_report(billing_engine, status="failed", error="模型鉴权失败 401")
    body = client.get(
        "/admin/api/ops/failures/detail",
        params={"reason": ops_store.CATEGORY_AUTH},
        headers=auth_headers,
    ).json()
    assert body["count"] == 1
    assert [item["error"] for item in body["items"]] == ["模型鉴权失败 401"]


def test_failure_detail_caps_items_and_flags_the_cut(client, auth_headers, super_account, billing_engine):
    """超限时只回前 limit 组，返回体自述被截断，且 LIMIT 真写在 SQL 里（不是取回来再切片）。"""
    for _ in range(60):
        insert_report(billing_engine, status="failed", error="数据源超时：timeout")
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(billing_engine, "before_cursor_execute", record)
    try:
        response = client.get(
            "/admin/api/ops/failures/detail",
            params={"reason": ops_store.CATEGORY_TIMEOUT, "hours": 168},
            headers=auth_headers,
        )
    finally:
        event.remove(billing_engine, "before_cursor_execute", record)
    assert response.status_code == 200
    body = response.json()
    detail_sql = [sql for sql in statements if "FROM reports AS r" in sql]
    assert detail_sql, statements
    assert "LIMIT" in detail_sql[-1].upper()
    assert body["limit"] == ops_store.FAILURE_DETAIL_LIMIT
    assert len(body["items"]) == ops_store.FAILURE_DETAIL_LIMIT
    assert body["truncated"] is True
    # 截断只截明细行，不改次数：count 仍是窗口内该分类的总次数，与聚合接口那份相等。
    assert body["count"] == 60
    aggregate = client.get(
        "/admin/api/ops/failures", params={"hours": 168}, headers=auth_headers
    ).json()
    timeout = next(item for item in aggregate["categories"] if item["reason"] == ops_store.CATEGORY_TIMEOUT)
    assert body["count"] == timeout["count"]


def test_failure_detail_limit_param_narrows_the_page(client, auth_headers, super_account, billing_engine):
    """`limit` 由调用方定：调小就少回几组，没到上限时不许自称被截断。"""
    for _ in range(8):
        insert_report(billing_engine, status="failed", error="数据源超时：timeout")
    small = client.get(
        "/admin/api/ops/failures/detail",
        params={"reason": ops_store.CATEGORY_TIMEOUT, "limit": 3},
        headers=auth_headers,
    ).json()
    assert small["limit"] == 3
    assert len(small["items"]) == 3
    assert small["truncated"] is True
    assert small["count"] == 8
    # 被 limit 截住的是展示的组数，扫描并没有少行：scanned 仍等于总数
    assert small["scanned"] == 8
    whole = client.get(
        "/admin/api/ops/failures/detail",
        params={"reason": ops_store.CATEGORY_TIMEOUT},
        headers=auth_headers,
    ).json()
    assert len(whole["items"]) == 8
    assert whole["truncated"] is False
    assert whole["limit"] == ops_store.FAILURE_DETAIL_LIMIT
    assert whole["count"] == whole["scanned"] == 8


def test_failure_detail_flags_the_cut_when_the_scan_cap_bites(
    client, auth_headers, super_account, billing_engine, monkeypatch
):
    """行数远没到 limit 也要如实说被截断：SQL 的扫描上限先咬住，看到的就是窗口的一部分。"""
    # 时间戳显式给定：按下标、毫秒一档排进同一秒里。扫描按 ``created_at DESC`` 取最近 3 行，
    # 靠 ``datetime.now()`` 连插 5 行会全撞在同一刻，截到哪 3 行就成了运气，断言时绿时红；
    # 而这 5 行本来就落在同一秒内——让它们分得开，靠的正是 ``created_at`` 那份小数秒精度。
    started = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=10)
    for step in range(4):
        insert_report(
            billing_engine,
            status="failed",
            error="数据源超时：timeout",
            user_id="U-CAP-01",
            created_at=started + timedelta(milliseconds=2 * step),
        )
    # 最新那一条属于 U-CAP-02：窗口取最新 3 行，它必在其中，归并出来就是 2 组而不是 1 组。
    insert_report(
        billing_engine,
        status="failed",
        error="数据源超时：timeout",
        user_id="U-CAP-02",
        created_at=started + timedelta(milliseconds=8),
    )
    monkeypatch.setattr(ops_store, "FAILURE_DETAIL_SCAN_MAX", 3)
    body = client.get(
        "/admin/api/ops/failures/detail",
        params={"reason": ops_store.CATEGORY_TIMEOUT, "hours": 168},
        headers=auth_headers,
    ).json()
    assert len(body["items"]) == 2 < body["limit"]
    assert body["truncated"] is True
    # 扫描被截断时总数字段仍是窗口内的真实次数（5 次），只有 scanned 退化成扫到的行数（3 行）：
    # 拿扫到的行数当总数印给运营，就是「少算了还说成完整总数」。
    assert body["count"] == 5
    assert body["scanned"] == 3
    assert body["count"] > body["scanned"]
    # 上限恰好等于行数时不算截断：没多出来的行，就不许对运营说「仅显示前 N 条」
    monkeypatch.setattr(ops_store, "FAILURE_DETAIL_SCAN_MAX", 5)
    exact = client.get(
        "/admin/api/ops/failures/detail",
        params={"reason": ops_store.CATEGORY_TIMEOUT, "hours": 168},
        headers=auth_headers,
    ).json()
    assert exact["truncated"] is False
    assert exact["count"] == 5
    assert exact["scanned"] == 5
    assert len(exact["items"]) == 2


def test_failure_detail_total_is_the_window_count_not_the_scanned_rows(
    client, auth_headers, super_account, billing_engine, monkeypatch
):
    """超限时总数仍是真实总数：先单独数一遍窗口，再扫明细，两个数各说各的事。"""
    for _ in range(7):
        insert_report(billing_engine, status="failed", error="数据源超时：read timed out", user_id="U-TOTAL-01")
    insert_report(billing_engine, status="failed", error="数据源超时：timeout", user_id="U-TOTAL-02")
    insert_report(billing_engine, status="failed", error="模型鉴权失败 401")
    monkeypatch.setattr(ops_store, "FAILURE_DETAIL_SCAN_MAX", 4)
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(billing_engine, "before_cursor_execute", record)
    try:
        body = client.get(
            "/admin/api/ops/failures/detail",
            params={"reason": ops_store.CATEGORY_TIMEOUT, "hours": 168},
            headers=auth_headers,
        ).json()
    finally:
        event.remove(billing_engine, "before_cursor_execute", record)
    assert body["count"] == 8
    assert body["scanned"] < body["count"]
    assert body["truncated"] is True
    # scanned 就是这批行里属于本分类的条数：明细各行的次数加起来与它一致
    assert sum(item["count"] for item in body["items"]) == body["scanned"]
    # 总数单独一条计数查询取回来：按 error 原文分组、分类仍在 Python 侧用 classify_failure 做，
    # 不另写一套 SQL 分类（那会让聚合与明细各判一遍）
    counted = [sql for sql in statements if "GROUP BY error" in sql]
    assert counted, statements
    assert all(" LIKE " not in sql.upper() for sql in counted)
    aggregate = client.get("/admin/api/ops/failures", params={"hours": 168}, headers=auth_headers).json()
    timeout = next(item for item in aggregate["categories"] if item["reason"] == ops_store.CATEGORY_TIMEOUT)
    assert body["count"] == timeout["count"] == 8


def test_failure_detail_scanned_can_be_zero_while_the_total_is_not(
    client, auth_headers, super_account, billing_engine, monkeypatch
):
    """扫描配额被别的分类吃掉时，本分类一条明细都扫不到——总数照旧是真的，明细如实是空的。"""
    now = datetime.now(timezone.utc)
    insert_report(
        billing_engine,
        status="failed",
        error="数据源超时：timeout",
        user_id="U-HIDDEN-01",
        created_at=now - timedelta(minutes=2),
    )
    insert_report(billing_engine, status="failed", error="模型鉴权失败 401", created_at=now - timedelta(minutes=1))
    monkeypatch.setattr(ops_store, "FAILURE_DETAIL_SCAN_MAX", 1)
    body = client.get(
        "/admin/api/ops/failures/detail",
        params={"reason": ops_store.CATEGORY_TIMEOUT, "hours": 168},
        headers=auth_headers,
    ).json()
    assert body["count"] == 1
    assert body["scanned"] == 0
    assert body["items"] == []
    assert body["truncated"] is True


def test_failure_detail_requires_a_reason_and_view_log(billing_engine, client, auth_headers, super_account):
    assert client.get("/admin/api/ops/failures/detail", headers=auth_headers).status_code == 422
    assert (
        client.get(
            "/admin/api/ops/failures/detail",
            params={"reason": ops_store.CATEGORY_TIMEOUT, "limit": 0},
            headers=auth_headers,
        ).status_code
        == 422
    )
    grant_permissions(billing_engine, TASK_ADMIN_ONLY)
    denied = client.get(
        "/admin/api/ops/failures/detail",
        params={"reason": ops_store.CATEGORY_TIMEOUT},
        headers=auth_headers,
    )
    assert denied.status_code == 404


def test_version_stats_masks_every_address(client, auth_headers, super_account, billing_engine):
    insert_version(billing_engine, version="1.4.2", remote_ip="116.24.31.55")
    insert_version(billing_engine, version="1.4.1", remote_ip="183.6.7.91")
    response = client.get("/admin/api/ops/version-stats", headers=auth_headers)
    body = response.json()
    assert body["total"] == 2
    assert {item["version"] for item in body["versions"]} == {"1.4.2", "1.4.1"}
    assert {item["segment"] for item in body["ip_segments"]} == {"116.24.**.*", "183.6.**.*"}
    assert "116.24.31.55" not in response.text


def test_ops_endpoints_require_view_log(billing_engine, client, auth_headers):
    grant_permissions(billing_engine, TASK_ADMIN_ONLY)
    for path in ("/admin/api/ops/status", "/admin/api/ops/failures"):
        assert client.get(path, headers=auth_headers).status_code == 404


# ── 二、维护模式 ───────────────────────────────────────────

def test_maintenance_is_readable_without_login(client, super_account):
    response = client.get("/admin/api/maintenance")
    assert response.status_code == 200
    body = response.json()
    assert body["enabled"] is False
    assert body["notice"]
    assert body["can_edit"] is False
    assert "allow_list" not in body


def test_maintenance_shows_allow_list_to_a_logged_in_admin(client, auth_headers, super_account):
    body = client.get("/admin/api/maintenance", headers=auth_headers).json()
    assert body["allow_list"] == []
    assert body["can_edit"] is True
    assert [item["value"] for item in body["scopes"]] == ["all", "analysis", "trading"]
    assert body["viewer"]["email"] == SUPER_EMAIL


def test_maintenance_put_switches_on_and_leaves_an_audit_trail(client, auth_headers, super_account, billing_engine):
    response = client.put(
        "/admin/api/maintenance",
        json={
            "enabled": True,
            "started_at": "2026-11-01",
            "expected_end": "2026-11-01T23:30:00+08:00",
            "scope": "all",
            "allow_list": ["U-20260312-0042"],
            "notice": "今晚升级数据源，分析与盯盘暂停。",
        },
        headers=auth_headers,
    )
    assert response.status_code == 200
    state = response.json()["maintenance"]
    assert state["enabled"] is True
    assert state["allow_list"] == ["U-20260312-0042"]
    assert state["expected_end"] == "2026-11-01T23:30:00+08:00"
    row = store.fetch_one(
        "SELECT actor, before_json, after_json FROM admin_audit_log WHERE action = :action",
        {"action": "admin.maintenance.update"},
    )
    assert row["actor"] == SUPER_EMAIL
    assert json.loads(row["after_json"])["enabled"] is True
    log_row = store.fetch_one("SELECT source, message FROM system_log WHERE source = :source", {"source": "admin.maintenance"})
    assert "维护模式开启" in log_row["message"]


def test_maintenance_put_requires_super_admin(billing_engine, client, auth_headers):
    grant_permissions(billing_engine, SYS_CONFIG_ONLY)
    assert client.put("/admin/api/maintenance", json={"enabled": True}, headers=auth_headers).status_code == 404


def test_maintenance_rejects_bad_input(client, auth_headers, super_account):
    assert client.put("/admin/api/maintenance", json={"scope": "everything"}, headers=auth_headers).status_code == 400
    assert client.put("/admin/api/maintenance", json={"notice": "长" * 301}, headers=auth_headers).status_code == 400
    assert client.put("/admin/api/maintenance", json={"started_at": "今晚"}, headers=auth_headers).status_code == 400


def test_maintenance_state_stays_single_row(client, auth_headers, super_account, billing_engine):
    client.put("/admin/api/maintenance", json={"enabled": True}, headers=auth_headers)
    client.put("/admin/api/maintenance", json={"enabled": False}, headers=auth_headers)
    with billing_engine.begin() as conn:
        rows = conn.execute(text("SELECT COUNT(*) FROM maintenance_state")).fetchone()
    assert rows[0] == 1


def test_allow_list_accepts_comma_text_and_dedupes(client, auth_headers, super_account):
    body = client.put(
        "/admin/api/maintenance",
        json={"allow_list": "U-1, U-2 ,U-1"},
        headers=auth_headers,
    ).json()
    assert body["maintenance"]["allow_list"] == ["U-1", "U-2"]


def test_public_payload_never_leaks_the_allow_list(client, auth_headers, super_account):
    client.put("/admin/api/maintenance", json={"allow_list": ["U-secret-0001"]}, headers=auth_headers)
    raw = client.get("/admin/api/maintenance").text
    assert "U-secret-0001" not in raw
    assert "allow_list" not in raw


# ── 七、筛选时间区间：「至」端含当天整天 ──────────────────────

def _order_ids_in_range(engine, values):
    clauses: list[str] = []
    params: dict[str, Any] = {}
    filters.between(clauses, params, "created_at", values, "created_from", "created_to")
    sql = "SELECT id FROM payment_order"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    with engine.begin() as conn:
        return {row[0] for row in conn.execute(text(sql), params).fetchall()}


def test_between_to_date_covers_the_whole_day(billing_engine):
    """至端只给日期：当天 00:00 与 23:59 都要选中，次日 00:00 不选。"""
    start = insert_order(billing_engine, user_id="U-DAY-01", created_at="2026-11-22T00:00:00+00:00")
    end = insert_order(billing_engine, user_id="U-DAY-02", created_at="2026-11-22T23:59:59+00:00")
    insert_order(billing_engine, user_id="U-DAY-03", created_at="2026-11-23T00:00:00+00:00")

    assert _order_ids_in_range(billing_engine, {"created_to": "2026-11-22"}) == {start, end}
    assert _order_ids_in_range(billing_engine, {"created_from": "2026-11-22", "created_to": "2026-11-22"}) == {start, end}


def test_between_to_datetime_stays_literal(billing_engine):
    """至端带时间部分：仍按字面时刻比较，不扩成次日。"""
    before = insert_order(billing_engine, user_id="U-TIME-01", created_at="2026-11-22T11:59:00+00:00")
    insert_order(billing_engine, user_id="U-TIME-02", created_at="2026-11-22T12:01:00+00:00")

    assert _order_ids_in_range(billing_engine, {"created_to": "2026-11-22T12:00"}) == {before}


def test_between_without_bounds_adds_no_clause(billing_engine):
    clauses: list[str] = []
    params: dict[str, Any] = {}
    filters.between(clauses, params, "created_at", {}, "created_from", "created_to")
    assert clauses == [] and params == {}
