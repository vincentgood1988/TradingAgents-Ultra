#!/usr/bin/env python3
"""MySQL 全库备份（Q-08）：mysqldump + 时间戳文件 + 保留最近 N 份。

用法：
    .venv/bin/python scripts/backup_mysql.py --output-dir /var/backups/tradingagents --keep 7

口令来源：只从环境变量读取（``DATABASE_URL`` 优先，否则 ``MYSQL_HOST`` /
``MYSQL_PORT`` / ``MYSQL_USER`` / ``MYSQL_PASSWORD`` / ``MYSQL_DATABASE``）；
脚本与仓库里没有明文口令。mysqldump 通过 ``MYSQL_PWD`` 环境变量拿口令，不放在命令行。

cron 示例（每天 03:15，保留 7 份；环境文件权限应为 600）：

    15 3 * * * cd /srv/tradingagents && set -a && . /etc/tradingagents/backup.env && set +a && .venv/bin/python scripts/backup_mysql.py --output-dir /var/backups/tradingagents --keep 7 >> /var/log/tradingagents-backup.log 2>&1

``/etc/tradingagents/backup.env`` 的键（值是部署侧注入，不进仓库）：

    MYSQL_HOST=127.0.0.1
    MYSQL_PORT=3306
    MYSQL_USER=ta_app
    MYSQL_PASSWORD=<从 secret store 注入>
    MYSQL_DATABASE=trading_ai

任何一步失败（建目录、调用 mysqldump、文件为空、清理旧备份）都以非 0 退出并打印原因。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Mapping, Optional, Sequence
from urllib.parse import unquote, urlsplit

#: 本脚本生成的文件前缀；保留策略只动这一前缀，不误删目录里的其他文件。
PREFIX = "mysql-backup-"

DEFAULT_KEEP = 7


class BackupError(RuntimeError):
    """可直接打印给运维的失败原因。"""


@dataclass(frozen=True)
class DbSettings:
    host: str
    port: int
    user: str
    password: str
    database: str


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} TiB"


def _safe_name(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in value) or "db"


def _settings_from_url(url: str) -> DbSettings:
    parts = urlsplit(url)
    if not parts.scheme.lower().startswith("mysql"):
        raise BackupError(
            f"DATABASE_URL 不是 MySQL 连接串（{parts.scheme or '空'}），mysqldump 只能备份 MySQL"
        )
    try:
        port = parts.port or 3306
    except ValueError as exc:
        raise BackupError(f"DATABASE_URL 里的端口不合法：{exc}") from exc
    return DbSettings(
        host=parts.hostname or "127.0.0.1",
        port=int(port),
        user=unquote(parts.username or ""),
        password=unquote(parts.password or ""),
        database=unquote((parts.path or "").lstrip("/")),
    )


def resolve_settings(env: Mapping[str, str], database_override: str = "") -> DbSettings:
    """按应用同一套变量取库地址；``DATABASE_URL`` 优先，缺库名时再回落到 MYSQL_*。"""
    url = str(env.get("DATABASE_URL") or "").strip()
    if url:
        settings = _settings_from_url(url)
        database = settings.database or str(env.get("MYSQL_DATABASE") or "").strip()
        user = settings.user or str(env.get("MYSQL_USER") or "").strip()
        host = settings.host
        port = settings.port
        password = settings.password
    else:
        host = str(env.get("MYSQL_HOST") or "127.0.0.1").strip()
        user = str(env.get("MYSQL_USER") or "").strip()
        password = str(env.get("MYSQL_PASSWORD") or "")
        database = str(env.get("MYSQL_DATABASE") or "").strip()
        try:
            port = int(str(env.get("MYSQL_PORT") or "3306").strip())
        except ValueError as exc:
            raise BackupError(f"MYSQL_PORT 不是整数：{exc}") from exc

    if database_override:
        database = database_override
    if not database:
        raise BackupError("没有库名：请设置 MYSQL_DATABASE 或 DATABASE_URL，或用 --database 指定")
    if not user:
        raise BackupError("没有数据库账号：请设置 MYSQL_USER 或 DATABASE_URL")
    return DbSettings(host=host, port=int(port), user=user, password=password, database=database)


def _target_path(directory: Path, database: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = f"{PREFIX}{_safe_name(database)}-{stamp}"
    candidate = directory / f"{base}.sql"
    index = 1
    while candidate.exists():
        candidate = directory / f"{base}-{index}.sql"
        index += 1
    return candidate


def prune_backups(directory: Path, keep: int, prefix: str = PREFIX) -> list[Path]:
    """只保留最近 ``keep`` 份；返回删掉的文件列表。删除失败抛 OSError。"""
    if keep < 1:
        raise BackupError(f"保留份数必须 >= 1，收到 {keep}")
    files = sorted(
        (path for path in directory.glob(f"{prefix}*.sql") if path.is_file()),
        key=lambda path: (path.stat().st_mtime, path.name),
        reverse=True,
    )
    removed: list[Path] = []
    for path in files[keep:]:
        path.unlink()
        removed.append(path)
    return removed


def _dump(settings: DbSettings, target: Path, mysqldump: str, env: Mapping[str, str]) -> None:
    command = [
        mysqldump,
        "--single-transaction",
        "--quick",
        "--routines",
        "--triggers",
        "--no-tablespaces",
        "--default-character-set=utf8mb4",
        "-h",
        settings.host,
        "-P",
        str(settings.port),
        "-u",
        settings.user,
        "--databases",
        settings.database,
    ]
    child_env = dict(env)
    if settings.password:
        child_env["MYSQL_PWD"] = settings.password
    try:
        with target.open("wb") as handle:
            completed = subprocess.run(
                command, stdout=handle, stderr=subprocess.PIPE, env=child_env, check=False
            )
    except FileNotFoundError as exc:
        raise BackupError(f"找不到 mysqldump 命令：{mysqldump}") from exc
    except OSError as exc:
        raise BackupError(f"无法执行 mysqldump：{type(exc).__name__}: {exc}") from exc
    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", "replace").strip()
        raise BackupError(
            f"mysqldump 退出码 {completed.returncode}：{stderr[:1000] or '无错误输出'}"
        )


def _keep_default(env: Mapping[str, str]) -> int:
    raw = str(env.get("TA_BACKUP_KEEP") or DEFAULT_KEEP).strip()
    try:
        return int(raw)
    except ValueError as exc:
        raise BackupError(f"TA_BACKUP_KEEP 不是整数：{raw}") from exc


def _parser(env: Mapping[str, str]) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="MySQL 全库备份（mysqldump）")
    parser.add_argument(
        "--output-dir",
        default=str(env.get("TA_BACKUP_DIR") or "./backups"),
        help="备份输出目录（默认环境变量 TA_BACKUP_DIR 或 ./backups）",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=None,
        help=f"保留最近几份（默认环境变量 TA_BACKUP_KEEP 或 {DEFAULT_KEEP}）",
    )
    parser.add_argument("--database", default="", help="覆盖要备份的库名")
    parser.add_argument(
        "--mysqldump",
        default=str(env.get("TA_MYSQLDUMP") or "mysqldump"),
        help="mysqldump 可执行文件路径（默认环境变量 TA_MYSQLDUMP 或 PATH 里的 mysqldump）",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None, env: Optional[Mapping[str, str]] = None) -> int:
    source = os.environ if env is None else env
    try:
        args = _parser(source).parse_args(list(argv) if argv is not None else None)
        keep = args.keep if args.keep is not None else _keep_default(source)
        if keep < 1:
            raise BackupError(f"--keep 必须 >= 1，收到 {keep}")

        settings = resolve_settings(source, database_override=args.database)
        directory = Path(args.output_dir).expanduser()
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise BackupError(f"无法创建输出目录 {directory}：{type(exc).__name__}: {exc}") from exc

        target = _target_path(directory, settings.database)
        try:
            _dump(settings, target, args.mysqldump, source)
            size = target.stat().st_size
            if size <= 0:
                raise BackupError("mysqldump 成功退出，但备份文件为空")
        except BaseException as exc:
            try:
                target.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                print(f"警告：未完成的备份文件清理失败：{cleanup_exc}", file=sys.stderr)
            if isinstance(exc, BackupError):
                raise
            raise BackupError(f"备份写入/校验失败：{type(exc).__name__}: {exc}") from exc

        print(f"备份完成：{target}（{size} 字节，{_human_size(size)}）")
        try:
            removed = prune_backups(directory, keep)
        except OSError as exc:
            raise BackupError(f"清理旧备份失败：{type(exc).__name__}: {exc}") from exc
        print(f"保留最近 {keep} 份，已删除 {len(removed)} 份旧备份")
        for path in removed:
            print(f"已删除：{path}")
        return 0
    except BackupError as exc:
        print(f"备份失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
