"""建表语句解析器：列名撞关键字、表尾带括号选项时都要拆对。"""

from __future__ import annotations

import pytest

from admin import sqlfile

#: 三列的名字都以键/约束关键字开头，另有反引号包起来的 ``key``；它们是列，不是子句。
CLAUSE_HOMOGRAPH_DDL = (
    "CREATE TABLE IF NOT EXISTS probe_kinds ("
    "id INTEGER PRIMARY KEY, "
    "unique_key TEXT NOT NULL, "
    "check_sum INTEGER, "
    "index_name TEXT, "
    "`key` TEXT, "
    "UNIQUE KEY uk_probe_kinds_unique_key (unique_key)"
    ")"
)

#: 表尾的表选项里带注释和括号：表体必须截到配对的那个右括号。
PAREN_TAIL_DDL = (
    "CREATE TABLE IF NOT EXISTS probe_tail ("
    "id BIGINT NOT NULL AUTO_INCREMENT, "
    "amount DECIMAL(12, 2) NOT NULL, "
    "note VARCHAR(64) DEFAULT '(none)', "
    "PRIMARY KEY (id), "
    "KEY idx_probe_tail_amount (amount)"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='(括号)选项' "
    "/*!50100 PARTITION BY HASH (id) PARTITIONS 4 */"
)


def statements_of(raw: str):
    return sqlfile.split_statements(raw)


def test_column_type_normalization_folds_case_and_spacing_only():
    """类型归一：大小写与空白不算差异，宽度与 TEXT 家族的档位各算一种类型。"""
    assert sqlfile.normalize_type("VARCHAR(64) NOT NULL") == "VARCHAR(64)"
    assert sqlfile.normalize_type("varchar( 64 )") == sqlfile.normalize_type("VARCHAR(64)")
    assert sqlfile.normalize_type("DECIMAL(12, 2) NOT NULL DEFAULT 0") == "DECIMAL(12,2)"
    assert sqlfile.normalize_type("INT UNSIGNED NOT NULL") == "INT UNSIGNED"
    assert sqlfile.normalize_type("ENUM('not','null') NOT NULL") == "ENUM('not','null')"
    assert sqlfile.normalize_type("LONGTEXT NOT NULL") != sqlfile.normalize_type("TEXT NOT NULL")
    assert sqlfile.normalize_type("VARCHAR(64)") != sqlfile.normalize_type("VARCHAR(32)")


def test_character_only_ends_a_type_when_it_starts_character_set():
    """``CHARACTER`` 只在 ``CHARACTER SET`` 处算类型终结：VARYING 系列与 ``CHARACTER(n)`` 各自保留。"""
    varying64 = sqlfile.normalize_type("CHARACTER VARYING(64)")
    varying32 = sqlfile.normalize_type("CHARACTER VARYING(32)")
    single = sqlfile.normalize_type("CHARACTER(1)")
    assert varying64 == "CHARACTER VARYING(64)"
    assert varying32 == "CHARACTER VARYING(32)"
    assert single == "CHARACTER(1)"
    # 三种真正不同的声明不许归一成同一个串：那样真差异会被吞成「没差别」
    assert len({varying64, varying32, single}) == 3
    assert sqlfile.normalize_type("character varying(64)") == varying64
    assert (
        sqlfile.normalize_type("NATIONAL CHARACTER VARYING(64)")
        == "NATIONAL CHARACTER VARYING(64)"
    )


def test_character_set_and_the_old_type_ends_still_stop_the_type():
    """回归：``CHARACTER SET`` 后面跟的是字符集而不是类型，其余终结词的归一结果一个不变。"""
    assert sqlfile.normalize_type("VARCHAR(64) CHARACTER SET utf8mb4") == "VARCHAR(64)"
    assert (
        sqlfile.normalize_type("varchar(64) character set utf8mb4 collate utf8mb4_0900_ai_ci")
        == "VARCHAR(64)"
    )
    assert sqlfile.normalize_type("text COLLATE utf8mb4_0900_ai_ci") == "TEXT"
    assert sqlfile.normalize_type("varchar(64) NOT NULL") == "VARCHAR(64)"
    assert sqlfile.normalize_type("CHARACTER VARYING(64) CHARACTER SET utf8mb4") == "CHARACTER VARYING(64)"


