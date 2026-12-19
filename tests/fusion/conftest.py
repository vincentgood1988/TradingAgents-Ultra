"""融合层测试的公共夹具：候选池、龙虎榜、新闻流量、板块信号与宏观快照统一落临时库，避免污染开发库。"""

from __future__ import annotations

import ipaddress
import os
import socket
from contextlib import ExitStack, contextmanager

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, make_url

from fusion import db as fusion_db
from fusion.activity import snapshot as activity_snapshot
from fusion.longhubang import fetch as lhb_fetch
from fusion.macro import snapshot as macro_snapshot
from fusion.longhubang import score as lhb_score
from fusion.picker import repository
from fusion.monitor import alert as alert_schema
from fusion.monitor import watch as watch_schema
from fusion.trading import audit as trade_audit
from fusion.review import snapshot as review_snapshot
from fusion.portfolio import job as portfolio_job
from fusion.sector import heat as sector_heat


# ── 测试禁真实出网 ──────────────────────────────────────────
#
# 三条用例曾真去请求外网（akshare → 东方财富），失败还被 ``except Exception``
# 吞成空结构照常通过：门禁以为测过了，实际只是网络超时。拦截放在测试会话边界内，
# 接管 ``socket.socket.connect`` / ``socket.socket.connect_ex`` / ``socket.create_connection``
# 与 ``socket.getaddrinfo``：非本机回环一律拦下并抛 ``NetworkBlockedError``，本机回环
# （测试库就在 127.0.0.1）原样放行。默认生效，不受任何环境变量控制；确实要联网的用例在
# 自己身上打 ``@pytest.mark.allow_network``。禁止全局禁用 akshare：只掐 socket 出口。
# ``create_connection`` 那一支按目标自己的地址家族判（IPv4 / IPv6 各判各的），不写死家族。
# ``getaddrinfo`` 必须一起接管：名字目标在建连之前就会把 DNS 查询真发出去，只拦接续口子
# 时「一个字节都不发」在解析层不成立，离线环境里那一步还会挂到超时。
#
# 代理也要摘：本机常配着 ``HTTP_PROXY=127.0.0.1:7890`` 这类回环代理，代理地址本身
# 是回环会被放行，外部请求就经它绕出去。会话内摘掉代理变量，外部请求直连目标主机，
# 再由上面的 socket 拦截挡下。范围只到 Python 的 socket 层，libcurl 一类的原生客户端
# （如 yfinance 的 curl_cffi 通道）不走这里；本项目测试一律注入取数函数，不依赖那条路。
# 接管的是解释器会话里的 socket，进程退出即失效，不改任何生产代码分支。


#: 代理类环境变量：回环代理会把外部请求放出去，拦截要生效就必须先摘掉它们。
PROXY_ENV_KEYS: tuple = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


class NetworkBlockedError(OSError):
    """测试会话里发起非本机出网时抛的错；需要联网请显式打 ``allow_network`` 标记。"""


def _address_family(host: str) -> object:
    """字面量地址对应的 socket 家族；不是字面量地址返回 ``None``（交给解析去定）。"""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return None
    return socket.AF_INET6 if address.version == 6 else socket.AF_INET


#: 真解析器：测试会话里 ``socket.getaddrinfo`` 被拦截器接管后，判据本身仍要能解析回环名字。
_REAL_GETADDRINFO = socket.getaddrinfo


def _is_loopback_name(host: str) -> bool:
    """名字是不是本机回环（``localhost`` 与它下面的子域）。"""
    text = str(host or "").strip()
    return not text or text == "localhost" or text.endswith(".localhost")


