"""融合层共用数据库工具：引擎注入、按需建表、JSON 编解码。

融合各模块的表都在各自模块内按需创建，不触碰底座既有表；
生产走底座引擎，测试可注入独立引擎。
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import weakref
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError, NoSuchTableError

LOGGER = logging.getLogger(__name__)

_engine_override: Any = None
#: ``engine`` 弱引用 → 已执行过的语句集合。
#: 键用引擎对象本身，不用 ``id(engine)``：CPython 会复用已回收对象的 id，
#: 复用后「新引擎 + 同一批语句」会被误判成已建过表而跳过建表。
_schema_ready: "weakref.WeakKeyDictionary[Any, set]" = weakref.WeakKeyDictionary()
_schema_lock = threading.Lock()


def set_engine(engine: Any) -> None:
    """注入引擎（测试或独立进程使用）；传 None 回到底座引擎。"""
    global _engine_override
    _engine_override = engine
    with _schema_lock:
        _schema_ready.clear()


def get_engine() -> Any:
    if _engine_override is not None:
        return _engine_override
    from api.database import engine

    return engine


def finite_number(value: Any) -> Optional[float]:
    """把取数端读到的一格原始值读成有限数；读不出、``NaN``、``±inf`` 返回 ``None``。

    融合层金额归一的**唯一实现**：龙虎榜抓取（``fusion.longhubang.fetch``）、交易所主源
    （``fusion.longhubang.exchange``）、游资打分（``fusion.longhubang.score``）都调这一处，
    谁也别再各写一份同口径的解析。

    ``NaN`` / ``inf`` 也是 ``float(...)`` 读得出来的数，放过去之后净额、席位合计、排序键
    全成 NaN/inf：NaN 参与比较恒为假，榜单顺序退化成输入顺序，inf 永远排最前；落库那一步
    MySQL 更直接——参数里绑着 ``nan``，整条 INSERT 被拒（日志原文 ``'sell_amt': nan``）。

    读法：剥千分位、去空白，只认有限数。``"1,000"`` → ``1000.0``；``None`` / ``""`` /
    ``"--"`` / ``"nan"`` → ``None``。读不出来之后落成 ``0.0`` 还是 ``None`` 由调用点按业务
    口径定：席位金额缺失按 0 计（当日只买不卖），判「上游到底给没给」则必须保住 ``None``。
    """
    text = str(value if value is not None else "").replace(",", "").strip()
    if not text:
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def quote_ident(name: str) -> str:
    """一个标识符（列名、表名）加反引号。

    名字可能撞上 MySQL 保留字（`rank`、`key` 都是 8.0 的保留字），不加引号整条语句就报
    1064；整条语句只按 MySQL 口径拼，不再有第二种方言要迁就。
    谓词里只用一个列名时调这个，别用 :func:`quote_columns`——那个返回的是逗号连接的列表。
    """
    return f"`{name}`"


def quote_columns(columns: Sequence[str]) -> str:
    """把列名拼成带反引号的列表，供 ``SELECT`` / ``INSERT`` 的列清单用。"""
    return ", ".join(quote_ident(name) for name in columns)


def upsert_sql(
    table: str,
    columns: Sequence[str],
    *,
    conflict_columns: Sequence[str] = (),
    update_columns: Sequence[str] = (),
    key_columns: Sequence[str] = (),
) -> str:
    """拼一条 MySQL 口径的「重复就覆盖」写入语句。

    ``conflict_columns`` 是冲突判定列（表上要有主键或唯一键，冲突交给库自己判）；
    ``update_columns`` 是冲突时真正要覆盖的列，不传就覆盖除冲突列之外的全部列。
    ``key_columns`` 是 ``conflict_columns`` 的旧名，留着只为不改动早批的调用点。

    语句固定是 ``INSERT ... ON DUPLICATE KEY UPDATE``：只覆盖 ``update_columns`` 那几列，
    其余列保持库里原值。库只有 MySQL 一种，不再按方言分支。
    """
    names = quote_columns(columns)
    placeholders = ", ".join(f":{name}" for name in columns)
    keys = set(conflict_columns or key_columns)
    overwrites = (
        list(update_columns)
        if update_columns
        else [name for name in columns if name not in keys]
    )
    if not overwrites:
        overwrites = list(columns[:1])
    assignments = ", ".join(f"`{name}` = VALUES(`{name}`)" for name in overwrites)
    return (
        f"INSERT INTO {table} ({names}) VALUES ({placeholders}) "
        f"ON DUPLICATE KEY UPDATE {assignments}"
    )


def insert_ignore_sql(table: str, columns: Sequence[str]) -> str:
    """拼一条 MySQL 口径的「重复就跳过」写入语句：``INSERT IGNORE``。"""
    names = quote_columns(columns)
    placeholders = ", ".join(f":{name}" for name in columns)
    return f"INSERT IGNORE INTO {table} ({names}) VALUES ({placeholders})"


#: ``CREATE [UNIQUE] INDEX … ON 表(列, …)`` 的解析口径；``IF NOT EXISTS`` 可有可无。
#: 认它是为了读出语句里的表名、索引名与列，不是因为能下发：MySQL 8 没有这个子句
#: （error 1064），语句一律由 :func:`create_index_sql` 重新拼，库里永远见不到 ``IF NOT EXISTS``。
INDEX_STATEMENT_RE = re.compile(
    r"^CREATE\s+(UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"`?([A-Za-z_][A-Za-z0-9_]*)`?\s+ON\s+"
    r"`?([A-Za-z_][A-Za-z0-9_]*)`?\s*\(([^)]*)\)$",
    re.IGNORECASE,
)


def index_statement_spec(statement: str) -> Optional[Tuple[str, str, Tuple[str, ...], bool]]:
    """一条建索引语句 →（表名, 索引名, 列名序列, 是否唯一）；不是建索引语句答 ``None``。"""
    match = INDEX_STATEMENT_RE.match(str(statement).strip())
    if match is None:
        return None
    columns = tuple(
        part.strip().strip("`") for part in match.group(4).split(",") if part.strip()
    )
    return match.group(3), match.group(2), columns, bool(match.group(1))


def create_index_sql(table: str, name: str, columns: Sequence[str], *, unique: bool = False) -> str:
    """拼一条建索引语句：不带 ``IF NOT EXISTS``，列名一律加反引号。

    重建索引不发这条（见 :func:`rebuild_index_sql`：DROP 与 ADD 必须同处一条 ``ALTER TABLE``），
    这里留给「表上还没有这条索引、直接建」的调用点。存在性不交给库去判：
    ``IF NOT EXISTS`` 在 MySQL 8 上直接是语法错（error 1064），到不了库上。
    列名加反引号是因为 ``key``、``rank`` 这类保留字裸写会被 MySQL 当关键字。
    """
    keyword = "UNIQUE INDEX" if unique else "INDEX"
    return f"CREATE {keyword} {name} ON {table}({quote_columns(columns)})"


def drop_index_sql(table: str, name: str) -> str:
    """删索引：``DROP INDEX 名字 ON 表``。

    MySQL 8 没有 ``DROP INDEX IF EXISTS``（那是 MariaDB 的写法），所以「本来就不在」
    不靠子句吃，靠 :func:`_missing_index` 认 1091 这个错误码。
    """
    return f"DROP INDEX {name} ON {table}"


def _index_definition(name: str, columns: Sequence[str], unique: bool) -> str:
    """``[UNIQUE] INDEX 名 (列, …)`` 这一段：只加索引与重建索引共用，列名一律加反引号。"""
    keyword = "UNIQUE INDEX" if unique else "INDEX"
    return f"{keyword} {name} ({quote_columns(columns)})"


def rebuild_index_sql(table: str, name: str, columns: Sequence[str], *, unique: bool = False) -> str:
    """重建一个索引的单条语句：``ALTER TABLE … DROP INDEX …, ADD [UNIQUE] INDEX … (…)``。

    DROP 与 ADD 必须落在同一条 ``ALTER TABLE`` 里：MySQL 的 DDL 隐式提交，``with conn.begin()``
    包不住它，拆成两条时 ``CREATE`` 一失败（列不存在 1072、语法错）旧索引已经永久删掉，
    既没补偿也没提示，表就在这段时间里裸着。一条语句则由库整条判成功或整条判失败
    （本机 mysql 8.4 实测：ADD 那半用不存在的列报 1072，事后 ``SHOW INDEX`` 仍是旧的列清单）。
    """
    return f"ALTER TABLE {table} DROP INDEX {name}, ADD {_index_definition(name, columns, unique)}"


def add_index_sql(table: str, name: str, columns: Sequence[str], *, unique: bool = False) -> str:
    """只加不删的单条语句：``ALTER TABLE … ADD [UNIQUE] INDEX … (…)``。

    索引本来就不在时用这条：那条重建语句的 DROP 半句会报 1091 把整条拖失败，改发纯 ADD。
    """
    return f"ALTER TABLE {table} ADD {_index_definition(name, columns, unique)}"


def _missing_index(exc: Exception) -> bool:
    """库在说「要删的这个索引本来就没有」：MySQL 报 1091，正文是 check that column/key exists。"""
    orig = getattr(exc, "orig", exc)
    args = getattr(orig, "args", ())
    if args and str(args[0]) == "1091":
        return True
    return "check that column/key exists" in str(orig).lower()


@contextmanager
def _connection(target: Any) -> Iterator[Connection]:
    """引擎开一段事务，连接就直接用；:func:`rebuild_index` 两种入参走同一条实现。"""
    if isinstance(target, Connection):
        yield target
        return
    with target.begin() as conn:
        yield conn


def rebuild_index(
    target: Any,
    table: str,
    name: str,
    columns: Sequence[str],
    *,
    unique: bool = False,
    logger: Any = None,
) -> None:
    """按本次定义重建索引：一条 ``ALTER TABLE … DROP INDEX …, ADD INDEX …`` 原子换掉。不查存在性、不比定义。

    第二遍跑同一批语句也是重建，既不会撞同名索引报 1061，也不会因为「库里已经有了」
    就把语句吞掉。``target`` 收引擎也收连接：连接已在一段事务里时直接用它，不另开事务。

    为什么不是「先 DROP 再 CREATE」两条：DDL 隐式提交，两条之间不在一段事务里，CREATE 一失败
    旧索引就永久没了。合成一条 ``ALTER TABLE`` 之后库要么两句都做成、要么一句都不做，
    重建期间不存在「旧索引已删、新索引未建」的窗口（见 :func:`rebuild_index_sql`）。
    索引本来就不在时整条报 1091，改发纯 ``ADD``（见 :func:`add_index_sql`）。
    """
    log = logger if logger is not None else LOGGER
    with _connection(target) as conn:
        try:
            conn.execute(text(rebuild_index_sql(table, name, columns, unique=unique)))
        except DBAPIError as exc:  # noqa: BLE001 - 只吃「本来就不在」，其余原样上抛
            if not _missing_index(exc):
                raise
            conn.execute(text(add_index_sql(table, name, columns, unique=unique)))
    log.debug("%s 上的索引 %s 已按本次定义重建", table, name)


def apply_statement(conn: Any, statement: str, *, logger: Any = None) -> Optional[bool]:
    """在一条已开的连接上执行一条建表/建索引语句。

    建表语句原样下发：语句本身已经是 MySQL 口径，幂等靠语句里自带的 ``IF NOT EXISTS`` 子句，
    不再先查一遍表在不在。建索引语句转成 :func:`rebuild_index`（按本次定义原子重建）。
    """
    head = str(statement).strip()
    spec = index_statement_spec(head)
    if spec is None:
        conn.execute(text(head))
        return None
    table, name, columns, unique = spec
    rebuild_index(conn, table, name, columns, unique=unique, logger=logger)
    return None


def apply_statements(conn: Any, statements: Sequence[str], *, logger: Any = None) -> None:
    """在一条已开的连接上把一批语句建起来：按声明顺序逐条下发。"""
    for statement in statements:
        apply_statement(conn, statement, logger=logger)


def ensure_schema(statements: Sequence[str], engine: Any = None) -> Any:
    """把建表语句应用到目标引擎；同一引擎 + 同一批语句只执行一次。

    记账只为省掉「每个请求都把同一批 DDL 再发一遍」：第一次真的建，之后同进程内的调用直接返回。
    换进程或换引擎就是新的一段，按语句里的 ``IF NOT EXISTS`` 与索引重建再来一遍。
    """
    target = engine if engine is not None else get_engine()
    statements_key = tuple(statements)
    with _schema_lock:
        # 记账只是省掉重复 DDL 的优化，不参与正确性。``target`` 不保证可弱引用
        # （``__slots__`` 壳对象、内置标量、按身份哈希不足的替身），弱字典对这类对象
        # 读不到也写不进 —— 一律走「不记账」的降级路径，每次照常下发。
        # 为什么不记账也不会重复建表：表语句自带 ``IF NOT EXISTS``，索引走单条原子重建
        # （见 :func:`rebuild_index`），同一批语句重发是幂等的；反倒是让字典抛出的
        # ``TypeError`` 穿出去，会把一次「DDL 已经跑完、表已经建好」的调用报成硬失败。
        try:
            done = _schema_ready.get(target)
        except TypeError:
            done = None
        if done is not None and statements_key in done:
            return target
        with target.begin() as conn:
            apply_statements(conn, statements)
        if done is None:
            done = set()
            try:
                _schema_ready[target] = done
            except TypeError:
                # 不可弱引用：这一次不记账，下次照常下发（同上，幂等）
                pass
        done.add(statements_key)
    return target


class SchemaReflectionError(RuntimeError):
    """读不到库结构。与「这张表/这一列确实不存在」是两回事：前者必须停手报错。"""


#: ``read_structure`` 的 ``absent`` 缺省值：没传就表示调用方不认「表不存在」这个答案。
_UNSET = object()


def read_structure(read: Callable[[], Any], what: str, *, absent: Any = _UNSET) -> Any:
    """跑一次反射，把两种失败分开。

    ``NoSuchTableError`` 是「这张表确实不存在」的正常信号，不是「读不到」：调用方传了
    ``absent`` 就交回它，不抛异常。其余异常（连接断、权限不足、驱动错）一律抛
    :class:`SchemaReflectionError`——fail-closed 不退化，绝不把「读不到」变成「没有」。
    """
    try:
        return read()
    except NoSuchTableError as exc:
        if absent is _UNSET:
            raise SchemaReflectionError(
                f"读取{what}失败（不是「没有」）：{type(exc).__name__}: {exc}"
            ) from exc
        return absent
    except Exception as exc:  # noqa: BLE001 - 驱动异常类型随方言变，统一成同一种错误往上抛
        raise SchemaReflectionError(f"读取{what}失败（不是「没有」）：{type(exc).__name__}: {exc}") from exc


def table_names(conn: Any) -> set:
    """当前库里的表名集合：走 SQLAlchemy 反射，与方言无关。"""
    names = read_structure(lambda: inspect(conn).get_table_names(), "表名集合")
    return {str(name) for name in names}


def table_exists(conn: Any, name: str) -> bool:
    """某张表是否存在；表确实不存在答 ``False``，库结构读不到仍抛错。

    建表前的存在性判断走这里：首次初始化时表本来就没有，那是正常答案，
    不能让调用方把它当成「反射失败」而中断启动。只认表——同名视图不算「已存在」，
    与反射的 ``get_table_names`` 同一口径。
    """
    return str(name) in table_names(conn)


def column_names(conn: Any, table: str) -> List[str]:
    """某张表的列名，按定义顺序；表确实不存在答空表，库结构读不到直接抛错。"""
    columns = read_structure(
        lambda: inspect(conn).get_columns(table), f"{table} 的列", absent=[]
    )
    return [str(item["name"]) for item in columns]


def index_names(conn: Any, table: str) -> List[str]:
    """某张表已建的索引名；表确实不存在答空表，库结构读不到直接抛错。"""
    indexes = read_structure(
        lambda: inspect(conn).get_indexes(table), f"{table} 的索引", absent=[]
    )
    return [str(item["name"]) for item in indexes]


def database_size_bytes(engine: Any) -> int:
    """整库占用字节数：汇总本库各表的数据长度与索引长度（MySQL 的 information_schema）。"""
    try:
        with engine.begin() as conn:
            total = conn.execute(
                text(
                    "SELECT COALESCE(SUM(data_length + index_length), 0) "
                    "FROM information_schema.tables WHERE table_schema = DATABASE()"
                )
            ).scalar()
            return int(total or 0)
    except Exception:  # noqa: BLE001 - 读不到库体积不影响健康面板其余读数
        return 0


def replace_day_rows(
    table: str,
    trade_date: str,
    rows: Iterable[Mapping[str, Any]],
    columns: Sequence[str],
    engine: Any = None,
) -> int:
    """先删同一交易日的旧行再逐行写入，保证重跑不堆积；列名由调用方声明。"""
    target = engine if engine is not None else get_engine()
    items = list(rows)
    statement = upsert_sql(table, columns)
    with target.begin() as conn:
        conn.execute(
            text(f"DELETE FROM {table} WHERE trade_date = :trade_date"),
            {"trade_date": str(trade_date)},
        )
        for row in items:
            payload: Dict[str, Any] = {name: row.get(name) for name in columns}
            payload["trade_date"] = str(row.get("trade_date") or trade_date)
            conn.execute(text(statement), payload)
    return len(items)


def fetch_all(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> List[Dict[str, Any]]:
    """按 SQL 取多行，列名即字典键；供各模块复用，避免各自重写读库骨架。"""
    target = engine if engine is not None else get_engine()
    with target.begin() as conn:
        result = conn.execute(text(sql), dict(params or {}))
        return [dict(row._mapping) for row in result]


def fetch_one(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> Optional[Dict[str, Any]]:
    """按 SQL 取单行；无行返回 ``None``。"""
    rows = fetch_all(sql, params=params, engine=engine)
    return rows[0] if rows else None


def execute(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> int:
    """执行一条写语句，返回影响行数。"""
    target = engine if engine is not None else get_engine()
    with target.begin() as conn:
        return int(conn.execute(text(sql), dict(params or {})).rowcount or 0)


def insert_row(table: str, row: Mapping[str, Any], columns: Sequence[str], engine: Any = None) -> Optional[int]:
    """按声明列插入一行，返回自增主键。"""
    names = [name for name in columns if name in row]
    placeholders = ", ".join(f":{name}" for name in names)
    statement = f"INSERT INTO {table} ({quote_columns(names)}) VALUES ({placeholders})"
    payload = {name: row.get(name) for name in names}
    target = engine if engine is not None else get_engine()
    with target.begin() as conn:
        result = conn.execute(text(statement), payload)
        return getattr(result, "lastrowid", None)


def update_row(
    table: str,
    values: Mapping[str, Any],
    where: Mapping[str, Any],
    engine: Any = None,
) -> int:
    """按等值条件更新一行或多行，返回影响行数；条件或列集为空一律拒绝。

    两条空集都会拼出残缺语句：没有 ``values`` 是 ``SET`` 后面空着，没有 ``where`` 是
    ``WHERE`` 后面空着——后者在别处会静默变成「整表更新」，所以宁可直接报错，不让它执行。
    """
    if not values:
        raise ValueError("update_row 至少要有一个要改的列")
    if not where:
        raise ValueError("update_row 至少要有一个等值条件，否则会更新整表")
    assignments = ", ".join(f"`{name}` = :set_{name}" for name in values)
    conditions = " AND ".join(f"`{name}` = :where_{name}" for name in where)
    payload: Dict[str, Any] = {f"set_{name}": value for name, value in values.items()}
    payload.update({f"where_{name}": value for name, value in where.items()})
    return execute(f"UPDATE {table} SET {assignments} WHERE {conditions}", payload, engine=engine)


#: 中国市场墙钟：UTC+8，无夏令时。用固定偏移而不是 ``ZoneInfo``，避免 slim 镜像缺 tzdata。
CHINA_TZ = timezone(timedelta(hours=8))


def china_now_stamp() -> str:
    """当前中国市场墙钟，格式与 ``TIMESTAMP(6)`` 入参一致。

    新鲜度阈值来自交易日/收盘后的中国市场时点，写库也用同一口径；不依赖宿主机进程时区。
    """
    return datetime.now(CHINA_TZ).strftime("%Y-%m-%d %H:%M:%S.%f")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def load_json(raw: Any) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_json_row(
    row: Mapping[str, Any],
    *,
    label: str,
    logger: Any,
    column: str = "payload_json",
) -> Dict[str, Any]:
    """解一行里的 JSON 列；正文坏掉先落一条 WARNING，再返回空表。

    与 :func:`load_json` 的区别只有留痕：这里必须让人一眼分得清「没有这一行」
    与「这一行坏了」——坏行只回空表不留日志，会让读端每次请求都悄悄重算全量。
    """
    marker = (
        f"快照 computed_at={row.get('computed_at') or '—'}"
        f" / trade_date={row.get('trade_date') or '—'}"
    )
    try:
        decoded = json.loads(row.get(column) or "")
    except (TypeError, ValueError) as exc:
        logger.warning(
            "%s正文解码失败（非「没有快照」），已降级为接口现场重算：%s，异常=%s",
            label,
            marker,
            type(exc).__name__,
        )
        return {}
    if not isinstance(decoded, dict) or not decoded:
        logger.warning(
            "%s正文不是可用对象（非「没有快照」），已降级为接口现场重算：%s，正文类型=%s",
            label,
            marker,
            type(decoded).__name__,
        )
        return {}
    return decoded
