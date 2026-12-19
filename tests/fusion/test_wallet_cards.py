"""钱包银行卡：一人一卡、同号丢弃、异号覆盖、户名与实名一致、卡信息只出脱敏值。"""

from __future__ import annotations

import json
import logging
from contextlib import ExitStack
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from admin import realname_store, wallet_store, wallet_schema
from admin.billing_store import InvalidPayload
from api.services import auth_service

from admin_wallet_fixture import billing_engine, insert_wallet, wallet_engine  # noqa: F401 - 夹具在同名模块里复用
from conftest import temporary_mysql_database
from user_billing_fixture import USER_A, USER_B, build_client

CARD_A = "6222020000001111"
CARD_B = "6222020000002222"
HOLDER = "张三"
REAL_NAME = "张三丰"
ID_CARD_A = "110101199003077777"


def card_rows(engine, user_id: str):
    with engine.begin() as conn:
        return [
            dict(row._mapping)
            for row in conn.execute(
                text("SELECT * FROM withdraw_bank_card WHERE user_id = :user_id ORDER BY created_at"),
                {"user_id": str(user_id)},
            ).fetchall()
        ]


def verify_realname(engine, user_id: str, real_name: str, id_card_no: str):
    return realname_store.create(str(user_id), real_name, id_card_no, engine=engine)


# ── 一、一人一卡：同号丢弃、异号覆盖 ─────────────────────────────

def test_same_card_number_twice_keeps_one_row_and_the_same_tail(wallet_engine):
    first = wallet_store.add_card(user_id=USER_A, holder_name=HOLDER, card_no=CARD_A, engine=wallet_engine)
    second = wallet_store.add_card(user_id=USER_A, holder_name=HOLDER, card_no=f" {CARD_A} ", engine=wallet_engine)

    rows = card_rows(wallet_engine, USER_A)
    assert len(rows) == 1
    assert rows[0]["card_tail"] == "1111"
    assert second["id"] == first["id"]
    assert second["card_tail"] == first["card_tail"]


def test_different_card_number_overwrites_the_only_row(wallet_engine):
    first = wallet_store.add_card(user_id=USER_A, holder_name=HOLDER, card_no=CARD_A, engine=wallet_engine)
    second = wallet_store.add_card(user_id=USER_A, holder_name=HOLDER, card_no=CARD_B, engine=wallet_engine)

    rows = card_rows(wallet_engine, USER_A)
    assert len(rows) == 1
    assert rows[0]["card_tail"] == "2222"
    assert second["card_tail"] == "2222"
    # 覆盖的是同一行：卡 id 不变，历史提现单里的 card_id 不会指向不存在的行
    assert second["id"] == first["id"]


def test_each_user_keeps_exactly_one_card(wallet_engine):
    wallet_store.add_card(user_id=USER_A, holder_name=HOLDER, card_no=CARD_A, engine=wallet_engine)
    wallet_store.add_card(user_id=USER_B, holder_name=HOLDER, card_no=CARD_B, engine=wallet_engine)

    assert len(card_rows(wallet_engine, USER_A)) == 1
    assert len(card_rows(wallet_engine, USER_B)) == 1
    assert wallet_store.user_card(USER_A, engine=wallet_engine)["card_tail"] == "1111"
    assert wallet_store.user_card(USER_B, engine=wallet_engine)["card_tail"] == "2222"


def test_schema_declares_unique_index_on_user_id(wallet_engine):
    indexes = wallet_schema.expected_indexes()
    declared = {name: columns for _table, name, columns in indexes if _table == wallet_store.TABLE_CARDS}
    assert declared["uk_card_user"] == ["user_id"]
    assert "idx_card_user" not in declared


def test_database_rejects_a_second_row_for_the_same_user(wallet_engine):
    wallet_store.add_card(user_id=USER_A, holder_name=HOLDER, card_no=CARD_A, engine=wallet_engine)
    with pytest.raises(IntegrityError):
        with wallet_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO withdraw_bank_card (id, user_id, holder_name_enc, card_no_enc, card_tail, "
                    "bank_name, created_at) VALUES ('CARD-DUP', :user_id, 'x', 'y', '9999', NULL, '2026-01-01')"
                ),
                {"user_id": USER_A},
            )
    assert len(card_rows(wallet_engine, USER_A)) == 1