def _connection_targets(target: object) -> tuple:
    """``socket.create_connection`` 真正会用的那些 ``(family, sockaddr)``。

    ``create_connection`` 先解析主机再按解析结果建 socket，家族由解析结果决定，不看调用方
    写了什么。这里照同一条路取家族：字面量地址不必解析，名字才走整轮装着的那个解析器
    （``socket.getaddrinfo``，测试会话里已被拦截器接管；用例替换它造解析结果时也跟着走）。
    外网名字由拦截器直接拒绝、原样抛出；解析不出或目标不是 ``(host, port)`` 形态时返回
    空元组，由调用方按「不可判」处理。
    """
    if not isinstance(target, (tuple, list)) or not target:
        return ()
    host = _target_host(target)
    port = target[1] if len(target) > 1 else None
    family = _address_family(host)
    if family is not None:
        return ((family, (host, port)),)
    if _is_loopback_name(host):
        return ()
    try:
        # 取会话里当前的解析器：用例可以替换 ``socket.getaddrinfo`` 造解析结果，
        # 这里要跟着它走，不能绕过它直接问真解析器。
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    except NetworkBlockedError:
        # 拦截器已经判过这是外网名字：原样交出去，不吞成「不可判」。
        raise
    except (OSError, UnicodeError):
        return ()
    return tuple((info[0], info[4]) for info in infos)


def _target_host(target: object) -> str:
    """从 ``connect`` 的地址里取出主机段：``("127.0.0.1", 3307)`` → ``127.0.0.1``。"""
    if isinstance(target, (tuple, list)) and target:
        target = target[0]
    if isinstance(target, (bytes, bytearray)):
        target = bytes(target).decode("utf-8", "replace")
    return str(target or "").strip().strip("[]")


def _is_local(family: object, target: object) -> bool:
    """本机回环与本地 socket 放行：测试库、本地进程间通信都靠它。"""
    if family == getattr(socket, "AF_UNIX", None):
        return True
    host = _target_host(target)
    if _is_loopback_name(host):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _refuse(kind: str, target: object) -> NetworkBlockedError:
    return NetworkBlockedError(
        f"测试禁真实出网：{kind} 被拦下，目标 {_target_host(target)!r} 不是本机回环；"
        "这条用例真要联网请显式打 @pytest.mark.allow_network"
    )


@pytest.fixture(autouse=True)
def blocked_external_network(request, monkeypatch):
    """默认生效的出网拦截；``yield`` 出去的是本条用例被拦下的出网尝试清单。"""
    attempts: list = []
    if request.node.get_closest_marker("allow_network") is None:
        for name in PROXY_ENV_KEYS:
            monkeypatch.delenv(name, raising=False)
        real_connect = socket.socket.connect
        real_connect_ex = socket.socket.connect_ex
        real_create_connection = socket.create_connection
        real_getaddrinfo = _REAL_GETADDRINFO

        def getaddrinfo(host, port, *args, **kwargs):
            # 解析本身也是一次出网：名字目标在建连之前就把 DNS 查询真发出去了。
            # 非回环名字在这里直接拒绝，回环名字（``localhost`` 与字面回环地址）照旧解析。
            if not _is_local(None, host):
                attempts.append(f"getaddrinfo {_target_host(host)}")
                raise _refuse("socket.getaddrinfo", host)
            return real_getaddrinfo(host, port, *args, **kwargs)

        def connect(sock, target, *args, **kwargs):
            if not _is_local(sock.family, target):
                attempts.append(f"connect {_target_host(target)}")
                raise _refuse("socket.connect", target)
            return real_connect(sock, target, *args, **kwargs)

        def connect_ex(sock, target, *args, **kwargs):
            if not _is_local(sock.family, target):
                attempts.append(f"connect_ex {_target_host(target)}")
                raise _refuse("socket.connect_ex", target)
            return real_connect_ex(sock, target, *args, **kwargs)

        def create_connection(target, *args, **kwargs):
            # 家族按真实解析结果判：写死一个 ``AF_INET`` 等于用假家族做判据，IPv6 那条路
            # （``::1`` 与解析到 ``::1`` 的主机）在这一步拿不到自己的家族。逐条候选判，
            # 只要有一条不是本机回环就拦下；解析不出时退回按名字判（名字一律不算回环）。
            targets = _connection_targets(target)
            if targets:
                blocked = [item for item in targets if not _is_local(item[0], item[1])]
            else:
                blocked = [] if _is_local(None, target) else [target]
            if blocked:
                attempts.append(f"create_connection {_target_host(target)}")
                raise _refuse("socket.create_connection", target)
            return real_create_connection(target, *args, **kwargs)

        monkeypatch.setattr(socket.socket, "connect", connect)
        monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
        monkeypatch.setattr(socket, "create_connection", create_connection)
        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    try:
        yield attempts
    finally:
        attempts.clear()


