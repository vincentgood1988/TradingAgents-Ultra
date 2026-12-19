"""密钥轮换脚本：正常轮换、坏密文整批回滚、dry-run 不改数据。

夹具落在真 MySQL 上（C-2c）：脚本自 C-1 起只认 MySQL 系连接串，测试也就不再有「库里那只
文件」这条路。``admin_config`` 不在这里手写第二份 DDL：它由 ``admin.store.ensure_schema``
建，``sql/init.sql`` 里那张表正是由这套 DDL 生成的（``scripts/gen_sql_init.py``），手写一份
迟早与真实表结构漂移。
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine, make_url

from admin import store as admin_store
from admin.security import password as password_tool
from api.services import auth_service
from conftest import temporary_mysql_database

PROJECT = Path(__file__).resolve().parents[2]
SCRIPT = PROJECT / "scripts" / "rotate_secret.py"
OLD_KEY = "old-secret-key-for-rotation"
NEW_KEY = "new-secret-key-for-rotation"
NEXT_KEY = "next-secret-key-for-rotation"

#: 表名与两个保留字列：``key`` / ``value`` 在 MySQL 上裸写就是 1064，一律带反引号。
TABLE = "admin_config"
KEY_COLUMN = "`key`"
VALUE_COLUMN = "`value`"
STAMP = "2026-01-01T00:00:00+00:00"
ACTOR = "ops@example.com"

PLAINS = {
    "MAIL_PASS": "Smtp-Pass-2026!",
}


@contextmanager
def keyed(env_key: str):
    previous = os.environ.get("TA_APP_SECRET_KEY")
    os.environ["TA_APP_SECRET_KEY"] = env_key
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TA_APP_SECRET_KEY", None)
        else:
            os.environ["TA_APP_SECRET_KEY"] = previous


def cipher_of(plain: str, key: str) -> str:
    with keyed(key):
        return auth_service.encrypt_secret(plain)


def plain_of(cipher: str, key: str) -> Optional[str]:
    with keyed(key):
        return auth_service.decrypt_secret(cipher)


def mask_url(url: str) -> str:
    """连接串去口令形态：只用于展示与比对，不参与连库。"""
    return make_url(url).render_as_string(hide_password=True)


class RotationDb(NamedTuple):
    """一套临时库的两件东西：交给脚本的连接串，以及测试自己读写用的引擎。"""

    url: str
    engine: Engine

    def __repr__(self) -> str:
        # 用例失败时 pytest 会把夹具的 repr 打进日志：连接串里的口令必须先打掉。
        return f"RotationDb(url={mask_url(self.url)!r}, engine={self.engine!r})"


def url_of(engine: Engine) -> str:
    """临时库的连接串：脚本按 URL 连库，测试把同一台库的地址交给它。"""
    return engine.url.render_as_string(hide_password=False)


def build_db(engine: Engine, rows: Iterable[Tuple[str, str, int]]) -> None:
    """插初始行：列名带反引号，占位符是 SQLAlchemy 的 ``:name``，不再是 ``?``。"""
    with engine.begin() as conn:
        for key, value, is_secret in rows:
            conn.execute(
                text(
                    f"INSERT INTO {TABLE} ({KEY_COLUMN}, {VALUE_COLUMN}, is_secret, updated_at, updated_by) "
                    "VALUES (:key, :value, :is_secret, :updated_at, :updated_by)"
                ),
                {
                    "key": key,
                    "value": value,
                    "is_secret": is_secret,
                    "updated_at": STAMP,
                    "updated_by": ACTOR,
                },
            )


def secret_rows(engine: Engine) -> Dict[str, str]:
    with engine.connect() as conn:
        return {
            str(key): str(value)
            for key, value in conn.execute(text(f"SELECT {KEY_COLUMN}, {VALUE_COLUMN} FROM {TABLE}"))
        }


def rows_snapshot(engine: Engine) -> List[Tuple]:
    """整表快照（五个列原样）：「一个字节都没动」要按行比，不是只看 key/value。"""
    with engine.connect() as conn:
        return [
            tuple(row)
            for row in conn.execute(
                text(
                    f"SELECT {KEY_COLUMN}, {VALUE_COLUMN}, is_secret, updated_at, updated_by "
                    f"FROM {TABLE} ORDER BY {KEY_COLUMN}"
                )
            )
        ]


def backup_tables(engine: Engine) -> List[str]:
    """库里的备份表，按名字倒序：``information_schema`` 那一份，不是库自己的系统表。"""
    with engine.connect() as conn:
        return [
            str(name)
            for (name,) in conn.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = DATABASE() AND table_name LIKE 'admin_config_bak_%' "
                    "ORDER BY table_name DESC"
                )
            )
        ]


def load_script():
    """按文件路径加载轮换脚本：直接调它自己的函数，验删除时序不改实现。"""
    spec = importlib.util.spec_from_file_location("rotate_secret_module", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def table_rows(conn: Connection, table: str) -> int:
    """一张表的行数；``conn`` 是 SQLAlchemy 连接（C-2c 之前是直连库文件的原始连接）。"""
    return int(conn.execute(text(f"SELECT COUNT(*) FROM `{table}`")).scalar_one())


def count_rows(engine: Engine, table: str) -> int:
    """另开一条连接数行数：断言用的读数与脚本自己的连接分开，不共用它的事务。"""
    with engine.connect() as conn:
        return table_rows(conn, table)


def saved_rows(engine: Engine, table: str) -> Dict[str, str]:
    with engine.connect() as conn:
        return {
            str(key): str(value)
            for key, value in conn.execute(
                text(f"SELECT {KEY_COLUMN}, {VALUE_COLUMN} FROM `{table}`")
            )
        }


def autocommit_execute(engine: Engine, sql: str) -> None:
    """DDL / 造数单独走自动提交的连接：与脚本自己开的事务互不干扰。"""
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text(sql))


@contextmanager
def rotation_database(label: str, rows: Optional[Iterable[Tuple[str, str, int]]] = None):
    """一套临时 MySQL 库：``admin_config`` 按生产建表语句建好，再插初始行，用完删库。"""
    with temporary_mysql_database(label, install_schema=False) as engine:
        admin_store.ensure_schema(engine)
        build_db(engine, rows if rows is not None else default_rows())
        yield RotationDb(url_of(engine), engine)


def default_rows() -> List[Tuple[str, str, int]]:
    rows: List[Tuple[str, str, int]] = [
        ("sysconfig." + key, cipher_of(plain, OLD_KEY), 1) for key, plain in PLAINS.items()
    ]
    rows.append(("sysconfig.MAIL_HOST", "smtp.example.com", 0))
    rows.append(("sysconfig.MAIL_FROM", "", 1))
    return rows


def script_env(
    old_key: str = OLD_KEY,
    new_key: Optional[str] = NEW_KEY,
    database_url: Optional[str] = None,
) -> Dict[str, str]:
    """子进程环境：两把密钥显式给全，``DATABASE_URL`` 先摘掉再由调用方决定写不写。"""
    env = dict(os.environ)
    env["TA_APP_SECRET_KEY"] = old_key
    env.pop("NEW_SECRET_KEY", None)
    if new_key is not None:
        env["NEW_SECRET_KEY"] = new_key
    env.pop("DATABASE_URL", None)
    if database_url is not None:
        env["DATABASE_URL"] = database_url
    return env


def run_script(
    url: str,
    *args: str,
    old_key: str = OLD_KEY,
    new_key: Optional[str] = NEW_KEY,
) -> subprocess.CompletedProcess:
    """按 ``--db`` 跑一遍脚本：库地址走命令行，``DATABASE_URL`` 也一起指向同一台库。"""
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--db", url, *args],
        cwd=str(PROJECT),
        env=script_env(old_key, new_key, url),
        capture_output=True,
        text=True,
    )


def run_script_env(
    database_url: str,
    *args: str,
    old_key: str = OLD_KEY,
    new_key: Optional[str] = NEW_KEY,
) -> subprocess.CompletedProcess:
    """不给 ``--db``：库地址只从 ``DATABASE_URL`` 来，验的是生产那条取值路。"""
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=str(PROJECT),
        env=script_env(old_key, new_key, database_url),
        capture_output=True,
        text=True,
    )


@pytest.fixture
def rotation_db():
    with rotation_database("rotate") as db:
        yield db


def test_rotation_reencrypts_every_secret(rotation_db):
    before = secret_rows(rotation_db.engine)
    result = run_script(rotation_db.url)
    assert result.returncode == 0, result.stdout
    assert result.stdout.strip().splitlines()[-1] == f"ROTATE:OK:{len(PLAINS)}"

    after = secret_rows(rotation_db.engine)
    for key, plain in PLAINS.items():
        name = "sysconfig." + key
        assert after[name] != before[name]
        assert plain_of(after[name], NEW_KEY) == plain
    assert after["sysconfig.MAIL_HOST"] == "smtp.example.com"
    assert after["sysconfig.MAIL_FROM"] == ""


def test_rotation_backs_up_before_writing(rotation_db):
    before = secret_rows(rotation_db.engine)
    result = run_script(rotation_db.url)
    assert result.returncode == 0, result.stdout
    backups = backup_tables(rotation_db.engine)
    assert len(backups) == 1
    assert saved_rows(rotation_db.engine, backups[0]) == before


def test_repeated_rotation_keeps_only_the_newest_backup(rotation_db):
    first = run_script(rotation_db.url, old_key=OLD_KEY, new_key=NEW_KEY)
    assert first.returncode == 0, first.stdout
    before_second = secret_rows(rotation_db.engine)

    second = run_script(rotation_db.url, old_key=NEW_KEY, new_key=NEXT_KEY)
    assert second.returncode == 0, second.stdout

    backups = backup_tables(rotation_db.engine)
    assert len(backups) == 1
    kept = saved_rows(rotation_db.engine, backups[0])
    assert kept == before_second
    for key, plain in PLAINS.items():
        assert plain_of(kept["sysconfig." + key], NEW_KEY) == plain


def test_stale_backup_is_dropped_only_after_the_new_one_is_written(rotation_db, monkeypatch):
    stale = "admin_config_bak_20200101000000"
    autocommit_execute(rotation_db.engine, f"CREATE TABLE `{stale}` AS SELECT * FROM {TABLE}")

    module = load_script()
    events: List[Tuple[str, Dict[str, int]]] = []

    real_backup = module._backup
    real_write = module._write_rows
    real_verify = module._verify
    real_drop = module._drop_old_backups

    def _backup(store):
        name = real_backup(store)
        events.append(("backup", {"rows": count_rows(rotation_db.engine, name)}))
        return name

    def _write_rows(store, ciphertexts):
        real_write(store, ciphertexts)
        events.append(("write", {"rows": count_rows(rotation_db.engine, TABLE)}))

    def _verify(store, plaintexts, key, decrypt):
        mismatched = real_verify(store, plaintexts, key, decrypt)
        events.append(("verify", {"rows": len(mismatched)}))
        return mismatched

    def _drop_old_backups(store, keep):
        newest = backup_tables(rotation_db.engine)
        events.append(("prune", {"rows": count_rows(rotation_db.engine, newest[0]), "present": len(newest)}))
        return real_drop(store, keep)

    monkeypatch.setattr(module, "_backup", _backup)
    monkeypatch.setattr(module, "_write_rows", _write_rows)
    monkeypatch.setattr(module, "_verify", _verify)
    monkeypatch.setattr(module, "_drop_old_backups", _drop_old_backups)
    monkeypatch.setenv("TA_APP_SECRET_KEY", OLD_KEY)
    monkeypatch.setenv("NEW_SECRET_KEY", NEW_KEY)

    assert module.main(["--db", rotation_db.url]) == 0
    assert [name for name, _ in events] == ["backup", "write", "verify", "prune"]
    assert events[0][1]["rows"] == count_rows(rotation_db.engine, TABLE)
    assert events[3][1]["present"] == 2
    assert events[3][1]["rows"] == count_rows(rotation_db.engine, TABLE)
    assert stale not in backup_tables(rotation_db.engine)
    assert len(backup_tables(rotation_db.engine)) == 1


def test_incomplete_new_backup_keeps_the_older_ones():
    with rotation_database("guard", [("sysconfig.MAIL_HOST", "smtp.example.com", 0)]) as db:
        module = load_script()
        autocommit_execute(db.engine, f"CREATE TABLE `admin_config_bak_20200101000000` AS SELECT * FROM {TABLE}")
        autocommit_execute(
            db.engine, f"CREATE TABLE `admin_config_bak_20200102000000` AS SELECT {KEY_COLUMN} FROM {TABLE} LIMIT 0"
        )
        store, error = module._connect(db.url)
        assert error == ""
        try:
            with pytest.raises(RuntimeError):
                module._drop_old_backups(store, 1)
            assert module._backup_names(store) == [
                "admin_config_bak_20200102000000",
                "admin_config_bak_20200101000000",
            ]
        finally:
            store.close()


def test_rotation_never_prints_plaintext(rotation_db):
    result = run_script(rotation_db.url)
    assert result.returncode == 0, result.stdout
    for plain in PLAINS.values():
        assert plain not in result.stdout
        assert plain not in result.stderr
    assert "cipher_len=" in result.stdout


def test_broken_cipher_rolls_back_everything():
    rows = [
        ("sysconfig.MAIL_PASS", cipher_of(PLAINS["MAIL_PASS"], OLD_KEY), 1),
        ("sysconfig.SMS_ACCESS_KEY_SECRET", "definitely-not-a-token", 1),
    ]
    with rotation_database("broken", rows) as db:
        before = rows_snapshot(db.engine)
        result = run_script(db.url)
        assert result.returncode == 2
        assert "ROTATE:FAIL:" in result.stdout
        assert "SMS_ACCESS_KEY_SECRET" in result.stdout
        assert rows_snapshot(db.engine) == before
        assert backup_tables(db.engine) == []


def test_dry_run_changes_nothing():
    with rotation_database("dry") as db:
        before = rows_snapshot(db.engine)
        result = run_script(db.url, "--dry-run")
        assert result.returncode == 0, result.stdout
        assert f"ROTATE:DRYRUN:{len(PLAINS)}" in result.stdout
        # 整表五列逐行比对：dry-run 之后库里一个字都没变，不是只看退出码。
        assert rows_snapshot(db.engine) == before
        assert backup_tables(db.engine) == []
        for plain in PLAINS.values():
            assert plain not in result.stdout


def test_missing_new_key_is_refused():
    with rotation_database("nokey", [("sysconfig.MAIL_PASS", cipher_of(PLAINS["MAIL_PASS"], OLD_KEY), 1)]) as db:
        before = rows_snapshot(db.engine)
        result = run_script(db.url, new_key=None)
        assert result.returncode == 1
        assert "ROTATE:FAIL:" in result.stdout
        assert "NEW_SECRET_KEY" in result.stdout
        assert rows_snapshot(db.engine) == before


def test_missing_table_is_refused():
    # 只建库不建表：脚本要自己发现库里没有 admin_config，而不是被方言闸门挡在前面。
    with temporary_mysql_database("rotate-empty", install_schema=False) as engine:
        result = run_script(url_of(engine))
    assert result.returncode == 1
    assert "ROTATE:FAIL:" in result.stdout
    assert f"库里没有 {TABLE}" in result.stdout


def build_hash_db(engine):
    """一条口令散列 + 一条真密文：只有后者应当被轮换。"""
    scrypt_value = password_tool.hash_password("Ops-Pass-2026!")
    rows = [
        ("sysconfig.ops_password_hash", scrypt_value, 1),
        ("sysconfig.ops_totp_secret", cipher_of(PLAINS["MAIL_PASS"], OLD_KEY), 1),
    ]
    build_db(engine, rows)
    return scrypt_value


def test_scrypt_hash_is_skipped_not_failed():
    with temporary_mysql_database("rotate-hash", install_schema=False) as engine:
        admin_store.ensure_schema(engine)
        scrypt_value = build_hash_db(engine)
        result = run_script(url_of(engine))
        assert result.returncode == 0, result.stdout
        assert result.stdout.strip().splitlines()[-1] == "ROTATE:OK:1"

        after = secret_rows(engine)
        assert after["sysconfig.ops_password_hash"] == scrypt_value
        assert plain_of(after["sysconfig.ops_totp_secret"], NEW_KEY) == PLAINS["MAIL_PASS"]


def test_unknown_secret_format_still_fails_closed():
    rows = [
        ("sysconfig.ops_totp_secret", cipher_of(PLAINS["MAIL_PASS"], OLD_KEY), 1),
        ("sysconfig.ops_password_hash", "乱码abc123", 1),
    ]
    with rotation_database("unknown", rows) as db:
        before = rows_snapshot(db.engine)
        result = run_script(db.url)
        assert result.returncode == 2
        assert "ROTATE:FAIL:" in result.stdout
        assert "password_hash" in result.stdout
        assert "ROTATE:OK" not in result.stdout
        assert rows_snapshot(db.engine) == before
        assert backup_tables(db.engine) == []


def test_skipped_items_are_reported():
    with temporary_mysql_database("rotate-report", install_schema=False) as engine:
        admin_store.ensure_schema(engine)
        scrypt_value = build_hash_db(engine)
        result = run_script(url_of(engine), "--dry-run")
        assert result.returncode == 0, result.stdout
        line = next(item for item in result.stdout.splitlines() if "sysconfig.ops_password_hash" in item)
        assert "skip" in line
        assert "reason=scrypt-hash" in line
        assert "ROTATE:SKIP:1" in result.stdout
        assert "ROTATE:DRYRUN:1" in result.stdout
        assert scrypt_value not in result.stdout


def test_mysql_dsn_is_not_treated_as_a_file_path():
    """MySQL 连接串必须交给 SQLAlchemy，而不是当成路径去查文件。"""
    module = load_script()
    handle, error = module._connect("mysql+pymysql://ta_app:x@127.0.0.1:1/trading_ai?charset=utf8mb4")
    assert handle is None
    assert "库文件不存在" not in error
    assert error.startswith("连接数据库失败")


def test_codec_failure_still_closes_the_connection(monkeypatch):
    """加解密那一步的导入会拉起 api.database，失败时已经建好的连接必须照关。"""
    module = load_script()
    closed: List[int] = []

    class _FakeConn:
        def close(self) -> None:
            closed.append(1)

    monkeypatch.setattr(module, "_db_url", lambda explicit: "mysql+pymysql://ta_app:x@127.0.0.1:3306/trading_ai")
    monkeypatch.setattr(module, "_connect", lambda url: (_FakeConn(), ""))
    monkeypatch.setenv(module.NEW_SECRET_ENV, NEXT_KEY)

    def boom():
        raise ImportError("No module named 'api.services.auth_service'")

    monkeypatch.setattr(module, "_codec", boom)
    with pytest.raises(ImportError):
        module.main([])
    assert closed == [1], "加解密导入失败时连接没关"


def test_failed_probe_disposes_the_engine(monkeypatch):
    """MySQL 探测失败时，已经建出来的 engine 及其连接池必须 dispose，不能留在内存里。"""
    module = load_script()
    disposed: List[int] = []

    class _FakeEngine:
        def connect(self):
            raise RuntimeError("refused")

        def dispose(self) -> None:
            disposed.append(1)

    monkeypatch.setattr(module, "create_engine", lambda url, **_kwargs: _FakeEngine())
    handle, error = module._connect("mysql+pymysql://ta_app:x@127.0.0.1:1/trading_ai")
    assert handle is None
    assert error.startswith("连接数据库失败")
    assert disposed == [1], "探测失败时 engine 没 dispose"


def test_successful_probe_hands_the_engine_to_the_store(monkeypatch):
    """探测成功时 engine 交给 ``_Store``，不在 ``_connect`` 里提前 dispose。"""
    module = load_script()
    disposed: List[int] = []
    handed: List[object] = []

    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *_exc) -> bool:
            return False

    class _FakeEngine:
        def connect(self):
            return _Ctx()

        def dispose(self) -> None:
            disposed.append(1)

    engine = _FakeEngine()
    monkeypatch.setattr(module, "create_engine", lambda url, **_kwargs: engine)
    monkeypatch.setattr(module, "_Store", lambda item: handed.append(item) or "store")
    handle, error = module._connect("mysql+pymysql://ta_app:x@127.0.0.1:1/trading_ai")
    assert error == ""
    assert handle == "store"
    assert handed == [engine]
    assert disposed == []


def test_unsupported_dialect_is_refused():
    module = load_script()
    handle, error = module._connect("postgresql://u:p@127.0.0.1:5432/trading_ai")
    assert handle is None
    assert "不支持的库方言" in error


def test_db_url_defers_to_the_app_single_source(monkeypatch):
    """没给 --db 时不许自带 fallback 链：取的就是应用连库那一个值。"""
    module = load_script()
    assert not hasattr(module, "DEFAULT_DB_URL")

    dsn = "mysql+pymysql://ta_app:pw@db-host:3306/trading_ai?charset=utf8mb4"
    monkeypatch.setenv("DATABASE_URL", dsn)
    assert module._db_url(None) == dsn
    assert module._dialect(module._db_url(None)) == "mysql"
    from api.db_url import database_url

    assert module._db_url(None) == database_url()


def test_default_url_is_not_a_local_file_fallback(monkeypatch):
    """DATABASE_URL 未设置时应用按 MYSQL_* 拼 MySQL 串，脚本必须跟着走，不许落到库文件。"""
    module = load_script()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    for name, value in {
        "MYSQL_HOST": "127.0.0.1",
        "MYSQL_PORT": "3306",
        "MYSQL_USER": "ta_app",
        "MYSQL_PASSWORD": "p@ss:word",
        "MYSQL_DATABASE": "trading_ai",
    }.items():
        monkeypatch.setenv(name, value)
    built = module._db_url(None)
    assert built.startswith("mysql+pymysql://")
    from api.db_url import database_url

    assert built == database_url()
    assert "%40" in built and "%3A" in built


def test_restore_refuses_a_backup_with_a_different_column_set():
    """备份表列集与主表不一致时拒绝回拷，并报出两侧差集，主表一个字节都不动。"""
    with rotation_database("mismatch") as db:
        before = rows_snapshot(db.engine)
        narrow = "admin_config_bak_20200101000000"
        autocommit_execute(
            db.engine, f"CREATE TABLE `{narrow}` AS SELECT {KEY_COLUMN}, {VALUE_COLUMN} FROM {TABLE}"
        )
        module = load_script()
        store, error = module._connect(db.url)
        assert error == ""
        try:
            with pytest.raises(module.BackupColumnsDiffer) as caught:
                module._restore(store, narrow)
            reason = str(caught.value)
            assert "is_secret" in reason
            assert "updated_at" in reason
            assert "updated_by" in reason
        finally:
            store.close()
        assert rows_snapshot(db.engine) == before


def test_restore_copies_back_when_both_sides_match():
    """列集一致时照旧整表回拷：先清空再按列名写入，行数与内容都回到备份当时。"""
    with rotation_database("same") as db:
        before = rows_snapshot(db.engine)
        module = load_script()
        store, error = module._connect(db.url)
        assert error == ""
        try:
            backup = module._backup(store)
            autocommit_execute(db.engine, f"DELETE FROM {TABLE}")
            module._restore(store, backup)
        finally:
            store.close()
        assert rows_snapshot(db.engine) == before


def test_column_mismatch_on_restore_fails_the_rotation(monkeypatch, capsys):
    """回读不一致要走回拷、而备份列集又对不上时：整批判红，主表既没被清空也没被乱拷。"""
    with rotation_database("narrow") as db:
        expected = count_rows(db.engine, TABLE)
        module = load_script()
        real_backup = module._backup

        def narrow_backup(store):
            name = real_backup(store)
            store.run(f"CREATE TABLE `admin_config_narrow` AS SELECT {KEY_COLUMN}, {VALUE_COLUMN} FROM {TABLE}")
            store.run(f"DROP TABLE `{name}`")
            store.run(f"ALTER TABLE `admin_config_narrow` RENAME TO `{name}`")
            return name

        monkeypatch.setattr(module, "_backup", narrow_backup)
        monkeypatch.setattr(module, "_verify", lambda *args, **kwargs: ["sysconfig.MAIL_PASS"])
        monkeypatch.setenv("TA_APP_SECRET_KEY", OLD_KEY)
        monkeypatch.setenv("NEW_SECRET_KEY", NEW_KEY)

        assert module.main(["--db", db.url]) == 2
        printed = capsys.readouterr().out
        assert "ROTATE:FAIL:" in printed
        assert "列集不一致" in printed
        assert count_rows(db.engine, TABLE) == expected


def test_rotation_sql_carries_no_legacy_only_syntax():
    """轮换跑在同一套语句上，MySQL 侧不能出现位置占位符、PRAGMA 或旧方言写入。"""
    module = load_script()
    statements = [
        module.cipher_select(),
        f"UPDATE {module.TABLE} SET value = :value WHERE `key` = :key",
        f"CREATE TABLE {module.BACKUP_PREFIX}x AS SELECT * FROM {module.TABLE}",
    ]
    for sql in statements:
        assert "?" not in sql
        assert "PRAGMA" not in sql
        assert "INSERT OR " not in sql


def test_bare_path_is_refused_while_a_mysql_dsn_is_taken_verbatim(tmp_path, monkeypatch):
    """本地库文件那条路 C-1 已删：裸路径不再被改写成地址，交给方言闸门拒掉。"""
    module = load_script()
    monkeypatch.chdir(tmp_path)
    bare = "./data/app.db"
    assert module._db_url(bare) == bare
    handle, error = module._connect(bare)
    assert handle is None
    assert "不支持的库方言" in error

    dsn = "mysql+pymysql://ta_app:pw@db-host:3306/trading_ai?charset=utf8mb4"
    assert module._db_url(dsn) == dsn
    assert module._dialect(dsn) == "mysql"


def test_non_mysql_urls_are_refused_before_any_engine_is_built(monkeypatch):
    """方言闸门在 ``create_engine`` 之前就该判掉：非 MySQL 地址一条连接池都不许建。"""
    module = load_script()
    built: List[str] = []
    monkeypatch.setattr(module, "create_engine", lambda url, **_kwargs: built.append(url))
    for url in (
        "postgresql://u:p@127.0.0.1:5432/trading_ai",
        "duckdb:///tmp/rotate.duckdb",
        "./data/app.db",
    ):
        handle, error = module._connect(url)
        assert handle is None, url
        assert "不支持的库方言" in error, (url, error)
    assert built == []


def test_local_file_helpers_are_gone_from_the_script():
    """C-1 删掉了「本地库文件」那条路：脚本里不该再有按文件路径解析地址的辅助函数。"""
    module = load_script()
    assert not hasattr(module, "_normalized")
    assert not hasattr(module, "_db_path")


def test_explicit_mysql_dsn_connects_to_the_given_database(tmp_path, monkeypatch):
    """``--db`` 给的 MySQL 串原样使用，站在哪个目录都一样，连上的就是那台库。"""
    with rotation_database("dsn") as db:
        module = load_script()
        monkeypatch.chdir(tmp_path)
        # 比去口令形态：失败信息里也不会把库口令带出来，判的仍是「地址没被改写」。
        assert mask_url(module._db_url(db.url)) == mask_url(db.url)
        handle, error = module._connect(db.url)
        assert error == ""
        try:
            assert module._table_exists(handle, TABLE) is True
        finally:
            handle.close()


def test_query_and_fragment_on_a_dsn_are_kept_verbatim():
    """连接串上的 ``?query`` / ``#fragment`` 原样传给 SQLAlchemy，脚本一个字符都不改。"""
    module = load_script()
    url = "mysql+pymysql://ta_app:pw@db-host:3306/trading_ai?charset=utf8mb4#main"
    assert module._db_url(url) == url
    assert module._dialect(url) == "mysql"
    assert module._db_url("  " + url + "  ") == url