# ── 二、户名必须与实名一致 ─────────────────────────────────────

def test_holder_must_match_realname_or_nothing_is_written(wallet_engine):
    verify_realname(wallet_engine, USER_A, REAL_NAME, ID_CARD_A)

    with pytest.raises(InvalidPayload) as excinfo:
        wallet_store.add_card(user_id=USER_A, holder_name=HOLDER, card_no=CARD_A, engine=wallet_engine)

    assert "与实名信息不一致" in str(excinfo.value)
    assert card_rows(wallet_engine, USER_A) == []


def test_holder_matching_realname_is_bound(wallet_engine):
    verify_realname(wallet_engine, USER_A, REAL_NAME, ID_CARD_A)

    bound = wallet_store.add_card(user_id=USER_A, holder_name=REAL_NAME, card_no=CARD_A, engine=wallet_engine)

    rows = card_rows(wallet_engine, USER_A)
    assert len(rows) == 1
    assert bound["card_tail"] == "1111"


def test_holder_with_inner_spaces_matches_the_realname(wallet_engine):
    """实名存「张三丰」，用户填「张 三丰」：按实名那一套归一化（去掉所有空白）判为同一个名字。"""
    verify_realname(wallet_engine, USER_A, REAL_NAME, ID_CARD_A)

    bound = wallet_store.add_card(user_id=USER_A, holder_name="张 三丰", card_no=CARD_A, engine=wallet_engine)

    rows = card_rows(wallet_engine, USER_A)
    assert len(rows) == 1
    assert bound["card_tail"] == "1111"


def test_holder_comparison_uses_the_realname_normalizer(wallet_engine):
    """口径只有一份：比较走的必须是 realname_store.normalize_name，不是页面上那个 strip()。"""
    from admin import realname_store

    verify_realname(wallet_engine, USER_A, REAL_NAME, ID_CARD_A)
    spaced = " 张  三丰 "
    assert realname_store.normalize_name(spaced) == REAL_NAME
    assert wallet_store.holder_matches(spaced, REAL_NAME) is True
    assert wallet_store.holder_matches("张三", REAL_NAME) is False


def test_unreadable_realname_is_a_system_side_error_not_a_mismatch(wallet_engine):
    """实名行在、姓名却解不出来：报「系统读不到实名资料」，不许说成「你填错了名字」。"""
    verify_realname(wallet_engine, USER_A, REAL_NAME, ID_CARD_A)
    with wallet_engine.begin() as conn:
        conn.execute(
            text("UPDATE realname_verification SET real_name_enc = 'broken-token' WHERE user_id = :user_id"),
            {"user_id": USER_A},
        )

    with pytest.raises(InvalidPayload) as excinfo:
        wallet_store.add_card(user_id=USER_A, holder_name=REAL_NAME, card_no=CARD_A, engine=wallet_engine)

    message = str(excinfo.value)
    assert message == wallet_store.REALNAME_UNREADABLE
    assert "读不到" in message and "实名" in message
    assert "与实名信息不一致" not in message
    assert card_rows(wallet_engine, USER_A) == []


def test_real_name_mismatch_still_says_the_name_differs(wallet_engine):
    """另一条路径：实名读得到、就是不等于户名 → 仍是「与实名信息不一致」。"""
    verify_realname(wallet_engine, USER_A, REAL_NAME, ID_CARD_A)

    with pytest.raises(InvalidPayload) as excinfo:
        wallet_store.add_card(user_id=USER_A, holder_name=HOLDER, card_no=CARD_A, engine=wallet_engine)

    assert str(excinfo.value) == wallet_store.HOLDER_MISMATCH
    assert "与实名信息不一致" in str(excinfo.value)
    assert card_rows(wallet_engine, USER_A) == []


def test_holder_mismatch_does_not_overwrite_the_stored_card(wallet_engine):
    verify_realname(wallet_engine, USER_A, REAL_NAME, ID_CARD_A)
    wallet_store.add_card(user_id=USER_A, holder_name=REAL_NAME, card_no=CARD_A, engine=wallet_engine)

    with pytest.raises(InvalidPayload):
        wallet_store.add_card(user_id=USER_A, holder_name=HOLDER, card_no=CARD_B, engine=wallet_engine)

    rows = card_rows(wallet_engine, USER_A)
    assert len(rows) == 1
    assert rows[0]["card_tail"] == "1111"