@pytest.fixture
def blocked_network_calls(blocked_external_network):
    """本条用例被拦下的出网尝试；空列表表示一个外部请求都没发出去。"""
    return blocked_external_network


@pytest.fixture(autouse=True)
def isolated_chain_state():
    """主源/降级链的运行态是进程级的：每条用例前后都清空，避免上一条的降级事实污染健康检查。"""
    from fusion.adapters import reset_state

    reset_state()
    try:
        yield
    finally:
        reset_state()


# ── 真 MySQL 临时库 ──────────────────────────────────────────
#
# 建表语句是 MySQL 原生语法（``AUTO_INCREMENT`` / ``information_schema`` /
# ``DROP INDEX ... ON``）：融合层的公共夹具全部落到真 MySQL。三条 autouse 夹具（候选池 / 龙虎榜 / 新闻）一个用例共用一个临时库；其余按需
# 夹具各建一个独立临时库。用完删库；库名带进程号，同一台 MySQL 上并行跑多个 pytest
# 进程互不撞库，也不需要任何锁。
#
# 默认不按 ``sql/init.sql`` 装全量表，是刻意的：这些夹具用「空临时库 + 各模块自己的
# ``ensure_schema`` 建表」，隔离语义与建表责任都在模块自己身上；装全量还会让模块自己的
# ``CREATE TABLE IF NOT EXISTS`` 全部空转，用例守着的表就不再是它自己建的那张。装全量 55 张表实测 0.7~0.9 秒一个库，三条 autouse 夹具
# 共用一个库，每条用例也会多付近一秒（本目录 3602 条用例 = 一小时起）。要和生产同构的
# 用例显式打开 ``install_schema``（模块级 ``mysql_engine`` 与 ``billing_engine`` 就是这样）。

#: 临时库名前缀：跑完用 ``SHOW DATABASES LIKE 'c2a_%'`` 查残留，必须为空。
TEST_DB_PREFIX = "c2a"

#: ``sql/init.sql`` 切好的建表语句：读一次缓存，装库时反复用同一份。
_INIT_SQL_STATEMENTS = None


def init_sql_statements():
    """``sql/init.sql`` 切好的建表语句（与生产初始化同一份脚本、同一个切分器）。"""
    global _INIT_SQL_STATEMENTS
    if _INIT_SQL_STATEMENTS is None:
        from pathlib import Path as _Path

        from admin import sqlfile

        root = _Path(__file__).resolve().parents[2]
        _INIT_SQL_STATEMENTS = sqlfile.split_statements(
            (root / "sql" / "init.sql").read_text(encoding="utf-8")
        )
    return _INIT_SQL_STATEMENTS


def install_init_sql(engine) -> None:
    """按 ``sql/init.sql`` 把整库表装进 ``engine`` 指向的库。"""
    with engine.begin() as conn:
        for statement in init_sql_statements():
            conn.execute(text(statement))


def database_label(label: str) -> str:
    """库名里的标签段：只留字母数字下划线，空标签退回 ``db``。"""
    safe = "".join(ch for ch in str(label) if ch.isalnum() or ch == "_")[:24]
    return safe or "db"