def test_binary_after_a_type_ends_it_while_binary_as_a_type_survives():
    """``BINARY`` 跟在类型后面是修饰词，归一结果与不带它时一致；它自己当类型时整段留着。

    ``BINARY`` 不在终结词里时，扫描一路吃到 ``NOT`` 才停，声明归一成 ``VARCHAR(64)BINARY``，
    与库里报的 ``varchar`` 对不上，一列带修饰词就让整个漂移核对判成不一致。
    """
    assert sqlfile.normalize_type("VARCHAR(64) BINARY NOT NULL") == "VARCHAR(64)"
    assert sqlfile.normalize_type("VARCHAR(64) BINARY") == "VARCHAR(64)"
    assert sqlfile.normalize_type("TEXT BINARY") == "TEXT"
    assert sqlfile.normalize_type("varchar(64) binary not null") == "VARCHAR(64)"
    assert sqlfile.normalize_type("VARCHAR(64)") == sqlfile.normalize_type("VARCHAR(64) BINARY NOT NULL")
    assert sqlfile.normalize_type("TEXT") == sqlfile.normalize_type("TEXT BINARY")
    # BINARY 本身是合法类型名：它排在列定义开头时整段是类型，宽度差异仍要能比出来
    assert sqlfile.normalize_type("BINARY(16) NOT NULL") == "BINARY(16)"
    assert sqlfile.normalize_type("BINARY") == "BINARY"
    assert sqlfile.normalize_type("VARBINARY(16)") == "VARBINARY(16)"
    assert sqlfile.normalize_type("BINARY(16)") != sqlfile.normalize_type("BINARY(32)")


def test_binary_end_keeps_the_older_type_ends():
    """回归：``BINARY`` 只在自己那一处收尾，字符集、排序规则与旧终结词的归一结果一个不变。"""
    assert sqlfile.normalize_type("VARCHAR(64) NOT NULL") == "VARCHAR(64)"
    assert sqlfile.normalize_type("VARCHAR(64) CHARACTER SET utf8mb4") == "VARCHAR(64)"
    assert sqlfile.normalize_type("VARCHAR(64) BINARY CHARACTER SET utf8mb4") == "VARCHAR(64)"
    assert sqlfile.normalize_type("TEXT BINARY DEFAULT NULL COMMENT '正文'") == "TEXT"
    assert sqlfile.normalize_type("CHARACTER VARYING(64)") == "CHARACTER VARYING(64)"
    assert sqlfile.normalize_type("CHARACTER(1)") == "CHARACTER(1)"


def test_columns_named_like_clause_keywords_are_parsed_as_columns():
    """``unique_key`` / ``check_sum`` / ``index_name`` 是列名，不能被前缀匹配当成约束子句。"""
    statements = statements_of(CLAUSE_HOMOGRAPH_DDL)
    tables, _indexes = sqlfile.parse(statements)
    columns = [name for name, _definition in tables["probe_kinds"]]
    assert columns == ["id", "unique_key", "check_sum", "index_name", "key"]
    definitions = dict(tables["probe_kinds"])
    assert definitions["unique_key"] == "TEXT NOT NULL"
    assert definitions["check_sum"] == "INTEGER"
    assert definitions["index_name"] == "TEXT"

    found = sqlfile.clauses(statements)
    assert found["probe_kinds"] == ["UNIQUE KEY uk_probe_kinds_unique_key (unique_key)"]
    assert sqlfile.column_names(statements)["probe_kinds"] == columns


def test_table_body_stops_at_the_paired_paren():
    """表尾带 ``/*!50100 ... (id) ... */`` 或含括号选项时，表体截到配对的那个 ``)``。"""
    statements = statements_of(PAREN_TAIL_DDL)
    tables, _indexes = sqlfile.parse(statements)
    columns = tables["probe_tail"]
    assert [name for name, _definition in columns] == ["id", "amount", "note"]
    assert dict(columns)["amount"] == "DECIMAL(12, 2) NOT NULL"
    assert dict(columns)["note"] == "VARCHAR(64) DEFAULT '(none)'"

    found = sqlfile.clauses(statements)
    assert found["probe_tail"] == ["PRIMARY KEY (id)", "KEY idx_probe_tail_amount (amount)"]


def test_clause_word_must_stand_on_its_own():
    """整词才算子句：``UNIQUE (`` / ``KEY (`` / ``INDEX 名字 (`` 是子句，``unique_key TEXT`` 不是。"""
    assert sqlfile.is_clause("UNIQUE (a)") is True
    assert sqlfile.is_clause("UNIQUE KEY uk_a (a)") is True
    assert sqlfile.is_clause("KEY idx_a (a)") is True
    assert sqlfile.is_clause("INDEX idx_a (a)") is True
    assert sqlfile.is_clause("PRIMARY KEY (a)") is True
    assert sqlfile.is_clause("CONSTRAINT fk_a FOREIGN KEY (a) REFERENCES b (id)") is True
    assert sqlfile.is_clause("CHECK (a > 0)") is True
    assert sqlfile.is_clause("`key` TEXT") is False
    assert sqlfile.is_clause("unique_key TEXT") is False
    assert sqlfile.is_clause("check_sum INTEGER") is False
    assert sqlfile.is_clause("index_name TEXT") is False
    assert sqlfile.is_clause("key_hint TEXT") is False


