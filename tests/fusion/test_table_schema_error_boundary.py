"""建表语句解析失败必须在 table_schema 边界换成 TableSchemaError。

各业务模块（钱包、实名、运维）按自己的异常族捕获；解析器那个跨界异常漏出去就成了
「上层接到一个不认识的异常」，错误信息与捕获分支都对不上。
"""

from __future__ import annotations

from typing import List

import pytest

from admin import sqlfile, table_schema

BROKEN_DDL = "CREATE TABLE IF NOT EXISTS probe_broken (id INTEGER"
TABLES = ("probe_broken",)
UNKNOWN_STATEMENT_DDL = (
    "CREATE TABLE IF NOT EXISTS probe_broken (id INTEGER PRIMARY KEY); GRANT ALL ON probe_broken TO someone"
)


def test_unparsable_ddl_is_wrapped_with_the_original_cause():
    with pytest.raises(table_schema.TableSchemaError) as caught:
        table_schema.declared(BROKEN_DDL, TABLES)
    assert isinstance(caught.value.__cause__, sqlfile.SqlTextError)


def test_unrecognized_statement_is_wrapped_as_well():
    with pytest.raises(table_schema.TableSchemaError) as caught:
        table_schema.load_statements(UNKNOWN_STATEMENT_DDL, TABLES)
    assert isinstance(caught.value.__cause__, sqlfile.SqlTextError)


def test_expected_columns_raises_the_module_error():
    """读列这条公共入口也是同一个异常族：调用方按 TableSchemaError 捕就够。"""
    with pytest.raises(table_schema.TableSchemaError) as caught:
        table_schema.expected_columns(BROKEN_DDL, TABLES)
    assert isinstance(caught.value.__cause__, sqlfile.SqlTextError)


def test_migrate_raises_the_module_error():
    with pytest.raises(table_schema.TableSchemaError) as caught:
        table_schema.migrate(_WatchedEngine(), BROKEN_DDL, TABLES)
    assert isinstance(caught.value.__cause__, sqlfile.SqlTextError)


class _WatchedEngine:
    """一碰就记账的引擎：表名口径对不上时，迁移不许走到建表这一步。"""

    def __init__(self) -> None:
        self.touched: List[str] = []

    def begin(self):
        self.touched.append("begin")
        raise AssertionError("表名口径对不上时不许碰库")


def test_table_only_in_the_caller_list_stops_before_touching_the_database():
    """表在调用方清单里、DDL 里没有：报错点名该表，且一次都不碰库。"""
    engine = _WatchedEngine()
    ddl = "CREATE TABLE IF NOT EXISTS probe_known (id INTEGER PRIMARY KEY)"
    with pytest.raises(table_schema.TableSchemaError) as caught:
        table_schema.migrate(engine, ddl, ("probe_known", "probe_absent"))
    assert "probe_absent" in str(caught.value)
    assert engine.touched == []


def test_one_parse_serves_the_statements_and_the_columns(monkeypatch, mysql_scratch):
    """语句与列来自同一遍解析：迁移路径不把同一份 DDL 解析第二次。"""
    calls: List[str] = []
    original = sqlfile.shape

    def counted(statements):
        calls.append("parse")
        return original(statements)

    monkeypatch.setattr(sqlfile, "shape", counted)
    ddl = "CREATE TABLE IF NOT EXISTS probe_single (id INTEGER PRIMARY KEY, note TEXT)"
    engine = mysql_scratch("table-schema")
    result = table_schema.migrate(engine, ddl, ("probe_single",))
    assert calls == ["parse"], calls
    assert result["columns"]["probe_single"] == ["id", "note"]


def test_statements_and_columns_come_from_one_result():
    """三个入口拿的是同一份结果：语句清单与列、索引不会各走一条路。"""
    ddl = "CREATE TABLE IF NOT EXISTS probe_shared (id INTEGER PRIMARY KEY, note TEXT)"
    statements, shape = table_schema.load_shape(ddl, ("probe_shared",))
    loaded_statements, loaded_shape = table_schema.loaded(ddl, ("probe_shared",))
    assert loaded_statements == statements
    assert loaded_shape == shape
    assert table_schema.load_statements(ddl, ("probe_shared",)) == statements
    assert table_schema.expected_columns(ddl, ("probe_shared",)) == shape[0]


def test_table_missing_from_the_parsed_shape_is_reported():
    """解析结果里没有这张表时，抛本模块异常并点名缺哪张，不抛裸 KeyError。"""
    with pytest.raises(table_schema.TableSchemaError) as caught:
        table_schema.declared("CREATE TABLE IF NOT EXISTS probe_other (id INTEGER)", ("probe_broken",))
    assert "probe_broken" in str(caught.value)