@contextmanager
def temporary_mysql_database(label: str, *, install_schema: bool = True):
    """开一个临时 MySQL 库，``yield`` 出它的引擎，退出时删掉这个库。

    库名 ``<前缀>_<标签>_<pid>``：同进程内靠标签区分夹具，跨进程靠 pid 区分。
    删库放在 ``finally`` 里：建库到 ``yield`` 之间任何一步炸了也要清掉，否则共享的
    测试 MySQL 上会留一个脏库，下一次跑从脏状态开始。
    ``MYSQL_TEST_URL`` 没配就判失败——真库用例不允许「静默通过」，skip 也不算通过。
    """
    url_text = os.environ.get("MYSQL_TEST_URL", "")
    if not url_text:
        pytest.fail("没有 MYSQL_TEST_URL：真 MySQL 用例无法运行，skip 不算通过")
    url = make_url(url_text)
    name = f"{TEST_DB_PREFIX}_{database_label(label)}_{os.getpid()}"
    admin = create_engine(url.set(database=None))
    engine = None
    try:
        with admin.begin() as conn:
            # 先删再建：上一轮被硬杀时可能留下同名库（同名只可能来自同一个 pid）。
            conn.execute(text(f"DROP DATABASE IF EXISTS `{name}`"))
            conn.execute(text(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4"))
        engine = create_engine(url.set(database=name))
        if install_schema:
            install_init_sql(engine)
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        try:
            with admin.begin() as conn:
                conn.execute(text(f"DROP DATABASE IF EXISTS `{name}`"))
        finally:
            admin.dispose()


@pytest.fixture
def mysql_scratch():
    """按标签开一个临时库：``engine = mysql_scratch("item03")``，用例结束自动删库。

    包的是同一个 :func:`temporary_mysql_database`（``install_schema=False``，表由模块自己建）。
    """
    with ExitStack() as stack:
        opened: list = []

        def _open(label: str):
            # 同一个用例里开第二个库时给标签加序号：库名是 ``<前缀>_<标签>_<pid>``，
            # 同名就是同一个库，后开的那次会把先开的那份 ``DROP`` 掉，两个引擎指向同一张库。
            unique = label if not opened else f"{label}-{len(opened)}"
            opened.append(unique)
            return stack.enter_context(temporary_mysql_database(unique, install_schema=False))

        yield _open


# ── 库结构反射：按 MySQL 口径读 ``information_schema`` ──────────────────
#
# 「读库现状」这一步统一问 ``information_schema``：列按库里的顺序；索引里不含 ``PRIMARY``
# （用例断言的是业务索引）。三个函数只写一份，供各测试模块共用。


@contextmanager
def _borrowed(target):
    """入参是连接就在这条连接上查（调用方已在一段事务里），是引擎就自己开一段。"""
    if isinstance(target, Connection):
        yield target
        return
    with target.begin() as conn:
        yield conn


def table_columns(target, table: str) -> list:
    """表里实际落下的列名，按库里的顺序（``ordinal_position``）。"""
    with _borrowed(target) as conn:
        rows = conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :table "
                "ORDER BY ordinal_position"
            ),
            {"table": table},
        )
        return [row[0] for row in rows]


def table_indexes(target, table: str) -> dict:
    """表上的业务索引：``{索引名: (列名元组, 是否唯一)}``，主键那条不算。"""
    with _borrowed(target) as conn:
        rows = conn.execute(
            text(
                "SELECT index_name, column_name, non_unique FROM information_schema.statistics "
                "WHERE table_schema = DATABASE() AND table_name = :table "
                "AND index_name <> 'PRIMARY' ORDER BY index_name, seq_in_index"
            ),
            {"table": table},
        ).fetchall()
    grouped: dict = {}
    for name, column, non_unique in rows:
        entry = grouped.setdefault(name, ([], not int(non_unique)))
        entry[0].append(column)
    return {name: (tuple(columns), unique) for name, (columns, unique) in grouped.items()}


def table_exists(target, table: str) -> bool:
    """这张表在不在当前库。"""
    with _borrowed(target) as conn:
        row = conn.execute(
            text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = :table"
            ),
            {"table": table},
        ).first()
    return row is not None


@pytest.fixture
def shared_fusion_engine():
    """一个用例一个共享库：候选池、龙虎榜、新闻三条 autouse 夹具都注入这一个引擎。

    三条夹具原来各开一个库、各自往同一个进程级槽（``fusion.db._engine_override``）注入，
    谁最后注入谁生效；读写分属两个库时，读路径看不到另一个库里灌的表。库收敛成一个之后，
    注入的仍是同一个槽，但指向同一个库，读路径与种子数据同源。
    """
    with temporary_mysql_database("fusion", install_schema=False) as engine:
        yield engine


@pytest.fixture(autouse=True)
def isolated_pool_engine(shared_fusion_engine):
    repository.set_engine(shared_fusion_engine)
    try:
        yield shared_fusion_engine
    finally:
        repository.set_engine(None)


@pytest.fixture(autouse=True)
def isolated_longhubang_engine(shared_fusion_engine):
    lhb_fetch.set_engine(shared_fusion_engine)
    lhb_score.set_engine(shared_fusion_engine)
    try:
        yield shared_fusion_engine
    finally:
        lhb_fetch.set_engine(None)
        lhb_score.set_engine(None)


