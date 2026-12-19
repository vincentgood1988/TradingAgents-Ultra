"""四个「存第三方原始响应」的列：建语句里必须是 LONGTEXT，老库的 TEXT 列要被幂等放宽。

MySQL 的 TEXT 只有 64KB：写入超长正文就是 1406，整行插不进去，写端多半只记一条异常就跳过。
所以这里钉两件事：建表语句与建库脚本都写 LONGTEXT；老库已有的 TEXT 列由迁移真的改宽。
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from typing import Dict, List, Tuple

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DataError

from admin import billing_schema, large_text, sqlfile
from fusion import db as fusion_db
from fusion.macro import scheduler as macro_scheduler
from fusion.macro import snapshot as macro_snapshot
from fusion.news import scheduler as news_scheduler

PROJECT = Path(__file__).resolve().parents[2]
GENERATOR = PROJECT / "scripts" / "gen_sql_init.py"

#: 四个要放宽的列：模块、表、列。
WIDE_COLUMNS: Tuple[Tuple[str, str, str], ...] = (
    ("fusion/macro/snapshot.py", "fusion_macro_snapshot", "raw_json"),
    ("fusion/macro/scheduler.py", "fusion_macro_stat_snapshot", "payload_json"),
    ("fusion/news/scheduler.py", "fusion_news_sentiment_snapshot", "payload_json"),
    ("admin/billing_schema.py", "payment_order", "raw_payload"),
)

#: 这几张表里不许跟着变成大对象的业务列：跟着改只会多占行外存储。
STAYS_TEXT: Tuple[Tuple[str, str], ...] = (
    ("fusion_macro_snapshot", "source"),
    ("fusion_macro_stat_snapshot", "source"),
    ("payment_order", "status"),
    ("payment_order", "currency"),
)

#: 新增的配额小时表（T2-9）：``init.sql`` 的表数从 54 变 55 就是因为它。只改数字不够——
#: 表在不在集合里、四列的类型是不是与运行时建表语句（``quota_store.DDL``）逐字一致，
#: 都要在下面读出来，否则下次再丢一张表还是只能靠猜数字。
HOURLY_TABLE = "fusion_usage_hourly"
HOURLY_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("user_id", "VARCHAR(36) NOT NULL"),
    ("usage_hour", "VARCHAR(13) NOT NULL"),
    ("kind", "VARCHAR(16) NOT NULL"),
    ("used", "INTEGER NOT NULL DEFAULT 0"),
)

MODULES = {
    "fusion/macro/snapshot.py": (macro_snapshot, "DDL"),
    "fusion/macro/scheduler.py": (macro_scheduler, "STAT_DDL"),
    "fusion/news/scheduler.py": (news_scheduler, "SENTIMENT_DDL"),
    "admin/billing_schema.py": (billing_schema, "DDL"),
}


def big_json() -> str:
    """一份超过 64KB 的第三方原文：TEXT 装不下，LONGTEXT 装得下。"""
    payload = json.dumps({"items": ["x" * 400] * 200}, ensure_ascii=False)
    assert len(payload.encode("utf-8")) > 65535
    return payload


def module_ddl(path: str) -> str:
    module, attribute = MODULES[path]
    ddl = getattr(module, attribute)
    if isinstance(ddl, str):
        return ddl
    return "\n".join(item if item.strip().endswith(";") else item + ";" for item in ddl)



def declared(statement_text: str) -> Dict[str, Dict[str, str]]:
    """一份 DDL 读成「表 → 列 → 定义」；种子行与 ``SET NAMES`` 不参与结构比对。"""
    statements = [
        item for item in sqlfile.split_statements(statement_text) if item.upper().startswith("CREATE TABLE")
    ]
    tables, _indexes = sqlfile.parse(statements)
    return {name: {column: definition for column, definition in columns} for name, columns in tables.items()}


def init_sql_text() -> str:
    return (PROJECT / "sql" / "init.sql").read_text(encoding="utf-8")


def init_sql_clauses() -> Dict[str, List[str]]:
    statements = [item for item in sqlfile.split_statements(init_sql_text()) if item.upper().startswith("CREATE TABLE")]
    return sqlfile.clauses(statements)


def test_module_ddl_declares_longtext_for_the_four_columns():
    """四个列在自己的建表语句里就是 LONGTEXT：新装的库一开始就该装得下超长正文。"""
    for path, table, column in WIDE_COLUMNS:
        columns = declared(module_ddl(path))[table]
        assert columns[column].upper().startswith("LONGTEXT"), f"{path} 的 {table}.{column}：{columns[column]}"


def test_business_columns_of_the_same_tables_stay_text():
    """同一批表里的业务列仍是 TEXT：放宽只针对第三方原文，不牵连状态、币种这类列。"""
    every: Dict[str, Dict[str, str]] = {}
    for path, _table, _column in WIDE_COLUMNS:
        every.update(declared(module_ddl(path)))
    for table, column in STAYS_TEXT:
        definition = every[table][column].upper()
        # C-1 之后状态、币种这类列写的是 MySQL 原生的 ``VARCHAR(191)``：这条判的是「没被放宽成
        # 大对象」，不是「类型名恰好叫 TEXT」。放宽了会直接撞上下一条断言。
        assert definition.startswith(("VARCHAR", "TEXT")), f"{table}.{column} 被一起改了：{definition}"
        assert not definition.startswith("LONGTEXT"), f"{table}.{column} 被一起放宽了：{definition}"


def test_init_sql_declares_longtext_for_exactly_the_four_columns():
    """建库脚本里恰好这四列是 LONGTEXT，其余一列都不多。"""
    tables = declared(init_sql_text())
    for _path, table, column in WIDE_COLUMNS:
        assert tables[table][column].upper().startswith("LONGTEXT"), tables[table][column]
    wide = [
        f"{table}.{column}"
        for table, columns in tables.items()
        for column, definition in columns.items()
        if definition.upper().startswith("LONGTEXT")
    ]
    assert sorted(wide) == sorted(f"{table}.{column}" for _path, table, column in WIDE_COLUMNS)


def test_init_sql_keeps_its_table_count_and_keys():
    """重生成之后表数、字符集口径与两条唯一键都没变
    （64 = 原 61 + 资金流 / 业绩 / 比率三张快照表）。"""
    tables = declared(init_sql_text())
    assert len(tables) == 64
    assert "COLLATE" not in init_sql_text()
    clauses = init_sql_clauses()
    named = {clause.split("`")[1]: clause for clause in clauses["users"] if "`" in clause}
    assert "uk_users_phone" in named and "uk_users_invite_code" in named
    order = [clause for clause in clauses["payment_order"] if "uk_order_idem" in clause]
    assert order == ["UNIQUE KEY `uk_order_idem` (`trade_id`, `user_id`, `amount_cents`)"], order


def test_init_sql_carries_the_hourly_quota_table_column_by_column():
    """小时配额表在 ``init.sql`` 里，四列与运行时建表语句逐字一致——不是只在表数上凑够 55。

    列宽单独钉住：小时键是 ``YYYY-MM-DDTHH`` 共 13 个字符，写成 11 在 MySQL 严格模式下插入
    直接报 Data too long，而宽松的库上一切照常——同一个错只在真库上现形。
    唯一键也要在：没有它，同一小时的并发插入会各写一行，小时计数被拆散成两份。
    """
    from admin import quota_store

    generated = declared(init_sql_text())
    runtime = "\n".join(
        item if item.strip().endswith(";") else item + ";" for item in quota_store.DDL
    )
    assert generated[HOURLY_TABLE] == dict(HOURLY_COLUMNS)
    assert generated[HOURLY_TABLE] == declared(runtime)[HOURLY_TABLE]
    assert [
        clause for clause in init_sql_clauses()[HOURLY_TABLE] if "uk_usage_hour" in clause
    ] == ["CONSTRAINT uk_usage_hour UNIQUE (user_id, usage_hour, kind)"]


@pytest.fixture(scope="module")
def generator():
    spec = importlib.util.spec_from_file_location("gen_sql_init_for_large_text", GENERATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generator_keeps_longtext_when_it_reexports_a_declaration(generator):
    """导出走「声明原样落进脚本」：LONGTEXT 不许在这一步被抹平成窄类型。

    C-1 把「先反射再按声明还原 LONGTEXT」那一段删了：反射会把大对象列抹平成 TEXT，
    导出只能靠另一份列清单还原回来。现在声明直接进脚本，这里钉的就是「原样」这一面。
    """
    statement = (
        "CREATE TABLE IF NOT EXISTS probe_wide ("
        "id INTEGER NOT NULL AUTO_INCREMENT, raw_json LONGTEXT, note TEXT, PRIMARY KEY (id))"
    )
    script = generator.render_declared(statement)
    assert "raw_json LONGTEXT" in script
    assert "note TEXT" in script


def test_build_puts_the_four_columns_at_longtext(generator):
    """整份生成结果里这四列都是 LONGTEXT：不只是 init.sql 改对了，生成器也得产出同一个口径。

    生成器同样要带上 T2-9 的小时配额表：表数按实际读，新表在不在生成结果里由下面点名证明。
    """
    script, total = generator.build()
    assert total == 64
    tables = declared(script)
    assert tables[HOURLY_TABLE] == dict(HOURLY_COLUMNS)
    for _path, table, column in WIDE_COLUMNS:
        assert tables[table][column].upper().startswith("LONGTEXT"), tables[table][column]


def test_widen_refuses_a_call_without_columns():
    """不给列名就什么都不动：放宽必须按名点，不能顺手扫全库。"""
    with pytest.raises(large_text.LargeTextError) as caught:
        large_text.widen(None, "probe_absent", ())
    assert "probe_absent" in str(caught.value)


# ─── 真 MySQL 8：卡面点名的「老库 TEXT 列被真的改宽」 ──────────────────────────
MYSQL_TEST_URL = os.environ.get("MYSQL_TEST_URL", "")

needs_mysql = pytest.mark.skipif(
    not MYSQL_TEST_URL,
    reason="没有 MYSQL_TEST_URL：跳过真 MySQL 用例，不假装通过",
)


def column_state(engine, table: str) -> Dict[str, Tuple[str, str]]:
    """列名 →（类型, 是否可空）：真库上直接读 ``information_schema``。"""
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT column_name AS column_name, data_type AS data_type, "
                "is_nullable AS is_nullable FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :table"
            ),
            {"table": table},
        ).fetchall()
    return {str(row[0]): (str(row[1]), str(row[2])) for row in rows}


def downgrade_to_text(engine, table: str, column: str) -> None:
    """把一列改回老库的样子：类型退回有上限的 TEXT，可空性照原样。"""
    nullable = column_state(engine, table)[column][1]
    suffix = "" if nullable == "YES" else " NOT NULL"
    with engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE {table} MODIFY `{column}` TEXT{suffix}"))


@needs_mysql
def test_a_text_column_rejects_64kb_then_widening_accepts_it(mysql_engine):
    """先复现 1406，再放宽：同一条超过 64KB 的正文改前写不进去、改后写得进去。"""
    payload = big_json()
    with mysql_engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE probe_wide_1406 ("
                "id INTEGER PRIMARY KEY AUTO_INCREMENT, "
                "raw_json TEXT NULL, "
                "payload_json TEXT NOT NULL)"
            )
        )
    with mysql_engine.begin() as conn:
        with pytest.raises(DataError) as caught:
            conn.execute(text("INSERT INTO probe_wide_1406 (raw_json) VALUES (:body)"), {"body": payload})
    assert "1406" in str(caught.value), str(caught.value)
    assert "Data too long" in str(caught.value)

    large_text.reset_cache()
    assert large_text.widen(mysql_engine, "probe_wide_1406", ("raw_json", "payload_json")) == {
        "raw_json": large_text.ACTION_WIDENED,
        "payload_json": large_text.ACTION_WIDENED,
    }
    state = column_state(mysql_engine, "probe_wide_1406")
    assert state["raw_json"] == ("longtext", "YES")
    assert state["payload_json"] == ("longtext", "NO"), "放宽顺手把 NOT NULL 丢了"

    large_text.reset_cache()
    assert large_text.widen(mysql_engine, "probe_wide_1406", ("raw_json", "payload_json")) == {
        "raw_json": large_text.ACTION_LONG_TEXT,
        "payload_json": large_text.ACTION_LONG_TEXT,
    }
    assert column_state(mysql_engine, "probe_wide_1406") == state

    with mysql_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO probe_wide_1406 (raw_json, payload_json) VALUES (:a, :b)"),
            {"a": payload, "b": payload},
        )
        stored = conn.execute(
            text(
                "SELECT LENGTH(raw_json) AS raw, LENGTH(payload_json) AS payload "
                "FROM probe_wide_1406"
            )
        ).first()
    assert tuple(stored) == (len(payload.encode("utf-8")), len(payload.encode("utf-8")))


@needs_mysql
def test_an_old_database_is_widened_by_each_owner_entry(mysql_engine):
    """老库的四个 TEXT 列：各自归属的建表入口跑一遍就变宽，跑第二遍不报错也不变样。"""
    for _path, table, column in WIDE_COLUMNS:
        downgrade_to_text(mysql_engine, table, column)
    for _path, table, column in WIDE_COLUMNS:
        assert column_state(mysql_engine, table)[column][0] == "text"

    stations = (
        ("宏观快照", lambda: macro_snapshot.ensure_schema(engine=mysql_engine)),
        ("宏观统计快照", lambda: macro_scheduler.ensure_stat_schema(engine=mysql_engine)),
        ("新闻情绪快照", lambda: news_scheduler.ensure_sentiment_schema(engine=mysql_engine)),
        ("支付订单", lambda: billing_schema.migrate(mysql_engine)),
    )
    for _round in (1, 2):
        fusion_db.set_engine(None)
        large_text.reset_cache()
        for _label, call in stations:
            call()
        for _path, table, column in WIDE_COLUMNS:
            assert column_state(mysql_engine, table)[column][0] == "longtext", f"{table}.{column} 没变宽"

    assert column_state(mysql_engine, "fusion_macro_snapshot")["raw_json"] == ("longtext", "YES")
    assert column_state(mysql_engine, "fusion_macro_stat_snapshot")["payload_json"] == ("longtext", "NO")
    assert column_state(mysql_engine, "fusion_news_sentiment_snapshot")["payload_json"] == ("longtext", "NO")
    assert column_state(mysql_engine, "payment_order")["raw_payload"] == ("longtext", "YES")

    payload = big_json()
    fusion_db.insert_row(
        "fusion_macro_snapshot",
        {"snapshot_date": "2026-01-05", "raw_json": payload},
        macro_snapshot.COLUMNS,
        engine=mysql_engine,
    )
    stored = fusion_db.fetch_one(
        "SELECT LENGTH(raw_json) AS size FROM fusion_macro_snapshot WHERE snapshot_date = :day",
        {"day": "2026-01-05"},
        engine=mysql_engine,
    )
    assert stored is not None and stored["size"] == len(payload.encode("utf-8"))


@needs_mysql
def test_widen_refuses_a_column_that_is_not_text(mysql_engine):
    """列不是有上限的文本列时不猜着改：报出库里真实的类型，让人先核对。"""
    with mysql_engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE probe_wide_other "
                "(id INTEGER PRIMARY KEY AUTO_INCREMENT, note VARCHAR(64) NULL)"
            )
        )
    large_text.reset_cache()
    with pytest.raises(large_text.LargeTextError) as caught:
        large_text.widen(mysql_engine, "probe_wide_other", ("note",))
    assert "varchar" in str(caught.value)
    assert column_state(mysql_engine, "probe_wide_other")["note"][0] == "varchar"


@needs_mysql
def test_widen_refuses_when_the_table_is_missing(mysql_engine):
    """表读不到时停手：不把「没有这张表」当成「不用放宽」。"""
    large_text.reset_cache()
    with pytest.raises(large_text.LargeTextError) as caught:
        large_text.widen(mysql_engine, "probe_absent_table", ("raw_json",))
    assert "probe_absent_table" in str(caught.value)


@needs_mysql
def test_widen_refuses_a_column_the_table_does_not_have(mysql_engine):
    """表在、列不在：点名是哪一列，不静默跳过。"""
    with mysql_engine.begin() as conn:
        conn.execute(
            text("CREATE TABLE probe_wide_thin (id INTEGER PRIMARY KEY AUTO_INCREMENT, note TEXT)")
        )
    large_text.reset_cache()
    with pytest.raises(large_text.LargeTextError) as caught:
        large_text.widen(mysql_engine, "probe_wide_thin", ("raw_json",))
    assert "raw_json" in str(caught.value)
    assert column_state(mysql_engine, "probe_wide_thin")["note"][0] == "text"


def column_meta(engine, table: str) -> Dict[str, Dict[str, str]]:
    """列名 →（类型, 可空性, 排序规则）：看放宽有没有顺手改掉别的属性。"""
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT column_name AS column_name, data_type AS data_type, "
                "is_nullable AS is_nullable, collation_name AS collation_name "
                "FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :table"
            ),
            {"table": table},
        ).mappings().all()
    return {
        str(row["column_name"]): {
            "type": str(row["data_type"]),
            "nullable": str(row["is_nullable"]),
            "collation": str(row["collation_name"] or ""),
        }
        for row in rows
    }


@needs_mysql
def test_widen_keeps_the_column_collation(mysql_engine):
    """列上原本挂着的排序规则要留着：MODIFY 重写整列属性，漏了 COLLATE 就把口径换了。"""
    with mysql_engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE probe_wide_collation ("
                "id INTEGER PRIMARY KEY AUTO_INCREMENT, "
                "raw_json TEXT NULL COLLATE utf8mb4_unicode_ci COMMENT '回执原文')"
            )
        )
    before = column_meta(mysql_engine, "probe_wide_collation")["raw_json"]
    assert before["collation"] == "utf8mb4_unicode_ci"

    large_text.reset_cache()
    large_text.widen(mysql_engine, "probe_wide_collation", ("raw_json",))
    after = column_meta(mysql_engine, "probe_wide_collation")["raw_json"]
    assert after["type"] == "longtext"
    assert after["collation"] == "utf8mb4_unicode_ci"
    with mysql_engine.begin() as conn:
        comment = conn.execute(
            text(
                "SELECT column_comment AS column_comment FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = 'probe_wide_collation' "
                "AND column_name = 'raw_json'"
            )
        ).scalar()
    assert comment == "回执原文", "放宽把列注释丢了"


@needs_mysql
def test_the_real_write_paths_widen_then_write_over_64kb(mysql_engine):
    """老库上不做任何显式迁移调用：每条真实写路径自己先把列放宽，再把超长正文写进去。

    这是事故现场那一条路：`fusion_macro_poll` 先落快照、再落统计快照，两处都在写之前
    走各自的建表入口。顺序要是反了，部署后第一次轮询照样 1406。
    """
    # 先把库清空：列退回 TEXT 时，上一级用例留下的超长行同样装不下（1406），
    # 那是「类型变窄」一边的限制，与本用例要验的「写之前先放宽」无关。
    with mysql_engine.begin() as conn:
        for _path, table, _column in WIDE_COLUMNS:
            conn.execute(text(f"DELETE FROM {table}"))
    for _path, table, column in WIDE_COLUMNS:
        downgrade_to_text(mysql_engine, table, column)
    for _path, table, column in WIDE_COLUMNS:
        assert column_state(mysql_engine, table)[column][0] == "text"
    large_text.reset_cache()

    payload = big_json()
    series = [{"indicator": "M4", "period": "2026-01", "value": "x" * 400} for _ in range(200)]

    stored = macro_snapshot.save(
        {
            "snapshot_date": "2026-01-06",
            "data_date": "2026-01-01",
            "source": "nbs",
            "raw": {"series": series, "errors": [], "datasets": []},
        },
        engine=mysql_engine,
    )
    assert stored["snapshot_date"] == "2026-01-06"

    stat_row = macro_scheduler.record_stat_snapshot(
        {"trade_date": "2026-01-06", "total_rows": len(series), "series": series, "indicators": []},
        engine=mysql_engine,
    )
    assert stat_row is not None

    news_row = news_scheduler.record_sentiment_snapshot(
        {"as_of": "2026-01-06T10:00:00+08:00", "total_items": 200, "items": series},
        engine=mysql_engine,
    )
    assert news_row is not None

    for _path, table, column in WIDE_COLUMNS[:3]:
        assert column_state(mysql_engine, table)[column][0] == "longtext", f"{table}.{column} 没被放宽"
    sizes = {
        table: fusion_db.fetch_one(
            f"SELECT LENGTH({column}) AS size FROM {table} ORDER BY id DESC LIMIT 1", engine=mysql_engine
        )["size"]
        for _path, table, column in WIDE_COLUMNS[:3]
    }
    assert all(size > 65535 for size in sizes.values()), sizes
    assert payload  # 同一份超长正文的字节数在别的用例里已经量过


@needs_mysql
def test_the_order_write_path_widens_payment_order_before_inserting(mysql_engine):
    """支付订单那条路同样先放宽再写：老库上直接下单，回执原文超过 64KB 也要写进去。"""
    from admin import billing_store

    with mysql_engine.begin() as conn:
        conn.execute(text("DELETE FROM payment_order"))
    downgrade_to_text(mysql_engine, "payment_order", "raw_payload")
    assert column_state(mysql_engine, "payment_order")["raw_payload"][0] == "text"
    large_text.reset_cache()
    billing_store.reset_ready()

    payload = big_json()
    billing_store.insert(
        "payment_order",
        {
            "id": "order-fix12-0001",
            "trade_id": "trade-fix12-0001",
            "user_id": "user-fix12",
            "channel_code": "alipay",
            "amount_cents": 100,
            "currency": "CNY",
            "status": "pending",
            "raw_payload": payload,
            "created_at": "2026-01-06T10:00:00+00:00",
        },
        engine=mysql_engine,
    )
    assert column_state(mysql_engine, "payment_order")["raw_payload"][0] == "longtext"
    stored = fusion_db.fetch_one(
        "SELECT LENGTH(raw_payload) AS size FROM payment_order WHERE id = :id",
        {"id": "order-fix12-0001"},
        engine=mysql_engine,
    )
    assert stored["size"] == len(payload.encode("utf-8"))


@needs_mysql
def test_widen_keeps_an_expression_default(mysql_engine):
    """列上有表达式默认值时不许一律丢掉：放宽后默认值还在，插入不给这一列仍能取到新值。"""
    with mysql_engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE probe_wide_default ("
                "id INTEGER PRIMARY KEY AUTO_INCREMENT, "
                "raw_json TEXT NULL DEFAULT (uuid()))"
            )
        )
    large_text.reset_cache()
    large_text.widen(mysql_engine, "probe_wide_default", ("raw_json",))
    with mysql_engine.begin() as conn:
        meta = conn.execute(
            text(
                "SELECT data_type AS data_type, column_default AS column_default "
                "FROM information_schema.columns WHERE table_schema = DATABASE() "
                "AND table_name = 'probe_wide_default' AND column_name = 'raw_json'"
            )
        ).one()
        assert meta[0] == "longtext"
        assert "uuid" in str(meta[1]).lower(), meta[1]
        conn.execute(text("INSERT INTO probe_wide_default (id) VALUES (1)"))
        filled = conn.execute(
            text("SELECT LENGTH(raw_json) AS size FROM probe_wide_default WHERE id = 1")
        ).scalar()
    assert filled and filled > 0


#: 重写一句 MODIFY 时要照抄回来的列属性：这里只看拼出来的语句，不连库。
MODIFY_ROW = {
    "is_nullable": "YES",
    "character_set_name": "utf8mb4",
    "collation_name": "utf8mb4_0900_ai_ci",
    "column_default": None,
    "extra": "",
    "column_comment": "",
}


def test_modify_sql_quotes_the_table_as_well_as_the_column():
    """表名与列名都带反引号：表名撞保留字时裸写整条 ``ALTER`` 报 1064，放宽在下发那一刻就失败。"""
    statement = large_text._modify_sql("fusion_macro_snapshot", "raw_json", MODIFY_ROW)
    assert statement.startswith("ALTER TABLE `fusion_macro_snapshot` MODIFY `raw_json` LONGTEXT"), statement
    assert "ALTER TABLE fusion_macro_snapshot " not in statement


def test_modify_sql_quotes_a_table_named_like_a_reserved_word():
    """``rank`` / ``key`` / ``groups`` 都是 MySQL 8 的保留字：表名和列名一样要加引号。"""
    for table, column in (("rank", "key"), ("groups", "raw_json"), ("key", "rank")):
        statement = large_text._modify_sql(table, column, MODIFY_ROW)
        assert statement.split(" MODIFY ")[0] == f"ALTER TABLE `{table}`", statement
        assert statement.split(" MODIFY ")[1].startswith(f"`{column}` LONGTEXT"), statement


def test_modify_sql_quotes_each_segment_of_a_qualified_table():
    """``schema.table`` 逐段加引号：整段包一层会变成一张名叫 ``schema.table`` 的表。"""
    statement = large_text._modify_sql("fusion.rank", "raw_json", MODIFY_ROW)
    assert statement.startswith("ALTER TABLE `fusion`.`rank` MODIFY `raw_json` LONGTEXT"), statement
    assert "`fusion.rank`" not in statement
    # 已经带反引号的表名不会再被包一层：整段包两次会拼出一张名字里带反引号的表
    assert large_text._modify_sql("`fusion`.`rank`", "raw_json", MODIFY_ROW) == statement


def test_modify_sql_keeps_the_rest_of_the_column_definition():
    """加强引号只是拼接口径：可空性、字符集、排序规则、注释一个不丢、顺序不变。"""
    statement = large_text._modify_sql("probe", "raw_json", MODIFY_ROW)
    assert statement == (
        "ALTER TABLE `probe` MODIFY `raw_json` LONGTEXT "
        "CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci NULL"
    ), statement
    assert large_text._modify_sql("probe", "raw_json", {**MODIFY_ROW, "is_nullable": "NO"}).endswith("NOT NULL")


def test_modify_sql_refuses_a_literal_default():
    """文本列带字面量默认值这种事只在旧结构里出现过：重写会丢或写坏它，停手让人核对。"""
    row = {
        "is_nullable": "YES",
        "character_set_name": "utf8mb4",
        "collation_name": "utf8mb4_0900_ai_ci",
        "column_default": "x",
        "extra": "",
        "column_comment": "",
    }
    with pytest.raises(large_text.LargeTextError) as caught:
        large_text._modify_sql("probe", "raw_json", row)
    assert "raw_json" in str(caught.value)


@needs_mysql
def test_widen_accepts_an_open_connection(mysql_engine):
    """传连接也认：调用方已经在一段事务里时用它，不另开一条（不给自己制造锁等待）。"""
    with mysql_engine.begin() as conn:
        conn.execute(
            text("CREATE TABLE probe_wide_conn (id INTEGER PRIMARY KEY AUTO_INCREMENT, raw_json TEXT NULL)")
        )
    large_text.reset_cache()
    with mysql_engine.begin() as conn:
        assert large_text.widen(conn, "probe_wide_conn", ("raw_json",)) == {"raw_json": "widened"}
        found = conn.execute(
            text(
                "SELECT data_type AS data_type FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = 'probe_wide_conn' "
                "AND column_name = 'raw_json'"
            )
        ).scalar()
    assert found == "longtext"


@needs_mysql
def test_widen_runs_on_a_table_whose_name_is_a_reserved_word(mysql_engine):
    """真库上表名撞保留字（``rank`` / ``key``）：放宽语句真的跑得通，列变宽、名字与可空性都不变。"""
    with mysql_engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS `rank`"))
        conn.execute(text("CREATE TABLE `rank` (id INTEGER PRIMARY KEY AUTO_INCREMENT, `key` TEXT NOT NULL)"))
    large_text.reset_cache()
    assert large_text.widen(mysql_engine, "rank", ("key",)) == {"key": large_text.ACTION_WIDENED}
    assert column_state(mysql_engine, "rank")["key"] == ("longtext", "NO")
    with mysql_engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS `rank`"))


@needs_mysql
def test_widen_queries_the_database_once_per_engine_and_group(mysql_engine):
    """同一引擎同一批列只查一次库：第二次不再动库（读端每个请求都会走建表入口）。"""
    with mysql_engine.begin() as conn:
        conn.execute(
            text("CREATE TABLE probe_wide_once (id INTEGER PRIMARY KEY AUTO_INCREMENT, raw_json TEXT NULL)")
        )
    large_text.reset_cache()
    assert large_text.widen(mysql_engine, "probe_wide_once", ("raw_json",)) == {"raw_json": "widened"}
    # 背着缓存把列退回 TEXT：第二遍若不查库，就不会发现、也不会再放宽
    with mysql_engine.begin() as conn:
        conn.execute(text("ALTER TABLE probe_wide_once MODIFY `raw_json` TEXT NULL"))
    assert large_text.widen(mysql_engine, "probe_wide_once", ("raw_json",)) == {"raw_json": "widened"}
    assert column_state(mysql_engine, "probe_wide_once")["raw_json"][0] == "text"
    large_text.reset_cache()
    assert large_text.widen(mysql_engine, "probe_wide_once", ("raw_json",)) == {"raw_json": "widened"}
    assert column_state(mysql_engine, "probe_wide_once")["raw_json"][0] == "longtext"


@needs_mysql
def test_a_read_path_survives_a_column_type_drift_while_the_write_path_refuses(mysql_engine):
    """``raw_json`` 被人工改成 VARCHAR：读接口照常返回行，写路径照旧 fail-closed。

    放宽是 DDL，列类型一旦不是预期的那几档它会以 ``LargeTextError`` 停手。读路径不该下发它，
    否则一次类型漂移就把 ``/v1/fusion/macro/cycle``、``/macro/stat`` 直接拖成 500。
    """
    large_text.reset_cache()
    with mysql_engine.begin() as conn:
        conn.execute(text("DELETE FROM fusion_macro_snapshot"))

    macro_snapshot.save(
        {"snapshot_date": "2026-02-01", "raw": {"series": [{"period_code": "202601"}]}},
        engine=mysql_engine,
    )
    assert column_state(mysql_engine, "fusion_macro_snapshot")["raw_json"][0] == "longtext"
    normal = macro_snapshot.load_latest(engine=mysql_engine)
    assert normal["snapshot_date"] == "2026-02-01"
    assert normal["raw"]["series"] == [{"period_code": "202601"}]

    with mysql_engine.begin() as conn:
        conn.execute(text("ALTER TABLE fusion_macro_snapshot MODIFY `raw_json` VARCHAR(64) NULL"))
    assert column_state(mysql_engine, "fusion_macro_snapshot")["raw_json"][0] == "varchar"

    for _round in (1, 2):
        large_text.reset_cache()
        latest = macro_snapshot.load_latest(engine=mysql_engine)
        assert latest["snapshot_date"] == "2026-02-01"
        assert latest["raw"]["series"] == [{"period_code": "202601"}]
        one = macro_snapshot.load("2026-02-01", engine=mysql_engine)
        assert one["snapshot_date"] == "2026-02-01"
        # 读路径既没抛错，也没背着自己把库改宽
        assert column_state(mysql_engine, "fusion_macro_snapshot")["raw_json"][0] == "varchar"

    large_text.reset_cache()
    with pytest.raises(large_text.LargeTextError) as caught:
        macro_snapshot.save({"snapshot_date": "2026-02-02", "raw": {"series": []}}, engine=mysql_engine)
    assert "varchar" in str(caught.value)
    assert column_state(mysql_engine, "fusion_macro_snapshot")["raw_json"][0] == "varchar"

    with mysql_engine.begin() as conn:
        conn.execute(text("ALTER TABLE fusion_macro_snapshot MODIFY `raw_json` LONGTEXT NULL"))


@needs_mysql
def test_a_stat_snapshot_read_survives_a_column_drift_while_the_write_path_refuses(mysql_engine):
    """``fusion_macro_stat_snapshot.payload_json`` 被人工改成 VARCHAR：读路径照常返回，写路径照旧停手。

    放宽是 DDL，列类型一旦不是预期的那几档，``large_text.widen`` 会以 ``LargeTextError`` 停手。
    读路径不下发它，否则一次类型漂移就把 ``GET /v1/fusion/macro/stat`` 拖成 500。
    """
    table = "fusion_macro_stat_snapshot"
    large_text.reset_cache()
    with mysql_engine.begin() as conn:
        conn.execute(text(f"DELETE FROM {table}"))

    row = macro_scheduler.record_stat_snapshot(
        {"trade_date": "2026-01-06", "series": [{"indicator": "M4"}]}, engine=mysql_engine
    )
    assert row is not None
    assert column_state(mysql_engine, table)["payload_json"][0] == "longtext"
    normal = macro_scheduler.load_stat_snapshot(engine=mysql_engine)
    assert normal["payload"]["series"] == [{"indicator": "M4"}]

    with mysql_engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE {table} MODIFY `payload_json` VARCHAR(64) NOT NULL"))
    assert column_state(mysql_engine, table)["payload_json"][0] == "varchar"

    for _round in (1, 2):
        large_text.reset_cache()
        loaded = macro_scheduler.load_stat_snapshot(engine=mysql_engine)
        assert loaded["payload"]["series"] == [{"indicator": "M4"}]
        # 读路径既没抛错，也没背着自己把库改宽
        assert column_state(mysql_engine, table)["payload_json"][0] == "varchar"

    large_text.reset_cache()
    with pytest.raises(large_text.LargeTextError) as caught:
        macro_scheduler.record_stat_snapshot(
            {"trade_date": "2026-01-06", "series": [{"indicator": "M5"}]}, engine=mysql_engine
        )
    assert "varchar" in str(caught.value)
    assert column_state(mysql_engine, table)["payload_json"][0] == "varchar"

    with mysql_engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE {table} MODIFY `payload_json` LONGTEXT NOT NULL"))


@needs_mysql
def test_a_sentiment_snapshot_read_survives_a_column_drift_while_the_write_path_refuses(mysql_engine):
    """``fusion_news_sentiment_snapshot.payload_json`` 被人工改成 VARCHAR：读路径照常返回，写路径照旧停手。

    同一条口径的另一个归属入口，对应 ``GET /v1/fusion/news/sentiment``。
    """
    table = "fusion_news_sentiment_snapshot"
    large_text.reset_cache()
    with mysql_engine.begin() as conn:
        conn.execute(text(f"DELETE FROM {table}"))

    row = news_scheduler.record_sentiment_snapshot({"total_items": 1, "items": []}, engine=mysql_engine)
    assert row is not None
    assert column_state(mysql_engine, table)["payload_json"][0] == "longtext"
    normal = news_scheduler.load_sentiment_snapshot(engine=mysql_engine)
    assert normal["total_items"] == 1
    assert normal["payload"]["items"] == []

    with mysql_engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE {table} MODIFY `payload_json` VARCHAR(64) NOT NULL"))
    assert column_state(mysql_engine, table)["payload_json"][0] == "varchar"

    for _round in (1, 2):
        large_text.reset_cache()
        loaded = news_scheduler.load_sentiment_snapshot(engine=mysql_engine)
        assert loaded["total_items"] == 1
        assert loaded["payload"]["items"] == []
        assert column_state(mysql_engine, table)["payload_json"][0] == "varchar"

    large_text.reset_cache()
    with pytest.raises(large_text.LargeTextError) as caught:
        news_scheduler.record_sentiment_snapshot({"total_items": 2, "items": []}, engine=mysql_engine)
    assert "varchar" in str(caught.value)
    assert column_state(mysql_engine, table)["payload_json"][0] == "varchar"

    with mysql_engine.begin() as conn:
        conn.execute(text(f"ALTER TABLE {table} MODIFY `payload_json` LONGTEXT NOT NULL"))