def test_same_card_number_still_returns_the_bound_card_after_the_realname_changed(wallet_engine):
    """已绑卡 + 实名姓名之后改过 + 再提交同一张卡：什么都不写，照旧返回原卡，不再报「与实名不一致」。"""
    verify_realname(wallet_engine, USER_A, REAL_NAME, ID_CARD_A)
    bound = wallet_store.add_card(user_id=USER_A, holder_name=REAL_NAME, card_no=CARD_A, engine=wallet_engine)
    with wallet_engine.begin() as conn:
        conn.execute(
            text("UPDATE realname_verification SET real_name_enc = :enc WHERE user_id = :user_id"),
            {"enc": auth_service.encrypt_secret("李四"), "user_id": USER_A},
        )
    before = card_rows(wallet_engine, USER_A)

    again = wallet_store.add_card(user_id=USER_A, holder_name=REAL_NAME, card_no=CARD_A, engine=wallet_engine)

    assert again["id"] == bound["id"]
    assert again["card_tail"] == "1111"
    assert card_rows(wallet_engine, USER_A) == before


def test_a_new_card_number_still_has_to_pass_the_realname_check(wallet_engine):
    """对照组：改名后换一张卡仍然要过实名，写新卡的路径没被放宽。"""
    verify_realname(wallet_engine, USER_A, REAL_NAME, ID_CARD_A)
    wallet_store.add_card(user_id=USER_A, holder_name=REAL_NAME, card_no=CARD_A, engine=wallet_engine)
    with wallet_engine.begin() as conn:
        conn.execute(
            text("UPDATE realname_verification SET real_name_enc = :enc WHERE user_id = :user_id"),
            {"enc": auth_service.encrypt_secret("李四"), "user_id": USER_A},
        )
    before = card_rows(wallet_engine, USER_A)

    with pytest.raises(InvalidPayload) as excinfo:
        wallet_store.add_card(user_id=USER_A, holder_name=REAL_NAME, card_no=CARD_B, engine=wallet_engine)

    assert str(excinfo.value) == wallet_store.HOLDER_MISMATCH
    assert card_rows(wallet_engine, USER_A) == before


def test_out_of_range_stored_realname_says_the_realname_is_unavailable(wallet_engine):
    """库里的实名姓名本身不在 2~32：报「读不到实名资料」，不说成户名长度、也不漏实名长度原文案。"""
    verify_realname(wallet_engine, USER_A, REAL_NAME, ID_CARD_A)
    with wallet_engine.begin() as conn:
        conn.execute(
            text("UPDATE realname_verification SET real_name_enc = :enc WHERE user_id = :user_id"),
            {"enc": auth_service.encrypt_secret("张" * 40), "user_id": USER_A},
        )

    with pytest.raises(InvalidPayload) as excinfo:
        wallet_store.add_card(user_id=USER_A, holder_name=HOLDER, card_no=CARD_A, engine=wallet_engine)

    assert str(excinfo.value) == wallet_store.REALNAME_UNREADABLE
    assert "姓名长度需在" not in str(excinfo.value)
    assert card_rows(wallet_engine, USER_A) == []


def assert_holder_length_error(engine, holder: str) -> None:
    """户名长度不合规：报持卡人姓名自己的错，不漏实名那句长度文案。"""
    verify_realname(engine, USER_A, REAL_NAME, ID_CARD_A)
    with pytest.raises(InvalidPayload) as realname_error:
        realname_store.normalize_name(holder)

    with pytest.raises(InvalidPayload) as excinfo:
        wallet_store.add_card(user_id=USER_A, holder_name=holder, card_no=CARD_A, engine=engine)

    message = str(excinfo.value)
    assert message == wallet_store.BAD_HOLDER_LENGTH
    assert "持卡人姓名" in message
    assert message != str(realname_error.value)
    assert "实名" not in message
    assert card_rows(engine, USER_A) == []


def test_single_char_holder_says_the_holder_name_is_too_short(wallet_engine):
    assert_holder_length_error(wallet_engine, "张")


def test_holder_over_32_chars_says_the_holder_name_is_too_long(wallet_engine):
    assert_holder_length_error(wallet_engine, "张" * 33)