@pytest.fixture(autouse=True)
def isolated_news_engine(shared_fusion_engine):
    fusion_db.set_engine(shared_fusion_engine)
    try:
        yield shared_fusion_engine
    finally:
        fusion_db.set_engine(None)


@pytest.fixture
def sector_engine():
    """板块信号专用引擎；按需传给 service / heat，避免依赖全局引擎。"""
    with temporary_mysql_database("sector", install_schema=False) as engine:
        sector_heat.ensure_schema(engine=engine)
        yield engine


@pytest.fixture
def activity_engine():
    """资金活跃度快照专用引擎；读写都显式传引擎，不落开发库。"""
    with temporary_mysql_database("activity", install_schema=False) as engine:
        activity_snapshot.ensure_schema(engine=engine)
        yield engine


@pytest.fixture
def endpoint_pairs():
    """把某个路径前缀下的（路径, 方法）收成集合，供端点数量断言复用。"""
    from fastapi import FastAPI

    from api.fusion.router import router as fusion_router

    def _pairs(prefix: str) -> "set[tuple[str, str]]":
        app = FastAPI()
        app.include_router(fusion_router)
        return {
            (path, method.upper())
            for path, item in app.openapi()["paths"].items()
            if prefix in path
            for method in item
        }

    return _pairs


@pytest.fixture
def monitor_engine():
    """盯盘两张表（配置 + 事件）的临时库；读写都显式传引擎。"""
    with temporary_mysql_database("monitor", install_schema=False) as engine:
        watch_schema.ensure_schema(engine=engine)
        alert_schema.ensure_schema(engine=engine)
        yield engine


@pytest.fixture
def portfolio_engine():
    """持仓两张表（定时任务 + 自动执行持仓）的临时库。"""
    with temporary_mysql_database("portfolio", install_schema=False) as engine:
        portfolio_job.ensure_schema(engine=engine)
        yield engine


@pytest.fixture
def macro_engine():
    """宏观快照专用引擎；按需传给 service / snapshot，避免依赖全局引擎。"""
    with temporary_mysql_database("macro", install_schema=False) as engine:
        macro_snapshot.ensure_schema(engine=engine)
        yield engine


#: 复盘要读的最小分析报告表：只放复盘真正取的那几列，类型按 MySQL 写。
#: 全量 ``reports`` 表在 ``sql/init.sql`` 里，这里不装全库（见上面的取舍说明）。
REVIEW_REPORTS_DDL = (
    "CREATE TABLE IF NOT EXISTS reports ("
    "id VARCHAR(36) NOT NULL, symbol VARCHAR(20), trade_date VARCHAR(10), "
    "decision VARCHAR(50), direction VARCHAR(50), confidence INTEGER, "
    "target_price DOUBLE, stop_loss_price DOUBLE, analyst_traces TEXT, "
    "PRIMARY KEY (id))"
)


@pytest.fixture
def review_engine():
    """复盘两张表 + 成交审计表 + 一张最小的分析报告表；复盘读写都显式传引擎。"""
    with temporary_mysql_database("review", install_schema=False) as engine:
        trade_audit.ensure_schema(engine=engine)
        review_snapshot.ensure_schema(engine=engine)
        with engine.begin() as conn:
            conn.execute(text(REVIEW_REPORTS_DDL))
        yield engine


@pytest.fixture
def trading_engine():
    """交易审计表（fusion_trade_log）与持仓表的临时库；下单与回写都显式传引擎。"""
    with temporary_mysql_database("trading", install_schema=False) as engine:
        trade_audit.ensure_schema(engine=engine)
        portfolio_job.ensure_schema(engine=engine)
        yield engine


def authed_fusion_client(overrides=None):
    """返回「已登录」的融合客户端：鉴权依赖换成固定用户，其余依赖按需覆盖。

    读端点统一要求登录后，服务层契约与响应体结构的用例不再需要自己拼 token；
    ``overrides`` 传入的键必须是挂在 ``Depends(...)`` 上的依赖函数（如各路由的 ``get_xxx_service``），
    值的签名与 ``require_user`` 覆盖一致：无参可调用对象。
    """
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.fusion import deps
    from api.fusion.router import router as fusion_router

    app = FastAPI()
    app.include_router(fusion_router)
    app.dependency_overrides[deps.require_user] = lambda: SimpleNamespace(
        id="u-fusion-read", email="reader@example.com", is_active=True
    )
    app.dependency_overrides.update(dict(overrides or {}))
    return TestClient(app)


