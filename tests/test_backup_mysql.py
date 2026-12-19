"""Q-08：备份脚本的保留份数、失败退出与口令来源。"""

from __future__ import annotations

import os
from pathlib import Path

from scripts import backup_mysql


def _env(**overrides):
    env = {
        "MYSQL_HOST": "127.0.0.1",
        "MYSQL_PORT": "3306",
        "MYSQL_USER": "tester",
        "MYSQL_PASSWORD": "not-in-repo",
        "MYSQL_DATABASE": "trading_ai",
        "PATH": os.environ.get("PATH", ""),
    }
    env.update(overrides)
    return env


def _stub(tmp_path, body: str) -> Path:
    path = tmp_path / "fake-mysqldump"
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _old_backup(directory: Path, name: str, mtime: int) -> Path:
    path = directory / name
    path.write_text("old backup\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


def test_prune_keeps_latest_n_and_ignores_other_files(tmp_path):
    directory = tmp_path / "backups"
    directory.mkdir()
    for index in range(8):
        _old_backup(directory, f"mysql-backup-db-2026010{index + 1}-000000.sql", 1000 + index)
    other = directory / "manual.sql"
    other.write_text("keep me\n", encoding="utf-8")

    removed = backup_mysql.prune_backups(directory, keep=7)

    remaining = sorted(path.name for path in directory.glob("mysql-backup-*.sql"))
    assert len(remaining) == 7
    assert "mysql-backup-db-20260101-000000.sql" in [path.name for path in removed]
    assert "mysql-backup-db-20260108-000000.sql" in remaining
    assert other.exists()


def test_main_success_writes_non_empty_file_and_prunes(tmp_path, capsys):
    directory = tmp_path / "backups"
    directory.mkdir()
    for index in range(3):
        _old_backup(directory, f"mysql-backup-old-{index}.sql", 1000 + index)
    stub = _stub(tmp_path, "echo 'CREATE TABLE t (id int);'\n")

    code = backup_mysql.main(
        ["--output-dir", str(directory), "--keep", "2", "--mysqldump", str(stub)],
        env=_env(),
    )

    output = capsys.readouterr().out
    files = sorted(directory.glob("mysql-backup-*.sql"), key=lambda path: path.stat().st_mtime)
    assert code == 0
    assert "备份完成" in output
    assert "字节" in output
    assert len(files) == 2
    assert files[-1].stat().st_size > 0


def test_empty_dump_fails_and_leaves_no_file(tmp_path, capsys):
    directory = tmp_path / "backups"
    stub = _stub(tmp_path, "exit 0\n")

    code = backup_mysql.main(
        ["--output-dir", str(directory), "--mysqldump", str(stub)],
        env=_env(),
    )

    assert code == 1
    assert "备份文件为空" in capsys.readouterr().err
    assert list(directory.glob("mysql-backup-*.sql")) == []


def test_missing_mysqldump_fails_with_reason(tmp_path, capsys):
    code = backup_mysql.main(
        ["--output-dir", str(tmp_path / "backups"), "--mysqldump", str(tmp_path / "missing")],
        env=_env(),
    )

    assert code == 1
    assert "找不到 mysqldump" in capsys.readouterr().err


def test_unwritable_output_dir_fails_with_reason(tmp_path, capsys):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory\n", encoding="utf-8")

    code = backup_mysql.main(
        ["--output-dir", str(blocker / "sub")],
        env=_env(),
    )

    assert code == 1
    assert "无法创建输出目录" in capsys.readouterr().err


def test_keep_must_be_positive(tmp_path, capsys):
    code = backup_mysql.main(["--output-dir", str(tmp_path), "--keep", "0"], env=_env())

    assert code == 1
    assert "必须 >= 1" in capsys.readouterr().err


def test_settings_read_password_from_database_url_without_hardcoding():
    settings = backup_mysql.resolve_settings(
        _env(DATABASE_URL="mysql+pymysql://ta_app:p%40ss@127.0.0.1:3307/trading_ai?charset=utf8mb4")
    )

    assert settings.user == "ta_app"
    assert settings.password == "p@ss"
    assert settings.database == "trading_ai"
    assert settings.port == 3307
