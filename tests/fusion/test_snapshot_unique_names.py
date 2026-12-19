"""迁移留证：每遍各留一张新快照，撞名换名，行数对不上就停手。

同一张表在一天里被迁移两次，两次的快照必须同名不同表、各留各的行数；
名字被占用（含建表那一刻被别人抢先）只许换名重试，不许把库的建表错误抛到启动路径上；
快照建成后源表还在变，就报错点名两个行数，这张不可信的快照不留。

全部用例都跑在真 MySQL 临时库上（建表语句是 MySQL 原生语法，旧方言解析不了）：
每个用例开一个独立临时库、用完删库；``MYSQL_TEST_URL`` 没配就跳过，不假装通过。
"""

from __future__ import annotations

from typing import Any, List

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError

from admin import table_schema, wallet_schema
from api.services import auth_service
from conftest import temporary_mysql_database

from test_wallet_cards import USER_A, card_indexes, legacy_card_engine

DAY = "20261107"
STAMP = "031500"
CARD = wallet_schema.CARD_TABLE


def table_rows(engine: Any, name: str) -> int:
    with engine.begin() as conn:
        return int(conn.execute(text(f"SELECT COUNT(*) FROM {name}")).scalar() or 0)


def table_exists(engine: Any, name: str) -> bool:
    """这张表在不在：问库的目录表（``information_schema``），不信按连接缓存的反射结果。"""
    with engine.begin() as conn:
        probe = (
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name = :name"
        )
        return int(conn.execute(text(probe), {"name": name}).scalar() or 0) > 0


def backup_tables(engine: Any) -> List[str]:
    """库里的快照表名：按后缀在目录表里查。"""
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name LIKE :pattern"
            ),
            {"pattern": "%" + table_schema.BACKUP_SUFFIX + "%"},
        ).fetchall()
    return sorted(str(row[0]) for row in rows)


@pytest.fixture
def source_engine():
    """一张三行的源表：快照的对照物。"""
    with temporary_mysql_database("snap-source", install_schema=False) as engine:
        with engine.begin() as conn:
            conn.execute(
                text("CREATE TABLE probe_source (id INTEGER NOT NULL PRIMARY KEY, note TEXT)")
            )
            for index in range(3):
                conn.execute(
                    text("INSERT INTO probe_source (id, note) VALUES (:id, :note)"),
                    {"id": index, "note": f"row-{index}"},
                )
        yield engine


# ── 一、快照名每遍都新 ────────────────────────────────────────────

def test_two_snapshots_of_the_same_table_get_two_names(source_engine):
    """同一天连留两次：两个名字、两张表、各 3 行，源表一行不动。"""
    with source_engine.begin() as conn:
        first = table_schema.snapshot(conn, "probe_source", DAY)
    with source_engine.begin() as conn:
        second = table_schema.snapshot(conn, "probe_source", DAY)

    assert first != second
    assert first.startswith(f"probe_source{table_schema.BACKUP_SUFFIX}{DAY}_")
    assert second.startswith(f"probe_source{table_schema.BACKUP_SUFFIX}{DAY}_")
    print("SNAPSHOT-1", first, table_rows(source_engine, first))
    print("SNAPSHOT-2", second, table_rows(source_engine, second))
    assert table_rows(source_engine, first) == 3
    assert table_rows(source_engine, second) == 3
    assert table_rows(source_engine, "probe_source") == 3


def test_a_taken_name_is_skipped_instead_of_failing(source_engine):
    """名字先被人占了：换下一个名字新建，占位表原样留着，不报错。"""
    taken = table_schema.snapshot_name("probe_source", DAY, STAMP)
    with source_engine.begin() as conn:
        conn.execute(text(f"CREATE TABLE {taken} (id INTEGER, marker TEXT)"))
        conn.execute(text(f"INSERT INTO {taken} (id, marker) VALUES (99, 'old')"))
        name = table_schema.snapshot(conn, "probe_source", DAY, stamp=STAMP)

    print("TAKEN", taken, "NEW", name)
    assert name == f"{taken}_2"
    with source_engine.begin() as conn:
        kept = [tuple(row) for row in conn.execute(text(f"SELECT id, marker FROM {taken}")).fetchall()]
    assert kept == [(99, "old")]
    assert table_rows(source_engine, name) == 3


