#!/usr/bin/env python3
"""生成 ``sql/init.sql``：把底座 ORM 表与各模块声明的建表语句合成一份 MySQL 8.x 建库脚本。

真源有两处，脚本只做导出，不另立一份列清单：
  1. ``api/database.py`` 的 ``Base.metadata``（分析报告、用户、令牌等底座表）；
  2. 各模块模块级的 ``DDL`` 常量（运营端、融合层、调度状态、用户层开关）。

模块声明的那一端直接写 MySQL 语法（键列写 ``VARCHAR(191)``、自增写 ``AUTO_INCREMENT``、
大对象列不带字面量默认值），脚本原样导出，不再做任何方言翻译。导出只补两件事：把模块里的
``CREATE INDEX`` 语句并成建表语句里的 ``KEY`` 子句（MySQL 没有建索引的 ``IF NOT EXISTS``），
以及表尾声明 utf8mb4 字符集。底座 ORM 表由 SQLAlchemy 按 MySQL 方言编译，语义与模块声明同一条路。

用法：
  .venv/bin/python scripts/gen_sql_init.py            写文件
  .venv/bin/python scripts/gen_sql_init.py --count    只打印表数量
  .venv/bin/python scripts/gen_sql_init.py --check    逐表核对列（含类型）与键：表数一样但列、列类型或索引变了也算漂移
  .venv/bin/python scripts/gen_sql_init.py --check --target 其它.sql   核对指定脚本

``--check`` 的退出码：0 一致、1 有漂移、2 目标脚本解析不了（不会抛栈，也不会当成漂移糊过去）；
产物里出现导不进 MySQL 的形态时退出码 3（例如 LONGTEXT 列参与键），错误点名表.列；
导入应用模块失败（ImportError、SyntaxError、AttributeError、驱动错误等）退出码 4，
只打一行可读原因，不让 Python traceback 直接甩给运维。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import MetaData  # noqa: E402
from sqlalchemy.dialects import mysql  # noqa: E402
from sqlalchemy.schema import CreateTable  # noqa: E402

from admin import sqlfile  # noqa: E402  —— 与运营端建表核对同一份解析器

TARGET = ROOT / "sql" / "init.sql"
DIALECT = mysql.dialect()


#: 表分组：组名 → 取语句的模块（顺序即文件里的先后）。
DDL_MODULES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("运营端基础与配置", ("admin.store", "admin.accounts_schema", "admin.billing_schema",
                          "admin.wallet_schema", "admin.realname_schema", "admin.ops_schema")),
    ("融合层投研", ("fusion.config.registry", "fusion.longhubang.fetch", "fusion.longhubang.score",
                    "fusion.picker.repository", "fusion.picker.industry_map_store",
                    "admin.quota_store", "fusion.review.snapshot", "fusion.portfolio.job",
                    "fusion.sector.heat", "fusion.trading.audit", "fusion.activity.snapshot",
                    "fusion.monitor.watch", "fusion.monitor.alert", "fusion.news.collector",
                    "fusion.news.topic", "fusion.news.alert", "fusion.news.scheduler",
                    "fusion.macro.snapshot", "fusion.macro.scheduler",
                    "fusion.market.daily_store", "fusion.market.backfill",
                    "fusion.market.snapshot_store")),
    ("调度与用户层开关", ("scheduler.fusion_dispatch", "api.database")),
)

#: 种子：只保留配置类必需行；没有行就什么都插不进来。
SEEDS: Tuple[Tuple[str, str], ...] = (
    (
        "维护模式单行状态（固定 id=1，运行期由运营端改写；updated_at 取导入那一刻的 UTC 时刻）",
        "INSERT INTO maintenance_state (id, enabled, updated_at) "
        "VALUES (1, 0, DATE_FORMAT(UTC_TIMESTAMP(6), '%Y-%m-%dT%H:%i:%s.%f+00:00')) "
        "ON DUPLICATE KEY UPDATE enabled = enabled",
    ),
)

STATEMENT_START = ("CREATE TABLE", "CREATE INDEX", "CREATE UNIQUE INDEX")

#: 建索引语句：拆成索引名、表名与列清单三截，用来还原成 MySQL 的 KEY 子句。
CREATE_INDEX_HEAD = re.compile(
    r"^CREATE\s+(?P<unique>UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"[`\"]?(?P<name>[A-Za-z_][A-Za-z0-9_]*)[`\"]?\s+ON\s+"
    r"[`\"]?(?P<table>[A-Za-z_][A-Za-z0-9_]*)[`\"]?\s*\((?P<columns>[^)]*)\)",
    re.IGNORECASE,
)

#: 生成结果里不许出现的形态：带字面量 DEFAULT 的大对象列。行首是列名，故只认独立的类型词。
#: 类型词按 TEXT 家族与 BLOB 家族的每一档宽度写全：只写 ``TEXT`` 的话，前面的整词边界会把
#: ``LONGTEXT``/``MEDIUMTEXT``/``TINYTEXT``/``LONGBLOB`` 一起挡在外面，而 MySQL 8 对它们同样
#: 报 1101，红线却抓不到。表达式默认值（``DEFAULT (表达式)``）在 MySQL 8.0.13 起合法，不算命中。
TEXT_FAMILY = r"TINYTEXT|TEXT|MEDIUMTEXT|LONGTEXT|TINYBLOB|BLOB|MEDIUMBLOB|LONGBLOB|JSON"
TEXT_DEFAULT = re.compile(rf"(?<![A-Za-z0-9_])(?:{TEXT_FAMILY})[^,)]*DEFAULT(?!\s*\()", re.IGNORECASE)

def ddl_statements(module_name: str) -> List[str]:
    """取某模块声明的 CREATE TABLE / CREATE INDEX 语句。"""
    module = __import__(module_name, fromlist=["_"])
    found: List[str] = []
    for attribute, value in vars(module).items():
        if attribute.startswith("_"):
            continue
        texts: List[str] = []
        if isinstance(value, str):
            texts = [value]
        elif isinstance(value, (tuple, list)) and all(isinstance(item, str) for item in value):
            texts = list(value)
        for text in texts:
            for statement in sqlfile.split_statements(text):
                if statement.upper().startswith(STATEMENT_START):
                    found.append(statement)
    return found


def index_clauses(module_name: str) -> Dict[str, List[str]]:
    """某模块 DDL 里的 ``CREATE [UNIQUE] INDEX`` 语句，还原成「表名 → 建表语句里的 KEY 子句」。"""
    clauses: Dict[str, List[str]] = {}
    for statement in ddl_statements(module_name):
        match = CREATE_INDEX_HEAD.match(statement)
        if not match:
            continue
        columns = ", ".join(
            f"`{part.strip().strip('`')}`"
            for part in match.group("columns").split(",")
            if part.strip()
        )
        keyword = "UNIQUE KEY" if match.group("unique") else "KEY"
        clauses.setdefault(match.group("table"), []).append(
            f"  {keyword} `{match.group('name')}` ({columns})"
        )
    return clauses


def all_index_clauses() -> Dict[str, List[str]]:
    """全仓的建索引语句按表名归好：各模块 DDL 里的 ``CREATE [UNIQUE] INDEX`` 都算。

    同名索引只留一条，模块换个顺序也得出同一份结果；这些子句最后并进对应表的建表语句。
    """
    modules: List[str] = [module for _label, group in DDL_MODULES for module in group]
    merged: Dict[str, List[str]] = {}
    for module_name in modules:
        for table, clauses in index_clauses(module_name).items():
            known = merged.setdefault(table, [])
            for clause in clauses:
                if clause not in known:
                    known.append(clause)
    return merged


def collect() -> Tuple[List[Tuple[str, List[str]]], List[Tuple[str, List[str]]]]:
    """返回（底座表分组, 语句分组）：底座表直接用 ORM 定义，其余是各模块声明的建表语句。"""
    from api import database

    base = [table.name for table in database.Base.metadata.sorted_tables]
    groups: List[Tuple[str, List[str]]] = []
    for label, modules in DDL_MODULES:
        statements: List[str] = []
        for module in modules:
            statements.extend(ddl_statements(module))
        groups.append((label, statements))
    return [("底座：报告、用户与自选", base)], groups


def _prepare(table) -> None:
    """按 MySQL 的口径补两条 ORM 定义里没写明的东西：主键列显式 NOT NULL，整表声明字符集。

    MySQL 会替人把主键补成 NOT NULL，但那不是写下来的约束；建库脚本里必须自己写明。
    """
    for column in table.columns:
        if column.primary_key:
            column.nullable = False
    table.dialect_options["mysql"]["default_charset"] = "utf8mb4"


class SqlShapeError(RuntimeError):
    """编译出来的建表语句形态超出预期，索引子句插不进去。"""


def split_column_list(body: str, table_name: str) -> Tuple[str, str]:
    """编译产物切成（列清单正文, 收尾）两段，索引子句插在两段之间。

    收尾一律按括号配对定位：从表体那个左括号数到配对的右括号，才是列清单的终点。
    按「最后一个换行右括号」去找会被表选项里单独成行的右括号骗到；
    左括号取「不在引号里的第一个」，括号计数也跳过引号里的内容，带括号的表名与
    ``DEFAULT ')'`` 这类字面量都不会把位置带偏；配不上就报错停下。
    """
    open_at = sqlfile.first_unquoted(body, "(")
    close_at = sqlfile.paired_paren(body, open_at) if open_at >= 0 else -1
    if close_at < 0:
        raise SqlShapeError(
            f"{table_name} 的建表语句里定位不到列清单的收尾括号，索引子句无处插入：{body[:80]}"
        )
    head = body[:close_at].rstrip()
    return head, body[len(head):]


def render(table, extra_clauses: Optional[Iterable[str]] = None) -> str:
    """一条底座 ORM 表编译成 MySQL 建表语句；索引并进语句，重复导入不会因索引同名而失败。

    ``extra_clauses`` 是运行时迁移补的索引子句：ORM 定义里没有的索引也从这里并进来，
    同一张表两种来源合成一条建表语句，同名索引只留一条。

    在副本上改：传进来的表可能是 live metadata 里的对象，就地改可空性会把副作用留在进程里。
    """
    table = table.to_metadata(MetaData())
    _prepare(table)
    body = str(CreateTable(table, if_not_exists=True).compile(dialect=DIALECT))
    clauses = []
    seen = set()
    for index in sorted(table.indexes, key=lambda item: item.name):
        columns = ", ".join(f"`{column.name}`" for column in index.columns)
        keyword = "UNIQUE KEY" if index.unique else "KEY"
        clauses.append(f"  {keyword} `{index.name}` ({columns})")
        seen.add(index.name)
    for clause in extra_clauses or ():
        name = clause.split("`")[1] if "`" in clause else ""
        if name in seen:
            continue
        seen.add(name)
        clauses.append(clause)
    if clauses:
        head, tail = split_column_list(body, table.name)
        body = head + ",\n" + ",\n".join(clauses) + tail
    return body.rstrip() + ";"


def render_declared(statement: str, extra_clauses: Optional[Iterable[str]] = None) -> str:
    """一条模块声明按原样落进脚本：表尾补字符集，模块里的建索引语句并成 ``KEY`` 子句。

    声明本身就是 MySQL 口径，这里一个字都不翻译：脚本里的列、类型与键逐字等于运行时下发的那条
    语句，两条路不可能各盖一套。``extra_clauses`` 是同一模块里 ``CREATE INDEX`` 语句还原出来的
    子句——MySQL 没有建索引的 ``IF NOT EXISTS``，索引并进建表语句才能真正重复导入。

    一条列一行、列定义用制表符缩进（与底座表同一版式）：``sqlfile.split_statements`` 交出来的
    语句已经压成单行，导出的脚本按列再展开，这份文件是给人读与给运维导入用的。
    """
    body = str(statement).strip()
    name, items = sqlfile.table_items(body)
    if name is None:
        raise SqlShapeError(f"不是一条建表语句，无法导出：{body[:80]}")
    open_at = body.index("(")
    head = body[:open_at].rstrip()
    clauses: List[str] = []
    seen = set()
    for clause in extra_clauses or ():
        key = clause.split("`")[1] if "`" in clause else ""
        if key in seen:
            continue
        seen.add(key)
        clauses.append(clause.strip())
    rendered = ["\t" + item.strip() for item in items] + ["  " + clause for clause in clauses]
    return head + " (\n" + ",\n".join(rendered) + "\n)DEFAULT CHARSET=utf8mb4;"


#: 键/约束子句里的列清单：括号里就是参与这个键的列。
KEY_COLUMNS_RE = re.compile(r"\(([^)]*)\)")


def longtext_key_columns(text: str) -> List[str]:
    """声明成 LONGTEXT 又参与键的列，逐条点名表.列。

    MySQL 不接受无前缀的大对象索引（建表报 1170）：这样的脚本写得出来、导不进去。
    以前这条判据落在「反射后还原 LONGTEXT」那一步，现在声明直接进脚本，判据改成读脚本本身。
    """
    statements = [s for s in sqlfile.split_statements(text) if s.upper().startswith("CREATE")]
    tables, indexes, clauses_found = sqlfile.shape(statements)
    keyed: Dict[str, set] = {}
    for table, clauses in clauses_found.items():
        for clause in clauses:
            if clause.upper().startswith("CHECK"):
                continue
            found = KEY_COLUMNS_RE.search(clause)
            if found is None:
                continue
            keyed.setdefault(table, set()).update(
                part.strip().strip("`").lower() for part in found.group(1).split(",") if part.strip()
            )
    for table, _name, columns, _unique in indexes:
        keyed.setdefault(table, set()).update(str(column).strip("`").lower() for column in columns)
    problems: List[str] = []
    for table, columns in tables.items():
        for name, definition in columns:
            if not definition.upper().startswith("LONGTEXT"):
                continue
            if name.lower() in keyed.get(table, set()):
                problems.append(
                    f"{table}.{name} 声明成 LONGTEXT，它同时参与索引：MySQL 不接受无前缀的大对象"
                    f"索引（建表报 1170），生成出来的脚本导入即死。请改声明：把它换成可做键的类型，"
                    f"或把索引前缀长度写进索引定义"
                )
    return problems


def build() -> Tuple[str, int]:
    """生成建库脚本全文与表数量，调用方按二元组解包。"""
    base_groups, groups = collect()
    (base_group,) = base_groups
    extras = all_index_clauses()
    from api import database

    lines: List[str] = [
        "-- 投研库建库脚本：MySQL 8.x，表字符集一律 utf8mb4，字符序取库默认值。",
        "-- 由 scripts/gen_sql_init.py 从 ORM 表定义与各模块建表语句导出。",
        "-- 建表带 IF NOT EXISTS，种子行幂等，整份脚本可重复导入。",
        "",
        "SET NAMES utf8mb4;",
        "",
    ]
    total = 0
    lines.append("-- ── 底座：报告、用户与自选 ──")
    for name in base_group[1]:
        table = database.Base.metadata.tables[name]
        lines.append(render(table, extra_clauses=extras.get(name, ())).rstrip())
        lines.append("")
        total += 1
    for label, statements in groups:
        if not statements:
            continue
        lines.append(f"-- ── {label} ──")
        for statement in statements:
            name, _items = sqlfile.table_items(statement)
            if name is None:
                continue  # 建索引语句已经并进对应表的 KEY 子句
            lines.append(render_declared(statement, extras.get(name, ())).rstrip())
            lines.append("")
            total += 1
    lines.append("-- ── 种子：配置类必需行 ──")
    for comment, statement in SEEDS:
        lines.append(f"-- {comment}")
        lines.append(f"{statement};")
        lines.append("")
    text = "\n".join(lines).rstrip() + "\n"
    text = re.sub(r"\n{3,}", "\n\n", text)
    problems = longtext_key_columns(text)
    if problems:
        raise SqlShapeError("；".join(problems))
    return text, total


def text_defaults(text: str) -> List[str]:
    """生成结果里带 DEFAULT 的 TEXT/BLOB/JSON 列；这类列在 MySQL 8 上一处都不许有。"""
    return [line.strip() for line in text.splitlines() if TEXT_DEFAULT.search(line)]


def table_statements(text: str) -> List[str]:
    """一份建库脚本里的建表语句；种子行与 ``SET NAMES`` 不参与结构比对。"""
    return [
        statement
        for statement in sqlfile.split_statements(text)
        if statement.upper().startswith("CREATE TABLE")
    ]


def script_shape(text: str) -> Tuple[Dict[str, List[Tuple[str, str]]], Dict[str, List[str]]]:
    """一份建库脚本读成（表名 → (列名, 归一化类型), 表名 → 主键/唯一键/KEY 条目）。

    列名与类型一起读出、只切一次、只解析一次：只记列名的话，列类型被改窄（``LONGTEXT`` 改回
    ``TEXT``、``VARCHAR(64)`` 改回 ``VARCHAR(32)``）在核对里看不见。
    """
    tables, _indexes, clauses_found = sqlfile.shape(table_statements(text))
    columns = {
        name: [(column, sqlfile.normalize_type(definition)) for column, definition in found]
        for name, found in tables.items()
    }
    return columns, clauses_found


def shape_of(text: str) -> Dict[str, List[str]]:
    """一份建库脚本读成「表名 → 列名（按定义顺序）」。"""
    columns = script_shape(text)[0]
    return {name: [column for column, _type in found] for name, found in columns.items()}


def clauses_of(text: str) -> Dict[str, List[str]]:
    """一份建库脚本读成「表名 → 主键/唯一键/KEY 条目」。"""
    return script_shape(text)[1]


def drift(
    expected: str,
    actual: str,
    actual_parsed: Optional[Tuple[Dict[str, List[Tuple[str, str]]], Dict[str, List[str]]]] = None,
) -> List[str]:
    """两份脚本的结构差异：表名增减、列名集合与顺序、列类型、键与索引条目，逐条列出。

    ``actual_parsed`` 是 ``script_shape(actual)`` 的结果；已经算好就复用，同一份文件不重复解析。
    列类型按归一化后比对，差异点名到 ``表.列``：类型被改窄是最难靠肉眼发现的那一类。
    """
    problems: List[str] = []
    want, want_clauses = script_shape(expected)
    got, got_clauses = actual_parsed if actual_parsed is not None else script_shape(actual)
    for table in sorted(set(want) - set(got)):
        problems.append(f"多出来的表：{table}（文件里没有）")
    for table in sorted(set(got) - set(want)):
        problems.append(f"文件里多出来的表：{table}（生成器不产出）")
    for table in sorted(set(want) & set(got)):
        want_columns = [name for name, _type in want[table]]
        got_columns = [name for name, _type in got[table]]
        if want_columns != got_columns:
            problems.append(f"{table} 的列不一致：应为 {want_columns}，文件里是 {got_columns}")
            continue
        for (name, want_type), (_same, got_type) in zip(want[table], got[table]):
            if want_type != got_type:
                problems.append(
                    f"{table}.{name} 的列类型不一致：应为 {want_type}，文件里是 {got_type}"
                )
    for table in sorted(set(want_clauses) | set(got_clauses)):
        # 同一张建表语句里的 KEY 子句先后不改变 MySQL 结构（``KEY a`` 与 ``KEY b`` 换个位置，
        # 建出来的表一模一样），所以这里按集合比对：谁先谁后属文件版式，不是结构。增、删、
        # 改名、改列都还在比对范围内。
        if sorted(want_clauses.get(table) or []) != sorted(got_clauses.get(table) or []):
            problems.append(
                f"{table} 的键/索引不一致：应为 {want_clauses.get(table)}，文件里是 {got_clauses.get(table)}"
            )
    return problems


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", action="store_true", help="只打印表数量")
    parser.add_argument("--check", action="store_true", help="逐表核对列（含类型）与键是否与生成器一致")
    parser.add_argument("--target", default=str(TARGET), help="要核对的脚本路径，缺省 sql/init.sql")
    options = parser.parse_args(argv)
    target = Path(options.target)
    try:
        text, total = build()
    except SqlShapeError as exc:
        print(f"生成失败，未产出脚本：{exc}", file=sys.stderr)
        return 3
    except Exception as exc:  # noqa: BLE001 - 导入应用模块失败也是环境问题，给一行可读原因
        print(f"生成失败，未产出脚本：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 4
    bad = text_defaults(text)
    if bad:
        print(
            f"TEXT/BLOB/JSON 列不能带 DEFAULT（MySQL 8 报 1101），命中 {len(bad)} 处：",
            file=sys.stderr,
        )
        for line in bad[:10]:
            print(f"  {line}", file=sys.stderr)
        return 1
    if options.count:
        print(total)
        return 0
    if options.check:
        actual = target.read_text(encoding="utf-8") if target.exists() else ""
        try:
            actual_parsed = script_shape(actual)
            problems = drift(text, actual, actual_parsed)
            in_file = len(actual_parsed[0])
        except sqlfile.SqlTextError as exc:
            print(f"目标脚本无法解析，不做漂移比对：{target}\n  {exc}", file=sys.stderr)
            return 2
        for line in text_defaults(actual):
            problems.append(f"文件里的大对象列带了 DEFAULT：{line}")
        print(f"metadata={total} in_file={in_file} drift={len(problems)}")
        for item in problems[:20]:
            print(f"  {item}")
        return 0 if not problems else 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    print(f"wrote {target} tables={total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