def test_dialect_name_comes_from_the_url_scheme():
    """方言取连接串的 scheme 段：大小写无关，驱动后缀（``+pymysql``）不算方言。"""
    module = load_script()
    assert module._dialect("MySQL+PyMySQL://u:p@db:3306/trading_ai") == "mysql"
    assert module._dialect("mariadb+pymysql://u:p@db:3306/trading_ai") == "mariadb"
    assert module._dialect("postgresql+psycopg://u:p@db:5432/trading_ai") == "postgresql"
    assert module._dialect(module._db_url("  mariadb+pymysql://u:p@db:3306/trading_ai  ")) == "mariadb"


def test_database_url_that_is_not_mysql_is_refused():
    """``DATABASE_URL`` 不是 MySQL 时脚本按用法问题退出，不试着连、也不退回本地库文件。"""
    result = run_script_env("postgresql://ta_app:pw@127.0.0.1:5432/trading_ai")
    assert result.returncode == 1
    assert "ROTATE:FAIL:" in result.stdout
    assert "不支持的库方言" in result.stdout
    assert "postgresql" in result.stdout


def test_unsupported_dialects_name_the_dialect_in_the_error():
    """拒掉的时候要点名是哪个方言，别只报一句「不支持」。"""
    module = load_script()
    for url, dialect in (
        ("duckdb:///tmp/rotate.duckdb", "duckdb"),
        ("oracle+cx_oracle://u:p@db:1521/xe", "oracle"),
        ("mssql+pyodbc://u:p@db:1433/trading_ai", "mssql"),
    ):
        handle, error = module._connect(url)
        assert handle is None, url
        assert dialect in error, (url, error)