def test_the_create_itself_losing_the_race_moves_to_the_next_name(source_engine, monkeypatch):
    """建表那一刻别人抢先建了同名表：库抛「已存在」，照旧换下一个名字，不抛给调用方。"""
    real = table_schema._copy_table
    calls: List[str] = []

    def raced(conn, table, name):
        calls.append(name)
        if len(calls) == 1:
            real(conn, table, name)
        real(conn, table, name)

    monkeypatch.setattr(table_schema, "_copy_table", raced)
    with source_engine.begin() as conn:
        name = table_schema.snapshot(conn, "probe_source", DAY, stamp=STAMP)

    print("CREATE-ATTEMPTS", calls, "NAME", name)
    assert len(calls) == 2
    assert name == f"probe_source_bak_{DAY}_{STAMP}_2"
    assert table_rows(source_engine, name) == 3


def test_a_real_create_failure_is_not_swallowed(source_engine, monkeypatch):
    """不是撞名的失败照原样抛：换名重试只对「这个名字已经有了」生效。"""

    def broken(conn, table, name):
        raise OperationalError("CREATE TABLE", {}, RuntimeError("disk I/O error"))

    monkeypatch.setattr(table_schema, "_copy_table", broken)
    with pytest.raises(OperationalError):
        with source_engine.begin() as conn:
            table_schema.snapshot(conn, "probe_source", DAY, stamp=STAMP)


# ── 二、快照行数必须与源表一致 ────────────────────────────────────

def test_a_source_changed_after_the_copy_is_reported_with_both_row_counts(source_engine, monkeypatch):
    """快照建成后源表又被写：报错点名两个行数，这张快照不留。"""
    real = table_schema._copy_table
    name = table_schema.snapshot_name("probe_source", DAY, STAMP)

    def row_arrives_after_the_copy(conn, table, target):
        real(conn, table, target)
        conn.execute(text(f"INSERT INTO {table} (id, note) VALUES (99, 'late')"))

    monkeypatch.setattr(table_schema, "_copy_table", row_arrives_after_the_copy)
    with pytest.raises(table_schema.SnapshotRowsMismatch) as excinfo:
        with source_engine.begin() as conn:
            table_schema.snapshot(conn, "probe_source", DAY, stamp=STAMP)

    message = str(excinfo.value)
    print("MISMATCH", message)
    assert name in message
    assert "3" in message and "4" in message
    assert table_exists(source_engine, name) is False
    assert backup_tables(source_engine) == []
    # 那条「后到的行」留在源表里：MySQL 的建表语句会隐式提交当前事务，回滚不到它。
    # 修复前跑在旧方言上靠「DDL 可回滚」才把这一行一起撤掉——那是库的语义，不是产品承诺。
    # 本用例守的是「行数对不上就报错、这张快照不留」，源表的行数只用来对照报错里的两个读数。
    assert table_rows(source_engine, "probe_source") == 4


# ── 三、钱包：同一天两遍迁移各留一张 ──────────────────────────────

def restore_legacy_card(engine: Any) -> None:
    """把已收口的卡表打回老形态：非唯一索引 + 同一 user 三行。"""
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX uk_card_user ON withdraw_bank_card"))
        conn.execute(text("CREATE INDEX idx_card_user ON withdraw_bank_card(user_id)"))
        for tail in ("1111", "2222"):
            conn.execute(
                text(
                    "INSERT INTO withdraw_bank_card (id, user_id, holder_name_enc, card_no_enc, card_tail, "
                    "bank_name, created_at) VALUES (:id, :user_id, :holder, :card_no, :tail, '招商银行', :created_at)"
                ),
                {
                    "id": f"CARD-OLD-{tail}",
                    "user_id": USER_A,
                    "holder": auth_service.encrypt_secret("张三"),
                    "card_no": auth_service.encrypt_secret(f"622202000000{tail}"),
                    "tail": tail,
                    "created_at": f"2026-10-0{tail[-1]}T00:00:00+00:00",
                },
            )


