#!/usr/bin/env python3
"""密钥轮换：把运营端落库的密文项从旧密钥换成新密钥。

用途：``TA_APP_SECRET_KEY`` 换新时，用旧密钥把每条密文解开、再用新密钥重新加密写回。
新密钥只从环境变量 ``NEW_SECRET_KEY`` 读，不接受命令行明文；本脚本不改 ``.env``，
换密钥本身由人完成。

过程固定五步：列出待重加密的项（只报键名与密文长度）→ 备份整表 → 事务内逐条重写 →
任一条解密失败整批回滚 → 回读用新密钥解密并逐条比对明文 → 回读一致后只留最新一张备份。
回读不一致要从备份回拷时，先比对备份表与主表的列名集合：不一致（例如中途被迁移过）就
拒绝回拷并报出差集，不做部分拷贝，也不静默成功。

``is_secret = 1`` 的行里混着两种东西：``encrypt_secret`` 产出的密文，和口令散列。
散列不参与轮换：按前缀识别为已知散列的行输出 ``skip`` 行并给出原因，原样留在库里；
既不像密文也不像已知散列的行一律判红，不放行。预检只有这一份分类，dry-run 与实跑共用。

结果只有三种，落在标准输出最后一行：
    ``ROTATE:OK:<n>``     ``n`` 条全部换成新密钥，回读一致
    ``ROTATE:DRYRUN:<n>`` 只列清单，库内一个字节都没动
    ``ROTATE:FAIL:<原因>`` 一条都没改（失败回滚），原因写在同一行

退出码：0 成功 / 1 用法或环境问题 / 2 数据问题（解密或回读校验失败，已整批回滚）。

库地址不在这里拼：没给 ``--db`` 时取 ``api.db_url.database_url()``——与 ``api.database``
的 ``DATABASE_URL`` 同一个表达式（环境变量 ``DATABASE_URL``，否则按 ``MYSQL_*`` 拼），脚本
不再自带 fallback 链。取地址这一趟**不导入 ``api.database``**：那个模块在模块级就建引擎与
Session 工厂，脚本只想知道「连哪个库」，不该因此顺带建连接池，也不该把这个动作的失败报成
``api.database`` 的错。到算加解密时才 ``from api.services import auth_service``（复用应用
自己的加解密），那条链里 ``api.database`` 仍会被导入，但那时库地址已经定好、不再由它决定。

拿到地址后只认 MySQL 系连接串（``mysql``/``mariadb``）：线上只有 MySQL，脚本不留「本地库
文件」那条路径。五步过程、备份表命名、回读校验三种结果与三个退出码都在这一条路上。

用法::

    NEW_SECRET_KEY=<新密钥> python3 scripts/rotate_secret.py
    NEW_SECRET_KEY=<新密钥> python3 scripts/rotate_secret.py --dry-run
    NEW_SECRET_KEY=<新密钥> python3 scripts/rotate_secret.py \
        --db mysql+pymysql://ta_app:口令@127.0.0.1:3306/trading_ai?charset=utf8mb4
"""

from __future__ import annotations

import argparse
import os
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from sqlalchemy import create_engine, text

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SECRET_ENV = "TA_APP_SECRET_KEY"
NEW_SECRET_ENV = "NEW_SECRET_KEY"
TABLE = "admin_config"
BACKUP_PREFIX = "admin_config_bak_"

#: 备份只留最新一张：它只服务于本轮失败回滚与一次事后取证，多留的是同一份旧密文的全量副本。
KEEP_BACKUPS = 1

CIPHER_PREFIX = "gAAAAA"
HASH_PREFIXES: Tuple[Tuple[str, str], ...] = (
    ("scrypt$", "scrypt-hash"),
    ("bcrypt$", "bcrypt-hash"),
    ("pbkdf2_sha256$", "pbkdf2-hash"),
    ("pbkdf2_sha1$", "pbkdf2-hash"),
    ("pbkdf2$", "pbkdf2-hash"),
    ("argon2", "argon2-hash"),
    ("$argon2", "argon2-hash"),
    ("$2a$", "bcrypt-hash"),
    ("$2b$", "bcrypt-hash"),
    ("$2y$", "bcrypt-hash"),
    ("sha256$", "sha256-hash"),
    ("sha1$", "sha1-hash"),
    ("md5$", "md5-hash"),
)
KIND_CIPHER = "cipher"
KIND_HASH = "hash"
KIND_UNKNOWN = "unknown"

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_DATA = 2


def _fail(reason: str) -> None:
    print(f"ROTATE:FAIL:{reason}")


