"""MySQL 连接串拼装：口令与账号里的保留字符必须先编码，否则连的就不是那台库。"""

from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy.engine import make_url

from api.database import build_database_url, pool_capacity, thread_limit_default

#: 口令里最容易把连接串切断的五个字符：``@`` 切主机、``:`` 切口令、``/`` 切库名、
#: ``#`` 之后整段被当片段扔掉、``%`` 是转义符本身。
SPECIAL_PASSWORD = "p@ss:word/#1"


def test_password_with_reserved_characters_round_trips():
    dsn = build_database_url(
        {
            "MYSQL_USER": "ta_app",
            "MYSQL_PASSWORD": SPECIAL_PASSWORD,
            "MYSQL_HOST": "db.local",
            "MYSQL_PORT": "3307",
            "MYSQL_DATABASE": "trading_ai",
        }
    )
    assert dsn.count("@") == 1
    assert make_url(dsn).password == SPECIAL_PASSWORD
    assert make_url(dsn).username == "ta_app"
    assert make_url(dsn).host == "db.local"
    assert make_url(dsn).port == 3307
    assert make_url(dsn).database == "trading_ai"
    assert make_url(dsn).query["charset"] == "utf8mb4"


def test_password_contains_no_bare_at_sign():
    dsn = build_database_url({"MYSQL_PASSWORD": SPECIAL_PASSWORD})
    credentials = dsn.split("://", 1)[1].split("@", 1)[0]
    assert "@" not in credentials
    assert "%40" in credentials


def test_space_in_password_round_trips_as_percent_twenty():
    dsn = build_database_url({"MYSQL_PASSWORD": "two words"})
    assert make_url(dsn).password == "two words"
    assert "%20" in dsn


def test_username_with_at_sign_round_trips():
    dsn = build_database_url({"MYSQL_USER": "ops@corp", "MYSQL_PASSWORD": "x"})
    assert dsn.count("@") == 1
    assert make_url(dsn).username == "ops@corp"


def test_defaults_follow_the_mysql_variable_names():
    dsn = build_database_url({})
    assert dsn.startswith("mysql+pymysql://ta_app:@127.0.0.1:3306/trading_ai?charset=utf8mb4")


# ── 线程上限与连接池容量：默认值必须与 ``pool_size + max_overflow`` 对齐 ──────────────
#
# 线程 120 而池 30 时，最多 90 个线程拿不到连接只挂在 ``pool_timeout=30`` 上干等，
# 超时后抛错——那是配置造出来的排队。线上实测历史峰值只用到 6 条连接，
# MySQL ``max_connections`` 为 151，所以收敛的是线程上限，不是放大连接池。


def test_thread_limit_default_fits_pool_capacity(monkeypatch):
    """线程上限默认值 ≤ 连接池容量；不设环境变量时取默认值。

    只守关系不钉数字：池参数怎么拆是部署决定，判据关心的是上限会不会超过容量。
    池容量本身由 ``test_pool_capacity_covers_executor_workers_and_thread_limit_follows_pool``
    的更强关系式（容量 ≥ 执行器线程数、上限 = 容量）守住。
    """
    monkeypatch.delenv("ANYIO_THREAD_LIMIT", raising=False)
    assert thread_limit_default() <= pool_capacity()


def test_pool_capacity_covers_executor_workers_and_thread_limit_follows_pool(monkeypatch):
    """池容量 ≥ 执行器默认线程数，且线程上限默认值 = 池容量。

    两侧都实测取数：执行器默认值从 ``api/main.py`` 源码里解析，池容量取自引擎；
    不写死 64 —— 写死等于把判据锁在今天的取值上。判据本身是关系式的：
    池不该小于执行器（否则多出来的线程挂在 ``pool_timeout`` 上干等），
    线程上限不该与池脱钩（否则又回到「上限 > 容量」的老毛病）。
    """
    monkeypatch.delenv("ANYIO_THREAD_LIMIT", raising=False)
    main_py = Path(__file__).resolve().parents[2] / "api" / "main.py"
    match = re.search(
        r'ASYNCIO_DEFAULT_EXECUTOR_WORKERS", "(\d+)"',
        main_py.read_text(encoding="utf-8"),
    )
    assert match, "api/main.py 里找不到 ASYNCIO_DEFAULT_EXECUTOR_WORKERS 的默认值"

    executor_workers = int(match.group(1))
    assert pool_capacity() >= executor_workers
    assert thread_limit_default() == pool_capacity()