def test_wallet_two_runs_on_the_same_day_keep_two_snapshots(legacy_card_engine):
    """同一天跑两遍都动了行：两张快照名字不同、各 3 行，第一张不被覆盖。"""
    engine = legacy_card_engine("snapshot-two-runs")
    first = wallet_schema.migrate(engine, today=DAY)
    restore_legacy_card(engine)
    second = wallet_schema.migrate(engine, today=DAY)

    first_name = first["card_index"]["snapshot"]
    second_name = second["card_index"]["snapshot"]
    print("WALLET-RUN-1", first_name, table_rows(engine, first_name))
    print("WALLET-RUN-2", second_name, table_rows(engine, second_name))
    assert first_name != second_name
    assert first_name.startswith(f"{CARD}_bak_{DAY}_")
    assert second_name.startswith(f"{CARD}_bak_{DAY}_")
    assert table_rows(engine, first_name) == 3
    assert table_rows(engine, second_name) == 3
    assert backup_tables(engine) == sorted([first_name, second_name])
    assert table_rows(engine, CARD) == 1


def test_wallet_a_placeholder_with_the_same_name_is_skipped(legacy_card_engine, monkeypatch):
    """同名表先占位：换名新建成功，占位表一行不动，迁移不报错。"""
    monkeypatch.setattr(table_schema, "_stamp", lambda: STAMP)
    engine = legacy_card_engine("snapshot-taken-name")
    taken = table_schema.snapshot_name(CARD, DAY, STAMP)
    with engine.begin() as conn:
        conn.execute(text(f"CREATE TABLE {taken} (id TEXT, marker TEXT)"))
        conn.execute(text(f"INSERT INTO {taken} (id, marker) VALUES ('probe', 'old')"))

    report = wallet_schema.migrate(engine, today=DAY)

    print("WALLET-TAKEN", taken, "NEW", report["card_index"]["snapshot"])
    assert report["card_index"]["snapshot"] == f"{taken}_2"
    with engine.begin() as conn:
        kept = [tuple(row) for row in conn.execute(text(f"SELECT id, marker FROM {taken}")).fetchall()]
    assert kept == [("probe", "old")]
    assert table_rows(engine, f"{taken}_2") == 3
    assert "uk_card_user" in card_indexes(engine)


# ── 四、真库：同一套判据复验 ──────────────────────────────────────

def test_a_taken_snapshot_name_is_skipped_on_mysql(mysql_engine, monkeypatch):
    """真库上先复现 1050，再跑迁移：换名新建成功，启动不会被同名表打挂。"""
    monkeypatch.setattr(table_schema, "_stamp", lambda: STAMP)
    with mysql_engine.begin() as conn:
        conn.execute(text("ALTER TABLE withdraw_bank_card DROP INDEX uk_card_user"))
        conn.execute(text("ALTER TABLE withdraw_bank_card ADD INDEX idx_card_user (user_id)"))
        for tail in ("1111", "2222", "3333"):
            conn.execute(
                text(
                    "INSERT INTO withdraw_bank_card (id, user_id, holder_name_enc, card_no_enc, card_tail, "
                    "bank_name, created_at) VALUES (:id, :user_id, 'enc', 'enc', :tail, '招商银行', :created_at)"
                ),
                {"id": f"CARD-SNAPSHOT-{tail}", "user_id": USER_A, "tail": tail,
                 "created_at": f"2026-1{tail[-1]}-01T00:00:00+00:00"},
            )
    taken = table_schema.snapshot_name(CARD, DAY, STAMP)
    with mysql_engine.begin() as conn:
        conn.execute(text(f"CREATE TABLE {taken} (id VARCHAR(36), marker VARCHAR(8))"))
        conn.execute(text(f"INSERT INTO {taken} (id, marker) VALUES ('probe', 'old')"))

    with pytest.raises(DBAPIError) as excinfo:
        with mysql_engine.begin() as conn:
            conn.execute(text(f"CREATE TABLE {taken} AS SELECT * FROM {CARD}"))
    print("MYSQL-1050", str(excinfo.value.orig))
    assert "already exists" in str(excinfo.value.orig).lower()

    report = wallet_schema.migrate(mysql_engine, today=DAY)

    name = report["card_index"]["snapshot"]
    print("MYSQL-SNAPSHOT", name, table_rows(mysql_engine, name))
    assert name == f"{taken}_2"
    assert table_rows(mysql_engine, name) == 3
    assert table_rows(mysql_engine, taken) == 1
    assert table_rows(mysql_engine, CARD) == 1
