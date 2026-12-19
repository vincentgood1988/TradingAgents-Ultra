"""运营端身份真源验收：``admin_accounts`` 建表与引导超管迁移。

建表语句声明的每一列都逐列核对，迁移按「搬一次、不覆盖、可重跑」三条判定；
迁移脚本既能在命令行单独跑，也被服务在首次取账号时调用。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError

from admin import accounts, accounts_schema, bootstrap, rbac, store
from admin.security import captcha as captcha_tool
from admin.security import password as password_tool
from admin.security import totp as totp_tool
from api.admin import auth as admin_auth
from api.admin import build_router
from api.admin import deps as admin_deps
from api.services import auth_service
from scripts import migrate_admin_super

from admin_account_fixture import columns_of
from conftest import temporary_mysql_database

migrate_mod = migrate_admin_super

PROJECT_ROOT = Path(__file__).resolve().parents[2]
INIT_SQL = PROJECT_ROOT / "sql" / "init.sql"
SUPER_EMAIL = "ops@example.com"
SUPER_PASSWORD = "Init-Passw0rd!2026"
LOCKED_UNTIL = "2026-11-03T10:00:00+00:00"
LEGACY_KEY_COUNT = 9


@pytest.fixture
def admin_engine():
    """运营端临时库：参数表与身份表都建在它上面，迁移读写的都是同一只库。"""
    with temporary_mysql_database("identity", install_schema=False) as engine:
        store.set_engine(engine)
        store.ensure_schema(engine)
        accounts_schema.ensure_tables(engine)
        try:
            yield engine
        finally:
            store.set_engine(None)


def seed_legacy(**overrides):
    """按遗留口径写一遍引导超管字段：键名只从迁移脚本取，测试里不另抄一份。"""
    values = {
        migrate_mod.KEY_EMAIL: SUPER_EMAIL,
        migrate_mod.KEY_ROLE: "super_admin",
        migrate_mod.KEY_PASSWORD_HASH: password_tool.hash_password(SUPER_PASSWORD),
        migrate_mod.KEY_TOTP_SECRET: "",
        migrate_mod.KEY_TOTP_ENABLED: "0",
        migrate_mod.KEY_MUST_CHANGE: "1",
        migrate_mod.KEY_FAILED_COUNT: "2",
        migrate_mod.KEY_LOCKED_UNTIL: LOCKED_UNTIL,
        migrate_mod.KEY_TOKEN_VERSION: "4",
    }
    values.update(overrides)
    for key, value in values.items():
        store.config_set(key, value)
    return values


# ── 一、身份表的列定义 ──────────────────────────────────────────

def test_identity_table_declares_the_thirteen_columns_in_order(admin_engine):
    assert list(accounts_schema.COLUMNS) == [
        "id",
        "email",
        "role",
        "permissions",
        "password_hash",
        "totp_secret",
        "totp_enabled",
        "must_change_password",
        "failed_count",
        "locked_until",
        "token_version",
        "created_at",
        "updated_at",
    ]
    assert columns_of(admin_engine, accounts_schema.TABLE) == list(accounts_schema.COLUMNS)


def test_identity_table_builds_once_and_keeps_one_row_per_email(admin_engine):
    accounts_schema.ensure_tables(admin_engine)
    row = accounts_schema.new_row(SUPER_EMAIL, role="super_admin", password_hash="x")
    assert accounts_schema.insert(row, engine=admin_engine) is True
    assert accounts_schema.insert(
        accounts_schema.new_row(SUPER_EMAIL, role="operator"), engine=admin_engine
    ) is False
    assert accounts_schema.count(engine=admin_engine) == 1
    assert accounts_schema.get(SUPER_EMAIL.upper(), engine=admin_engine)["email"] == SUPER_EMAIL


def test_primary_prefers_the_earliest_super_admin(admin_engine):
    accounts_schema.insert(accounts_schema.new_row("first@example.com", role="operator"), engine=admin_engine)
    accounts_schema.insert(accounts_schema.new_row(SUPER_EMAIL, role="super_admin"), engine=admin_engine)

    assert accounts_schema.primary(engine=admin_engine)["email"] == SUPER_EMAIL


def test_init_sql_carries_the_same_table_and_unique_key():
    script = INIT_SQL.read_text(encoding="utf-8")
    start = script.index("CREATE TABLE IF NOT EXISTS admin_accounts")
    block = script[start : script.index("DEFAULT CHARSET=utf8mb4", start)]
    for column in accounts_schema.COLUMNS:
        assert f"`{column}`" in block or f"\n\t{column} " in block, column
    assert "UNIQUE KEY `uk_admin_accounts_email` (`email`)" in block
    assert "COLLATE" not in block
    assert script.count("CREATE TABLE IF NOT EXISTS admin_accounts") == 1


# ── 二、遗留键迁移 ──────────────────────────────────────────────

def test_migration_moves_the_bootstrap_row_and_deletes_the_keys(admin_engine):
    secret = totp_tool.generate_secret()
    seed_legacy(
        **{
            migrate_mod.KEY_TOTP_SECRET: auth_service.encrypt_secret(secret),
            migrate_mod.KEY_TOTP_ENABLED: "1",
        }
    )

    summary = migrate_mod.migrate(admin_engine)

    assert summary["email"] == SUPER_EMAIL
    assert summary["inserted"] is True
    assert summary["reason"] == migrate_mod.REASON_INSERTED
    assert summary["keys_deleted"] == LEGACY_KEY_COUNT
    assert migrate_mod.legacy_keys(admin_engine) == {}

    row = accounts_schema.get(SUPER_EMAIL, engine=admin_engine)
    assert row["role"] == "super_admin"
    assert row["totp_enabled"] == 1
    assert row["must_change_password"] == 1
    assert row["failed_count"] == 2
    assert row["locked_until"] == LOCKED_UNTIL
    assert row["token_version"] == 4
    assert auth_service.decrypt_secret(row["totp_secret"]) == secret
    assert password_tool.verify_password(SUPER_PASSWORD, row["password_hash"]) is True


def test_migration_is_idempotent(admin_engine):
    seed_legacy()
    first = migrate_mod.migrate(admin_engine)
    second = migrate_mod.migrate(admin_engine)

    assert first["inserted"] is True
    assert second["inserted"] is False
    assert second["reason"] == migrate_mod.REASON_NO_LEGACY
    assert second["keys_deleted"] == 0
    assert accounts_schema.count(engine=admin_engine) == 1


def test_migration_does_not_overwrite_an_existing_account(admin_engine):
    keep = password_tool.hash_password("Init-Passw0rd!2026")
    accounts_schema.insert(
        accounts_schema.new_row(
            SUPER_EMAIL, role="super_admin", password_hash=keep, token_version=7
        ),
        engine=admin_engine,
    )
    before = accounts_schema.get(SUPER_EMAIL, engine=admin_engine)
    seed_legacy(**{migrate_mod.KEY_PASSWORD_HASH: password_tool.hash_password("Legacy-Passw0rd!9")})

    summary = migrate_mod.migrate(admin_engine)

    after = accounts_schema.get(SUPER_EMAIL, engine=admin_engine)
    assert summary["inserted"] is False
    assert summary["reason"] == migrate_mod.REASON_PRESENT
    assert summary["keys_deleted"] == LEGACY_KEY_COUNT
    assert after["password_hash"] == keep
    assert after["token_version"] == before["token_version"] == 7
    assert after["created_at"] == before["created_at"]


def test_migration_without_an_email_leaves_the_keys_alone(admin_engine):
    store.config_set(migrate_mod.KEY_ROLE, "super_admin")
    store.config_set(migrate_mod.KEY_TOKEN_VERSION, "3")

    summary = migrate_mod.migrate(admin_engine)

    assert summary["reason"] == migrate_mod.REASON_NO_EMAIL
    assert summary["keys_deleted"] == 0
    assert migrate_mod.legacy_keys(admin_engine) != {}


def test_dry_run_reports_without_writing(admin_engine):
    seed_legacy()

    summary = migrate_mod.migrate(admin_engine, dry_run=True)

    assert summary["inserted"] is True
    assert summary["keys_deleted"] == 0
    assert accounts_schema.count(engine=admin_engine) == 0
    assert migrate_mod.legacy_keys(admin_engine) != {}


def test_dry_run_counts_the_keys_it_would_delete(admin_engine):
    """预演要报「将要删除 N 个键」，且与真跑删掉的条数同一口径。

    改前：``dry_run`` 不进删除分支，``keys_deleted`` 恒为 0，操作者拿 ``--dry-run`` 判风险时
    读到的是「什么都不删」的假读数，而真跑会把整组遗留键删光。
    """
    seed_legacy()

    preview = migrate_mod.migrate(admin_engine, dry_run=True)
    real = migrate_mod.migrate(admin_engine)

    assert preview["keys_to_delete"] == real["keys_deleted"] == LEGACY_KEY_COUNT
    assert preview["keys_deleted"] == 0  # 预演一个都没删
    assert real["keys_to_delete"] == real["keys_deleted"]


def test_a_skipped_migration_reports_zero_keys_to_delete(admin_engine):
    """没有遗留键、或没有邮箱时，真跑一个键都不会删：预演的两个条数都要是 0，不报假风险。"""
    empty = migrate_mod.migrate(admin_engine, dry_run=True)
    assert empty["reason"] == migrate_mod.REASON_NO_LEGACY
    assert empty["keys_to_delete"] == empty["keys_deleted"] == 0

    store.config_set(migrate_mod.KEY_ROLE, "super_admin")
    store.config_set(migrate_mod.KEY_TOKEN_VERSION, "3")
    no_email = migrate_mod.migrate(admin_engine, dry_run=True)
    assert no_email["reason"] == migrate_mod.REASON_NO_EMAIL
    assert no_email["keys_to_delete"] == no_email["keys_deleted"] == 0


def test_a_hand_edited_legacy_role_is_normalized_and_reported(admin_engine):
    """遗留角色 ``admin`` 不在 ``rbac.ROLES`` 里：过归一，并在摘要里点名原值与归一键值。

    改前：原样写进新表，授权那一侧只认 ``ROLES``、其余当 ``user``——超管被静默降级，
    账面上一点痕迹都没有。
    """
    seed_legacy(**{migrate_mod.KEY_ROLE: "admin"})

    summary = migrate_mod.migrate(admin_engine)

    assert summary["role"] == {
        "legacy": "admin",
        "effective": "user",
        "normalized": True,
        "missing": False,
    }
    row = accounts_schema.get(SUPER_EMAIL, engine=admin_engine)
    assert row["role"] == "user"
    assert row["role"] == rbac.normalize_role("admin")


def test_a_valid_legacy_role_is_kept_and_flagged_as_not_normalized(admin_engine):
    """认得出的角色一个都不改：摘要里 ``normalized`` 为假，键值与原值相同。"""
    seed_legacy()

    summary = migrate_mod.migrate(admin_engine)

    assert summary["role"] == {
        "legacy": "super_admin",
        "effective": "super_admin",
        "normalized": False,
        "missing": False,
    }
    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["role"] == "super_admin"


def test_a_missing_legacy_role_lands_on_the_lowest_role(admin_engine):
    """遗留配置只写了邮箱、没写角色：落 ``rbac.ROLE_USER``，不许凭空造出超管。

    改前：缺值取 ``DEFAULT_ROLE = "super_admin"``，一份手工改残的配置在迁移时直接提权；
    而 ``admin`` 这类错值反而 fail-closed 落到 ``user``——缺值比错值更宽松。
    """
    seed_legacy(**{migrate_mod.KEY_ROLE: ""})

    summary = migrate_mod.migrate(admin_engine)

    assert summary["role"] == {
        "legacy": "",
        "effective": rbac.ROLE_USER,
        "normalized": True,
        "missing": True,
    }
    assert summary["warnings"] == [
        f"{migrate_mod.REASON_ROLE_MISSING}: 缺 {migrate_mod.KEY_ROLE}，按 {rbac.ROLE_USER} 落库"
    ]
    assert accounts_schema.count(engine=admin_engine) == 1
    row = accounts_schema.get(SUPER_EMAIL, engine=admin_engine)
    assert row["role"] == rbac.ROLE_USER
    assert row["role"] != "super_admin"
    assert accounts.load(engine=admin_engine).can("*") is False


def test_a_missing_legacy_role_is_named_by_the_dry_run_too(admin_engine):
    """预演与真跑同一口径：缺角色在预演里就要点名，不能等真跑落库后才发现多了一个超管。"""
    seed_legacy(**{migrate_mod.KEY_ROLE: ""})

    preview = migrate_mod.migrate(admin_engine, dry_run=True)

    assert preview["role"] == {
        "legacy": "",
        "effective": rbac.ROLE_USER,
        "normalized": True,
        "missing": True,
    }
    assert preview["warnings"] == [
        f"{migrate_mod.REASON_ROLE_MISSING}: 缺 {migrate_mod.KEY_ROLE}，按 {rbac.ROLE_USER} 落库"
    ]
    assert preview["inserted"] is True
    assert accounts_schema.count(engine=admin_engine) == 0


def test_cli_prints_a_summary_and_exits_zero(capsys):
    # 连接串取临时库引擎自己的那份：命令行入口拿到的库与夹具是同一类（真 MySQL），
    # 密码只在进程内传给子调用，不落文件也不进断言输出。
    with temporary_mysql_database("identity-cli", install_schema=False) as engine:
        url = engine.url.render_as_string(hide_password=False)
        assert migrate_mod.main(["--url", url]) == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["reason"] == migrate_mod.REASON_NO_LEGACY
    assert payload["dry_run"] is False


# ── 三、改行的定位口径：带行标识就不许落到主账号 ──────────────────

def _two_accounts(engine, *, first_version=0, second_version=0):
    """两行运营账号：最早建的是超管，第二行是运营；返回第一行与第二行的原始记录。"""
    accounts_schema.insert(
        accounts_schema.new_row(
            SUPER_EMAIL, role="super_admin", password_hash="first", token_version=first_version
        ),
        engine=engine,
    )
    accounts_schema.insert(
        accounts_schema.new_row(
            "ops2@example.com", role="operator", password_hash="second", token_version=second_version
        ),
        engine=engine,
    )
    return (
        accounts_schema.get(SUPER_EMAIL, engine=engine),
        accounts_schema.get("ops2@example.com", engine=engine),
    )


def test_a_row_id_locates_its_own_row_instead_of_the_primary_account(admin_engine):
    """不给 email、只给行标识时按标识定位。

    改前：``_patch`` 只认邮箱，调用方给了行标识也照样落到 ``accounts_schema.primary()``，
    也就是无论 id 指向哪一行，改的都是最早建的那个超管。
    """
    first, second = _two_accounts(admin_engine)

    accounts.set_must_change(True, engine=admin_engine, account_id=second["id"])

    assert accounts_schema.get("ops2@example.com", engine=admin_engine)["must_change_password"] == 1
    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["must_change_password"] == 0
    assert first["id"] != second["id"]


def test_a_row_id_targets_the_second_row_for_password_and_session_version(admin_engine):
    """改密与会话版本递增同一口径：给了行标识就改这一行，另一行的散列与版本不动。"""
    first, second = _two_accounts(admin_engine, first_version=7, second_version=2)

    accounts.set_password(
        "Ops2-Passw0rd!2026", must_change_password=True, engine=admin_engine, account_id=second["id"]
    )
    version = accounts.bump_session_version(engine=admin_engine, account_id=second["id"])

    changed = accounts_schema.get("ops2@example.com", engine=admin_engine)
    untouched = accounts_schema.get(SUPER_EMAIL, engine=admin_engine)
    assert password_tool.verify_password("Ops2-Passw0rd!2026", changed["password_hash"]) is True
    assert version == 3
    assert changed["token_version"] == 3
    assert untouched["password_hash"] == first["password_hash"]
    assert untouched["token_version"] == first["token_version"] == 7


def test_the_session_version_is_read_and_written_on_the_same_row(admin_engine):
    """自增的读与写落在同一行：第二行从 2 到 3，主账号的 7 一格不动。

    改前：读走不带邮箱的 ``session_version``（读到主账号的 7），写走行标识（写第二行），
    写下去的是 8 —— 主账号的版本号被算进了第二行的自增里。
    """
    first, second = _two_accounts(admin_engine, first_version=7, second_version=2)

    version = accounts.bump_session_version(engine=admin_engine, account_id=second["id"])

    assert version == 3
    assert accounts_schema.get("ops2@example.com", engine=admin_engine)["token_version"] == 3
    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["token_version"] == first["token_version"] == 7


def test_an_email_bumps_the_version_of_that_email(admin_engine):
    """按邮箱递增时读写的也是同一行：主账号的版本号不参与第二行的算术。"""
    first, second = _two_accounts(admin_engine, first_version=7, second_version=2)

    version = accounts.bump_session_version(engine=admin_engine, email="OPS2@example.com")

    assert version == 3
    assert accounts_schema.get("ops2@example.com", engine=admin_engine)["token_version"] == 3
    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["token_version"] == 7


def test_an_unresolvable_session_bump_stops_instead_of_using_the_primary_version(admin_engine):
    """定位不到就停手报错：既不递增主账号，也不把主账号的版本号写进别的行。"""
    _first, _second = _two_accounts(admin_engine, first_version=7, second_version=2)

    with pytest.raises(accounts.AccountRowNotFound):
        accounts.bump_session_version(engine=admin_engine, account_id=999999)
    with pytest.raises(accounts.AccountRowNotFound):
        accounts.bump_session_version(engine=admin_engine, email="nobody@example.com")

    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["token_version"] == 7
    assert accounts_schema.get("ops2@example.com", engine=admin_engine)["token_version"] == 2


# ── 三之一、会话版本自增是一次算完的：并发两次就是 +2 ──────────────

needs_mysql = pytest.mark.skipif(
    not os.environ.get("MYSQL_TEST_URL", ""),
    reason="没有 MYSQL_TEST_URL：跳过真 MySQL 的自增用例，不假装通过",
)

SECOND_EMAIL = "ops2@example.com"


def bump_in_parallel(engine, *, email, hold_update):
    """两个线程同时递增同一行，返回（排好序的返回值, 线程里抛出的异常）。

    ``hold_update`` 把两条 UPDATE 压在同一道栅栏上再一起放行：两边都在写之前
    把旧版本看完了。实现若是「读 N 再写 N+1」，这种交错下两次只加一格。
    """
    start_gate = threading.Barrier(2)
    update_gate = threading.Barrier(2) if hold_update else None
    results, errors = [], []

    def hold(conn, cursor, statement, params, context, executemany):
        flat = " ".join(statement.split()).upper()
        if flat.startswith("UPDATE") and accounts_schema.TABLE.upper() in flat:
            update_gate.wait(timeout=10)

    def work():
        start_gate.wait(timeout=10)
        try:
            results.append(accounts.bump_session_version(engine=engine, email=email))
        except Exception as exc:  # noqa: BLE001 - 线程里的异常带回主线程断言
            errors.append(exc)

    if hold_update:
        event.listen(engine, "before_cursor_execute", hold)
    threads = [threading.Thread(target=work) for _ in range(2)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
    finally:
        if hold_update:
            event.remove(engine, "before_cursor_execute", hold)
            update_gate.abort()
    return sorted(results), errors


def test_two_bumps_that_both_read_before_writing_still_add_two_versions(admin_engine):
    """两次自增都写之前，最终值是起始 + 2，两次返回的是两个不同的版本。

    栅栏把两条 UPDATE 一起放行：两边读到的都是同一个旧版本也照样加两格，
    因为加一是库在那条语句里做的；返回值是回读的落库结果，不是算出来的数。
    """
    _two_accounts(admin_engine, first_version=7, second_version=4)

    results, errors = bump_in_parallel(admin_engine, email=SECOND_EMAIL, hold_update=True)

    assert errors == []
    assert results == [5, 6]
    assert accounts_schema.get(SECOND_EMAIL, engine=admin_engine)["token_version"] == 6
    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["token_version"] == 7


def test_two_concurrent_bumps_add_two_versions(admin_engine):
    """两线程同时递增同一行：五轮，每轮都必须是起始 + 2，两次返回值互不相同。"""
    _two_accounts(admin_engine, first_version=7, second_version=0)

    for round_no in range(5):
        start = round_no * 10
        accounts_schema.update(SECOND_EMAIL, {"token_version": start}, engine=admin_engine)
        results, errors = bump_in_parallel(admin_engine, email=SECOND_EMAIL, hold_update=False)
        assert errors == [], f"轮 {round_no} 的线程异常：{errors}"
        assert results == [start + 1, start + 2], f"轮 {round_no} 起始 {start}，返回 {results}"
        landed = accounts_schema.get(SECOND_EMAIL, engine=admin_engine)["token_version"]
        assert landed == start + 2, f"轮 {round_no} 落库 {landed}，起始 {start}"
    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["token_version"] == 7


@needs_mysql
@pytest.mark.allow_network
def test_two_concurrent_bumps_add_two_versions_on_mysql(mysql_engine):
    """真 MySQL 上同一口径：两线程同时自增同一行是 +2，两次返回值互不相同。"""
    email = "b2fix24-concurrent@example.com"
    accounts_schema.insert(
        accounts_schema.new_row(email, role="operator", password_hash="x", token_version=11),
        engine=mysql_engine,
    )

    results, errors = bump_in_parallel(mysql_engine, email=email, hold_update=True)

    assert errors == []
    assert results == [12, 13]
    assert accounts_schema.get(email, engine=mysql_engine)["token_version"] == 13


def test_a_bump_without_identity_uses_the_primary_row(admin_engine):
    """不给标识时递增主账号那一行，第二行不动：带标识定位不到才停手。"""
    _two_accounts(admin_engine, first_version=7, second_version=4)

    assert accounts.bump_session_version(engine=admin_engine) == 8
    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["token_version"] == 8
    assert accounts_schema.get(SECOND_EMAIL, engine=admin_engine)["token_version"] == 4


def test_a_bump_without_any_row_answers_zero(admin_engine):
    """表里一行都没有时答 0（尚未引导），不自增也不报错。"""
    assert accounts.bump_session_version(engine=admin_engine) == 0
    assert accounts_schema.count(engine=admin_engine) == 0


def test_an_unresolvable_row_id_stops_instead_of_touching_the_primary_account(admin_engine):
    """行标识定位不到就停手报错：不静默略过，也不回落到主账号改别人。"""
    first, _second = _two_accounts(admin_engine)

    with pytest.raises(accounts.AccountRowNotFound):
        accounts.set_password(
            "New-Passw0rd!2026", must_change_password=True, engine=admin_engine, account_id=999999
        )

    after = accounts_schema.get(SUPER_EMAIL, engine=admin_engine)
    assert after["password_hash"] == first["password_hash"]
    assert after["must_change_password"] == first["must_change_password"]


def test_without_any_identifier_the_earliest_super_admin_is_still_the_target(admin_engine):
    """两个标识都不给才回落到主账号：运营行照旧不动，口径没被这次改动挪走。"""
    _first, _second = _two_accounts(admin_engine)

    accounts.set_must_change(True, engine=admin_engine)

    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["must_change_password"] == 1
    assert accounts_schema.get("ops2@example.com", engine=admin_engine)["must_change_password"] == 0


def test_an_email_wins_when_both_identifiers_are_given(admin_engine):
    """邮箱与行标识同时给时按邮箱定位：邮箱是调用方点名的那一个，行标识不越位。"""
    _first, second = _two_accounts(admin_engine)

    accounts.set_must_change(
        True, engine=admin_engine, email=SUPER_EMAIL, account_id=second["id"]
    )

    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["must_change_password"] == 1
    assert accounts_schema.get("ops2@example.com", engine=admin_engine)["must_change_password"] == 0


# ── 四、鉴权入口按标识定位：缺标识即报错，不落到主账号 ──────────────

OPS2_EMAIL = "ops2@example.com"
OPS2_PASSWORD = "Ops2-Passw0rd!2026"
CAPTCHA_ANSWER = "ABCD"


@pytest.fixture
def fixed_captcha(monkeypatch):
    """把图里的答案固定下来：登录用例不去猜图片字符。"""
    monkeypatch.setattr(captcha_tool, "new_answer", lambda rng=None: CAPTCHA_ANSWER)
    return CAPTCHA_ANSWER


@pytest.fixture
def login_client(fixed_captcha):
    captcha_tool.reset_throttle()
    app = FastAPI()
    app.include_router(build_router("admin"))
    return TestClient(app)


def _login(client, email, password, totp_code=None):
    assert client.get("/admin/api/login/captcha").status_code == 200
    return client.post(
        "/admin/api/login",
        json={"email": email, "password": password, "captcha": CAPTCHA_ANSWER, "totp": totp_code},
    )


def _two_login_accounts(engine):
    """两行都能登录的账号：主账号与第二个运营账号，口令散列各不相同。"""
    accounts_schema.insert(
        accounts_schema.new_row(
            SUPER_EMAIL, role="super_admin", password_hash=password_tool.hash_password(SUPER_PASSWORD)
        ),
        engine=engine,
    )
    accounts_schema.insert(
        accounts_schema.new_row(
            OPS2_EMAIL, role="operator", password_hash=password_tool.hash_password(OPS2_PASSWORD)
        ),
        engine=engine,
    )
    return (
        accounts_schema.get(SUPER_EMAIL, engine=engine),
        accounts_schema.get(OPS2_EMAIL, engine=engine),
    )


def test_the_second_account_logs_in_with_its_own_credentials(admin_engine, login_client):
    """第二个账号登录校验的是它自己的散列：主账号的口令既不放行也不算对。"""
    _two_login_accounts(admin_engine)

    ok = _login(login_client, OPS2_EMAIL, OPS2_PASSWORD)
    assert ok.status_code == 200
    assert ok.json()["account"]["email"] == OPS2_EMAIL

    crossed = _login(login_client, OPS2_EMAIL, SUPER_PASSWORD)
    assert crossed.status_code == 401
    assert crossed.json()["detail"] == admin_auth.BAD_CREDENTIAL_MESSAGE


def test_a_failed_second_account_login_counts_on_the_second_row(admin_engine, login_client):
    """失败计数按行累计：第二行涨，主账号那一格不动。"""
    first, second = _two_login_accounts(admin_engine)

    for attempt in range(3):
        failed = _login(login_client, OPS2_EMAIL, "Wrong-Passw0rd!99")
        assert failed.status_code == 401
        assert accounts_schema.get(OPS2_EMAIL, engine=admin_engine)["failed_count"] == attempt + 1

    primary = accounts_schema.get(SUPER_EMAIL, engine=admin_engine)
    assert primary["failed_count"] == 0
    assert primary["locked_until"] in (None, "")
    assert first["id"] != second["id"]


def test_the_second_account_logs_in_with_its_own_totp_secret(admin_engine, login_client):
    """动态码按行校验：主账号的种子答不了第二个账号的登录。"""
    _two_login_accounts(admin_engine)
    primary_secret = totp_tool.generate_secret()
    second_secret = totp_tool.generate_secret()
    accounts.set_totp_secret(primary_secret, enabled=True, email=SUPER_EMAIL, engine=admin_engine)
    accounts.set_totp_secret(second_secret, enabled=True, email=OPS2_EMAIL, engine=admin_engine)

    missing = _login(login_client, OPS2_EMAIL, OPS2_PASSWORD)
    assert missing.status_code == 401
    assert missing.headers[admin_auth.TOTP_REQUIRED_HEADER] == admin_auth.TOTP_REQUIRED_FLAG

    borrowed = _login(
        login_client, OPS2_EMAIL, OPS2_PASSWORD, totp_code=totp_tool.code_at(primary_secret)
    )
    assert borrowed.status_code == 401
    assert borrowed.json()["detail"] == admin_auth.TOTP_REQUIRED_MESSAGE

    own = _login(
        login_client, OPS2_EMAIL, OPS2_PASSWORD, totp_code=totp_tool.code_at(second_secret)
    )
    assert own.status_code == 200
    assert own.json()["account"]["email"] == OPS2_EMAIL


def test_the_authentication_entries_refuse_a_missing_identity(admin_engine):
    """五个入口不给标识就报错，且一行都没被改：主账号的计数与版本原样。"""
    _two_accounts(admin_engine, first_version=7, second_version=2)

    calls = {
        "verify_password": lambda: accounts.verify_password(SUPER_PASSWORD),
        "totp_secret": lambda: accounts.totp_secret(),
        "session_version": lambda: accounts.session_version(),
        "register_failure": lambda: accounts.register_failure(),
        "reset_failures": lambda: accounts.reset_failures(),
    }
    for entry, call in calls.items():
        with pytest.raises(accounts.MissingAccountIdentity, match=entry):
            call()

    primary = accounts_schema.get(SUPER_EMAIL, engine=admin_engine)
    assert primary["failed_count"] == 0
    assert primary["locked_until"] in (None, "")
    assert primary["token_version"] == 7
    assert accounts_schema.get(OPS2_EMAIL, engine=admin_engine)["token_version"] == 2


def test_the_authentication_entries_read_and_write_the_named_row(admin_engine):
    """给了标识就落在标识指向的那一行：口令、种子、版本、失败计数四样一起看。"""
    first, second = _two_accounts(admin_engine, first_version=7, second_version=2)
    primary_secret = totp_tool.generate_secret()
    second_secret = totp_tool.generate_secret()
    accounts.set_totp_secret(primary_secret, enabled=False, email=SUPER_EMAIL, engine=admin_engine)
    accounts.set_totp_secret(second_secret, enabled=False, email=OPS2_EMAIL, engine=admin_engine)
    accounts.set_password(SUPER_PASSWORD, must_change_password=False, email=SUPER_EMAIL, engine=admin_engine)
    accounts.set_password(OPS2_PASSWORD, must_change_password=False, email=OPS2_EMAIL, engine=admin_engine)

    assert accounts.verify_password(OPS2_PASSWORD, email=OPS2_EMAIL, engine=admin_engine) is True
    assert accounts.verify_password(OPS2_PASSWORD, email=SUPER_EMAIL, engine=admin_engine) is False
    assert accounts.verify_password(SUPER_PASSWORD, account_id=first["id"], engine=admin_engine) is True

    assert accounts.totp_secret(email=OPS2_EMAIL, engine=admin_engine) == second_secret
    assert accounts.totp_secret(account_id=first["id"], engine=admin_engine) == primary_secret

    assert accounts.session_version(account_id=second["id"], engine=admin_engine) == 2
    assert accounts.session_version(email=SUPER_EMAIL, engine=admin_engine) == 7

    assert accounts.register_failure(email=OPS2_EMAIL, engine=admin_engine) == (1, "")
    assert accounts_schema.get(OPS2_EMAIL, engine=admin_engine)["failed_count"] == 1
    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["failed_count"] == 0

    accounts.reset_failures(account_id=second["id"], engine=admin_engine)
    assert accounts_schema.get(OPS2_EMAIL, engine=admin_engine)["failed_count"] == 0


def test_the_named_primary_entries_keep_the_bootstrap_login(admin_engine, login_client):
    """主账号语义走写明名字的入口；引导超管首次登录照旧放行，且仍是首登改密态。"""
    assert accounts.create(
        SUPER_EMAIL, SUPER_PASSWORD, role=accounts.ROLE_SUPER, engine=admin_engine
    ) is True

    assert accounts.primary_account(engine=admin_engine).email == SUPER_EMAIL
    assert accounts.primary_verify_password(SUPER_PASSWORD, engine=admin_engine) is True
    assert accounts.primary_verify_password("Wrong-Passw0rd!99", engine=admin_engine) is False
    assert accounts.primary_totp_secret(engine=admin_engine) is None
    assert accounts.primary_session_version(engine=admin_engine) == 0
    assert accounts.primary_register_failure(engine=admin_engine) == (1, "")
    accounts.primary_reset_failures(engine=admin_engine)
    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["failed_count"] == 0

    first_login = _login(login_client, SUPER_EMAIL, SUPER_PASSWORD)
    assert first_login.status_code == 200
    assert first_login.json()["account"]["must_change_password"] is True


# ── 六、读出来的角色与授权判定同一口径：空值与认不出的值都不提权 ──────────

DIRTY_ROLES = ("", "   ", "瞎写", "admin", "root")


def _insert_role_row(engine, email, raw_role, permissions=None):
    """直接写一行指定角色与权限点的账号：不经过 ``new_row`` 的默认角色，模拟库里已有的脏数据。"""
    accounts_schema.insert(
        accounts_schema.new_row(email, role=raw_role, permissions=permissions), engine=engine
    )


@pytest.mark.parametrize("raw_role", DIRTY_ROLES)
def test_a_blank_or_unrecognized_role_reads_back_as_the_lowest_role(admin_engine, raw_role):
    """``role`` 空着或写着认不出的值：读出来的角色与 ``rbac.normalize_role`` 完全一致。

    改前：``_to_account`` 把空值回落成 ``super_admin``，还配一份 ``('*',)``，而同一行
    ``rbac.normalize_role`` 答 ``user``——一个值两套口径，读路径凭脏数据拿到超管。
    """
    _insert_role_row(admin_engine, "dirty@example.com", raw_role)

    account = accounts.load(email="dirty@example.com", engine=admin_engine)
    stored = accounts_schema.get("dirty@example.com", engine=admin_engine)

    assert account.role == rbac.normalize_role(stored["role"]) == rbac.ROLE_USER
    assert "*" not in account.permissions
    assert account.permissions == ()
    assert account.can("*") is False


@pytest.mark.parametrize("raw_role", DIRTY_ROLES)
def test_a_declared_permission_point_is_kept_but_never_widened(admin_engine, raw_role):
    """认不出的角色不会凭空多出权限点：行里写了 ``finance`` 就只给 ``finance``。"""
    _insert_role_row(
        admin_engine, "dirty@example.com", raw_role, permissions=json.dumps(["finance"])
    )

    account = accounts.load(email="dirty@example.com", engine=admin_engine)

    assert account.role == rbac.ROLE_USER
    assert account.permissions == ("finance",)
    assert "*" not in account.permissions
    assert account.can("finance") is True
    assert account.can("approve") is False


def test_the_read_path_and_the_grant_path_agree_on_a_blank_role(admin_engine):
    """同一行空角色：读路径给的权限就是鉴权依赖判的那一份，超管入口对它关着。"""
    _insert_role_row(admin_engine, "dirty@example.com", "")

    account = accounts.load(email="dirty@example.com", engine=admin_engine)

    assert admin_deps.permission_grants(account) == (rbac.ROLE_USER, ())
    with pytest.raises(HTTPException) as denied:
        admin_deps.require_super_admin(account)
    assert denied.value.status_code == 404


@pytest.mark.parametrize("raw_role", ["super_admin", "SUPER_ADMIN", " Super_Admin "])
def test_a_recognized_super_admin_role_still_reads_back_as_super_admin(admin_engine, raw_role):
    """认得出的超管角色一格不少：仍是超管，仍带通配权限点，超管入口照旧放行。"""
    _insert_role_row(admin_engine, SUPER_EMAIL, raw_role)

    account = accounts.load(email=SUPER_EMAIL, engine=admin_engine)

    assert account.role == rbac.ROLE_SUPER
    assert account.permissions == accounts.ALL_PERMISSIONS
    assert account.can("finance") is True
    assert admin_deps.permission_grants(account)[0] == rbac.ROLE_SUPER
    assert admin_deps.require_super_admin(account) is account


def test_the_account_object_defaults_to_the_lowest_role():
    """账号对象的缺省就是最低权限：没给角色构造出来的对象不带通配权限点。"""
    anonymous = accounts.AdminAccount(email="anonymous@example.com")

    assert anonymous.role == rbac.ROLE_USER
    assert anonymous.permissions == ()
    assert anonymous.can("*") is False


def test_a_new_row_defaults_to_the_lowest_role():
    """新行的缺省角色同样是 ``user``：要超管的那两处创建路径自己写明角色。"""
    row = accounts_schema.new_row("fresh@example.com")

    assert row["role"] == rbac.ROLE_USER


# ── 七、建号是一条语句：撞邮箱唯一键答 False，别的失败照常抛 ──────────────

def insert_in_parallel(engine, row, *, hold_insert):
    """两个线程同时插同一行，返回（排好序的返回值, 线程里抛出的异常）。

    ``hold_insert`` 把两条 ``INSERT`` 压在同一道栅栏上再一起放行：两个调用都在写之前
    把「这个邮箱还没有行」看完了。实现若是「先查再插」，这种交错下第二个会撞唯一键抛异常。
    """
    start_gate = threading.Barrier(2)
    insert_gate = threading.Barrier(2) if hold_insert else None
    results, errors = [], []

    def hold(conn, cursor, statement, params, context, executemany):
        flat = " ".join(statement.split()).upper()
        if flat.startswith("INSERT") and accounts_schema.TABLE.upper() in flat:
            insert_gate.wait(timeout=10)

    def work():
        start_gate.wait(timeout=10)
        try:
            results.append(accounts_schema.insert(dict(row), engine=engine))
        except Exception as exc:  # noqa: BLE001 - 线程里的异常带回主线程断言
            errors.append(exc)

    if hold_insert:
        event.listen(engine, "before_cursor_execute", hold)
    threads = [threading.Thread(target=work) for _ in range(2)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
    finally:
        if hold_insert:
            event.remove(engine, "before_cursor_execute", hold)
            insert_gate.abort()
    return sorted(results), errors


def test_two_concurrent_inserts_of_the_same_email_answer_true_and_false(admin_engine):
    """两线程同时建同一个邮箱：一个 ``True`` 一个 ``False``，谁都不抛 IntegrityError。

    改前：``insert`` 先 ``get`` 再 ``insert_row``，栅栏让两个调用都查完了才写，
    第二个在 ``uk_admin_accounts_email`` 上抛 IntegrityError——幂等路径变成 500。
    """
    row = accounts_schema.new_row("race@example.com", role="operator")

    results, errors = insert_in_parallel(admin_engine, row, hold_insert=True)

    assert errors == []
    assert results == [False, True]
    assert accounts_schema.count(engine=admin_engine) == 1
    assert accounts_schema.get("race@example.com", engine=admin_engine)["role"] == "operator"


def test_repeated_concurrent_inserts_never_leave_two_rows(admin_engine):
    """五轮真并发（无栅栏）各建一个新邮箱：每轮都是一个 True 一个 False，库里只多一行。"""
    for round_no in range(5):
        email = f"race-{round_no}@example.com"
        row = accounts_schema.new_row(email, role="operator")

        results, errors = insert_in_parallel(admin_engine, row, hold_insert=False)

        assert errors == [], f"轮 {round_no} 的线程异常：{errors}"
        assert results == [False, True], f"轮 {round_no} 返回 {results}"
        assert accounts_schema.count(engine=admin_engine) == round_no + 1


def test_a_failure_that_is_not_the_email_key_still_raises(admin_engine):
    """非唯一键的完整性错误照原样抛：吞掉它会把「写不进去」说成「这行已经有了」。"""
    broken = accounts_schema.new_row("broken@example.com")
    broken["role"] = None

    with pytest.raises(IntegrityError):
        accounts_schema.insert(broken, engine=admin_engine)

    assert accounts_schema.get("broken@example.com", engine=admin_engine) is None


@needs_mysql
@pytest.mark.allow_network
def test_a_duplicate_insert_answers_false_on_mysql(mysql_engine):
    """真 MySQL 上同一口径：同邮箱第二次建号答 ``False``，不抛 1062。"""
    email = "b2fix25-dup@example.com"
    assert accounts_schema.insert(
        accounts_schema.new_row(email, role="operator"), engine=mysql_engine
    ) is True

    assert accounts_schema.insert(
        accounts_schema.new_row(email, role="operator"), engine=mysql_engine
    ) is False
    assert accounts_schema.get(email, engine=mysql_engine)["role"] == "operator"


@needs_mysql
@pytest.mark.allow_network
def test_two_concurrent_inserts_of_the_same_email_answer_true_and_false_on_mysql(mysql_engine):
    """真 MySQL 上两线程同时建同一个邮箱：``[False, True]``，异常列表为空。"""
    row = accounts_schema.new_row("b2fix25-race@example.com", role="operator")

    results, errors = insert_in_parallel(mysql_engine, row, hold_insert=True)

    assert errors == []
    assert results == [False, True]
    assert accounts_schema.get("b2fix25-race@example.com", engine=mysql_engine)["role"] == "operator"


@needs_mysql
@pytest.mark.allow_network
def test_a_blank_role_is_not_a_super_admin_on_mysql(mysql_engine):
    """真 MySQL 上读空角色行：答 ``user``、不带通配权限点，与 ``rbac.normalize_role`` 一致。"""
    email = "b2fix25-blank-role@example.com"
    _insert_role_row(mysql_engine, email, "")

    account = accounts.load(email=email, engine=mysql_engine)
    stored = accounts_schema.get(email, engine=mysql_engine)

    assert account.role == rbac.normalize_role(stored["role"]) == rbac.ROLE_USER
    assert "*" not in account.permissions


# ── 八、给了邮箱却定位不到：写动作停手报错，不静默丢掉 ──────────────────

GHOST_EMAIL = "ghost@example.com"
NEW_PASSWORD = "New-Passw0rd!2026"


def test_set_password_with_an_unknown_email_stops_instead_of_answering_false(admin_engine):
    """给了邮箱却查不到这一行：抛 ``AccountRowNotFound``，两行都没被动过。

    改前：``_patch`` 只在「给了行标识又不带邮箱」时报错，给邮箱定位不到时返回 ``False``，
    四个调用点都没看返回值——改密、关动态验证器这类安全动作被静默丢掉，前台还以为成功了。
    """
    first, second = _two_accounts(admin_engine)

    with pytest.raises(accounts.AccountRowNotFound, match=GHOST_EMAIL):
        accounts.set_password(
            NEW_PASSWORD, must_change_password=True, engine=admin_engine, email=GHOST_EMAIL
        )

    assert accounts_schema.count(engine=admin_engine) == 2
    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["password_hash"] == first["password_hash"]
    assert accounts_schema.get(OPS2_EMAIL, engine=admin_engine)["password_hash"] == second["password_hash"]


def test_the_other_write_entries_report_a_missing_email_the_same_way(admin_engine):
    """关验证器、设种子、清零失败计数：同一条口径，都是抛错而不是静默返回。"""
    _two_accounts(admin_engine)
    calls = {
        "clear_totp_secret": lambda: accounts.clear_totp_secret(engine=admin_engine, email=GHOST_EMAIL),
        "set_totp_secret": lambda: accounts.set_totp_secret(
            totp_tool.generate_secret(), enabled=True, engine=admin_engine, email=GHOST_EMAIL
        ),
        "reset_failures": lambda: accounts.reset_failures(engine=admin_engine, email=GHOST_EMAIL),
        "set_must_change": lambda: accounts.set_must_change(True, engine=admin_engine, email=GHOST_EMAIL),
    }

    for entry, call in calls.items():
        with pytest.raises(accounts.AccountRowNotFound, match=GHOST_EMAIL):
            call()

    primary = accounts_schema.get(SUPER_EMAIL, engine=admin_engine)
    assert primary["totp_secret"] in (None, "")
    assert primary["totp_enabled"] == 0
    assert primary["failed_count"] == 0
    assert primary["must_change_password"] == 0


def test_a_resolvable_email_still_takes_the_write(admin_engine):
    """回归：定位得到的那一行照常改，报错口径只落在「定位不到」这一侧。"""
    _two_accounts(admin_engine)

    accounts.set_password(
        NEW_PASSWORD, must_change_password=False, engine=admin_engine, email=SUPER_EMAIL
    )

    stored = accounts_schema.get(SUPER_EMAIL, engine=admin_engine)
    assert password_tool.verify_password(NEW_PASSWORD, stored["password_hash"]) is True
    assert stored["must_change_password"] == 0


def test_nothing_given_and_no_row_is_still_silent(admin_engine):
    """两个标识都不给且表里一行都没有：仍是「尚未引导」，不抛错、不写任何一行。"""
    assert accounts_schema.count(engine=admin_engine) == 0

    accounts.set_password(NEW_PASSWORD, must_change_password=True, engine=admin_engine)
    accounts.primary_reset_failures(engine=admin_engine)

    assert accounts_schema.count(engine=admin_engine) == 0


# ── 九、失败计数在库里加一格：并发两条就是 +2，阈值按落库后的值判 ──────────

def register_failures_in_parallel(engine, email, callers=2):
    """两个线程各记一次失败；第一次定位读被压在同一道栅栏上再一起放行。

    这份栅栏专钉「读 N 写 N+1」：两个调用都在写之前把 ``failed_count`` 看完了。
    实现若是先读再写，两次写回的都是同一个 N+1，库里只多一格。
    """
    start_gate = threading.Barrier(callers)
    read_gate = threading.Barrier(callers)
    read_done: set = set()
    counts, errors = [], []

    def hold(conn, cursor, statement, params, context, executemany):
        flat = " ".join(statement.split()).upper()
        if not (flat.startswith("SELECT") and accounts_schema.TABLE.upper() in flat):
            return
        name = threading.current_thread().name
        if name in read_done:
            return
        read_done.add(name)
        read_gate.wait(timeout=10)

    def work():
        start_gate.wait(timeout=10)
        try:
            counts.append(accounts.register_failure(email=email, engine=engine))
        except Exception as exc:  # noqa: BLE001 - 线程里的异常带回主线程断言
            errors.append(exc)

    event.listen(engine, "before_cursor_execute", hold)
    threads = [threading.Thread(target=work) for _ in range(callers)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
    finally:
        event.remove(engine, "before_cursor_execute", hold)
        read_gate.abort()
    return sorted(counts), errors


def test_two_concurrent_failures_add_two_instead_of_one(admin_engine):
    """同一账号两条并发失败：``failed_count`` 是 2，不是 1。

    改前：``_count_failure`` 从早先读到的行里取 ``failed_count`` 再写 ``count+1``，
    栅栏让两个调用都读到 0、都写回 1，库里只多一格——计数少记一次。
    """
    _two_accounts(admin_engine)

    counts, errors = register_failures_in_parallel(admin_engine, SUPER_EMAIL)

    assert errors == []
    assert counts == [(1, ""), (2, "")]
    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["failed_count"] == 2
    assert accounts_schema.get(OPS2_EMAIL, engine=admin_engine)["failed_count"] == 0


def test_two_concurrent_failures_still_reach_the_lock_threshold(admin_engine):
    """差两格就到阈值时并发失败两条：如实到 5 并锁号，旧的算术会停在 4 永远锁不上。"""
    _two_accounts(admin_engine)
    accounts_schema.update(
        SUPER_EMAIL,
        {"failed_count": accounts.MAX_FAILURES - 2},
        engine=admin_engine,
    )

    counts, errors = register_failures_in_parallel(admin_engine, SUPER_EMAIL)

    assert errors == []
    assert [count for count, _locked in counts] == [accounts.MAX_FAILURES - 1, accounts.MAX_FAILURES]
    stored = accounts_schema.get(SUPER_EMAIL, engine=admin_engine)
    assert stored["failed_count"] == accounts.MAX_FAILURES
    assert stored["locked_until"]
    assert accounts.lock_seconds_left(accounts.load(email=SUPER_EMAIL, engine=admin_engine)) > 0


def test_the_lock_is_written_from_the_value_that_landed(admin_engine):
    """阈值判定用落库后的值：第四次失败不锁，第五次才锁，锁定窗是 ``LOCK_MINUTES``。"""
    _two_accounts(admin_engine)

    for _ in range(accounts.MAX_FAILURES - 1):
        count, locked_until = accounts.register_failure(email=SUPER_EMAIL, engine=admin_engine)
        assert locked_until == ""
        assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["locked_until"] in (None, "")

    count, locked_until = accounts.register_failure(email=SUPER_EMAIL, engine=admin_engine)

    assert count == accounts.MAX_FAILURES
    assert locked_until
    left = accounts.lock_seconds_left(accounts.load(email=SUPER_EMAIL, engine=admin_engine))
    assert 0 < left <= accounts.LOCK_MINUTES * 60


def test_the_primary_entry_counts_the_same_way(admin_engine):
    """``primary_register_failure`` 走同一段计数：主账号两格，运营行不动。"""
    _two_accounts(admin_engine)

    assert accounts.primary_register_failure(engine=admin_engine) == (1, "")
    assert accounts.primary_register_failure(engine=admin_engine) == (2, "")

    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["failed_count"] == 2
    assert accounts_schema.get(OPS2_EMAIL, engine=admin_engine)["failed_count"] == 0
@needs_mysql
@pytest.mark.allow_network
def test_two_concurrent_failures_add_two_on_mysql(mysql_engine):
    """真 MySQL 上同一口径：同一行两条并发失败各加一格，不是都写回 N+1。"""
    email = "b2fix26-failures@example.com"
    accounts_schema.insert(accounts_schema.new_row(email, role="operator"), engine=mysql_engine)

    counts, errors = register_failures_in_parallel(mysql_engine, email)

    assert errors == []
    assert counts == [(1, ""), (2, "")]
    assert accounts_schema.get(email, engine=mysql_engine)["failed_count"] == 2

# ── 十、非数字的行标识在入口就拒绝：不交给方言做隐式转换 ──────────────────

JUNK_ID = "abc"


def test_a_non_numeric_row_id_is_refused_at_the_entry(admin_engine):
    """``_as_row_id("abc")`` 直接抛 ``InvalidAccountIdentity``，四个写入口都不进 SQL。

    改前：非数字原样塞进 ``WHERE id = :id``。宽松的库查不到，MySQL 把 ``'abc'`` 隐式转成 0，
    可能命中 ``id = 0`` 那一行，改密就落到别人头上。
    """
    first, second = _two_accounts(admin_engine)

    with pytest.raises(accounts.InvalidAccountIdentity, match=JUNK_ID):
        accounts._as_row_id(JUNK_ID)

    calls = {
        "set_password": lambda: accounts.set_password(
            NEW_PASSWORD, must_change_password=True, engine=admin_engine, account_id=JUNK_ID
        ),
        "set_must_change": lambda: accounts.set_must_change(
            True, engine=admin_engine, account_id=JUNK_ID
        ),
        "clear_totp_secret": lambda: accounts.clear_totp_secret(engine=admin_engine, account_id=JUNK_ID),
        "bump_session_version": lambda: accounts.bump_session_version(
            engine=admin_engine, account_id=JUNK_ID
        ),
    }
    for entry, call in calls.items():
        with pytest.raises(accounts.InvalidAccountIdentity, match=JUNK_ID):
            call()

    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["password_hash"] == first["password_hash"]
    assert accounts_schema.get(OPS2_EMAIL, engine=admin_engine)["password_hash"] == second["password_hash"]
    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["token_version"] == first["token_version"]


def test_a_numeric_string_row_id_is_still_accepted(admin_engine):
    """回归：数字串照旧按整数比，定位到哪一行就改哪一行。"""
    _first, second = _two_accounts(admin_engine)

    accounts.set_must_change(True, engine=admin_engine, account_id=str(second["id"]))

    assert accounts_schema.get(OPS2_EMAIL, engine=admin_engine)["must_change_password"] == 1
    assert accounts_schema.get(SUPER_EMAIL, engine=admin_engine)["must_change_password"] == 0


@needs_mysql
@pytest.mark.allow_network
def test_a_non_numeric_id_would_hit_the_zero_row_on_mysql(mysql_engine):
    """真 MySQL 上先看方言的隐式转换：``id = 'abc'`` 命中的是 ``id = 0`` 那一行。

    这就是「不许让方言决定落到哪一行」的由来；改后同一入口在拼 SQL 之前就抛错，
    零号行的口令散列原样不动。
    """
    with mysql_engine.begin() as conn:
        conn.execute(text("SET SESSION sql_mode = 'NO_AUTO_VALUE_ON_ZERO'"))
        conn.execute(
            text(
                f"INSERT INTO {accounts_schema.TABLE} "
                "(`id`, `email`, `role`, `created_at`, `updated_at`) "
                "VALUES (0, :email, 'super_admin', :now, :now)"
            ),
            {"email": "b2fix26-zero@example.com", "now": "2026-11-05T00:00:00+00:00"},
        )
        matched = conn.execute(
            text(f"SELECT COUNT(*) FROM {accounts_schema.TABLE} WHERE `id` = 'abc'")
        ).scalar()
    assert matched == 1

    with pytest.raises(accounts.InvalidAccountIdentity, match=JUNK_ID):
        accounts.set_password(
            NEW_PASSWORD, must_change_password=True, engine=mysql_engine, account_id=JUNK_ID
        )

    zero_row = accounts_schema.get("b2fix26-zero@example.com", engine=mysql_engine)
    assert zero_row["password_hash"] in (None, "")
    assert zero_row["must_change_password"] == 0


# ── 十一、通用建号入口不提权：role 不给就是普通用户 ─────────────────────

PLAIN_EMAIL = "plain@example.com"


def test_create_without_a_role_builds_a_plain_user(admin_engine):
    """``create()`` 不传 role：落库是 ``user``，权限点是空，超管入口对它关着。

    改前：``create()`` 的缺省角色是 ``ROLE_SUPER``，而 ``accounts_schema.new_row()``
    写着 ``rbac.ROLE_USER``——同一个「建一行账号」的动作，两个缺省值相反，
    将来谁想建个普通运营号就会默默拿到 ``('*',)``。
    """
    assert accounts.create(PLAIN_EMAIL, OPS2_PASSWORD, engine=admin_engine) is True

    stored = accounts_schema.get(PLAIN_EMAIL, engine=admin_engine)
    account = accounts.load(email=PLAIN_EMAIL, engine=admin_engine)

    assert stored["role"] == rbac.ROLE_USER
    assert account.role == rbac.ROLE_USER
    assert account.permissions == ()
    assert account.can("*") is False
    assert account.can("finance") is False
    with pytest.raises(HTTPException) as denied:
        admin_deps.require_super_admin(account)
    assert denied.value.status_code == 404


def test_create_keeps_a_role_the_caller_writes(admin_engine):
    """调用方点名要运营账号时按它落库：缺省收紧，不代表角色写不进去。"""
    assert accounts.create(
        "operator@example.com", OPS2_PASSWORD, role=rbac.ROLE_OPERATOR, engine=admin_engine
    ) is True

    account = accounts.load(email="operator@example.com", engine=admin_engine)

    assert account.role == rbac.ROLE_OPERATOR
    assert account.permissions == ()
    assert account.can("finance") is False


def test_seed_from_env_still_builds_a_super_admin(admin_engine, monkeypatch):
    """回归：引导流程是唯一需要超管的调用点，它自己写明 ``ROLE_SUPER``。"""
    monkeypatch.setenv(bootstrap.ENV_EMAIL, SUPER_EMAIL)
    monkeypatch.setenv(bootstrap.ENV_PASSWORD, SUPER_PASSWORD)

    result = bootstrap.seed_from_env(engine=admin_engine)

    assert result["created"] is True
    account = accounts.load(email=SUPER_EMAIL, engine=admin_engine)
    assert account.role == rbac.ROLE_SUPER
    assert account.permissions == accounts.ALL_PERMISSIONS
    assert admin_deps.require_super_admin(account) is account
