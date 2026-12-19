"""套餐与订阅验收：建表幂等、金额精度、改价不动历史订单、授予与撤销连带关盯盘、双权限点 AND。"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

import api.database as api_database
from admin import billing_schema, billing_store, plan_store, subscription_store

from admin_account_fixture import insert_user
from admin_billing_fixture import (
    SUPER_EMAIL,
    add_watch,
    billing_engine,
    client,
    grant_permissions,
    insert_order,
    insert_plan,
    insert_subscription,
    stamp,
    super_account,
    auth_headers,
    watch_flags,
)

EXPECTED_PLAN_COLUMNS = [
    "id",
    "name",
    "period_unit",
    "period_count",
    "price_cents",
    "sort_order",
    "enabled",
    "description",
    "created_at",
    "updated_at",
]
EXPECTED_SUBSCRIPTION_COLUMNS = [
    "id",
    "user_id",
    "plan_id",
    "status",
    "source",
    "started_at",
    "expires_at",
    "revoked_at",
    "created_at",
]

FINANCE_ONLY = json.dumps(["finance"])
FINANCE_AND_APPROVE = json.dumps(["finance", "approve"])


def operator_login(engine, permissions: str) -> None:
    """把超管那一行改成运营账号，权限点按传入值生效。"""
    grant_permissions(engine, permissions)


# ── 一、建表与幂等 ────────────────────────────────────────────────

def test_migration_creates_three_tables_and_all_columns(mysql_scratch):
    """直接调迁移：三张表、列名与索引一次到位。"""
    engine = mysql_scratch("billing-fresh")
    result = billing_schema.migrate(engine)
    assert result["created_tables"] == list(billing_schema.TABLES)
    assert result["columns"]["subscription_plan"] == EXPECTED_PLAN_COLUMNS
    assert result["columns"]["user_subscription"] == EXPECTED_SUBSCRIPTION_COLUMNS
    assert set(EXPECTED_SUBSCRIPTION_COLUMNS) <= set(result["columns"]["user_subscription"])
    assert "uk_order_idem" in result["indexes"]["payment_order"]


def test_migration_is_idempotent(mysql_scratch):
    engine = mysql_scratch("billing-idempotent")
    first = billing_schema.migrate(engine)
    second = billing_schema.migrate(engine)
    assert first["created_tables"] == list(billing_schema.TABLES)
    assert second["created_tables"] == []
    assert second["columns_added"] == {}
    assert second["indexes_created"] == []
    assert second["columns"] == first["columns"]


def index_columns(engine, table, name):
    """库内某个索引的列集与唯一性：按定义读数，不看名字。"""
    from sqlalchemy import inspect

    with engine.begin() as conn:
        for item in inspect(conn).get_indexes(table):
            if item["name"] == name:
                return tuple(item["column_names"]), bool(item["unique"])
    return None


#: 迁移前那张 ``payment_order``：键列是定长文本（MySQL 不接受 TEXT 直接进主键，1170）。
LEGACY_PAYMENT_ORDER_DDL = """CREATE TABLE payment_order (
    id VARCHAR(36) PRIMARY KEY,
    trade_id VARCHAR(64) NOT NULL,
    user_id VARCHAR(36) NOT NULL,
    amount_cents INTEGER NOT NULL,
    channel_txn_id VARCHAR(128))"""

OLD_IDEMPOTENCY_INDEX = """CREATE UNIQUE INDEX uk_order_idem
ON payment_order(trade_id, user_id, amount_cents, channel_txn_id)"""


def test_old_four_column_idempotency_index_is_rebuilt_by_definition(mysql_scratch):
    """旧库里的 4 列幂等键：名字一样、列集不一样，迁移必须删掉重建成 3 列。

    只按名字判存在时这里会静默空操作，待支付阶段的幂等键一直坏着，谁都收不到提示。
    """
    engine = mysql_scratch("billing-old")
    with engine.begin() as conn:
        conn.execute(text(LEGACY_PAYMENT_ORDER_DDL))
        conn.execute(text(OLD_IDEMPOTENCY_INDEX))
    assert index_columns(engine, "payment_order", "uk_order_idem") == (
        ("trade_id", "user_id", "amount_cents", "channel_txn_id"),
        True,
    )

    first = billing_schema.migrate(engine)
    assert index_columns(engine, "payment_order", "uk_order_idem") == (
        ("trade_id", "user_id", "amount_cents"),
        True,
    )
    assert first["indexes_rebuilt"] == ["uk_order_idem"]

    second = billing_schema.migrate(engine)
    assert second["indexes_rebuilt"] == []
    assert second["indexes_created"] == []
    assert index_columns(engine, "payment_order", "uk_order_idem") == (
        ("trade_id", "user_id", "amount_cents"),
        True,
    )


def test_idempotency_index_is_rebuilt_when_it_lost_the_unique_flag(mysql_scratch):
    """列集一样但不再是唯一索引：仍算定义不一致，迁移要把它改回唯一索引。"""
    engine = mysql_scratch("billing-notunique")
    with engine.begin() as conn:
        conn.execute(text(LEGACY_PAYMENT_ORDER_DDL))
        conn.execute(
            text("CREATE INDEX uk_order_idem ON payment_order(trade_id, user_id, amount_cents)")
        )
    assert index_columns(engine, "payment_order", "uk_order_idem") == (
        ("trade_id", "user_id", "amount_cents"),
        False,
    )

    result = billing_schema.migrate(engine)
    assert index_columns(engine, "payment_order", "uk_order_idem") == (
        ("trade_id", "user_id", "amount_cents"),
        True,
    )
    assert result["indexes_rebuilt"] == ["uk_order_idem"]


def test_fresh_database_gets_the_three_column_idempotency_index(billing_engine):
    """新建的库一次到位就是 3 列：与旧库升级后的定义同一个口径。"""
    assert index_columns(billing_engine, "payment_order", "uk_order_idem") == (
        ("trade_id", "user_id", "amount_cents"),
        True,
    )


class RecordingConnection:
    """只记语句的连接替身：索引比对要验的就是「发了哪些语句」。"""

    def __init__(self) -> None:
        from types import SimpleNamespace

        self.dialect = SimpleNamespace(name="mysql")
        self.statements = []

    def execute(self, clause):
        self.statements.append(str(clause))


IDEMPOTENCY_INDEX_DDL = (
    "CREATE UNIQUE INDEX uk_order_idem "
    "ON payment_order(trade_id, user_id, amount_cents)"
)


def test_unreadable_index_definition_is_rebuilt_instead_of_created(monkeypatch):
    """名字在、列集读不到：先删再按新定义建，不许拿一条裸 CREATE 去撞同名旧索引。"""
    conn = RecordingConnection()
    monkeypatch.setattr(
        billing_schema, "_index_state", lambda _conn, _table: {"uk_order_idem": None}
    )
    outcome = billing_schema._reconcile_index(conn, IDEMPOTENCY_INDEX_DDL)
    assert outcome == ("uk_order_idem", "rebuilt")
    assert conn.statements == [
        # 删索引的拼法是 MySQL 口径 ``DROP INDEX 名 ON 表``。
        "DROP INDEX uk_order_idem ON payment_order",
        "CREATE UNIQUE INDEX uk_order_idem ON payment_order"
        "(`trade_id`, `user_id`, `amount_cents`)",
    ]


class FailingConnection(RecordingConnection):
    """建索引语句一律抛错的连接替身：用来钉「已经存在」与「重建失败」两条路。"""

    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def execute(self, clause):
        sql = str(clause)
        if sql.upper().startswith("CREATE"):
            from sqlalchemy.exc import SQLAlchemyError

            raise SQLAlchemyError(self.message)
        self.statements.append(sql)


def test_index_that_reflection_misses_is_tolerated_not_fatal(monkeypatch):
    """反射漏读、库里已有同名索引：不把启动打崩，日志里写清「没法核对定义」。"""
    conn = FailingConnection("index uk_order_idem already exists")
    monkeypatch.setattr(billing_schema, "_index_state", lambda _conn, _table: {})
    assert billing_schema._reconcile_index(conn, IDEMPOTENCY_INDEX_DDL) == (
        "uk_order_idem",
        "unverified",
    )


def test_rebuild_failure_after_drop_is_loud(monkeypatch):
    """删掉旧索引后重建失败：错误信息必须写明「该唯一约束当前不存在」，不能只留一句「已重建」。"""
    conn = FailingConnection("(1061, \"Duplicate key name 'uk_order_idem'\")")
    monkeypatch.setattr(
        billing_schema, "_index_state", lambda _conn, _table: {"uk_order_idem": None}
    )
    with pytest.raises(billing_schema.BillingSchemaError) as caught:
        billing_schema._reconcile_index(conn, IDEMPOTENCY_INDEX_DDL)
    message = str(caught.value)
    assert "uk_order_idem" in message
    assert "该唯一约束当前不存在" in message
    assert conn.statements == ["DROP INDEX uk_order_idem ON payment_order"]


def test_reflection_failure_names_the_index(monkeypatch):
    """读不到现有定义时，错误信息点名索引与表，不停在「读不到索引定义」这种泛泛的话上。"""
    from fusion import db as fusion_db

    conn = RecordingConnection()

    def boom(_conn, _table):
        raise fusion_db.SchemaReflectionError("读不到 payment_order 的索引定义：OperationalError")

    monkeypatch.setattr(billing_schema, "_index_state", boom)
    with pytest.raises(billing_schema.BillingSchemaError) as caught:
        billing_schema._reconcile_index(conn, IDEMPOTENCY_INDEX_DDL)
    message = str(caught.value)
    assert "uk_order_idem" in message and "payment_order" in message
    assert conn.statements == []


def test_create_index_sql_quotes_columns_so_reserved_words_still_work(mysql_scratch):
    """列名一律加反引号：``key`` / ``rank`` 这类保留字裸写会被 MySQL 当关键字（1064）。

    探针表建在真 MySQL 上：反引号到底管不管用，只有 8.0 的解析器说了算。键列写定长文本，
    TEXT 列进索引 MySQL 直接报 1170。
    """
    sql = billing_schema._create_index_sql(
        "idx_probe_words", "probe_words", (("key", "rank"), False)
    )
    assert sql == "CREATE INDEX idx_probe_words ON probe_words(`key`, `rank`)"
    engine = mysql_scratch("probe-words")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE probe_words (`key` VARCHAR(64), `rank` INTEGER)"))
        conn.execute(text(sql))


def test_optional_annotations_resolve_at_runtime():
    """注解里写了 ``Optional`` 就必须导入它：运行时解析注解的工具不能踩 NameError。

    ``from __future__ import annotations`` 让注解变成惰性字符串，导入期不会报错，
    于是漏导入能一路活到 ``typing.get_type_hints`` 这类运行时解析的路径上。
    """
    import typing

    for name in ("_index_state", "_describe", "_reconcile_index"):
        typing.get_type_hints(getattr(billing_schema, name))


def test_index_state_keeps_names_whose_columns_cannot_be_read(monkeypatch):
    """读不到列集的索引仍留在状态里（值为 None）：不是「没有这个索引」的意思。"""
    class Inspector:
        def get_indexes(self, table):
            return [
                {"name": "uk_order_idem", "column_names": None},
                {"name": "idx_order_user", "column_names": ["user_id"], "unique": False},
                {"name": "", "column_names": ["x"], "unique": False},
            ]

        def get_unique_constraints(self, table):
            return []

    monkeypatch.setattr(billing_schema, "inspect", lambda _conn: Inspector())
    assert billing_schema._index_state(object(), "payment_order") == {
        "uk_order_idem": None,
        "idx_order_user": (("user_id",), False),
    }


class TwoRouteInspector:
    """反射替身：索引一路给 ``indexes``，唯一约束一路给 ``uniques``。"""

    def __init__(self, indexes, uniques) -> None:
        self._indexes = indexes
        self._uniques = uniques

    def get_indexes(self, table):
        return list(self._indexes)

    def get_unique_constraints(self, table):
        return list(self._uniques)


def test_index_state_merges_the_unique_constraint_route(monkeypatch):
    """只出现在唯一约束一路的索引也算「库里已有」，等价成（列集, unique=True）。"""
    inspector = TwoRouteInspector(
        indexes=[{"name": "idx_order_user", "column_names": ["user_id"], "unique": False}],
        uniques=[{"name": "uk_order_idem", "column_names": ["trade_id", "user_id", "amount_cents"]}],
    )
    monkeypatch.setattr(billing_schema, "inspect", lambda _conn: inspector)
    assert billing_schema._index_state(object(), "payment_order") == {
        "idx_order_user": (("user_id",), False),
        "uk_order_idem": (("trade_id", "user_id", "amount_cents"), True),
    }


def test_unknown_definition_wins_over_the_other_route(monkeypatch):
    """两路都有这个名字、其中一路读不到列集：结果仍是「定义不明」，走重建，不替它圆场。

    拿另一条路读到的列集补上，等于把「不知道」说成「知道」：列集万一真不一样，
    比对会判成一致、坏索引就一直坏着。
    """
    cases = [
        (
            [{"name": "uk_order_idem", "column_names": ["trade_id"], "unique": True}],
            [{"name": "uk_order_idem", "column_names": None}],
        ),
        (
            [{"name": "uk_order_idem", "column_names": None}],
            [{"name": "uk_order_idem", "column_names": ["trade_id"]}],
        ),
    ]
    for indexes, uniques in cases:
        monkeypatch.setattr(
            billing_schema,
            "inspect",
            lambda _conn, i=indexes, u=uniques: TwoRouteInspector(i, u),
        )
        assert billing_schema._index_state(object(), "payment_order") == {"uk_order_idem": None}


def test_one_name_with_two_different_definitions_stops_the_migration(monkeypatch):
    """两路读到的同名定义不一致：报错停手，不按其中一条去建或去删。"""
    inspector = TwoRouteInspector(
        indexes=[
            {
                "name": "uk_order_idem",
                "column_names": ["trade_id", "user_id", "amount_cents", "channel_txn_id"],
                "unique": True,
            }
        ],
        uniques=[{"name": "uk_order_idem", "column_names": ["trade_id", "user_id", "amount_cents"]}],
    )
    monkeypatch.setattr(billing_schema, "inspect", lambda _conn: inspector)
    conn = RecordingConnection()
    with pytest.raises(billing_schema.BillingSchemaError) as caught:
        billing_schema._reconcile_index(conn, IDEMPOTENCY_INDEX_DDL)
    message = str(caught.value)
    assert "uk_order_idem" in message and "payment_order" in message
    assert "停手" in message
    assert "channel_txn_id" in message
    assert conn.statements == []


class RecordingRealConnection:
    """真连接外面套一层只记语句：反射仍走包着的这条真连接。"""

    def __init__(self, conn) -> None:
        self.conn = conn
        self.dialect = conn.dialect
        self.statements = []

    def execute(self, clause):
        self.statements.append(str(clause))
        return self.conn.execute(clause)


class _ConstraintOnlyInspector:
    """只从唯一约束一路看得见索引的反射替身：``get_indexes()`` 一条都不给。"""

    def get_indexes(self, _table):
        return []

    def get_unique_constraints(self, _table):
        return [
            {"name": "uk_order_idem", "column_names": ["trade_id", "user_id", "amount_cents"]}
        ]


def test_unique_constraint_seen_only_by_the_constraint_route_is_skipped(monkeypatch, mysql_scratch):
    """只有唯一约束一路读得到的索引：迁移识别为已存在且定义一致，一条语句都不发。"""
    engine = mysql_scratch("billing-constraint-only")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE payment_order (id VARCHAR(36) PRIMARY KEY, trade_id VARCHAR(64) NOT NULL,"
                " user_id VARCHAR(64) NOT NULL, amount_cents INT NOT NULL,"
                " CONSTRAINT uk_order_idem UNIQUE (trade_id, user_id, amount_cents))"
            )
        )
    with engine.begin() as raw:
        recorded = RecordingRealConnection(raw)
        monkeypatch.setattr(billing_schema, "inspect", lambda _conn: _ConstraintOnlyInspector())
        assert billing_schema._reconcile_index(recorded, IDEMPOTENCY_INDEX_DDL) == (
            "uk_order_idem",
            "present",
        )
        assert recorded.statements == []


def test_index_reading_uses_the_same_merged_state_as_the_decision(mysql_scratch):
    """迁移结束的索引名读数与存在性判断同一个口径：唯一约束一路可见的也算已建。

    读数要是还只走一条路，报告里就会写「幂等键索引不在」，而它其实在——比判错更坏的是
    报告让人以为没事，或者反过来让人以为有事。
    """
    engine = mysql_scratch("billing-index-merged")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE payment_order (id VARCHAR(36) PRIMARY KEY, trade_id VARCHAR(64) NOT NULL,"
                " user_id VARCHAR(64) NOT NULL, amount_cents INT NOT NULL,"
                " CONSTRAINT uk_order_idem UNIQUE (trade_id, user_id, amount_cents))"
            )
        )
    result = billing_schema.migrate(engine)
    assert "uk_order_idem" in result["indexes"]["payment_order"]
    assert "uk_order_idem" not in result["indexes_created"]
    assert result["indexes_rebuilt"] == []


def test_second_run_on_a_live_database_adds_nothing(billing_engine):
    result = billing_schema.migrate(billing_engine)
    assert result["created_tables"] == []
    assert result["columns_added"] == {}
    assert result["indexes_created"] == []


def test_migration_adds_missing_columns_to_an_existing_table(billing_engine):
    with billing_engine.begin() as conn:
        conn.execute(text("DROP TABLE user_subscription"))
        conn.execute(
            text("CREATE TABLE user_subscription (id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(36) NOT NULL)")
        )
    result = billing_schema.migrate(billing_engine)
    assert "user_subscription" not in result["created_tables"]
    assert sorted(result["columns_added"]["user_subscription"]) == sorted(
        [name for name in EXPECTED_SUBSCRIPTION_COLUMNS if name not in ("id", "user_id")]
    )


def test_service_startup_builds_the_three_tables(monkeypatch, mysql_scratch):
    engine = mysql_scratch("billing-startup")
    monkeypatch.setattr(api_database, "engine", engine)
    monkeypatch.setattr(api_database, "_migrate_tokens_to_hashed", lambda: None)
    monkeypatch.setattr(api_database, "_migrate_api_keys_reencrypt", lambda: None)
    api_database.init_db()
    assert billing_schema.is_ready(engine) is True


# ── 二、套餐与金额 ───────────────────────────────────────────────

def test_plan_price_is_stored_and_returned_in_cents(billing_engine, client, auth_headers):
    response = client.post(
        "/admin/api/plans",
        headers=auth_headers,
        json={"name": "月付套餐", "period_unit": "month", "period_count": 1, "price_cents": 1999, "sort_order": 1},
    )
    assert response.status_code == 201
    plan = response.json()["plan"]
    assert plan["price_cents"] == 1999
    assert plan["period_days"] == 30
    listed = client.get("/admin/api/plans", headers=auth_headers).json()
    assert listed["items"][0]["price_cents"] == 1999


def test_float_price_is_rejected(billing_engine, client, auth_headers):
    response = client.post(
        "/admin/api/plans",
        headers=auth_headers,
        json={"name": "月付套餐", "period_unit": "month", "price_cents": 19.99},
    )
    assert response.status_code == 422
    with billing_engine.begin() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM subscription_plan")).scalar() == 0


def test_unknown_period_unit_is_rejected(billing_engine, client, auth_headers):
    response = client.post(
        "/admin/api/plans",
        headers=auth_headers,
        json={"name": "周付套餐", "period_unit": "week", "price_cents": 999},
    )
    assert response.status_code == 400


def test_price_change_keeps_existing_orders(billing_engine, client, auth_headers):
    plan_id = insert_plan(billing_engine, price_cents=1999)
    user_id = insert_user(billing_engine)
    order_id = insert_order(billing_engine, user_id=user_id, plan_id=plan_id, amount_cents=1999)
    response = client.patch(f"/admin/api/plans/{plan_id}", headers=auth_headers, json={"price_cents": 2999})
    assert response.status_code == 200
    assert response.json()["plan"]["price_cents"] == 2999
    with billing_engine.begin() as conn:
        amount = conn.execute(text("SELECT amount_cents FROM payment_order WHERE id = :id"), {"id": order_id}).scalar()
    assert int(amount) == 1999


def test_toggle_off_keeps_the_plan_in_the_list(billing_engine, client, auth_headers):
    plan_id = insert_plan(billing_engine)
    response = client.post(f"/admin/api/plans/{plan_id}/toggle", headers=auth_headers, json={"enabled": False})
    assert response.status_code == 200
    assert response.json()["plan"]["enabled"] is False
    listed = client.get("/admin/api/plans", headers=auth_headers).json()["items"]
    assert [item["id"] for item in listed] == [plan_id]
    assert listed[0]["enabled"] is False


def test_plan_without_delete_endpoint(billing_engine, client, auth_headers):
    plan_id = insert_plan(billing_engine)
    assert client.delete(f"/admin/api/plans/{plan_id}", headers=auth_headers).status_code == 405


def test_plans_list_is_login_only(billing_engine, client, auth_headers):
    insert_plan(billing_engine)
    operator_login(billing_engine, json.dumps(["view_log"]))
    assert client.get("/admin/api/plans", headers=auth_headers).status_code == 200
    assert client.post("/admin/api/plans", headers=auth_headers, json={"name": "x", "period_unit": "day", "price_cents": 1}).status_code == 404


# ── 三、订阅列表与筛选 ──────────────────────────────────────────

def test_subscription_list_joins_user_and_plan(billing_engine, client, auth_headers):
    plan_id = insert_plan(billing_engine, name="季付套餐", price_cents=199900)
    user_id = insert_user(billing_engine, email="chen@example.com")
    insert_subscription(billing_engine, user_id=user_id, plan_id=plan_id)
    body = client.get("/admin/api/subscriptions", headers=auth_headers).json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["email"] == "chen@example.com"
    assert item["plan_name"] == "季付套餐"
    assert item["plan_price_cents"] == 199900
    assert item["status"] == "active"


def test_subscription_status_filter_counts_expired_rows_as_expired(billing_engine, client, auth_headers):
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine)
    insert_subscription(billing_engine, user_id=user_id, plan_id=plan_id, status="active", expires_at=stamp(-1))
    insert_subscription(billing_engine, user_id=user_id, plan_id=plan_id, status="active", expires_at=stamp(3))
    expired = client.get("/admin/api/subscriptions?status=expired", headers=auth_headers).json()
    active = client.get("/admin/api/subscriptions?status=active", headers=auth_headers).json()
    assert expired["total"] == 1
    assert active["total"] == 1
    assert expired["items"][0]["status"] == "expired"
    assert expired["items"][0]["status_label"] == "已到期"


def test_subscription_email_filter_unknown_user_returns_nothing(billing_engine, client, auth_headers):
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine, email="lily@example.com")
    insert_subscription(billing_engine, user_id=user_id, plan_id=plan_id)
    assert client.get("/admin/api/subscriptions?email=lily@example.com", headers=auth_headers).json()["total"] == 1
    assert client.get("/admin/api/subscriptions?email=nobody@example.com", headers=auth_headers).json()["total"] == 0


# ── 四、手动授予 ────────────────────────────────────────────────

def test_grant_supersedes_the_previous_active_subscription(billing_engine, client, auth_headers):
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine, email="lily@example.com")
    old = insert_subscription(billing_engine, user_id=user_id, plan_id=plan_id)
    response = client.post(
        "/admin/api/subscriptions/grant",
        headers=auth_headers,
        json={"email": "lily@example.com", "plan_id": plan_id, "source": "grant", "note": "客服补偿"},
    )
    assert response.status_code == 201
    granted = response.json()["subscription"]
    assert granted["source"] == "grant"
    assert granted["status"] == "active"
    assert granted["superseded"] == 1
    assert subscription_store.get_subscription(old)["status"] == "expired"
    with billing_engine.begin() as conn:
        audit = conn.execute(
            text("SELECT actor, after_json FROM admin_audit_log WHERE action = 'admin.subscriptions.grant'")
        ).fetchall()
    assert audit and audit[0][0] == SUPER_EMAIL
    assert "客服补偿" in audit[0][1]


def test_grant_supersedes_by_parsed_expiry_across_stored_formats(billing_engine, monkeypatch):
    """到期判断按时间算：``+00:00`` / ``Z`` / 带空格三种写法混存时结果一致。

    旧实现拿 ``expires_at`` 与 ``:now`` 直接做字符串比较：同一时刻写成 ``Z`` 会排在
    ``+00:00`` 后面，带空格的写法又排在 ``T`` 前面，于是「已经到期」与「仍然生效」会被
    日期串的写法决定，而不是时间本身。
    """
    fixed = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(subscription_store, "_now", lambda: fixed)
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine, email="format@example.com")
    later = fixed + timedelta(hours=1)

    expired = [
        insert_subscription(billing_engine, user_id=user_id, plan_id=plan_id, expires_at=value)
        for value in (
            fixed.isoformat(),
            fixed.isoformat().replace("+00:00", "Z"),
            fixed.strftime("%Y-%m-%d %H:%M:%S"),
        )
    ]
    live = [
        insert_subscription(billing_engine, user_id=user_id, plan_id=plan_id, expires_at=value)
        for value in (
            later.isoformat(),
            later.isoformat().replace("+00:00", "Z"),
            later.strftime("%Y-%m-%d %H:%M:%S"),
        )
    ]

    granted = subscription_store.grant_subscription(
        email="format@example.com", plan_id=plan_id, engine=billing_engine
    )
    assert granted["superseded"] == len(live)

    placeholders = ", ".join(f":id_{index}" for index in range(len(expired) + len(live)))
    with billing_engine.begin() as conn:
        rows = conn.execute(
            text(f"SELECT id, status FROM user_subscription WHERE id IN ({placeholders})"),
            {f"id_{index}": value for index, value in enumerate(expired + live)},
        ).fetchall()
    statuses = {str(row[0]): str(row[1]) for row in rows}
    assert {statuses[item] for item in expired} == {"active"}
    assert {statuses[item] for item in live} == {"expired"}


def test_grant_rejects_unknown_email_and_paid_source(billing_engine, client, auth_headers):
    plan_id = insert_plan(billing_engine)
    missing = client.post(
        "/admin/api/subscriptions/grant", headers=auth_headers, json={"email": "nobody@example.com", "plan_id": plan_id}
    )
    assert missing.status_code == 400
    user_id = insert_user(billing_engine, email="chen@example.com")
    paid = client.post(
        "/admin/api/subscriptions/grant",
        headers=auth_headers,
        json={"email": "chen@example.com", "plan_id": plan_id, "source": "paid"},
    )
    assert paid.status_code == 400
    assert insert_subscription(billing_engine, user_id=user_id, plan_id=plan_id)


def test_grant_needs_both_finance_and_approve(billing_engine, client, auth_headers):
    plan_id = insert_plan(billing_engine)
    insert_user(billing_engine, email="chen@example.com")
    operator_login(billing_engine, FINANCE_ONLY)
    payload = {"email": "chen@example.com", "plan_id": plan_id}
    assert client.post("/admin/api/subscriptions/grant", headers=auth_headers, json=payload).status_code == 404


# ── 五、撤销连带关盯盘 ──────────────────────────────────────────

def test_revoke_turns_every_watch_switch_off(billing_engine, client, auth_headers):
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine)
    subscription_id = insert_subscription(billing_engine, user_id=user_id, plan_id=plan_id)
    add_watch(billing_engine, user_id, "600519")
    add_watch(billing_engine, user_id, "000001")
    add_watch(billing_engine, "another-user", "600519")
    response = client.post(
        f"/admin/api/subscriptions/{subscription_id}/revoke", headers=auth_headers, json={"reason": "用户申请退款"}
    )
    assert response.status_code == 200
    body = response.json()["subscription"]
    assert body["status"] == "revoked"
    assert body["watches_disabled"] == 2
    assert watch_flags(billing_engine, user_id) == {"000001": 0, "600519": 0}
    assert watch_flags(billing_engine, "another-user") == {"600519": 1}


def test_revoke_needs_a_reason_and_refuses_the_second_call(billing_engine, client, auth_headers):
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine)
    subscription_id = insert_subscription(billing_engine, user_id=user_id, plan_id=plan_id)
    assert client.post(f"/admin/api/subscriptions/{subscription_id}/revoke", headers=auth_headers, json={"reason": " "}).status_code == 400
    assert client.post(f"/admin/api/subscriptions/{subscription_id}/revoke", headers=auth_headers, json={"reason": "退款"}).status_code == 200
    again = client.post(f"/admin/api/subscriptions/{subscription_id}/revoke", headers=auth_headers, json={"reason": "退款"})
    assert again.status_code == 400
    assert "已撤销" in again.json()["detail"]


def test_concurrent_revoke_of_the_same_subscription_succeeds_once(billing_engine, monkeypatch):
    """两条线程同时撤销同一订阅：只有一条真正改到行，另一条拿「已撤销」。

    两条事务都在改行之前读到了同一份 ``status='active'`` 快照；撤销若只信事务外
    读到的那一行，两条都会往下走。现在更新语句带 ``status IN ('active','expired')``
    条件，第二条受影响行数为 0，按「已撤销」拒绝。
    """
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine)
    subscription_id = insert_subscription(billing_engine, user_id=user_id, plan_id=plan_id)
    add_watch(billing_engine, user_id, "600519")

    barrier = threading.Barrier(2)
    original = subscription_store._revoke_row

    def rendezvous(*args, **kwargs):
        # 两条线程都读完同一行之后再放行，把原来的 check-then-act 窗口固定下来。
        barrier.wait(timeout=10)
        return original(*args, **kwargs)

    monkeypatch.setattr(subscription_store, "_revoke_row", rendezvous)

    def attempt(_index):
        try:
            return subscription_store.revoke_subscription(
                subscription_id, "并发撤销", engine=billing_engine
            )
        except Exception as exc:  # noqa: BLE001 - 用例要分拣成功结果与「已撤销」
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, range(2)))

    succeeded = [item for item in outcomes if isinstance(item, dict)]
    refused = [item for item in outcomes if isinstance(item, billing_store.InvalidPayload)]
    assert len(succeeded) == 1
    assert len(refused) == 1
    assert str(refused[0]) == subscription_store.ALREADY_REVOKED
    assert succeeded[0]["watches_disabled"] == 1
    assert subscription_store.get_subscription(subscription_id, engine=billing_engine)["status"] == "revoked"
    assert watch_flags(billing_engine, user_id) == {"600519": 0}


def test_revoke_for_plan_counts_are_the_same_on_both_connection_routes(billing_engine):
    """外部连接分支与内部事务分支：撤销条数与关盯盘数走同一套计数。"""
    def seed(email):
        plan_id = insert_plan(billing_engine)
        user_id = insert_user(billing_engine, email=email)
        subscriptions = [
            insert_subscription(billing_engine, user_id=user_id, plan_id=plan_id),
            insert_subscription(billing_engine, user_id=user_id, plan_id=plan_id),
        ]
        add_watch(billing_engine, user_id, "600519")
        add_watch(billing_engine, user_id, "000001")
        return user_id, plan_id, subscriptions

    inner_user, inner_plan, inner_subs = seed("inner@example.com")
    inner = subscription_store.revoke_for_plan(inner_user, inner_plan, "退款", engine=billing_engine)

    outer_user, outer_plan, outer_subs = seed("outer@example.com")
    with billing_engine.begin() as conn:
        outer = subscription_store.revoke_for_plan(
            outer_user, outer_plan, "退款", connection=conn
        )

    assert sorted(inner["revoked"]) == sorted(inner_subs)
    assert sorted(outer["revoked"]) == sorted(outer_subs)
    assert (len(inner["revoked"]), inner["watches_disabled"]) == (
        len(outer["revoked"]), outer["watches_disabled"]
    )
    assert inner["watches_disabled"] == outer["watches_disabled"] == 2
    assert watch_flags(billing_engine, inner_user) == {"000001": 0, "600519": 0}
    assert watch_flags(billing_engine, outer_user) == {"000001": 0, "600519": 0}


def test_revoke_counts_only_rows_the_conditional_update_hit(monkeypatch):
    """受影响行数为 0 的候选行不计入撤销条数，也不去关它的盯盘开关。"""
    class Result:
        def __init__(self, rowcount):
            self.rowcount = rowcount

    class Connection:
        def execute(self, clause, params=None):
            return Result(0 if params["id"] == "SUB-GONE" else 1)

    monkeypatch.setattr(subscription_store, "_disable_watches", lambda _conn, _user: 1)
    rows = [
        {"id": "SUB-GONE", "user_id": "u", "status": "active", "expires_at": "2099-01-01T00:00:00Z"},
        {"id": "SUB-LIVE", "user_id": "u", "status": "active", "expires_at": "2099-01-01T00:00:00Z"},
    ]
    outcome = subscription_store._revoke_active_rows(
        Connection(), rows, "退款", "2026-01-01T00:00:00+00:00"
    )
    assert outcome == {"revoked": ["SUB-LIVE"], "watches_disabled": 1}


# ── 六、双权限点 AND ───────────────────────────────────────────

def test_orders_need_finance_and_approve_together(billing_engine, client, auth_headers):
    operator_login(billing_engine, FINANCE_ONLY)
    response = client.get("/admin/api/orders", headers=auth_headers)
    assert response.status_code == 404
    assert response.status_code != 403
    operator_login(billing_engine, FINANCE_AND_APPROVE)
    assert client.get("/admin/api/orders", headers=auth_headers).status_code == 200


def test_subscriptions_need_finance_and_approve_together(billing_engine, client, auth_headers):
    operator_login(billing_engine, FINANCE_ONLY)
    assert client.get("/admin/api/subscriptions", headers=auth_headers).status_code == 404
    operator_login(billing_engine, json.dumps(["approve"]))
    assert client.get("/admin/api/subscriptions", headers=auth_headers).status_code == 404
    operator_login(billing_engine, FINANCE_AND_APPROVE)
    assert client.get("/admin/api/subscriptions", headers=auth_headers).status_code == 200


# ── 七、用户详情复用新表 ───────────────────────────────────────

def test_user_detail_reads_the_subscription_section_with_the_new_columns(billing_engine, client, auth_headers):
    plan_id = insert_plan(billing_engine)
    user_id = insert_user(billing_engine, email="ma@example.com")
    started = stamp(-2)
    expires = stamp(28)
    insert_subscription(billing_engine, user_id=user_id, plan_id=plan_id, started_at=started, expires_at=expires)
    body = client.get(f"/admin/api/users/{user_id}", headers=auth_headers).json()
    assert body["subscription"]["available"] is True
    assert body["subscription"]["status"] == "active"
    assert body["subscription"]["start_at"] == started
    assert body["subscription"]["end_at"] == expires


def test_plan_store_period_days_conversion():
    assert plan_store.period_days("day", 7) == 7
    assert plan_store.period_days("month", 3) == 90
    assert plan_store.period_days("year", 1) == 365
    with pytest.raises(plan_store.InvalidPayload):
        plan_store.period_days("week", 1)
