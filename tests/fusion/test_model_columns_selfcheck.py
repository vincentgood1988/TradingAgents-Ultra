"""启动自检补列的用例：模型有列、实表缺列时自动补齐，且幂等。"""

from __future__ import annotations

import logging

import pytest
from sqlalchemy import event, text

from api import database
from api.database import Base, ModelSchemaError, ensure_model_columns

USERS_TABLE = "users"
MISSING_USER_COLUMN = "commission_ratio_bp_override"


def _columns(engine, table: str) -> list:
    """表里实际的列，按库里的顺序。"""
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :table "
                "ORDER BY ordinal_position"
            ),
            {"table": table},
        )
        return [row[0] for row in rows]


def _column_type(engine, table: str, column: str) -> str:
    with engine.begin() as conn:
        return conn.execute(
            text(
                "SELECT column_type FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :table "
                "AND column_name = :column"
            ),
            {"table": table, "column": column},
        ).scalar_one()


def _alter_statements(engine):
    """监听引擎发出的 SQL，返回收集列表；用例自己负责摘监听。"""
    statements: list = []

    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    return statements, _record


def _drop_column(engine, table: str, column: str) -> None:
    with engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE `{table}` DROP COLUMN `{column}`"))


def test_missing_column_is_added_with_model_type(mysql_scratch, caplog):
    """模型有列、实表缺列 → 自动补上，列存在、类型正确，日志点名 表.列。"""
    caplog.set_level(logging.INFO, logger="api.database")
    engine = mysql_scratch("e1-add")
    Base.metadata.create_all(bind=engine)
    _drop_column(engine, USERS_TABLE, MISSING_USER_COLUMN)
    assert MISSING_USER_COLUMN not in _columns(engine, USERS_TABLE)

    added = ensure_model_columns(engine)

    assert added == {USERS_TABLE: [MISSING_USER_COLUMN]}
    assert MISSING_USER_COLUMN in _columns(engine, USERS_TABLE)
    # 模型是 Integer，MySQL 上编译出来是 INT / INTEGER 家族。
    assert _column_type(engine, USERS_TABLE, MISSING_USER_COLUMN).lower().startswith("int")
    assert "users.commission_ratio_bp_override" in caplog.text


def test_existing_column_is_not_alter_ed_again(mysql_scratch):
    """列已存在 → 不重复 ALTER，不报错。"""
    engine = mysql_scratch("e1-present")
    Base.metadata.create_all(bind=engine)
    _drop_column(engine, USERS_TABLE, MISSING_USER_COLUMN)
    ensure_model_columns(engine)

    statements, listener = _alter_statements(engine)
    try:
        added = ensure_model_columns(engine)
    finally:
        event.remove(engine, "before_cursor_execute", listener)

    assert added == {}
    assert [sql for sql in statements if sql.lstrip().upper().startswith("ALTER TABLE")] == []


def test_alter_failure_names_table_column_and_type(mysql_scratch):
    """补列失败 → 抛错，消息含表名、列名与类型，不静默跳过。"""
    engine = mysql_scratch("e1-fail")
    Base.metadata.create_all(bind=engine)
    # 造一个「同名不同大小写」的列：MySQL 列名大小写不敏感，反射回来的是大写名，
    # 自检按模型的小写名判成缺列，ALTER 撞上已存在列，走失败分支。
    _drop_column(engine, USERS_TABLE, MISSING_USER_COLUMN)
    with engine.begin() as conn:
        conn.execute(
            text(f"ALTER TABLE `{USERS_TABLE}` ADD COLUMN `{MISSING_USER_COLUMN.upper()}` INTEGER")
        )

    with pytest.raises(ModelSchemaError) as excinfo:
        ensure_model_columns(engine)

    message = str(excinfo.value)
    assert USERS_TABLE in message
    assert MISSING_USER_COLUMN in message
    assert "INTEGER" in message.upper()


def test_self_check_is_idempotent_across_all_model_tables(mysql_scratch):
    """连跑两次：第一次补齐，第二次一条 ALTER 都不发，列集合不变；覆盖非 users 表。"""
    engine = mysql_scratch("e1-idem")
    Base.metadata.create_all(bind=engine)
    _drop_column(engine, USERS_TABLE, MISSING_USER_COLUMN)
    _drop_column(engine, "reports", "confidence")

    first = ensure_model_columns(engine)

    assert first[USERS_TABLE] == [MISSING_USER_COLUMN]
    assert "confidence" in first["reports"]
    columns_after_first = {
        table: _columns(engine, table) for table in ("users", "reports")
    }

    statements, listener = _alter_statements(engine)
    try:
        second = ensure_model_columns(engine)
    finally:
        event.remove(engine, "before_cursor_execute", listener)

    assert second == {}
    assert [sql for sql in statements if sql.lstrip().upper().startswith("ALTER TABLE")] == []
    assert {table: _columns(engine, table) for table in ("users", "reports")} == columns_after_first


def test_init_db_repairs_a_production_shaped_users_table(mysql_scratch, monkeypatch):
    """端到端：按 init.sql 建好的 27 列库删成线上形态（26 列），真实 init_db() 修回 27 列。"""
    from tests.fusion.conftest import install_init_sql

    engine = mysql_scratch("e1-e2e")
    install_init_sql(engine)
    _drop_column(engine, USERS_TABLE, MISSING_USER_COLUMN)
    assert len(_columns(engine, USERS_TABLE)) == 26
    assert MISSING_USER_COLUMN not in _columns(engine, USERS_TABLE)

    monkeypatch.setattr(database, "engine", engine)
    statements, listener = _alter_statements(engine)
    try:
        database.init_db()
        first = [
            sql for sql in statements
            if sql.lstrip().upper().startswith("ALTER TABLE") and MISSING_USER_COLUMN.upper() in sql.upper()
        ]
        statements.clear()
        database.init_db()
        second = [
            sql for sql in statements
            if sql.lstrip().upper().startswith("ALTER TABLE") and MISSING_USER_COLUMN.upper() in sql.upper()
        ]
    finally:
        event.remove(engine, "before_cursor_execute", listener)

    assert len(first) == 1
    assert MISSING_USER_COLUMN in first[0]
    assert "INTEGER" in first[0].upper()
    assert second == []
    assert len(_columns(engine, USERS_TABLE)) == 27
    assert MISSING_USER_COLUMN in _columns(engine, USERS_TABLE)


def test_init_db_runs_model_column_self_check(monkeypatch):
    """启动流程真的接上了自检：``init_db`` 会调用它。"""
    calls: list = []
    monkeypatch.setattr(database.Base.metadata, "create_all", lambda *args, **kwargs: None)
    monkeypatch.setattr(database, "ensure_model_columns", lambda: calls.append("selfcheck"))
    for name in (
        "migrate_billing_tables",
        "migrate_wallet_tables",
        "migrate_realname_tables",
        "migrate_ops_tables",
        "ensure_user_fusion_prefs_schema",
        "_migrate_tokens_to_hashed",
        "_migrate_api_keys_reencrypt",
    ):
        monkeypatch.setattr(database, name, lambda *args, **kwargs: None)

    database.init_db()

    assert calls == ["selfcheck"]