def _kind(value: str) -> Tuple[str, str]:
    """认一条 ``is_secret`` 值的形态，返回 (类别, 跳过原因)；原因只对已知散列非空。"""
    text = (value or "").strip()
    if text.startswith(CIPHER_PREFIX):
        return KIND_CIPHER, ""
    for prefix, reason in HASH_PREFIXES:
        if text.startswith(prefix):
            return KIND_HASH, reason
    return KIND_UNKNOWN, ""


def _project_on_path() -> None:
    """把项目根放上 ``sys.path``：脚本按文件路径加载，应用模块不一定在搜索路径里。"""
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))


def _app_db_url() -> str:
    """应用自己的建库口径：连接串的单一真源，取的是 ``api.db_url`` 里的纯函数。

    刻意不导入 ``api.database``：那个模块在模块级就建引擎与 Session 工厂，导入它等于
    先连一次库；DSN 不可达或驱动缺失时脚本会在做任何事之前先崩在 import 上。
    """
    _project_on_path()
    from api.db_url import database_url

    return database_url()


def _db_url(explicit: Optional[str]) -> str:
    """库地址：``--db`` 显式给了就用它，否则一律问 ``api.db_url``——与应用同一份建库口径，
    脚本不再自己猜。两种来源都必须是一条 MySQL 系连接串，别的方言由 :func:`_connect` 报错。"""
    if explicit and explicit.strip():
        return explicit.strip()
    return _app_db_url()


def _dialect(url: str) -> str:
    """连接串的方言名：``mysql`` / ``mariadb`` 是唯一在用的两种。"""
    return url.split(":", 1)[0].split("+", 1)[0].lower()


class BackupColumnsDiffer(RuntimeError):
    """备份表与主表列名集合不一致：按位置回拷会写错列，因此拒绝执行。"""


class _Transaction:
    """一段事务里的执行与取数：调用方只认这两个动作，提交与回滚由外层管。"""

    def __init__(self, connection: Any) -> None:
        self.connection = connection

    def run(self, sql: str, params: Optional[Dict[str, Any]] = None) -> int:
        return int(self.connection.execute(text(sql), params or {}).rowcount or 0)

    def fetch(self, sql: str, params: Optional[Dict[str, Any]] = None) -> List[Tuple]:
        return [tuple(row) for row in self.connection.execute(text(sql), params or {})]