def assert_module_switch_gates(enable_fn, module: str, key: str) -> None:
    """未配置时放行；运营层显式写 false 后 403，再写回 true 后重新放行。

    enable_fn 传目标路由模块自带的 ensure_module_effective（合并生效值判定），key 传它对应的
    开关名。放行门要求「已登录用户」作为第二入参：这里给一个从未写过用户层的用户 ——
    用户层空表即「未设置 = 开」，于是这三段断言的判别力仍然只落在运营层上。
    """
    from types import SimpleNamespace

    from fastapi import HTTPException
    import pytest

    from fusion.config import registry, reload_config

    user = SimpleNamespace(id="u-module-switch-gate")
    # B19 配置分层：开关键只认数据库覆盖层，不再读环境变量，故改用 save_overrides 喂值。
    # B22：未配置即开启，所以「模块关闭」必须由运营层显式写 false 造成。
    registry.clear_overrides()
    reload_config()
    enable_fn(module, user)

    registry.save_overrides({key: "false"})
    reload_config()
    with pytest.raises(HTTPException) as excinfo:
        enable_fn(module, user)
    assert excinfo.value.status_code == 403

    registry.save_overrides({key: "true"})
    reload_config()
    enable_fn(module, user)


@pytest.fixture(scope="module")
def mysql_engine(request):
    """一个临时 MySQL 库：按 ``sql/init.sql`` 建好（与生产同构），用完即删。

    ``MYSQL_TEST_URL`` 没配就整条失败——真库用例不允许「静默通过」，skip 也不算通过。
    库名带上用例模块名与进程号，同一台 MySQL 上并行跑互不干扰。
    """
    label = "".join(ch for ch in request.module.__name__ if ch.isalnum())[-24:]
    with temporary_mysql_database(label) as engine:
        yield engine


def bind_fusion_quota_engine(engine):
    """把融合层的全局引擎临时指到 ``engine``：配额判定的计次、退款与断言读同一台库。

    写库前先清覆盖层再读一次配置，收尾用 :func:`unbind_fusion_quota_engine` 复原。
    拆成两个短函数而不是一个大夹具，是为了让「绑定」与「复原」各自只有一件事。
    """
    from admin import quota_store
    from fusion.config import registry, reload_config

    quota_store.reset_ready()
    fusion_db.set_engine(engine)
    registry.clear_overrides()
    reload_config()
    quota_store.ensure(engine)
    return engine


def unbind_fusion_quota_engine():
    """顺序只写一遍：先复原配置层，再把全局引擎交还给下一条用例自己的临时库。"""
    from admin import quota_store
    from fusion.config import registry, reload_config

    registry.clear_overrides()
    reload_config()
    fusion_db.set_engine(None)
    quota_store.reset_ready()


def assert_field_spec_registered(module, field_name, module_name, sources, supported_source):
    """字段登记是执行器取数的前提：名字、模块、源与「无本地层」都要对得上。"""
    from fusion.adapters.field_spec import get_field, registered_fields

    # 注册表是进程级的，可能被别的用例清空过：按模块自己的入口重登记一次再断言。
    module.register_field_spec()
    assert field_name in registered_fields()
    spec = get_field(field_name)
    assert spec is module._FIELD_DECL
    assert spec.module == module_name
    assert spec.sources == sources
    assert spec.local_tier is None
    assert spec.make_adapter(supported_source) is not None
    assert spec.make_adapter("not-a-source") is None


def stub_financial_snapshot(monkeypatch, metrics: dict) -> None:
    """把业绩快照与东财数据中心兜底同时钉成同一份读数。"""
    from fusion.picker import sources

    monkeypatch.setattr(sources, "fetch_performance_snapshot", lambda: metrics)
    monkeypatch.setattr(
        "fusion.adapters.eastmoney.fetch_financial_metrics",
        lambda *args, **kwargs: metrics,
    )