def test_unreadable_card_ciphertext_stops_binding_instead_of_overwriting(wallet_engine, caplog):
    """库里那条卡的密文解不开（密钥变过）：报错停手，原卡一行都不许被当成「换了张卡」覆盖。"""
    wallet_store.add_card(user_id=USER_A, holder_name=HOLDER, card_no=CARD_A, engine=wallet_engine)
    with wallet_engine.begin() as conn:
        conn.execute(
            text("UPDATE withdraw_bank_card SET card_no_enc = 'broken-token' WHERE user_id = :user_id"),
            {"user_id": USER_A},
        )
    before = card_rows(wallet_engine, USER_A)

    with caplog.at_level(logging.WARNING, logger="admin.wallet_store"):
        with pytest.raises(InvalidPayload) as excinfo:
            wallet_store.add_card(user_id=USER_A, holder_name=HOLDER, card_no=CARD_B, engine=wallet_engine)

    after = card_rows(wallet_engine, USER_A)
    assert str(excinfo.value) == wallet_store.CARD_SECRET_UNREADABLE
    assert "密文" in str(excinfo.value)
    assert len(after) == 1
    assert after[0]["card_tail"] == before[0]["card_tail"] == "1111"
    assert after[0]["card_no_enc"] == before[0]["card_no_enc"]
    assert any("密文" in record.getMessage() for record in caplog.records)


def test_withdraw_response_says_the_card_ciphertext_cannot_be_opened(wallet_engine):
    """同一个失败走接口：400 的 detail 里也看得出是「密文解不开」，不是「你换了张卡」。"""
    insert_wallet(wallet_engine, USER_A, balance=50000)
    first = build_client(USER_A).post(
        "/v1/billing/withdraw", json={"amount_cents": 10000, "card": {"holder_name": HOLDER, "card_no": CARD_A}}
    )
    assert first.status_code == 200, first.text[:200]
    with wallet_engine.begin() as conn:
        conn.execute(
            text("UPDATE withdraw_bank_card SET card_no_enc = 'broken-token' WHERE user_id = :user_id"),
            {"user_id": USER_A},
        )

    rejected = build_client(USER_A).post(
        "/v1/billing/withdraw", json={"amount_cents": 10000, "card": {"holder_name": HOLDER, "card_no": CARD_B}}
    )

    assert rejected.status_code == 400
    assert "密文" in rejected.json()["detail"]
    rows = card_rows(wallet_engine, USER_A)
    assert len(rows) == 1
    assert rows[0]["card_tail"] == "1111"


# ── 二·五、老库迁移：非唯一 idx_card_user 换成 uk_card_user ─────────

#: 老部署里那张银行卡表的形态：没有唯一索引，只有一条非唯一索引，且同一 user 可以有多行。
#: 键列写定长：MySQL 不接受 TEXT 列直接进主键或进索引（1170，缺前缀长度）。
LEGACY_CARD_DDL = (
    "CREATE TABLE withdraw_bank_card ("
    "id VARCHAR(191) NOT NULL PRIMARY KEY, user_id VARCHAR(191) NOT NULL, "
    "holder_name_enc TEXT NOT NULL, "
    "card_no_enc TEXT NOT NULL, card_tail TEXT NOT NULL, bank_name TEXT, created_at TEXT NOT NULL)"
)


def card_indexes(engine):
    """卡表上的索引名：读 ``information_schema``，MySQL 没有 ``PRAGMA index_list``。"""
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT DISTINCT index_name FROM information_schema.statistics "
                "WHERE table_schema = DATABASE() AND table_name = 'withdraw_bank_card'"
            )
        ).fetchall()
    return [row[0] for row in rows]


def card_index_shape(engine, name: str):
    """某条索引的（列名序列, 是否唯一）——读库现状，不读声明。"""
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                "SELECT column_name, non_unique FROM information_schema.statistics "
                "WHERE table_schema = DATABASE() AND table_name = 'withdraw_bank_card' "
                "AND index_name = :name ORDER BY seq_in_index"
            ),
            {"name": name},
        ).fetchall()
    columns = tuple(row[0] for row in rows)
    return columns, not any(int(row[1]) for row in rows)