class _Store:
    """轮换要用的库操作：每次操作开一条 SQLAlchemy 事务，DDL 与写入都按 InnoDB 的语义提交。"""

    dialect = "mysql"

    def __init__(self, engine: Any) -> None:
        self.engine = engine

    def run(self, sql: str, params: Optional[Dict[str, Any]] = None) -> int:
        with self.engine.begin() as conn:
            return int(conn.execute(text(sql), params or {}).rowcount or 0)

    def fetch(self, sql: str, params: Optional[Dict[str, Any]] = None) -> List[Tuple]:
        with self.engine.begin() as conn:
            return [tuple(row) for row in conn.execute(text(sql), params or {})]

    @contextmanager
    def transaction(self) -> Iterator[_Transaction]:
        with self.engine.begin() as conn:
            yield _Transaction(conn)

    def catalog_names(self, like: str) -> List[str]:
        """库里的表名，按名字倒序；``like`` 里的 ``%`` 由调用方给。"""
        rows = self.fetch(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name LIKE :like ORDER BY table_name DESC",
            {"like": like},
        )
        return [str(row[0]) for row in rows]

    def catalog_has(self, name: str) -> bool:
        rows = self.fetch(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name = :name",
            {"name": name},
        )
        return bool(rows)

    def column_names(self, table: str) -> List[str]:
        """某张表的列名，按定义顺序；表不存在答空表。"""
        rows = self.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = DATABASE() AND table_name = :name ORDER BY ordinal_position",
            {"name": table},
        )
        return [str(row[0]) for row in rows]

    def close(self) -> None:
        self.engine.dispose()

    def table_exists(self, name: str) -> bool:
        return self.catalog_has(name)

    def cipher_rows(self) -> List[Tuple[str, str]]:
        return [(str(key), str(value)) for key, value in self.fetch(cipher_select())]

    def backup(self) -> str:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f")
        name = f"{BACKUP_PREFIX}{stamp}"
        self.run(f"CREATE TABLE {name} AS SELECT * FROM {TABLE}")
        return name

    def backup_names(self) -> List[str]:
        return self.catalog_names(f"{BACKUP_PREFIX}%")

    def row_count(self, table: str) -> int:
        return int(self.fetch(f"SELECT COUNT(*) FROM {table}")[0][0])

    def drop_table(self, table: str) -> None:
        self.run(f"DROP TABLE {table}")

    def write_rows(self, ciphertexts: Dict[str, str]) -> None:
        with self.transaction() as tx:
            for key, cipher in ciphertexts.items():
                tx.run(f"UPDATE {TABLE} SET value = :value WHERE `key` = :key", {"value": cipher, "key": key})

    def restore(self, backup: str) -> None:
        """从备份整表回拷：先核对两侧列名集合，一致才拷，不一致报出差集并拒绝执行。"""
        live = [str(name) for name in self.column_names(TABLE)]
        saved = [str(name) for name in self.column_names(backup)]
        live_set, saved_set = set(live), set(saved)
        only_live = [name for name in live if name not in saved_set]
        only_saved = [name for name in saved if name not in live_set]
        if only_live or only_saved:
            raise BackupColumnsDiffer(
                f"备份 {backup} 与主表列集不一致，拒绝回拷："
                f"主表多出 {'、'.join(only_live) or '无'}；备份多出 {'、'.join(only_saved) or '无'}"
            )
        columns = ", ".join(f"`{name}`" for name in live)
        with self.transaction() as tx:
            tx.run(f"DELETE FROM {TABLE}")
            tx.run(f"INSERT INTO {TABLE} ({columns}) SELECT {columns} FROM {backup}")

    def drop_old_backups(self, keep: int = KEEP_BACKUPS) -> List[str]:
        """只留最新 *keep* 张；最新那张行数与主表不一致时一张都不删。"""
        names = self.backup_names()
        if len(names) <= keep:
            return []
        expected = self.row_count(TABLE)
        for name in names[:keep]:
            if self.row_count(name) != expected:
                raise RuntimeError(f"备份 {name} 行数与主表不一致，历史备份暂不删除")
        dropped = names[keep:]
        for name in dropped:
            self.drop_table(name)
        return dropped

    def verify(self, plaintexts: Dict[str, str], key: str, decrypt: object) -> List[str]:
        after = dict(self.cipher_rows())
        mismatched: List[str] = []
        for name, plain in plaintexts.items():
            if _under_key(key, decrypt, after.get(name)) != plain:
                mismatched.append(name)
        return mismatched


def cipher_select() -> str:
    return (
        f"SELECT `key`, value FROM {TABLE} "
        "WHERE is_secret = 1 AND value IS NOT NULL AND value <> '' ORDER BY `key`"
    )


def _connect(url: str) -> Tuple[Optional[Any], str]:
    """按地址的方言开连接：只认 MySQL 系连接串，连不上就报错，不猜。"""
    dialect = _dialect(url)
    if dialect not in ("mysql", "mariadb"):
        return None, f"不支持的库方言 {dialect}：只轮换 MySQL 库"
    engine = None
    try:
        engine = create_engine(url, pool_pre_ping=True)
        with engine.connect():
            pass
    except Exception as exc:  # noqa: BLE001 - 连不上库就是用法问题，回一条可读原因
        if engine is not None:
            # 探测失败也要把已经建出来的连接池收掉：交不出去的对象没人再 dispose。
            engine.dispose()
        return None, f"连接数据库失败：{type(exc).__name__}"
    return _Store(engine), ""


def _codec() -> Tuple[object, object]:
    """复用应用自己的加解密函数，不另写一套派生与编码。

    这条导入链会带进 ``api.database``（``auth_service`` 在模块级取模型类），但用途是加解密；
    库地址在那之前已经由 :func:`_app_db_url` 定好，与这里无关。
    """
    _project_on_path()
    from api.services import auth_service

    return auth_service.encrypt_secret, auth_service.decrypt_secret


def _under_key(key: str, func: object, value: Optional[str]) -> Optional[str]:
    """临时把进程密钥换成 *key* 调一次加解密，调用后恢复原值。"""
    previous = os.environ.get(SECRET_ENV)
    os.environ[SECRET_ENV] = key
    try:
        return func(value)  # type: ignore[operator]
    finally:
        if previous is None:
            os.environ.pop(SECRET_ENV, None)
        else:
            os.environ[SECRET_ENV] = previous


def _cipher_rows(conn: Any) -> List[Tuple[str, str]]:
    return conn.cipher_rows()


def _table_exists(conn: Any, name: str) -> bool:
    return conn.table_exists(name)


def _backup(conn: Any) -> str:
    return conn.backup()