def test_real_ddl_columns_named_key_are_kept():
    """三处真实建表语句里的 ``key`` 列曾整条被吞：它们是列名开头撞上 ``KEY `` 前缀。"""
    from admin import store
    from api import database as app_database
    from fusion.config import registry

    cases = (
        ("admin_config", store.DDL),
        ("fusion_config", registry.DDL),
        ("user_fusion_prefs", app_database.USER_FUSION_PREFS_DDL),
    )
    for table, ddl in cases:
        text = ddl if isinstance(ddl, str) else "".join(ddl)
        statements = [
            item
            for item in sqlfile.split_statements(text)
            if item.upper().startswith("CREATE TABLE")
        ]
        names = sqlfile.column_names(statements)[table]
        assert "key" in names, f"{table} 的 key 列被当成子句丢掉了"
        clause_items = sqlfile.clauses(statements)[table]
        assert not any(item.lower().startswith("key") for item in clause_items), (
            f"{table} 的 key 列被当成子句：{clause_items}"
        )


def test_unpaired_parens_are_refused():
    """表体括号没配对上就是解析不了，报错而不是猜一个截断点。"""
    with pytest.raises(sqlfile.SqlTextError):
        sqlfile.table_items("CREATE TABLE IF NOT EXISTS probe_bad (id INTEGER")


#: 行尾注释、字符串里的两个连字符：都不许按位置一刀切。
TRAILING_COMMENT_DDL = (
    "CREATE TABLE IF NOT EXISTS probe_notes (\n"
    "  id INTEGER PRIMARY KEY, -- 自增主键\n"
    "  role TEXT NOT NULL, -- 角色：admin/user\n"
    "  tag VARCHAR(16) DEFAULT '--', -- 默认值本身就是两个连字符\n"
    f"  `key` TEXT, -- 列名就叫 key\n"
    "  KEY idx_probe_notes_role (role)\n"
    ")"
)


def test_trailing_line_comment_does_not_pollute_columns():
    """行尾注释不是列定义的一部分：列名与类型按注释前的内容解析。"""
    statements = statements_of(TRAILING_COMMENT_DDL)
    tables, _indexes = sqlfile.parse(statements)
    definitions = dict(tables["probe_notes"])
    assert list(definitions) == ["id", "role", "tag", "key"]
    assert definitions["role"] == "TEXT NOT NULL"
    assert definitions["id"] == "INTEGER PRIMARY KEY"
    assert sqlfile.clauses(statements)["probe_notes"] == ["KEY idx_probe_notes_role (role)"]


def test_default_literal_with_two_dashes_is_kept():
    """``DEFAULT '--'`` 里的两个连字符在字符串里，不是注释起点。"""
    tables, _indexes = sqlfile.parse(statements_of(TRAILING_COMMENT_DDL))
    assert dict(tables["probe_notes"])["tag"] == "VARCHAR(16) DEFAULT '--'"


def test_two_dashes_inside_a_backticked_name_survive_comment_stripping():
    """反引号里的两个连字符属于标识符：剥离行尾注释时整段保留。"""
    line = "  `a--b` TEXT, -- 反引号里含两个连字符"
    assert sqlfile.strip_line_comment(line).strip() == "`a--b` TEXT,"


def test_comment_carrying_a_semicolon_does_not_split_the_statement():
    """注释里出现分号时，语句不能被这里切断成两段。"""
    raw = "CREATE TABLE IF NOT EXISTS probe_sep (id INTEGER PRIMARY KEY) -- 一条语句; 不是两条"
    assert len(statements_of(raw)) == 1


def test_doubled_backtick_inside_an_identifier_survives():
    """反引号里要放反引号时 MySQL 也写成成对的反引号：剥离注释不许把它当成标识符结束。"""
    line = "  `a``b` TEXT, -- 注释"
    assert sqlfile.strip_line_comment(line).strip() == "`a``b` TEXT,"


#: 列默认值里带右括号、表名里带括号：括号计数必须跳过引号里的内容。
LITERAL_PAREN_DDL = (
    "CREATE TABLE IF NOT EXISTS probe_lit ("
    "note VARCHAR(64) DEFAULT ')', "
    "KEY idx_probe_lit_note (note)"
    ")"
)