def test_connection_errors_do_not_leak_the_password():
    """连不上只报异常类型，连接串里的口令不许出现在给运维看的那行里。"""
    module = load_script()
    password = "dummy-Sup3r-Secret-Passw0rd"
    handle, error = module._connect(f"mysql+pymysql://ta_app:{password}@127.0.0.1:1/trading_ai")
    assert handle is None
    assert error.startswith("连接数据库失败")
    assert password not in error


def test_database_url_from_env_drives_the_rotation():
    """不给 ``--db`` 时走 ``DATABASE_URL``：生产那条取值路真的能连上库并完成轮换。"""
    with rotation_database("envpath") as db:
        result = run_script_env(db.url)
        assert result.returncode == 0, result.stdout
        assert result.stdout.strip().splitlines()[-1] == f"ROTATE:OK:{len(PLAINS)}"
        after = secret_rows(db.engine)
        for key, plain in PLAINS.items():
            assert plain_of(after["sysconfig." + key], NEW_KEY) == plain


def test_the_url_step_does_not_pull_in_the_app_database_module(tmp_path):
    """取地址这一步不导入 ``api.database``；加解密那一步才经由 auth_service 带进来。"""
    code = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('m', %r)\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "print('AFTER_IMPORT=' + str('api.database' in sys.modules))\n"
        "m._db_url(None)\n"
        "print('AFTER_URL=' + str('api.database' in sys.modules))\n"
        "m._codec()\n"
        "print('AFTER_CODEC=' + str('api.database' in sys.modules))\n"
    ) % str(SCRIPT)
    env = {key: value for key, value in os.environ.items() if key != "DATABASE_URL"}
    env.update({"MYSQL_HOST": "127.0.0.1", "MYSQL_PORT": "1", "MYSQL_PASSWORD": "x"})
    result = subprocess.run([sys.executable, "-c", code], cwd=str(tmp_path), env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    lines = dict(line.split("=", 1) for line in result.stdout.strip().splitlines() if "=" in line)
    assert lines["AFTER_IMPORT"] == "False"
    assert lines["AFTER_URL"] == "False"
    assert lines["AFTER_CODEC"] == "True"