def _backup_names(conn: Any) -> List[str]:
    """现有备份表按名字倒序：名字里的时间戳定长，字典序即时间序。"""
    return conn.backup_names()


def _row_count(conn: Any, table: str) -> int:
    return conn.row_count(table)


def _drop_old_backups(conn: Any, keep: int = KEEP_BACKUPS) -> List[str]:
    """只留最新 *keep* 张；最新那张行数与主表不一致时一张都不删。"""
    return conn.drop_old_backups(keep)


def _write_rows(conn: Any, ciphertexts: Dict[str, str]) -> None:
    conn.write_rows(ciphertexts)


def _restore(conn: Any, backup: str) -> None:
    conn.restore(backup)


def _verify(conn: Any, plaintexts: Dict[str, str], key: str, decrypt: object) -> List[str]:
    return conn.verify(plaintexts, key, decrypt)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--dry-run", action="store_true", help="只列清单，不改任何数据")
    parser.add_argument(
        "--db",
        default=None,
        help="MySQL 连接串；缺省取应用的 DATABASE_URL（api.db_url 那一份口径）",
    )
    args = parser.parse_args(argv)

    try:
        from dotenv import load_dotenv

        load_dotenv(dotenv_path=str(PROJECT_ROOT / ".env"), override=False)
    except Exception:  # noqa: BLE001 - 没有 .env 就按真实环境变量走
        pass

    new_key = (os.getenv(NEW_SECRET_ENV) or "").strip()
    if not new_key:
        _fail(f"缺少环境变量 {NEW_SECRET_ENV}")
        return EXIT_USAGE

    conn, error = _connect(_db_url(args.db))
    if conn is None:
        _fail(error)
        return EXIT_USAGE

    try:
        encrypt, decrypt = _codec()
        if not _table_exists(conn, TABLE):
            _fail(f"库里没有 {TABLE}")
            return EXIT_USAGE
        rows = _cipher_rows(conn)
        print(f"ROTATE:PLAN:{len(rows)}")
        plaintexts: Dict[str, str] = {}
        broken: List[str] = []
        unknown: List[str] = []
        skipped: List[str] = []
        for name, cipher in rows:
            kind, reason = _kind(cipher)
            if kind == KIND_HASH:
                print(f"  {name}  skip  reason={reason}")
                skipped.append(f"{name}({reason})")
                continue
            if kind == KIND_UNKNOWN:
                print(f"  {name}  FAIL  reason=unrecognized-format  value_len={len(cipher)}")
                unknown.append(name)
                continue
            plain = _under_key(os.getenv(SECRET_ENV) or "", decrypt, cipher)
            mark = "ok  " if plain is not None else "FAIL"
            print(f"  {name}  {mark}  cipher_len={len(cipher)}")
            if plain is None:
                broken.append(name)
            else:
                plaintexts[name] = plain
        if unknown:
            _fail("以下项既不像密文也不像已知散列，整批未改：" + "、".join(unknown))
            return EXIT_DATA
        if broken:
            _fail("以下项用当前密钥解不开，整批未改：" + "、".join(broken))
            return EXIT_DATA
        if skipped:
            print(f"ROTATE:SKIP:{len(skipped)}")
        if args.dry_run:
            print(f"ROTATE:DRYRUN:{len(plaintexts)}")
            return EXIT_OK
        if not plaintexts:
            print("ROTATE:OK:0")
            return EXIT_OK

        backup = _backup(conn)
        print(f"ROTATE:BACKUP:{backup}")
        ciphertexts = {name: _under_key(new_key, encrypt, plain) or "" for name, plain in plaintexts.items()}
        try:
            _write_rows(conn, ciphertexts)
        except Exception as exc:  # noqa: BLE001 - 写入失败整批回滚，一条都不留
            _fail(f"写入失败已回滚：{type(exc).__name__}")
            return EXIT_DATA

        mismatched = _verify(conn, plaintexts, new_key, decrypt)
        if mismatched:
            try:
                _restore(conn, backup)
            except BackupColumnsDiffer as exc:
                _fail(f"回读明文不一致，且备份与主表列集不一致，未回拷：{exc}")
                return EXIT_DATA
            _fail("回读明文不一致，已从备份还原：" + "、".join(mismatched))
            return EXIT_DATA
        try:
            _drop_old_backups(conn, KEEP_BACKUPS)
        except Exception as exc:  # noqa: BLE001 - 清旧副本失败不回滚已完成的轮换
            print(f"ROTATE:PRUNE:SKIP:{type(exc).__name__}")
        print(f"ROTATE:OK:{len(ciphertexts)}")
        return EXIT_OK
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