def seed_legacy_card_engine(engine):
    """把银行卡表打回老库形态：索引非唯一，同一 user 三行（尾号 1111/2222/3333）。"""
    with engine.begin() as conn:
        conn.execute(text(LEGACY_CARD_DDL))
        conn.execute(text("CREATE INDEX idx_card_user ON withdraw_bank_card(user_id)"))
        for index, tail in enumerate(("1111", "2222", "3333")):
            conn.execute(
                text(
                    "INSERT INTO withdraw_bank_card (id, user_id, holder_name_enc, card_no_enc, card_tail, "
                    "bank_name, created_at) VALUES (:id, :user_id, :holder, :card_no, :tail, '招商银行', :created_at)"
                ),
                {
                    "id": f"CARD-OLD-{index}",
                    "user_id": USER_A,
                    "holder": auth_service.encrypt_secret(HOLDER),
                    "card_no": auth_service.encrypt_secret(f"622202000000{tail}"),
                    "tail": tail,
                    "created_at": f"2026-1{index}-01T00:00:00+00:00",
                },
            )
    return engine


@pytest.fixture
def legacy_card_engine():
    """老库形态的临时库工厂：开出来的库在同一条用例结束时统一删掉。"""
    with ExitStack() as stack:
        opened = {"n": 0}

        def _open(label: str = "legacy-card"):
            opened["n"] += 1
            engine = stack.enter_context(
                temporary_mysql_database(f"{label}-{opened['n']}", install_schema=False)
            )
            return seed_legacy_card_engine(engine)

        yield _open


def test_legacy_index_becomes_unique_and_rows_collapse_to_the_newest(legacy_card_engine):
    engine = legacy_card_engine()

    first = wallet_schema.migrate(engine)

    assert first["card_index"]["dropped"] is True
    assert first["card_index"]["deduped_users"] == 1
    assert first["card_index"]["deduped_rows"] == 2
    assert "uk_card_user" in card_indexes(engine)
    assert "idx_card_user" not in card_indexes(engine)
    rows = card_rows(engine, USER_A)
    assert len(rows) == 1
    assert rows[0]["card_tail"] == "3333"  # 只留最新一行


def test_legacy_migration_runs_twice_without_changing_anything(legacy_card_engine):
    engine = legacy_card_engine()
    wallet_schema.migrate(engine)
    after_first = card_rows(engine, USER_A)
    indexes_first = card_indexes(engine)

    second = wallet_schema.migrate(engine)

    assert second["card_index"]["dropped"] is False
    assert second["card_index"]["deduped_users"] == 0
    assert second["card_index"]["deduped_rows"] == 0
    assert second["created_tables"] == []
    assert second["indexes_created"] == []
    assert card_rows(engine, USER_A) == after_first
    assert card_indexes(engine) == indexes_first


def test_legacy_migration_leaves_no_duplicate_behind_for_the_next_bind(legacy_card_engine):
    engine = legacy_card_engine()
    wallet_schema.migrate(engine)

    assert len(card_rows(engine, USER_A)) == 1
    bound = wallet_store.add_card(user_id=USER_A, holder_name=HOLDER, card_no=CARD_B, engine=engine)
    assert bound["card_tail"] == "2222"
    assert len(card_rows(engine, USER_A)) == 1


def show_card_index(engine):
    """真库上的 ``SHOW INDEX FROM withdraw_bank_card``：逐行读成字典，迁移前后各贴一次。"""
    with engine.begin() as conn:
        rows = conn.execute(text("SHOW INDEX FROM withdraw_bank_card")).fetchall()
    return [
        {
            "Key_name": row._mapping["Key_name"],
            "Non_unique": row._mapping["Non_unique"],
            "Column_name": row._mapping["Column_name"],
            "Seq_in_index": row._mapping["Seq_in_index"],
        }
        for row in rows
    ]


def snapshot_tables(engine):
    """库里的快照表名（按 ``BACKUP_SUFFIX`` 认）：迁移前后各贴一次。"""
    with engine.begin() as conn:
        names = [
            row[0]
            for row in conn.execute(
                text("SELECT table_name FROM information_schema.tables WHERE table_schema = DATABASE()")
            ).fetchall()
        ]
    return sorted(name for name in names if wallet_schema.BACKUP_SUFFIX in name)


