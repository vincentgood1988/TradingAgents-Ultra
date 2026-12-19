"""建库口径模块只拼串：导入它不建引擎、不连库，也不把 ``api.database`` 带进来。

密钥轮换脚本只想知道「连哪个库」。取口径时若导入 ``api.database``，那个模块在模块级就
建引擎与 Session 工厂，脚本等于先连一次库；DSN 不可达或驱动缺失时，报错会指向
``api.database`` 而不是脚本自己。所以口径独立成 ``api.db_url``，纯函数、无副作用。
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

import sqlalchemy

PROJECT = Path(__file__).resolve().parents[2]
SCRIPT = PROJECT / "scripts" / "rotate_secret.py"

#: 子进程里按文件路径加载轮换脚本，打印它取到的地址与是否把应用建库模块带进来。
#: ``{script}`` 与 ``{address}`` 由调用方填：后者换来「缺省地址」与「显式 --db」两种取法。
PROBE = (
    "import importlib.util, sys\n"
    "spec = importlib.util.spec_from_file_location('rotate_under_test', {script!r})\n"
    "module = importlib.util.module_from_spec(spec)\n"
    "spec.loader.exec_module(module)\n"
    "print('URL=' + module._db_url({address}))\n"
    "print('APP_DATABASE_IMPORTED=' + str('api.database' in sys.modules))\n"
)

MYSQL_ENV = {
    "MYSQL_HOST": "127.0.0.1",
    "MYSQL_PORT": "1",
    "MYSQL_USER": "ta_app",
    "MYSQL_PASSWORD": "p@ss:word",
    "MYSQL_DATABASE": "trading_ai",
}


def run_probe(cwd: Path, address: str, extra_env: dict) -> dict:
    """在干净的解释器里跑一次探针：那个进程的 ``sys.modules`` 只反映本次导入链。"""
    env = {key: value for key, value in os.environ.items() if key != "DATABASE_URL"}
    env.update(extra_env)
    result = subprocess.run(
        [sys.executable, "-c", PROBE.format(script=str(SCRIPT), address=address)],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return dict(line.split("=", 1) for line in result.stdout.strip().splitlines() if "=" in line)


def test_reimporting_the_url_module_calls_no_create_engine(monkeypatch):
    """重新执行口径模块的模块体，一次 ``create_engine`` 都不许发生。"""
    import api.db_url as db_url

    calls = []
    real_create_engine = sqlalchemy.create_engine

    def counting_create_engine(*args, **kwargs):
        calls.append(args[:1])
        return real_create_engine(*args, **kwargs)

    monkeypatch.setattr(sqlalchemy, "create_engine", counting_create_engine)
    reloaded = importlib.reload(db_url)
    monkeypatch.undo()
    assert calls == []
    assert reloaded.build_database_url({"MYSQL_PASSWORD": "p@ss:word"}).startswith("mysql+pymysql://")
    explicit = "mysql+pymysql://u:p@db-host:3306/trading_ai?charset=utf8mb4"
    assert reloaded.database_url({"DATABASE_URL": explicit}) == explicit
    assert reloaded.database_url({"MYSQL_PASSWORD": "x"}).startswith("mysql+pymysql://")


def test_the_url_module_carries_no_engine_of_its_own():
    """口径模块里没有引擎、没有 Session 工厂：只有拼串与求值两个函数。"""
    import api.db_url as db_url

    for name in ("engine", "SessionLocal", "create_engine", "sessionmaker", "declarative_base"):
        assert not hasattr(db_url, name), name
    assert callable(db_url.build_database_url)
    assert callable(db_url.database_url)


def test_app_database_keeps_its_public_names():
    """纯函数搬走不改对外行为：``DATABASE_URL`` / ``engine`` / ``SessionLocal`` 都还在原处。"""
    import api.database as app_database

    assert app_database.DATABASE_URL.startswith(("mysql", "mariadb"))
    assert app_database.build_database_url({"MYSQL_PASSWORD": "x"}).startswith("mysql+pymysql://")
    assert app_database.engine is not None
    assert app_database.SessionLocal is not None


def test_reading_the_url_never_imports_the_app_database_module(tmp_path):
    """哪怕库地址指向不可达的主机，只取地址这一趟也不许把 ``api.database`` 导进来。"""
    lines = run_probe(tmp_path, "None", MYSQL_ENV)
    assert lines["APP_DATABASE_IMPORTED"] == "False"
    assert lines["URL"].startswith("mysql+pymysql://")
    assert "%40" in lines["URL"] and "%3A" in lines["URL"]


def test_explicit_address_also_skips_the_app_database_module(tmp_path):
    """给了 ``--db`` 时更不该建引擎：显式地址那一支连应用建库模块都不该导进来。"""
    explicit = "mysql+pymysql://ta_app:pw@127.0.0.1:3307/app"
    lines = run_probe(tmp_path, repr(explicit), MYSQL_ENV)
    assert lines["APP_DATABASE_IMPORTED"] == "False"
    assert lines["URL"] == explicit
