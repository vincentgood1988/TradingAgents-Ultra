"""库地址的拼装口径：只拼串，不建引擎、不开连接、不读库文件。

轮换脚本与 ``api.database`` 都从这里取同一份口径。脚本只想知道「连哪个库」，导入一个
纯函数模块不该顺带创建引擎与 Session 工厂；副作用（``engine`` / ``SessionLocal``）只留在
``api.database``，由真正连库的一侧承担。
"""

from __future__ import annotations

import os
from typing import Mapping, Optional
from urllib.parse import quote


def build_database_url(env: Optional[Mapping[str, str]] = None) -> str:
    """按 MYSQL_* 拼 MySQL 8.x 连接串；账号与口令先做 URL 编码再拼。

    口令里出现 ``@``、``:``、``/``、``#``、``%`` 时，不编码会把连接串切成另一条 URL：
    ``@`` 之后会被当成主机名，``#`` 之后整段被当成片段扔掉。这里用 ``quote`` 而不是
    ``quote_plus``——后者把空格编成 ``+``，而连接串解析只认 ``%20``，口令里的空格会
    变成加号，连上库才发现认证失败。
    """
    source = os.environ if env is None else env
    user = quote(source.get("MYSQL_USER", "ta_app"), safe="")
    password = quote(source.get("MYSQL_PASSWORD", ""), safe="")
    host = source.get("MYSQL_HOST", "127.0.0.1")
    port = source.get("MYSQL_PORT", "3306")
    name = source.get("MYSQL_DATABASE", "trading_ai")
    return f"mysql+pymysql://{user}:{password}@{host}:{port}/{name}?charset=utf8mb4"


def database_url(env: Optional[Mapping[str, str]] = None) -> str:
    """应用连库用的地址：环境变量 ``DATABASE_URL`` 优先，否则按 ``MYSQL_*`` 拼。

    与 ``api.database.DATABASE_URL`` 同一个表达式，但这里只求值、不产生引擎。
    """
    source = os.environ if env is None else env
    return source.get("DATABASE_URL") or build_database_url(source)