def short_ledger(engine):
    """另一张既有表缺一列：让公共迁移在「列检查」这一步硬停，卡表本身是完整的。"""
    with engine.begin() as conn:
        # 键列写定长：MySQL 不接受 TEXT 列直接进主键（1170，缺前缀长度）。
        conn.execute(
            text("CREATE TABLE wallet_ledger (id VARCHAR(191) NOT NULL PRIMARY KEY, user_id VARCHAR(191) NOT NULL)")
        )


def test_hard_stop_keeps_every_card_row_and_leaves_a_snapshot(legacy_card_engine):
    """卡行重复 + 另一张表缺列：列检查就硬停，卡行一行不少，快照留得下。

    改前：收敛在列检查之前自行提交，卡行先被删掉 2 行，卡表也不留快照。
    """
    engine = legacy_card_engine()
    short_ledger(engine)
    before = card_rows(engine, USER_A)

    with pytest.raises(wallet_schema.ColumnsMissing) as excinfo:
        wallet_schema.migrate(engine)

    after = card_rows(engine, USER_A)
    snapshots = snapshot_tables(engine)
    assert [row["card_tail"] for row in after] == [row["card_tail"] for row in before] == ["1111", "2222", "3333"]
    assert len(snapshots) == 1
    assert snapshots[0].startswith(f"wallet_ledger{wallet_schema.BACKUP_SUFFIX}")
    assert snapshots[0] in str(excinfo.value)
    assert not any(name.startswith(wallet_schema.CARD_TABLE) for name in snapshots), "没动行就不该有卡表快照"


