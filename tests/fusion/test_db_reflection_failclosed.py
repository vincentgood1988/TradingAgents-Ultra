"""反射读不到时必须报错停手：不许把「读不到」当成「没有」。

对照组同样要有：表确实不存在时，读端照旧把整表报成缺列，不能因为这次收紧就变成抛错。
"""

from __future__ import annotations

import pytest
from sqlalchemy import inspect, text

from admin import billing_schema, table_schema
from fusion import db as fusion_db

DDL = "CREATE TABLE IF NOT EXISTS probe_table (id INTEGER PRIMARY KEY, name TEXT)"
TABLES = ("probe_table",)


@pytest.fixture
def engine(mysql_scratch):
    return mysql_scratch("db-reflection")


@pytest.fixture
def blind_inspector(monkeypatch):
    """整体读不到：任何一次结构查询都在反射这一步炸掉。"""

    def broken(connection):
        raise RuntimeError("驱动读不到结构")

    monkeypatch.setattr(fusion_db, "inspect", broken)
    return broken


def test_table_names_raises_instead_of_returning_empty(engine, blind_inspector):
    with engine.begin() as conn:
        with pytest.raises(fusion_db.SchemaReflectionError):
            fusion_db.table_names(conn)


def test_table_exists_raises_instead_of_returning_false(engine, blind_inspector):
    with engine.begin() as conn:
        with pytest.raises(fusion_db.SchemaReflectionError):
            fusion_db.table_exists(conn, "probe_table")


def test_column_names_raises_instead_of_returning_empty(engine, blind_inspector):
    with engine.begin() as conn:
        with pytest.raises(fusion_db.SchemaReflectionError):
            fusion_db.column_names(conn, "probe_table")


def test_index_names_raises_instead_of_returning_empty(engine, blind_inspector):
    with engine.begin() as conn:
        with pytest.raises(fusion_db.SchemaReflectionError):
            fusion_db.index_names(conn, "probe_table")


def test_migrate_stops_instead_of_building_tables(engine, blind_inspector):
    with pytest.raises(table_schema.TableSchemaError):
        table_schema.migrate(engine, DDL, TABLES)
    with engine.begin() as conn:
        assert "probe_table" not in set(inspect(conn).get_table_names())


def test_billing_migrate_stops_instead_of_building_tables(engine, blind_inspector):
    with pytest.raises(billing_schema.BillingSchemaError):
        billing_schema.migrate(engine)
    with engine.begin() as conn:
        assert inspect(conn).get_table_names() == []


def test_absent_table_is_still_answered_by_the_presence_check(engine):
    """表确实不存在时，「有没有这张表」照旧答得出来，问列与索引也是空表——都是「没有」，不是「读不到」。"""
    assert table_schema.missing_columns(engine, DDL, TABLES) == {"probe_table": ["id", "name"]}
    with engine.begin() as conn:
        assert fusion_db.table_exists(conn, "probe_table") is False
        assert fusion_db.column_names(conn, "probe_table") == []
        assert fusion_db.index_names(conn, "probe_table") == []


def test_missing_table_is_answered_without_raising(engine):
    """NoSuchTableError 是「这张表确实不存在」的正常信号：建表前的判断不能被它打断。"""
    with engine.begin() as conn:
        conn.execute(text(DDL))
        assert fusion_db.table_exists(conn, "probe_table") is True
        assert fusion_db.column_names(conn, "probe_table") == ["id", "name"]
        assert fusion_db.table_exists(conn, "not_created_yet") is False
        assert fusion_db.column_names(conn, "not_created_yet") == []
        assert fusion_db.index_names(conn, "not_created_yet") == []


def test_a_view_is_not_counted_as_a_table(engine):
    """只认表：同名视图不算「表已存在」，建表前的判断不会因此跳过建表。"""
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE base (id INTEGER PRIMARY KEY)"))
        conn.execute(text("CREATE VIEW base_view AS SELECT id FROM base"))
        assert fusion_db.table_exists(conn, "base") is True
        assert fusion_db.table_exists(conn, "base_view") is False
        assert fusion_db.table_exists(conn, "not_created_yet") is False


def test_connection_level_failure_still_raises(engine, monkeypatch):
    """连接断、权限不足这类「读不到」照旧抛错：fail-closed 不因为放开表不存在而退化。"""
    from sqlalchemy.exc import OperationalError

    def connection_gone(connection):
        raise OperationalError(
            "PRAGMA table_info(probe_table)", {}, RuntimeError("server has gone away")
        )

    monkeypatch.setattr(fusion_db, "inspect", connection_gone)
    with engine.begin() as conn:
        with pytest.raises(fusion_db.SchemaReflectionError):
            fusion_db.column_names(conn, "probe_table")
        with pytest.raises(fusion_db.SchemaReflectionError):
            fusion_db.index_names(conn, "probe_table")
        with pytest.raises(fusion_db.SchemaReflectionError):
            fusion_db.table_exists(conn, "probe_table")
        with pytest.raises(fusion_db.SchemaReflectionError):
            fusion_db.table_names(conn)


def test_read_structure_without_an_absent_answer_still_fails_closed():
    """没声明「表不存在怎么答」的调用方，拿到 NoSuchTableError 也必须是明确报错。"""
    from sqlalchemy.exc import NoSuchTableError

    def absent(**_kwargs):
        raise NoSuchTableError("probe_table")

    assert fusion_db.read_structure(absent, "probe_table 的列", absent=[]) == []
    with pytest.raises(fusion_db.SchemaReflectionError):
        fusion_db.read_structure(absent, "probe_table 的列")
