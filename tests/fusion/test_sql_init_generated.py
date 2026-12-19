"""sql/init.sql 的生成与漂移校验：表数不变但列或索引变了，必须判成漂移。"""

from __future__ import annotations

import importlib.util
import re
import shutil
import typing
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import pytest
from sqlalchemy import Integer, Text

from admin import sqlfile


PROJECT = Path(__file__).resolve().parents[2]
SCRIPT = PROJECT / "scripts" / "gen_sql_init.py"
TARGET = PROJECT / "sql" / "init.sql"

#: 不许再出现的旧方言自增写法；拼出来才查得到，写成整串会让本行自己命中自己。
DEAD_LEGACY_AUTO_INCREMENT_TOKEN = "AUTO" + "INCREMENT"

#: ``users`` 表的四条邀请与角色索引：名字、唯一性、列与顺序，逐字对照建库脚本（真源是 ``sql/init.sql``）。
USERS_INDEXES = (
    ("uk_users_phone", True, ["phone"]),
    ("uk_users_invite_code", True, ["invite_code"]),
    ("idx_users_inviter", False, ["inviter_user_id"]),
    ("idx_users_role", False, ["role", "is_active", "is_deleted"]),
)


def load_generator():
    spec = importlib.util.spec_from_file_location("gen_sql_init_module", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


@pytest.fixture(scope="module")
def generator():
    return load_generator()


@pytest.fixture(scope="module")
def committed_sql() -> str:
    return TARGET.read_text(encoding="utf-8")


@pytest.fixture
def drifted_sql(tmp_path, committed_sql) -> Tuple[Path, str]:
    """把已提交的脚本复制一份，由调用方改坏它再拿去核对。"""
    path = tmp_path / "init.sql"
    shutil.copyfile(TARGET, path)
    return path, committed_sql


def shape_of(text: str) -> Tuple[Dict[str, List[Tuple[str, str]]], Dict[str, List[str]]]:
    statements = [item for item in sqlfile.split_statements(text) if item.upper().startswith("CREATE TABLE")]
    tables, _indexes = sqlfile.parse(statements)
    return tables, sqlfile.clauses(statements)


def primary_key_columns(clauses: List[str]) -> List[str]:
    for clause in clauses:
        if clause.upper().startswith("PRIMARY KEY"):
            inside = clause[clause.index("(") + 1 : clause.rindex(")")]
            return [part.strip().strip("`") for part in inside.split(",")]
    return []


def test_committed_script_matches_the_generator(generator):
    assert generator.main(["--check"]) == 0


def test_build_annotation_matches_its_return(generator):
    """注解写的是二元组，真实返回也必须是二元组：注解与返回值不许两套。"""
    hints = typing.get_type_hints(generator.build)
    assert hints["return"] == typing.Tuple[str, int]
    text, total = generator.build()
    assert isinstance(text, str)
    assert isinstance(total, int) and total > 0


def test_renamed_column_is_reported_as_drift(generator, drifted_sql):
    path, text = drifted_sql
    broken = text.replace("\t`value` TEXT,", "\t`stored_value` TEXT,", 1)
    assert broken != text
    path.write_text(broken, encoding="utf-8")
    assert generator.main(["--check", "--target", str(path)]) == 1


def test_reordered_columns_are_reported_as_drift(generator, drifted_sql):
    path, text = drifted_sql
    broken = text.replace(
        "\tis_secret INTEGER NOT NULL DEFAULT 0,\n\tupdated_at TEXT NOT NULL,",
        "\tupdated_at TEXT NOT NULL,\n\tis_secret INTEGER NOT NULL DEFAULT 0,",
        1,
    )
    assert broken != text
    path.write_text(broken, encoding="utf-8")
    assert generator.main(["--check", "--target", str(path)]) == 1


def test_renamed_index_is_reported_as_drift(generator, drifted_sql):
    path, text = drifted_sql
    broken = text.replace("idx_fusion_news_raw_platform", "idx_fusion_news_raw_platform_old", 1)
    assert broken != text
    path.write_text(broken, encoding="utf-8")
    assert generator.main(["--check", "--target", str(path)]) == 1


def test_column_type_change_is_reported_with_table_and_column(generator, drifted_sql, capsys):
    """列类型被改窄（LONGTEXT 改回 TEXT）必须判红，并点名表.列：只比列名看不见这一类。"""
    path, text = drifted_sql
    broken = text.replace("\traw_json LONGTEXT,", "\traw_json TEXT,", 1)
    assert broken != text
    path.write_text(broken, encoding="utf-8")
    assert generator.main(["--check", "--target", str(path)]) == 1
    out = capsys.readouterr().out
    assert "fusion_macro_snapshot.raw_json" in out
    assert "应为 LONGTEXT，文件里是 TEXT" in out


def test_column_width_change_is_reported_with_table_and_column(generator, drifted_sql, capsys):
    """类型宽度被改（VARCHAR(191) 改回 VARCHAR(32)）同样判红，并点名表.列。"""
    path, text = drifted_sql
    broken = text.replace("email VARCHAR(191)", "email VARCHAR(32)", 1)
    assert broken != text
    path.write_text(broken, encoding="utf-8")
    assert generator.main(["--check", "--target", str(path)]) == 1
    out = capsys.readouterr().out
    assert "应为 VARCHAR(191)，文件里是 VARCHAR(32)" in out


def test_script_shape_carries_the_normalized_column_type(generator, committed_sql):
    """核对读出的列带归一化类型：宽度就是宽度，TEXT 与 LONGTEXT 不合并。"""
    columns, _clauses = generator.script_shape(committed_sql)
    types = dict(columns["fusion_macro_snapshot"])
    assert types["raw_json"] == "LONGTEXT"
    assert types["snapshot_date"] == "VARCHAR(191)"


def test_missing_table_is_reported_as_drift(generator, drifted_sql):
    path, text = drifted_sql
    head, rest = text.split("CREATE TABLE IF NOT EXISTS watchlist_items", 1)
    tail = rest.split("CREATE TABLE IF NOT EXISTS ", 1)[1]
    broken = head + "CREATE TABLE IF NOT EXISTS " + tail
    path.write_text(broken, encoding="utf-8")
    assert generator.main(["--check", "--target", str(path)]) == 1


def test_init_sql_users_declares_its_own_columns_and_indexes(committed_sql):
    """``users`` 的 27 列与四条邀请/角色索引都写在建库脚本里：脚本是唯一真源，没有运行期补列。"""
    tables, clauses = shape_of(committed_sql)
    users_columns = [column for column, _type in tables["users"]]
    assert len(users_columns) == 27

    by_name = {clause.split("`")[1]: clause for clause in clauses["users"] if "`" in clause}
    for name, unique, columns in USERS_INDEXES:
        assert name in by_name, f"init.sql 的 users 缺索引 {name}"
        clause = by_name[name]
        assert ("UNIQUE KEY" in clause.upper()) is unique, f"{name} 的唯一性口径不一致：{clause}"
        inside = clause[clause.index("(") + 1 : clause.rindex(")")]
        found = [part.strip().strip("`") for part in inside.split(",")]
        assert found == columns, f"{name} 的列与顺序不一致：{found} != {columns}"
        for column in columns:
            assert column in users_columns, f"{name} 用到的列 {column} 不在 users 里"


def test_user_llm_configs_declares_the_two_new_webhook_columns(committed_sql):
    """钉钉 / 飞书两列必须同时在 init.sql 里：只加 ORM 模型不加脚本，MySQL 首启就缺列。"""
    tables, _clauses = shape_of(committed_sql)
    types = dict(tables["user_llm_configs"])
    assert types["dingtalk_webhook_encrypted"] == "TEXT"
    assert types["feishu_webhook_encrypted"] == "TEXT"
    # 与企业微信列同一档类型：三列走同一条加密存储路径，类型不许分叉
    assert types["wecom_webhook_encrypted"] == "TEXT"


def test_text_columns_never_carry_a_default(generator, committed_sql):
    assert generator.text_defaults(committed_sql) == []


#: TEXT 家族的每一档宽度：MySQL 8 对它们一律不接受字面量默认值（1101）。
TEXT_FAMILY_WIDTHS = ("TINYTEXT", "TEXT", "MEDIUMTEXT", "LONGTEXT", "LONGBLOB")


@pytest.mark.parametrize("type_word", TEXT_FAMILY_WIDTHS)
def test_literal_default_on_every_text_family_width_is_flagged(generator, type_word):
    """每一档宽度的 TEXT 家族带字面量 DEFAULT 都要判红：红线不许只认不带前缀的 TEXT。"""
    script = (
        "CREATE TABLE IF NOT EXISTS probe_text_family (\n"
        "  id INTEGER NOT NULL,\n"
        f"  body {type_word} NOT NULL DEFAULT 'x'\n"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;"
    )
    assert generator.text_defaults(script) == [f"body {type_word} NOT NULL DEFAULT 'x'"]


@pytest.mark.parametrize("type_word", TEXT_FAMILY_WIDTHS + ("JSON",))
def test_expression_default_on_text_family_is_not_flagged(generator, type_word):
    """表达式默认值 ``DEFAULT (…)`` 在 MySQL 8.0.13 起合法：红线不许把它当成字面量。"""
    script = (
        "CREATE TABLE IF NOT EXISTS probe_text_expr (\n"
        "  id INTEGER NOT NULL,\n"
        f"  body {type_word} NOT NULL DEFAULT (JSON_OBJECT())\n"
        ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;"
    )
    assert generator.text_defaults(script) == []


def test_generator_writes_no_default_on_text_columns(generator):
    text, _total = generator.build()
    assert generator.text_defaults(text) == []
    assert "currency TEXT NOT NULL DEFAULT" not in text
    assert "price_type TEXT DEFAULT" not in text and "source TEXT DEFAULT" not in text


def test_fetched_value_default_does_not_break_the_generator(generator):
    """带 ``FetchedValue`` 默认值的列：生成器不许崩，产物里也不许写出一个 DEFAULT。

    这条只钉「不许崩、不许写出默认值」：C-1 之后默认值不再由生成器丢弃，而是「声明里
    写了什么就落什么」，stderr 逐条报「丢了哪个默认值」的那套口径连带 ``dropped_defaults``
    一起删掉了（见本卡交付说明）。
    """
    from sqlalchemy import Column, FetchedValue, Integer, Table

    from api import database

    probe = Table(
        "probe_fetched_default",
        database.Base.metadata,
        Column("id", Integer, primary_key=True),
        Column("note", Text, server_default=FetchedValue()),
        extend_existing=True,
    )
    try:
        text, _total = generator.build()
        assert generator.main(["--count"]) == 0
    finally:
        database.Base.metadata.remove(probe)

    assert "probe_fetched_default" in text
    body = text.split("probe_fetched_default", 1)[1].split(";", 1)[0]
    note_line = [line for line in body.splitlines() if line.strip().startswith("note")][0]
    assert note_line.strip().startswith("note TEXT")
    assert "DEFAULT" not in note_line


def test_json_expression_default_is_kept_and_not_judged_red(generator):
    """JSON 的表达式默认值在 MySQL 8.0.13 起合法：不当大对象丢掉，也不进判红清单。"""
    from sqlalchemy import JSON, Column, MetaData, Table
    from sqlalchemy import text as sql_text

    metadata = MetaData()
    table = Table(
        "probe_json_default",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("payload", JSON, server_default=sql_text("(JSON_OBJECT())")),
    )
    script = generator.render(table)
    assert "DEFAULT (JSON_OBJECT())" in script
    assert generator.text_defaults(script) == []


def test_text_column_default_in_file_is_reported_as_drift(generator, drifted_sql):
    """只给 TEXT 列加回默认值，列名与表数都没变，也必须判红。"""
    path, text = drifted_sql
    broken = text.replace(
        "\tchannel_code TEXT NOT NULL,", "\tchannel_code TEXT NOT NULL DEFAULT 'x',", 1
    )
    assert broken != text
    path.write_text(broken, encoding="utf-8")
    assert generator.main(["--check", "--target", str(path)]) == 1


def test_maintenance_seed_uses_the_import_time_instead_of_a_fixed_stamp(generator, committed_sql):
    """种子行不许把某个具体时刻写进新库：否则新装一台机器就显示那是「最后更新时间」。"""
    for _comment, statement in generator.SEEDS:
        assert "maintenance_state" in statement
        assert re.search(r"\d{4}-\d{2}-\d{2}T", statement) is None, statement

    seed_lines = [
        line for line in committed_sql.splitlines() if line.upper().startswith("INSERT INTO MAINTENANCE_STATE")
    ]
    assert len(seed_lines) == 1
    assert "UTC_TIMESTAMP(6)" in seed_lines[0]
    assert re.search(r"\d{4}-\d{2}-\d{2}T", seed_lines[0]) is None, seed_lines[0]


def test_primary_key_columns_are_explicitly_not_null(committed_sql):
    tables, clauses = shape_of(committed_sql)
    checked = 0
    for table, columns in tables.items():
        definitions = dict(columns)
        for name in primary_key_columns(clauses[table]):
            checked += 1
            assert "NOT NULL" in definitions[name].upper(), f"{table}.{name} 主键缺 NOT NULL"
    assert checked == 62


def test_autoincrement_columns_are_integer_primary_keys(committed_sql):
    tables, clauses = shape_of(committed_sql)
    autoinc: Set[str] = set()
    for table, columns in tables.items():
        definitions = dict(columns)
        hits = [name for name, definition in columns if "AUTO_INCREMENT" in definition.upper()]
        if not hits:
            continue
        autoinc.add(table)
        key = primary_key_columns(clauses[table])
        assert hits == key, f"{table} 的自增列 {hits} 与主键 {key} 不是同一列"
        assert len(key) == 1
        assert "INT" in definitions[key[0]].upper()


def test_autoincrement_tables_match_the_source_declarations(generator, committed_sql):
    tables, _clauses = shape_of(committed_sql)
    in_file = {
        table
        for table, columns in tables.items()
        if any("AUTO_INCREMENT" in definition.upper() for _name, definition in columns)
    }

    declared: Set[str] = set()
    for _label, modules in generator.DDL_MODULES:
        for module in modules:
            for statement in generator.ddl_statements(module):
                # 判据随 C-1 反过来：声明直接写 MySQL 语法，产物里再出现旧方言的
                # 自增写法就是回流。整串拼出来才查得到，否则这一行自己命中自己。
                assert DEAD_LEGACY_AUTO_INCREMENT_TOKEN not in statement.upper(), statement
                if "AUTO_INCREMENT" not in statement.upper():
                    continue
                found, _items = sqlfile.table_items(statement)
                if found:
                    declared.add(found)

    from api import database

    declared |= {
        table.name
        for table in database.Base.metadata.sorted_tables
        if len(table.primary_key.columns) == 1
        and isinstance(list(table.primary_key.columns)[0].type, Integer)
    }
    assert in_file == declared


def _metadata_snapshot():
    """底座 live metadata 的可观测读数：列类型、可空、自增、默认值、索引与方言选项。"""
    from api import database

    snapshot = {}
    for name, table in sorted(database.Base.metadata.tables.items()):
        snapshot[name] = (
            tuple(
                (
                    column.name,
                    type(column.type).__name__,
                    str(column.type),
                    bool(column.nullable),
                    str(column.autoincrement),
                    repr(column.server_default),
                )
                for column in table.columns
            ),
            tuple(sorted((index.name, tuple(item.name for item in index.columns)) for index in table.indexes)),
            tuple(sorted(table.dialect_kwargs.items())),
        )
    return snapshot


def test_generator_leaves_orm_metadata_untouched(generator):
    """生成一遍不算改写：live metadata 的列类型、自增标记、方言选项前后完全一致。"""
    before = _metadata_snapshot()
    assert before, "底座 metadata 读空了，这条用例失去意义"
    generator.build()
    after = _metadata_snapshot()
    assert before == after
    assert not any(kwargs for _columns, _indexes, kwargs in after.values()), (
        "生成器把 mysql 方言选项留在 live metadata 上了"
    )


def test_repeated_builds_produce_the_same_script(generator):
    """连生成两次，正文与表数必须逐字节相同：上一次的适配结果不许带到下一次。"""
    first, first_total = generator.build()
    second, second_total = generator.build()
    assert (first, first_total) == (second, second_total)


def test_collect_runs_once_per_build(generator, monkeypatch):
    """取语句只走一遍：``collect()`` 会逐个导入模块再切分语句，调两次就是整套跑两遍。"""
    calls: List[int] = []
    original = generator.collect

    def counted():
        calls.append(1)
        return original()

    monkeypatch.setattr(generator, "collect", counted)
    _text, total = generator.build()
    assert total > 0
    assert len(calls) == 1


def _probe_key_table():
    """一张键列是 TEXT 的探针表：方言适配必然要在它身上改类型。"""
    from sqlalchemy import Column, Index, MetaData, Table

    metadata = MetaData()
    table = Table(
        "probe_live_key",
        metadata,
        Column("code", Text, primary_key=True),
        Column("note", Text),
    )
    Index("idx_probe_live_key_note", table.c.note)
    return table


def test_render_leaves_the_source_table_untouched(generator):
    """渲染在副本上做：整表字符集与主键非空都落到产物里，源表一个字段都不改。

    改前这条还断言「键列被收窄成 VARCHAR(191)」：C-1 把键列宽度的改写从生成器里删掉了
    （声明自己写宽度），收窄这条路已不存在，故该断言随之删除；「不改源表」这条仍然钉住。
    """
    table = _probe_key_table()
    original_type = table.c.code.type
    script = generator.render(table)
    assert "DEFAULT CHARSET=utf8mb4" in script
    assert table.c.code.type is original_type, "键列类型被就地改回写到了源表上"
    assert isinstance(table.c.code.type, Text)
    assert table.dialect_kwargs == {}


class _FixedCompile:
    """把编译产物换成指定形态：用来看插入点在形态不对时怎么反应。"""

    def __init__(self, body: str) -> None:
        self._body = body

    def compile(self, **_kwargs) -> str:
        return self._body


def _stub_compile(generator, monkeypatch, body: str) -> None:
    monkeypatch.setattr(generator, "CreateTable", lambda *_args, **_kwargs: _FixedCompile(body))


def test_single_line_compile_still_gets_the_index_clause(generator, monkeypatch):
    """产物收成一行时按括号配对定位：索引子句仍落在列清单收尾之前，括号仍配对。"""
    table = _probe_key_table()
    _stub_compile(
        generator,
        monkeypatch,
        "CREATE TABLE IF NOT EXISTS probe_live_key "
        "(code TEXT NOT NULL, note TEXT, PRIMARY KEY (code))",
    )
    script = generator.render(table)
    assert script.count("(") == script.count(")")
    assert script.index("KEY `idx_probe_live_key_note`") < script.rindex(")")
    assert script.endswith(");")


def test_unlocatable_closing_paren_is_refused(generator, monkeypatch):
    """定位不到收尾括号时必须带表名报错，不许把索引子句插到倒数第一个字符前。"""
    table = _probe_key_table()
    _stub_compile(
        generator,
        monkeypatch,
        "CREATE TABLE IF NOT EXISTS probe_live_key (code TEXT NOT NULL, note TEXT",
    )
    with pytest.raises(generator.SqlShapeError) as caught:
        generator.render(table)
    assert "probe_live_key" in str(caught.value)


def test_closing_paren_later_in_the_options_is_not_the_anchor(generator):
    """表选项里另起一行的右括号不算列清单终点：收尾按括号配对取，不取最后一个。"""
    body = (
        "CREATE TABLE IF NOT EXISTS probe_opts (\n"
        "  amount DECIMAL(12, 2) NOT NULL\n"
        ") ENGINE=InnoDB\n"
        "  )"
    )
    head, tail = generator.split_column_list(body, "probe_opts")
    assert head.endswith("amount DECIMAL(12, 2) NOT NULL")
    assert tail == "\n) ENGINE=InnoDB\n  )"


def test_trailing_comment_in_module_ddl_is_stripped(generator, monkeypatch):
    """取语句与解析共用一份口径：模块 DDL 里的行尾注释也不会留在语句尾巴上。"""
    import sys
    import types

    module = types.ModuleType("probe_ddl_module")
    module.DDL = (
        "CREATE TABLE IF NOT EXISTS probe_ddl ("
        "id INTEGER PRIMARY KEY, "
        "role TEXT NOT NULL, -- 角色\n"
        ");"
    )
    monkeypatch.setitem(sys.modules, "probe_ddl_module", module)
    assert generator.ddl_statements("probe_ddl_module") == [
        "CREATE TABLE IF NOT EXISTS probe_ddl (id INTEGER PRIMARY KEY, role TEXT NOT NULL, )"
    ]


def test_unparsable_target_is_reported_instead_of_raising(generator, drifted_sql, capsys):
    """目标脚本括号没配上时给可读退出码 2，不把解析器的异常栈甩给调用方。"""
    path, text = drifted_sql
    cut = text.index("\n)", text.index("CREATE TABLE IF NOT EXISTS reports ("))
    broken = text[:cut] + text[cut + 2 :]
    assert broken != text
    path.write_text(broken, encoding="utf-8")
    assert generator.main(["--check", "--target", str(path)]) == 2
    message = capsys.readouterr().err
    assert "无法解析" in message
    assert "reports" in message


def test_import_failure_is_reported_instead_of_raising(generator, monkeypatch, capsys):
    """生成阶段导入应用模块失败时，运维要看到一行原因与退出码，不是 Python traceback。"""

    def boom():
        raise ImportError("No module named 'mysql'")

    monkeypatch.setattr(generator, "build", boom)
    code = generator.main([])
    assert code != 0
    assert code == 4
    message = capsys.readouterr().err
    assert "生成失败" in message and "ImportError" in message and "mysql" in message


def test_syntax_error_in_app_module_is_reported_as_well(generator, monkeypatch, capsys):
    def boom():
        raise SyntaxError("invalid syntax (fusion/db.py, line 1)")

    monkeypatch.setattr(generator, "build", boom)
    assert generator.main([]) == 4
    message = capsys.readouterr().err
    assert "SyntaxError" in message and "fusion/db.py" in message


def test_module_ddl_that_cannot_be_built_names_the_statement(generator):
    """模块里的建表语句坏了要带语句报错，不能只甩驱动异常。

    C-1 之后模块声明不再过 ``reflect``（那条反射翻译路已删），坏语句走的是
    ``render_declared``：括号没配对上由解析器抛带表名的 ``SqlTextError``，连表体都取不到
    则由生成器抛 ``SqlShapeError`` 并把语句原文带出来。两条都不是裸的驱动异常。
    """
    unbalanced = "CREATE TABLE IF NOT EXISTS probe_ddl_bad (id INTEGER"
    with pytest.raises(sqlfile.SqlTextError) as caught:
        generator.render_declared(unbalanced)
    assert "probe_ddl_bad" in str(caught.value)

    shapeless = "CREATE TABLE IF NOT EXISTS probe_ddl_bad"
    with pytest.raises(generator.SqlShapeError) as caught:
        generator.render_declared(shapeless)
    assert "probe_ddl_bad" in str(caught.value)