def test_the_run_after_a_hard_stop_converges(legacy_card_engine):
    """硬停后把缺的列补上再跑：卡行收敛到 1 行、唯一索引建出来。"""
    engine = legacy_card_engine()
    short_ledger(engine)
    with pytest.raises(wallet_schema.ColumnsMissing):
        wallet_schema.migrate(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE wallet_ledger"))

    report = wallet_schema.migrate(engine)

    assert (report["card_index"]["deduped_users"], report["card_index"]["deduped_rows"]) == (1, 2)
    assert [row["card_tail"] for row in card_rows(engine, USER_A)] == ["3333"]
    assert "uk_card_user" in card_indexes(engine)
    assert "idx_card_user" not in card_indexes(engine)


def test_a_same_name_index_with_another_definition_is_rebuilt_not_stopped(legacy_card_engine):
    """库里那条同名索引定义不对：新口径不查定义、直接先删后建，一次跑完。

    改前（先查后建的那个入口）：名字在、列集不一样就停手抛错，收敛整体回滚。新口径是
    ``rebuild_index``——先 ``DROP`` 再按本次声明 ``CREATE``，同名不同定义只是「删了再建」，
    不存在「停手」这条路，所以这里钉的是「跑完就换成本次声明的那条」。
    """
    engine = legacy_card_engine()
    with engine.begin() as conn:
        # 同名但定义不同：老库那条是建在 user_id 上的非唯一索引（MySQL 不接受在 TEXT 列上建索引，
        # 所以「不同定义」落在唯一性上，不落在列上）。
        conn.execute(text("CREATE INDEX uk_card_user ON withdraw_bank_card(user_id)"))

    report = wallet_schema.migrate(engine)

    assert (report["card_index"]["deduped_users"], report["card_index"]["deduped_rows"]) == (1, 2)
    assert [row["card_tail"] for row in card_rows(engine, USER_A)] == ["3333"]
    assert "uk_card_user" in card_indexes(engine)
    assert "idx_card_user" not in card_indexes(engine)
    # 老那条是建在 user_id 上的非唯一索引；重建后必须是声明里的那条：唯一、建在 user_id 上。
    assert card_index_shape(engine, "uk_card_user") == (("user_id",), True)
    assert len(snapshot_tables(engine)) == 1


def test_rows_appearing_after_the_check_stop_the_run_untouched(legacy_card_engine, monkeypatch):
    """核对时没看到多行、收敛时却看到：一行不动地停手，等下一次重跑把快照补上。"""
    engine = legacy_card_engine("raced")
    with engine.begin() as conn:
        # 删索引的拼法随 C-1 改成 MySQL 口径 ``DROP INDEX 名 ON 表``。
        conn.execute(text("DROP INDEX idx_card_user ON withdraw_bank_card"))
    real = wallet_schema._duplicated_rows
    calls = {"n": 0}

    def stale_then_real(conn):
        calls["n"] += 1
        return [] if calls["n"] == 1 else real(conn)

    monkeypatch.setattr(wallet_schema, "_duplicated_rows", stale_then_real)
    before = card_rows(engine, USER_A)

    with pytest.raises(wallet_schema.WalletSchemaError) as excinfo:
        wallet_schema.migrate(engine)

    assert calls["n"] >= 2, "核对一次、收敛前再读一次"
    assert "重跑一次" in str(excinfo.value)
    assert [row["card_tail"] for row in card_rows(engine, USER_A)] == [row["card_tail"] for row in before]
    assert snapshot_tables(engine) == []


def test_second_run_creates_no_new_snapshot(legacy_card_engine):
    """第二遍跑：不产生新快照、不改结果、计数归零。"""
    engine = legacy_card_engine()
    first = wallet_schema.migrate(engine)
    snapshots = snapshot_tables(engine)
    rows_first = card_rows(engine, USER_A)

    second = wallet_schema.migrate(engine)

    assert first["card_index"]["snapshot"] == snapshots[0]
    assert snapshot_tables(engine) == snapshots
    assert second["card_index"]["snapshot"] is None
    assert second["backup_tables"] == []
    assert (second["card_index"]["deduped_users"], second["card_index"]["deduped_rows"]) == (0, 0)
    assert second["card_index"]["dropped"] is False
    assert card_rows(engine, USER_A) == rows_first


def test_legacy_card_index_is_rebuilt_on_real_mysql(mysql_engine):
    """真库：老形态（非唯一 idx_card_user + 同一 user 三行）跑迁移后必须只剩一行与唯一索引。"""
    with mysql_engine.begin() as conn:
        conn.execute(text("ALTER TABLE withdraw_bank_card DROP INDEX uk_card_user"))
        conn.execute(text("ALTER TABLE withdraw_bank_card ADD INDEX idx_card_user (user_id)"))
        for index, tail in enumerate(("1111", "2222", "3333")):
            conn.execute(
                text(
                    "INSERT INTO withdraw_bank_card (id, user_id, holder_name_enc, card_no_enc, card_tail, "
                    "bank_name, created_at) VALUES (:id, :user_id, 'enc', 'enc', :tail, '招商银行', :created_at)"
                ),
                {
                    "id": f"CARD-LEGACY-{index}",
                    "user_id": USER_B,
                    "tail": tail,
                    "created_at": f"2026-1{index}-01T00:00:00+00:00",
                },
            )
    before = show_card_index(mysql_engine)

    first = wallet_schema.migrate(mysql_engine)
    after = show_card_index(mysql_engine)
    second = wallet_schema.migrate(mysql_engine)
    after_second = show_card_index(mysql_engine)

    print("BEFORE", json.dumps(before, ensure_ascii=False))
    print("AFTER ", json.dumps(after, ensure_ascii=False))
    print("AGAIN ", json.dumps(after_second, ensure_ascii=False))
    print("FIRST ", json.dumps(first["card_index"], ensure_ascii=False))
    print("SECOND", json.dumps(second["card_index"], ensure_ascii=False))

    assert {row["Key_name"] for row in before} == {"PRIMARY", "idx_card_user"}
    assert {row["Key_name"] for row in after} == {"PRIMARY", "uk_card_user"}
    assert [row["Non_unique"] for row in after if row["Key_name"] == "uk_card_user"] == [0]
    assert len(card_rows(mysql_engine, USER_B)) == 1
    assert card_rows(mysql_engine, USER_B)[0]["card_tail"] == "3333"
    assert first["card_index"]["dropped"] is True
    assert (first["card_index"]["deduped_users"], first["card_index"]["deduped_rows"]) == (1, 2)
    # 幂等：第二遍跑不删索引、不删行、不改结构
    assert after_second == after
    assert second["card_index"]["dropped"] is False
    assert (second["card_index"]["deduped_users"], second["card_index"]["deduped_rows"]) == (0, 0)


# ── 三、建库脚本同步 ─────────────────────────────────────────

def test_init_sql_has_no_network_column_and_a_unique_card_user_key():
    from pathlib import Path

    sql = (Path(__file__).resolve().parents[2] / "sql" / "init.sql").read_text(encoding="utf-8")
    head = sql.index("CREATE TABLE IF NOT EXISTS withdraw_bank_card")
    block = sql[head : sql.index(";", sql.index("DEFAULT CHARSET", head))]
    assert "network" not in block
    assert "UNIQUE KEY `uk_card_user` (`user_id`)" in block
    assert "idx_card_user" not in block


# ── 四、卡信息只出脱敏值 ─────────────────────────────────────

def test_card_view_has_no_ciphertext_columns(wallet_engine):
    bound = wallet_store.add_card(user_id=USER_A, holder_name=HOLDER, card_no=CARD_A, engine=wallet_engine)

    assert set(bound) == {"id", "user_id", "card_tail", "card_display", "holder_masked", "bank_name", "created_at"}
    assert bound["card_tail"] == "1111"
    assert bound["card_display"] == "**** 1111"
    assert bound["holder_masked"] == "张*"
    assert "holder_name_enc" not in bound and "card_no_enc" not in bound


def test_wallet_api_returns_only_masked_card_fields(wallet_engine):
    insert_wallet(wallet_engine, USER_A, balance=50000)
    created = build_client(USER_A).post(
        "/v1/billing/withdraw",
        json={"amount_cents": 10000, "card": {"holder_name": HOLDER, "card_no": CARD_A, "bank_name": "招商银行"}},
    )
    assert created.status_code == 200, created.text[:200]

    body = build_client(USER_A).get("/v1/billing/wallet").json()
    assert len(body["cards"]) == 1
    card = body["cards"][0]
    assert set(card) == {"id", "card_tail", "card_display", "holder_masked", "bank_name", "created_at"}
    assert card["card_tail"] == "1111"
    assert card["card_display"] == "**** 1111"
    assert card["holder_masked"] == "张*"

    for payload in (body, created.json()):
        dumped = json.dumps(payload, ensure_ascii=False)
        assert CARD_A not in dumped
        assert CARD_A[:8] not in dumped
        assert HOLDER not in dumped
        assert "holder_name_enc" not in dumped and "card_no_enc" not in dumped


# ── 五、删掉回填值再提交＝二次绑定 ─────────────────────────────

def test_withdraw_resubmit_with_the_same_card_keeps_one_row(wallet_engine):
    insert_wallet(wallet_engine, USER_A, balance=50000)
    card = {"holder_name": HOLDER, "card_no": CARD_A}
    first = build_client(USER_A).post("/v1/billing/withdraw", json={"amount_cents": 10000, "card": card})
    second = build_client(USER_A).post("/v1/billing/withdraw", json={"amount_cents": 10000, "card": card})

    assert (first.status_code, second.status_code) == (200, 200)
    rows = card_rows(wallet_engine, USER_A)
    assert len(rows) == 1
    assert rows[0]["card_tail"] == "1111"
    assert second.json()["withdraw"]["card_id"] == first.json()["withdraw"]["card_id"]


def test_withdraw_resubmit_with_another_card_overwrites_the_row(wallet_engine):
    insert_wallet(wallet_engine, USER_A, balance=50000)
    first = build_client(USER_A).post(
        "/v1/billing/withdraw", json={"amount_cents": 10000, "card": {"holder_name": HOLDER, "card_no": CARD_A}}
    )
    second = build_client(USER_A).post(
        "/v1/billing/withdraw", json={"amount_cents": 10000, "card": {"holder_name": HOLDER, "card_no": CARD_B}}
    )

    assert (first.status_code, second.status_code) == (200, 200)
    rows = card_rows(wallet_engine, USER_A)
    assert len(rows) == 1
    assert rows[0]["card_tail"] == "2222"
    assert second.json()["withdraw"]["card_tail"] == "2222"


def test_withdraw_rejects_a_holder_that_differs_from_realname(wallet_engine):
    verify_realname(wallet_engine, USER_A, REAL_NAME, ID_CARD_A)
    insert_wallet(wallet_engine, USER_A, balance=50000)

    rejected = build_client(USER_A).post(
        "/v1/billing/withdraw", json={"amount_cents": 10000, "card": {"holder_name": HOLDER, "card_no": CARD_A}}
    )

    assert rejected.status_code == 400
    assert "与实名信息不一致" in rejected.json()["detail"]
    assert card_rows(wallet_engine, USER_A) == []