def test_unbalanced_paren_in_a_literal_does_not_close_the_body_early():
    """``DEFAULT ')'`` 里的右括号不参与计数：表体仍截到真正的收尾。"""
    statements = statements_of(LITERAL_PAREN_DDL)
    tables, _indexes = sqlfile.parse(statements)
    assert [name for name, _definition in tables["probe_lit"]] == ["note"]
    assert dict(tables["probe_lit"])["note"] == "VARCHAR(64) DEFAULT ')'"
    assert sqlfile.clauses(statements)["probe_lit"] == ["KEY idx_probe_lit_note (note)"]


def test_quoted_table_name_with_parens_is_not_the_body_opener():
    """带括号的引号表名整段是标识符：左括号取「不在引号里的第一个」。"""
    body = "CREATE TABLE IF NOT EXISTS `t(x)` (note TEXT NOT NULL) ENGINE=InnoDB"
    opener = body.index("(", body.index("`t(x)`") + len("`t(x)`"))
    assert sqlfile.first_unquoted(body, "(") == opener


def test_paired_paren_refuses_a_start_that_is_not_a_left_paren():
    """起点不在左括号上就不算：从引号或普通字符起算只会数出错误的位置。"""
    body = "ab`(cd)` (x)"
    assert sqlfile.paired_paren(body, 2) == -1
    assert sqlfile.paired_paren(body, 0) == -1
    assert sqlfile.paired_paren(body, len(body) + 5) == -1
    assert sqlfile.paired_paren(body, body.index("(x")) == len(body) - 1


def test_table_head_regex_ends_on_the_body_open_paren():
    """抬头正则以左括号收尾，``end() - 1`` 就是表体左括号：表名与括号之间有空白也一样。"""
    for statement in (
        "CREATE TABLE IF NOT EXISTS probe_gap (id INTEGER)",
        "CREATE TABLE IF NOT EXISTS probe_gap    (id INTEGER)",
        "CREATE TABLE IF NOT EXISTS `probe_gap` (id INTEGER)",
    ):
        head = sqlfile.TABLE_HEAD_RE.match(statement)
        assert head is not None
        assert statement[head.end() - 1] == "("
        name, items = sqlfile.table_items(statement)
        assert name == "probe_gap"
        assert items == ["id INTEGER"]


def test_comma_after_a_check_constraint_stays_top_level():
    """``CHECK (id = 1)`` 之后的逗号仍在最外层：括号配平之后才与 0 比较。"""
    items = sqlfile.split_top_level("a INT CHECK (id = 1), b INT")
    assert [item.strip() for item in items] == ["a INT CHECK (id = 1)", "b INT"]


def test_semicolon_inside_a_string_literal_does_not_split_the_statement():
    """``DEFAULT 'x;y'`` 与 ``CHECK (note <> 'a;--b')`` 里的分号都不是语句边界。"""
    single = "CREATE TABLE IF NOT EXISTS probe_semi (note TEXT DEFAULT 'x;y')"
    assert statements_of(single) == [single]

    guarded = "CREATE TABLE IF NOT EXISTS probe_semi2 (note TEXT, CHECK (note <> 'a;--b'))"
    assert statements_of(guarded) == [guarded]
    tables, _indexes = sqlfile.parse(statements_of(guarded))
    assert [name for name, _definition in tables["probe_semi2"]] == ["note"]


#: 跨行的字符串字面量：第二行开头就是两个连字符，那一行不是注释。
CROSS_LINE_LITERAL_DDL = (
    "CREATE TABLE IF NOT EXISTS probe_multiline (\n"
    "  id INTEGER PRIMARY KEY, -- 主键\n"
    "  note TEXT DEFAULT 'line1\n"
    "-- not a comment\n"
    "line2'\n"
    ")"
)


def test_comment_inside_a_multi_line_literal_is_not_stripped():
    """跨行字面量里的两个连字符属于字符串：内容完整，不报错，也不被拦腰截断。"""
    statements = statements_of(CROSS_LINE_LITERAL_DDL)
    assert len(statements) == 1
    tables, _indexes = sqlfile.parse(statements)
    definitions = dict(tables["probe_multiline"])
    assert list(definitions) == ["id", "note"]
    assert definitions["note"] == "TEXT DEFAULT 'line1\n-- not a comment\nline2'"
    assert sqlfile.clauses(statements)["probe_multiline"] == []


#: 多行字面量后面紧跟一行行尾注释：注释必须剥掉，字面量的换行与语句边界都还在。
MULTILINE_LITERAL_WITH_TRAILING_COMMENT = (
    "CREATE TABLE IF NOT EXISTS probe_multiline_comment (\n"
    "  id INTEGER PRIMARY KEY,\n"
    "  note TEXT DEFAULT 'line1\n"
    "line2'   -- 这是注释\n"
    ");\n"
)


def test_comment_after_a_multi_line_literal_is_stripped():
    """字面量跨行、行尾紧跟注释：字符串原样是 line1\nline2，注释不在其中，语句照常切分。"""
    statements = statements_of(MULTILINE_LITERAL_WITH_TRAILING_COMMENT)
    assert len(statements) == 1
    assert "这是注释" not in statements[0]
    tables, _indexes = sqlfile.parse(statements)
    definitions = dict(tables["probe_multiline_comment"])
    assert definitions["note"] == "TEXT DEFAULT 'line1\nline2'"
    assert list(definitions) == ["id", "note"]


#: 字面量里带转义引号：``\'`` 不是结尾，后面的行尾注释与分号都还在引号外。
ESCAPED_QUOTE_WITH_TRAILING_COMMENT = (
    "CREATE TABLE IF NOT EXISTS probe_escaped_comment (\n"
    "  id INTEGER PRIMARY KEY,\n"
    "  note TEXT DEFAULT 'O\\'Brien'   -- 这是注释\n"
    ");\n"
    "SELECT 1;\n"
)


def test_escaped_quote_does_not_swallow_the_next_comment_and_semicolon():
    """转义引号认成结尾时，注释与分号会被一起吞进「字符串」：整段脚本变成一条语句。"""
    statements = statements_of(ESCAPED_QUOTE_WITH_TRAILING_COMMENT)
    assert len(statements) == 2, statements
    assert all("这是注释" not in statement for statement in statements)
    tables, _indexes = sqlfile.parse(statements[:1])
    definitions = dict(tables["probe_escaped_comment"])
    assert definitions["note"] == "TEXT DEFAULT 'O\\'Brien'"


def test_comment_after_a_multi_line_literal_with_an_escaped_quote():
    """两种形态叠在一起：跨行字面量里的转义引号后面紧跟行尾注释。"""
    raw = (
        "CREATE TABLE IF NOT EXISTS probe_both (\n"
        "  note TEXT DEFAULT 'line1\n"
        "O\\'Brien'   -- 这是注释\n"
        ");\n"
    )
    statements = statements_of(raw)
    assert len(statements) == 1
    assert "这是注释" not in statements[0]
    tables, _indexes = sqlfile.parse(statements)
    assert dict(tables["probe_both"])["note"] == "TEXT DEFAULT 'line1\nO\\'Brien'"


def test_literal_ending_with_a_backslash_still_closes_at_the_quote():
    """``'C:\\'``：MySQL 里是没关的引号，标准 SQL 里是完整字面量——按能收尾的那种读。

    反斜杠当转义会让这类字面量一路吞到正文结尾，把后面的注释与分号也卷进来；
    转义扫描收不了尾时退回不认转义再扫一遍，两种读法都不会把引号状态漏到下一行。
    """
    raw = (
        "CREATE TABLE IF NOT EXISTS probe_backslash (\n"
        "  path TEXT DEFAULT 'C:\\'  -- 这是注释\n"
        ");\n"
        "SELECT 1;\n"
    )
    statements = statements_of(raw)
    assert len(statements) == 2, statements
    assert all("这是注释" not in statement for statement in statements)
    tables, _indexes = sqlfile.parse(statements[:1])
    assert dict(tables["probe_backslash"])["path"] == "TEXT DEFAULT 'C:\\'"


def test_strip_comments_walks_the_whole_text():
    """整段扫描：引号外的注释剥掉，引号里的两个连字符与换行原样保留。"""
    raw = "a -- 行尾注释\nb 'x\n-- 字面量里的两个连字符\ny' -- 真注释\n"
    assert sqlfile.strip_comments(raw) == "a \nb 'x\n-- 字面量里的两个连字符\ny' \n"


def test_single_line_helper_cannot_see_the_quote_of_the_previous_line():
    """单行入口只看本行：上一行开着引号时，只有整段入口才认得出这一行不是注释。"""
    raw = "note TEXT DEFAULT 'line1\n-- not a comment\n"
    assert sqlfile.strip_line_comment("-- not a comment") == ""
    assert "-- not a comment" in sqlfile.strip_comments(raw)


def test_doubled_quote_around_a_semicolon_is_kept_whole():
    """成对引号转义里的分号同样不算边界。"""
    raw = "CREATE TABLE IF NOT EXISTS probe_semi3 (note TEXT DEFAULT 'it''s;ok')"
    assert statements_of(raw) == [raw]
