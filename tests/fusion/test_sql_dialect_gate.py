"""MySQL 8 方言闸：旧方言专有写法一律判红，运行时语句只在真 MySQL 上验一遍。

闸门补的是这一处盲区：``CREATE INDEX IF NOT EXISTS`` 这类写法在宽松的库上全都合法，
只有真 MySQL 才会以 1064（语法错）炸出来——生产 ta-app 的 CrashLoop 就是这么漏过去的。两道闸：

① 静态（每次都跑）：扫 ``fusion/``、``admin/``、``api/``、``scripts/``、``scheduler/`` 的 .py，
   命中旧方言专有写法就点名文件:行号；三族判据：旧方言的建表/加列/写入写法、行级 upsert
   语法（MySQL 只认 ``ON DUPLICATE KEY UPDATE``）、以及手写 SQL 里裸写的保留字标识符
   （``key`` / ``rank`` / ``groups`` 这类，MySQL 8 上不带上反引号就是 1064）；
② 动态（拿到 ``MYSQL_TEST_URL`` 才跑）：把 ``sql/init.sql`` 与运行时建索引语句在真 MySQL 上
   跑一遍、再跑一遍验幂等。没有这个变量就跳过，不假装通过。
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from typing import List

import pytest
from conftest import table_exists
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

BASE = Path(__file__).resolve().parents[2]

#: 参与静态扫描的目录：运行时真正会下发语句的那些（调度侧的 ``fusion_task_state`` 也在这里）。
SCANNED_DIRS = ("fusion", "admin", "api", "scripts", "scheduler")

#: 旧方言专有写法：每一条在 MySQL 8 上都是 1064（语法错），在宽松的库里却是合法的。
LEGACY_DIALECT_ONLY = (
    ("索引 DDL 带 IF NOT EXISTS", re.compile(r"INDEX\s+IF\s+NOT\s+EXISTS", re.IGNORECASE)),
    ("加列带 IF NOT EXISTS", re.compile(r"ALTER\s+TABLE\b[^;'\"\n]*\bIF\s+NOT\s+EXISTS", re.IGNORECASE)),
    ("INSERT OR IGNORE", re.compile(r"INSERT\s+OR\s+IGNORE", re.IGNORECASE)),
    ("INSERT OR REPLACE", re.compile(r"INSERT\s+OR\s+REPLACE", re.IGNORECASE)),
    ("PRAGMA 语句", re.compile(r"PRAGMA\s+`?[A-Za-z_]", re.IGNORECASE)),
)

#: 方言分支豁免名单。全库只剩 MySQL 一种引擎，不再有按方言分流的合法写法，
#: 所以这里是空的——任何一处旧方言写法都直接判红。
DIALECT_SWITCH = {}


def scan(root: Path = BASE) -> List[str]:
    """扫运行时目录，返回命中旧方言写法的 ``文件:行号`` 清单（空表示干净）。"""
    hits: List[str] = []
    for name in SCANNED_DIRS:
        base = root / name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            relative = path.relative_to(root).as_posix()
            allowed = DIALECT_SWITCH.get(relative, ())
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                for label, pattern in LEGACY_DIALECT_ONLY:
                    if label in allowed or not pattern.search(line):
                        continue
                    hits.append(f"{relative}:{number}:{label}: {line.strip()[:120]}")
    return hits


def test_runtime_code_has_no_legacy_dialect_sql():
    """静态闸：运行时目录里不许出现旧方言专有写法，命中就点名文件:行号。"""
    hits = scan()
    assert hits == [], "MySQL 8 上这些写法会报 1064（宽松的库里合法）：\n" + "\n".join(hits)


def test_static_gate_catches_a_planted_offender(tmp_path):
    """闸不是空转：种一条 ``CREATE INDEX IF NOT EXISTS`` 与一条 ``INSERT OR REPLACE`` 进去必须被抓到。"""
    planted = tmp_path / "fusion"
    planted.mkdir()
    (planted / "bad.py").write_text(
        'DDL = "CREATE UNIQUE INDEX IF NOT EXISTS uk_probe ON probe(id)"\n'
        'OTHER = "INSERT OR REPLACE INTO probe VALUES (1)"\n',
        encoding="utf-8",
    )
    hits = scan(tmp_path)
    assert any("bad.py:1:索引 DDL 带 IF NOT EXISTS" in item for item in hits), hits
    assert any("bad.py:2:INSERT OR REPLACE" in item for item in hits), hits


def test_allowlist_only_lists_files_that_still_exist():
    """豁免名单不许烂掉：点名的文件得真在，不然红线会悄悄失效。"""
    assert [name for name in DIALECT_SWITCH if not (BASE / name).is_file()] == []


def test_gate_covers_every_runtime_directory():
    """扫描面不许缩水：五个运行时目录（含调度侧）都必须在扫。"""
    assert SCANNED_DIRS == ("fusion", "admin", "api", "scripts", "scheduler")


#: 本卡范围外、已在册的旧方言写法，按「文件 → 行数」钉台账：只许照实调，不许悄悄变多。
#: 它们不是「已收口」，是「已点名」——下一张卡收一条，就把这里的数字往下调一格。
#: 两族都已收口：行级 upsert 那一族早先改为 ``fusion/db.py`` 的 ``upsert_sql``；
#: 建表语句里的 ``INTEGER PRIMARY KEY AUTOINCREMENT`` 在 C-1 一并改成 MySQL 原生的
#: ``INTEGER NOT NULL AUTO_INCREMENT PRIMARY KEY``，这棵树里一处不剩。
#: 栏位留着、数字清零，不是删掉整栏：下面按 token 调 ``_per_file``，空字典等于「一处都不许有」，
#: 将来再冒出一处就立刻判红，不必先把台账改回来。
OPEN_LEGACY_ISMS = {
    "INTEGER PRIMARY KEY AUTOINCREMENT": {},
}


def _per_file(token: str, root: Path = BASE) -> dict:
    """按文件数 token 出现了几行；扫描面与静态闸同一个（五个运行时目录）。"""
    pattern = re.compile(re.escape(token), re.IGNORECASE)
    found = {}
    for name in SCANNED_DIRS:
        base = root / name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            count = sum(
                1
                for line in path.read_text(encoding="utf-8").splitlines()
                if pattern.search(line)
            )
            if count:
                found[path.relative_to(root).as_posix()] = count
    return found


# ─── 判据二、三：行级 upsert 语法与裸写保留字（按 SQL 字符串常量扫，不按行扫） ───────────
#: 只在这些目录里找：运行时真正会下发语句的那些。
#: 以字符串常量为粒度扫，是为了放过注释与 docstring——那两处写「MySQL 不认某语法」是在讲规矩，
#: 不是在写 SQL；按行扫会把说明文字也判红，闸就逼着人不敢解释。
#: 唯一例外：模块/类/函数的第一段字符串（docstring）整体跳过。

#: 旧方言的行级 upsert：MySQL 8 只认 ``ON DUPLICATE KEY UPDATE``，这两种写法原样下发就是 1064。
LEGACY_UPSERT = re.compile(r"\bON\s+CONFLICT\b|\bexcluded\s*\.", re.IGNORECASE)

#: MySQL 8.0 里当列名会 1064 的保留字（``status`` / ``value`` 是 nonreserved，不在此列）。
RESERVED_WORDS = (
    "key", "rank", "order", "groups", "condition", "system", "interval", "usage", "leave",
    "range", "partition", "precision",
)

#: 建表语句里列定义会用的类型词：``key TEXT`` 这种形态才说明它是列名。
COLUMN_TYPES = (
    "TEXT|INTEGER|INT|REAL|VARCHAR|TIMESTAMP|BIGINT|SMALLINT|DECIMAL|NUMERIC|CHAR|"
    "BOOLEAN|DATETIME|JSON|DOUBLE|FLOAT|DATE|BLOB"
)

#: 只认「标识符位置」的形态：``ORDER BY`` 后面那一列是列名，而 ``ORDER`` 当关键字用不算，
#: 所以按形态逐个列，不按词一刀切。``status`` / ``value`` 这类 nonreserved 关键字不在判据里——
#: 加不加反引号两边的库都收，算进来会把这棵树里几十处既有写法一次性判红，却换不来方言收益。
IDENTIFIER_CONTEXTS = (
    r"\bSELECT\s+(?:DISTINCT\s+)?{word}\s*(?:,|FROM\b|AS\b)",   # 选择列表第一项
    r",\s*{word}\s*(?:,|FROM\b|AS\b)",                            # 选择列表后续项
    r"\(\s*{word}\s*[,)]",                                          # 写入列清单
    r",\s*{word}\s*[,)]",                                            # 列清单尾项
    r"\bWHERE\s+{word}\s*(?:=|IN\b|LIKE\b|<|>)",                  # 谓词
    r"\bAND\s+{word}\s*(?:=|IN\b|LIKE\b|<|>)",
    r"\bSET\s+{word}\s*=",                                          # UPDATE 的赋值
    r",\s*{word}\s*=",
    r"\bBY\s+{word}\s*(?:ASC|DESC|,|LIMIT\b)",                     # ORDER BY / GROUP BY 的列
    r"(?:\(|,)\s*{word}\s+(?:" + COLUMN_TYPES + r")\b",           # 建表语句的列定义
)

#: 裸写保留字的台账，按「文件 → 词 → 行数」钉住：多一处就判红。
#: 4 个文件 8 处（``admin/channel_store.py`` 的 ``key`` 1 处、``fusion/longhubang/score.py``
#: 的 ``rank`` 3 处、``fusion/news/topic.py`` 的 ``rank`` 2 处、``fusion/sector/heat.py``
#: 的 ``rank`` 2 处）已经全部改走 ``fusion/db.py`` 的 ``quote_ident()``，所以这里是空字典：
#: 结构留着不放宽，将来再冒出一处裸写就直接判红，不必先把台账改回来。
OPEN_RESERVED_ISMS: dict = {}

#: 钉住不扫的地方：闸自己会写这些字符串，依赖目录里的第三方代码也不归我们管。
SKIPPED_PARTS = (".venv", "node_modules", "__pycache__", ".git")
GATE_FILE = Path(__file__).resolve()


def _candidate_files(root: Path) -> List[Path]:
    """参与扫描的文件：运行时目录下的 .py，排除依赖目录与闸自己。"""
    found: List[Path] = []
    for name in SCANNED_DIRS:
        base = root / name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if any(part in SKIPPED_PARTS for part in path.parts):
                continue
            if path.resolve() == GATE_FILE:
                continue
            found.append(path)
    return found


def _docstring_ids(tree: ast.AST) -> set:
    """模块 / 类 / 函数第一段字符串的 id：docstring 里的说明文字不参与判据。"""
    ids = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", None) or []
        if not body:
            continue
        first = body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
            if isinstance(first.value.value, str):
                ids.add(id(first.value))
    return ids


def _sql_strings(path: Path) -> List[tuple]:
    """文件里可能被当成 SQL 下发的字符串：（行号, 文本）。f-string 取其中的文本片段。"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return []
    skip = _docstring_ids(tree)
    joined_children = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for item in node.values:
                if isinstance(item, ast.Constant):
                    joined_children.add(id(item))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in skip or id(node) in joined_children:
                continue
            found.append((node.lineno, node.value))
        elif isinstance(node, ast.JoinedStr):
            parts = [
                item.value
                for item in node.values
                if isinstance(item, ast.Constant) and isinstance(item.value, str)
            ]
            if parts:
                found.append((node.lineno, " ".join(parts)))
    return found


def _masked(text: str) -> str:
    """把反引号里已经加引号的标识符挖空：剩下的才是裸写。"""
    return re.sub(r"`[^`]*`", lambda match: " " * len(match.group(0)), text)


def scan_legacy_upsert(root: Path = BASE) -> List[str]:
    """行级 upsert 语法命中清单（空表示干净）。"""
    hits: List[str] = []
    for path in _candidate_files(root):
        relative = path.relative_to(root).as_posix()
        for number, text in _sql_strings(path):
            if LEGACY_UPSERT.search(text):
                hits.append(f"{relative}:{number}:旧方言专有 upsert 语法: {text.strip()[:120]}")
    return hits


def reserved_identifier_counts(root: Path = BASE) -> dict:
    """裸写保留字的台账读数：``{文件: {词: 行数}}``；同一行同一个词只算一次。"""
    counts: dict = {}
    for path in _candidate_files(root):
        relative = path.relative_to(root).as_posix()
        seen = set()
        for number, text in _sql_strings(path):
            masked = _masked(text)
            for word in RESERVED_WORDS:
                for template in IDENTIFIER_CONTEXTS:
                    if re.search(template.format(word=word), masked, re.IGNORECASE):
                        seen.add((number, word))
        for number, word in seen:
            counts.setdefault(relative, {}).setdefault(word, 0)
            counts[relative][word] += 1
    return counts


def scan_reserved_identifiers(root: Path = BASE) -> List[str]:
    """裸写保留字的命中清单，点名 ``文件:行号:词``。"""
    hits: List[str] = []
    for path in _candidate_files(root):
        relative = path.relative_to(root).as_posix()
        seen = set()
        for number, text in _sql_strings(path):
            masked = _masked(text)
            for word in RESERVED_WORDS:
                for template in IDENTIFIER_CONTEXTS:
                    if re.search(template.format(word=word), masked, re.IGNORECASE):
                        seen.add((number, word))
        for number, word in sorted(seen):
            hits.append(f"{relative}:{number}:{word}")
    return hits


def test_runtime_code_has_no_legacy_upsert_syntax():
    """静态闸：手写 SQL 里不许出现旧方言专有的行级 upsert 语法。"""
    hits = scan_legacy_upsert()
    assert hits == [], (
        "MySQL 8 只认 ON DUPLICATE KEY UPDATE，这两种写法原样下发就是 1064：\n" + "\n".join(hits)
    )


def test_bare_reserved_identifiers_do_not_grow():
    """静态闸：手写 SQL 里裸写的保留字标识符必须与台账一致，多一处就判红。"""
    found = reserved_identifier_counts()
    assert found == OPEN_RESERVED_ISMS, (
        "裸写保留字的清单与台账不一致（MySQL 8 上不加上反引号就是 1064）：\n"
        f"实际：{found}\n台账：{OPEN_RESERVED_ISMS}\n"
        f"逐条：{scan_reserved_identifiers()}"
    )


def test_reserved_ledger_only_lists_files_that_exist():
    """豁免名单不许烂掉：点名的文件得真在，不然红线会悄悄失效。"""
    assert [name for name in OPEN_RESERVED_ISMS if not (BASE / name).is_file()] == []


def test_static_gate_catches_planted_upsert_syntax_and_reserved_words(tmp_path):
    """闸不是空转：种一条行级 upsert、一条裸写 key、一条裸写 rank，必须逐个被抓到。"""
    planted = tmp_path / "fusion"
    planted.mkdir()
    (planted / "bad.py").write_text(
        '"""说明：本文件故意写坏，用来证明闸不是空转。"""\n'
        'UPSERT = "INSERT INTO probe (a) VALUES (1) ON CONFLICT(a) DO UPDATE SET a = excluded.a"\n'
        'RESERVED = "SELECT key, value FROM admin_config WHERE key = :key"\n'
        'RANKED = "SELECT score, rank FROM fusion_longhubang_score ORDER BY rank ASC"\n',
        encoding="utf-8",
    )
    upserts = scan_legacy_upsert(tmp_path)
    assert any("bad.py:2:旧方言专有 upsert 语法" in item for item in upserts), upserts
    reserved = scan_reserved_identifiers(tmp_path)
    assert "fusion/bad.py:3:key" in reserved, reserved
    assert "fusion/bad.py:4:rank" in reserved, reserved


def test_docstring_explaining_the_rule_is_not_flagged(tmp_path):
    """docstring 里讲「两边写法不同」不算写 SQL：否则闸会逼着人不敢解释自己。"""
    planted = tmp_path / "fusion"
    planted.mkdir()
    (planted / "note.py").write_text(
        '"""这里讲清楚：MySQL 不认 ON CONFLICT … DO UPDATE 与 excluded. 这两样，别照抄。"""\n'
        'PLAIN = "SELECT id FROM probe"\n',
        encoding="utf-8",
    )
    assert scan_legacy_upsert(tmp_path) == []
    assert scan_reserved_identifiers(tmp_path) == []


def test_known_open_legacy_isms_do_not_grow():
    """台账闸：本卡范围外的两族写法已逐文件点名，多一处就判红（收一处要同步把台账调下来）。"""
    for token, baseline in OPEN_LEGACY_ISMS.items():
        assert _per_file(token) == baseline, f"{token} 的台账与代码不一致：{_per_file(token)}"


# ─── 判据四：SQL 里的变量拼列 ──────────────────────────────────────────────
#: 前三条判据都以「字符串常量」为粒度，扫不到 ``f"SELECT {', '.join(COLUMNS)} FROM t"``——
#: 列名是在运行时拼进语句的，静态看只有一个 join 调用。线上 ``GET /v1/fusion/sector/rotation``
#: 的 500 就落在这个盲区里：``COLUMNS`` 里有 ``rank``（MySQL 8.0 保留字），``', '.join`` 拼出来
#: 没有反引号，整条语句 1064。
#:
#: 本条判据只认「在 SQL 语句里用逗号连接拼一项列表」这一种形态，再按被拼的每一项分类：
#: 占位符（``:name``）、已加引号的标识符（```name```）、字面量/表达式（``'全市场' AS symbol``、
#: ``COALESCE(SUM(CASE …)) AS day_0``）、SET 赋值（``name = :set_name``）都放过；
#: 拼的是裸列名就判红——列清单必须走 ``fusion/db.py`` 的 ``quote_columns()``，
#: 单个列名必须走 ``quote_ident()``。

#: SQL 语句头：出现在 f-string 的静态片段里，就按「会下发的语句」判。
SQL_STATEMENT_HEAD = re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE|REPLACE|CREATE|ALTER)\b", re.IGNORECASE)

#: 裸标识符：被拼的每一项长这样，说明它是列名，必须加反引号。
BARE_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: 会自己加引号或产出占位符/字面量的函数：它们拼出来的项不必再加工。
QUOTING_CALLS = ("quote_ident",)
VALUE_CALLS = ("str", "int", "float", "repr")

#: 往列表里塞元素的两种写法：``X.append(...)`` 与 ``X = [...]`` / ``X.extend(...)``。
LIST_METHODS = ("append", "extend")


def _static_text(node: ast.AST) -> "str | None":
    """节点里的静态文本（常量或 f-string 的静态片段）；取不到返回 None。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            item.value for item in node.values if isinstance(item, ast.Constant) and isinstance(item.value, str)
        )
    return None


def _called_name(node: ast.AST) -> str:
    """调用点的函数名（``quote_ident`` / ``db.quote_ident`` 都取 ``quote_ident``）；不是调用返回空串。"""
    if not isinstance(node, ast.Call):
        return ""
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _item_is_safe(node: ast.AST) -> bool:
    """被拼的这一项是否已经安全：占位符、已加引号、字面量/表达式、SET 赋值。

    只有「拼出来就是一串裸列名」的项才判红，所以这里认的是形态：
    ``:name`` 占位符、```name``` 已加引号、``COALESCE(SUM(CASE …)) AS day_0`` 这类表达式、
    ``name = :set_name`` 这类赋值都不必再加引号；反过来，纯列名（常量文本是 ``rank`` 这种，
    或干脆是个没有静态文本的表达式）都不安全。
    """
    text = _static_text(node)
    if text is not None:
        stripped = text.strip()
        if not stripped:
            return False
        return not BARE_IDENTIFIER.match(stripped)
    if isinstance(node, ast.IfExp):
        return _item_is_safe(node.body) and _item_is_safe(node.orelse)
    return _called_name(node) in QUOTING_CALLS + VALUE_CALLS


def _literal_sequence(tree: ast.AST) -> dict:
    """模块里 ``NAME = ("a", "b")`` 这类字面量表：名字 → ``("const"|"star"|"other", 值)`` 清单。"""
    table: dict = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        value = node.value
        if not isinstance(value, (ast.Tuple, ast.List)):
            continue
        items = []
        for element in value.elts:
            if isinstance(element, ast.Starred):
                items.append(("star", ast.unparse(element.value)))
            elif isinstance(element, ast.Constant) and isinstance(element.value, str):
                items.append(("const", element.value))
            else:
                items.append(("other", ""))
        for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
            if isinstance(target, ast.Name):
                table.setdefault(target.id, items)
    return table


def _resolved_names(node: ast.AST, table: dict, depth: int = 0) -> "list | None":
    """join 的入参能不能解析成「一串字面量名字」；能则返回清单，否则 None。"""
    if not isinstance(node, ast.Name) or depth > 3:
        return None
    items = table.get(node.id)
    if items is None:
        return None
    names: List[str] = []
    for kind, value in items:
        if kind == "const":
            names.append(value)
        elif kind == "star":
            nested = _resolved_names(ast.Name(id=value, ctx=ast.Load()), table, depth + 1)
            if nested is None:
                return None
            names.extend(nested)
        else:
            return None
    return names


def _list_items(tree: ast.AST, name: str) -> List[ast.AST]:
    """``name`` 被塞进去过的那些元素表达式（只看同一文件）。"""
    items: List[ast.AST] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == name
            and node.func.attr in LIST_METHODS
        ):
            items.extend(node.args)
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if not any(isinstance(item, ast.Name) and item.id == name for item in targets):
                continue
            if isinstance(node.value, (ast.Tuple, ast.List)):
                items.extend(node.value.elts)
            else:
                items.append(node.value)
    return items


def _join_argument(node: ast.AST) -> "ast.AST | None":
    """``<分隔符>.join(<入参>)`` 且分隔符里带逗号时返回入参，否则 None。"""
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    if not isinstance(func, ast.Attribute) or func.attr != "join" or not node.args:
        return None
    separator = _static_text(func.value)
    if separator is None or "," not in separator:
        return None
    return node.args[0]


def _join_builds_column_list(argument: ast.AST, tree: ast.AST, table: dict) -> bool:
    """这个 join 拼出来的是不是「一串裸列名」。"""
    if isinstance(argument, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
        return not _item_is_safe(argument.elt)
    names = _resolved_names(argument, table)
    if names is not None:
        return any(BARE_IDENTIFIER.match(name) for name in names)
    if not isinstance(argument, ast.Name):
        return True
    items = _list_items(tree, argument.id)
    if not items:
        return True
    return any(not _item_is_safe(item) for item in items)


def scan_variable_column_joins(root: Path = BASE) -> List[str]:
    """SQL 字符串里用逗号连接拼裸列名的命中清单，点名 ``文件:行号`` 与那段表达式。"""
    hits: List[str] = []
    for path in _candidate_files(root):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        relative = path.relative_to(root).as_posix()
        table = _literal_sequence(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.JoinedStr):
                continue
            statics = " ".join(
                item.value for item in node.values if isinstance(item, ast.Constant) and isinstance(item.value, str)
            )
            if not SQL_STATEMENT_HEAD.search(statics):
                continue
            for item in node.values:
                if not isinstance(item, ast.FormattedValue):
                    continue
                argument = _join_argument(item.value)
                if argument is None or not _join_builds_column_list(argument, tree, table):
                    continue
                hits.append(f"{relative}:{node.lineno}: {ast.unparse(item.value)[:120]}")
    return hits


def test_sql_column_lists_go_through_quote_columns():
    """静态闸：SQL 语句里的列清单不许用 ``', '.join(…)`` 现拼，必须走 ``quote_columns()``。"""
    hits = scan_variable_column_joins()
    assert hits == [], (
        "列名拼进 SQL 前没有加反引号（MySQL 8 上撞保留字就是 1064）：\n"
        + "\n".join(hits)
        + "\n改法：列清单用 fusion/db.py 的 quote_columns()，单个列名用 quote_ident()。"
    )


def test_variable_column_join_gate_catches_a_planted_offender(tmp_path):
    """闸不是空转：种一个 ``f"SELECT {', '.join(COLS)} FROM t"`` 的假文件，必须被抓到。"""
    planted = tmp_path / "fusion"
    planted.mkdir()
    (planted / "bad.py").write_text(
        """STMT = f"SELECT {', '.join(COLS)} FROM probe"
""",
        encoding="utf-8",
    )
    hits = scan_variable_column_joins(tmp_path)
    assert any("bad.py:1" in item and "join(COLS)" in item for item in hits), hits


def test_variable_column_join_gate_accepts_the_sanctioned_forms(tmp_path):
    """反向用例的另一半：放了行的那几种形态确实放行，否则闸会靠「全判红」假装有效。"""
    planted = tmp_path / "fusion"
    planted.mkdir()
    (planted / "good.py").write_text(
        """from fusion import db
QUOTED = f"SELECT {db.quote_columns(COLS)} FROM probe"
EACH = f"SELECT {', '.join(db.quote_ident(name) for name in COLS)} FROM probe"
MARKS = f"INSERT INTO probe ({db.quote_columns(COLS)}) VALUES ({', '.join(f':{name}' for name in COLS)})"
""",
        encoding="utf-8",
    )
    assert scan_variable_column_joins(tmp_path) == []


# ─── 动态闸：真 MySQL 8 ────────────────────────────────────────────────────
MYSQL_TEST_URL = os.environ.get("MYSQL_TEST_URL", "")

needs_mysql = pytest.mark.skipif(
    not MYSQL_TEST_URL,
    reason="没有 MYSQL_TEST_URL：跳过真 MySQL 方言闸，不假装通过",
)


def _scratch_mysql(label: str):
    url = make_url(MYSQL_TEST_URL)
    name = f"b1fix10_{label}_{os.getpid()}"
    admin = create_engine(url.set(database=None))
    with admin.begin() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {name}"))
        conn.execute(text(f"CREATE DATABASE {name} CHARACTER SET utf8mb4"))
    return admin, create_engine(url.set(database=name)), name


def _drop(admin, name: str) -> None:
    with admin.begin() as conn:
        conn.execute(text(f"DROP DATABASE IF EXISTS {name}"))
    admin.dispose()


def _statements(raw: str) -> List[str]:
    from admin import sqlfile

    return sqlfile.split_statements(raw)


@needs_mysql
@pytest.mark.allow_network
def test_init_sql_imports_into_real_mysql():
    """建库脚本本身在 MySQL 8 上要能建：索引都在建表语句里，不该出现 1064。"""
    admin, engine, name = _scratch_mysql("init")
    try:
        failures = []
        for statement in _statements((BASE / "sql" / "init.sql").read_text(encoding="utf-8")):
            try:
                with engine.begin() as conn:
                    conn.execute(text(statement))
            except Exception as exc:  # noqa: BLE001 - 逐条报出是哪一句炸了
                failures.append(f"{type(exc).__name__}: {statement[:100]}")
        assert failures == []
    finally:
        _drop(admin, name)


@needs_mysql
@pytest.mark.allow_network
def test_runtime_index_ddl_runs_twice_on_real_mysql():
    """运行时建索引语句在真 MySQL 上跑两遍：第一遍建、第二遍「已存在」，都不报错。"""
    from admin import billing_schema, ops_schema, realname_schema, wallet_schema

    admin, engine, name = _scratch_mysql("runtime")
    try:
        for statement in _statements((BASE / "sql" / "init.sql").read_text(encoding="utf-8")):
            with engine.begin() as conn:
                conn.execute(text(statement))
        stations = (
            ("billing", lambda: billing_schema.migrate(engine)),
            ("wallet", lambda: wallet_schema.migrate(engine)),
            ("realname", lambda: realname_schema.migrate(engine)),
            ("ops", lambda: ops_schema.migrate(engine)),
        )
        for _label, call in stations:
            call()
            call()
    finally:
        _drop(admin, name)


#: 运行时会自己建表/建索引的模块：把它们的语句逐条发到真 MySQL 上，等于是把「模块 × 语句」
#: 全过一遍——比只跑 5 个 admin 迁移站更严，fusion 那 19 个模块也在这个名单里。
RUNTIME_MODULES = (
    "admin.store",
    "admin.accounts_schema",
    "admin.billing_schema",
    "admin.wallet_schema",
    "admin.realname_schema",
    "admin.ops_schema",
    "fusion.config.registry",
    "fusion.longhubang.fetch",
    "fusion.longhubang.score",
    "fusion.picker.repository",
    "fusion.review.snapshot",
    "fusion.portfolio.job",
    "fusion.sector.heat",
    "fusion.trading.audit",
    "fusion.activity.snapshot",
    "fusion.monitor.watch",
    "fusion.monitor.alert",
    "fusion.news.collector",
    "fusion.news.topic",
    "fusion.news.alert",
    "fusion.news.scheduler",
    "fusion.macro.snapshot",
    "fusion.macro.scheduler",
    "scheduler.fusion_dispatch",
)


def _module_statements(module_name: str) -> List[str]:
    """某模块声明的建表 / 建索引语句：与 ``scripts/gen_sql_init.py`` 取语句同一口径。"""
    from admin import sqlfile
    from importlib import import_module

    module = import_module(module_name)
    found: List[str] = []
    for attribute, value in vars(module).items():
        if attribute.startswith("_"):
            continue
        texts: List[str] = []
        if isinstance(value, str):
            texts = [value]
        elif isinstance(value, (tuple, list)) and all(isinstance(item, str) for item in value):
            texts = list(value)
        for raw in texts:
            for statement in sqlfile.split_statements(raw):
                if statement.upper().startswith(
                    ("CREATE TABLE", "CREATE INDEX", "CREATE UNIQUE INDEX")
                ):
                    found.append(statement)
    return found


def _module_tables(module_name: str) -> List[str]:
    """某模块语句涉及的表名：建表语句的表名 + 建索引语句指向的表名，保持出现顺序。

    表名从语句本身解析（``admin/sqlfile`` 的解析器，与生成器同一份），不靠任何「建表语句认表名」
    的方言辅助函数——那一层已随方言翻译一起删除。
    """
    from admin import sqlfile
    from fusion import db as fusion_db

    statements = _module_statements(module_name)
    created, _indexes = sqlfile.parse(
        [item for item in statements if item.upper().startswith("CREATE TABLE")]
    )
    names: List[str] = list(created)
    for statement in statements:
        spec = fusion_db.index_statement_spec(statement)
        table = None if spec is None else spec[0]
        if table and table not in names:
            names.append(table)
    return names


# ─── 判据四：建表语句原样下发（不先查、不跳过） ──────────────────────────────
def test_apply_statement_sends_the_statement_even_when_the_table_exists(mysql_scratch):
    """表已在时也照原样下发：幂等靠语句自带的 ``IF NOT EXISTS``，入口不再先查一遍再跳过。

    用 ``before_cursor_execute`` 记下真正发到库上的语句，断言那一条建表语句确实发了；
    再核对库里没有因此多出东西（还是一张表、零行）。
    """
    from sqlalchemy import event

    from fusion import db as fusion_db

    engine = mysql_scratch("commented")
    issued: List[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _record(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        issued.append(statement)

    # 抬头带注释、表已存在：改前这条会被「先查后建」吞掉，改后必须照样下发。
    create = (
        "-- 探针表：抬头带注释，重复执行不报错。\n"
        "CREATE TABLE IF NOT EXISTS probe_commented (id INTEGER NOT NULL PRIMARY KEY, note TEXT)\n"
    )
    with engine.begin() as conn:
        conn.execute(text(create))
        conn.execute(text("INSERT INTO probe_commented (id, note) VALUES (1, 'kept')"))
        issued.clear()
        assert fusion_db.apply_statement(conn, create) is None
        tables = conn.execute(
            text(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = 'probe_commented'"
            )
        ).scalar()
        rows = conn.execute(text("SELECT COUNT(*) FROM probe_commented")).scalar()

    sent = [item for item in issued if "CREATE TABLE IF NOT EXISTS probe_commented" in item]
    assert sent == [create.strip()], "表已在也照样下发这一条：\n" + "\n".join(issued)
    assert tables == 1 and rows == 1, "多下发一遍没有多出东西：表还在、行还在"


def test_apply_statement_still_sends_the_statement_when_the_table_is_missing(mysql_scratch):
    """表不在时要照常下发：抬头带注释的建表语句原样发到库上，表真建出来。

    改前入口会「先查表在不在」，头部注释让那次检查认不出表名，语句被吞掉、表一直不建。
    """
    from fusion import db as fusion_db

    engine = mysql_scratch("commented-missing")
    ddl = (
        "-- 探针表：抬头带注释，表不在。\n"
        "-- 第二行注释。\n"
        "CREATE TABLE IF NOT EXISTS probe_commented (id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY, note TEXT)\n"
    )
    with engine.begin() as conn:
        fusion_db.apply_statement(conn, ddl)
    assert table_exists(engine, "probe_commented") is True


def test_generator_and_runtime_agree_on_column_types():
    """同一个 DDL 经生成器产出的列类型 与 运行时下发的列类型 必须相等。

    覆盖运营端参数表与身份表、融合层的调度快照与宏观快照：这四张表既有自增主键，
    也有「键写在另一条建索引语句里」与「复合键」两种形态。方言翻译层已删除，
    运行时下发的就是声明本身，所以这里比的是「声明 ↔ 建库脚本」两条路。
    """
    from scripts import gen_sql_init

    script = (BASE / "sql" / "init.sql").read_text(encoding="utf-8")
    generator_types, _clauses = gen_sql_init.script_shape(script)
    assert generator_types, "建库脚本里一个表都没解析出来，比对没有意义"

    for module_name in (
        "admin.store",
        "admin.accounts_schema",
        "fusion.news.scheduler",
        "fusion.macro.snapshot",
    ):
        statements = _module_statements(module_name)
        runtime_types, _runtime_clauses = gen_sql_init.script_shape("\n".join(statements))
        assert runtime_types, f"{module_name} 没解析出表"
        for table, columns in runtime_types.items():
            assert table in generator_types, f"{table} 不在建库脚本里"
            wanted = [name for name, _type in generator_types[table]]
            assert [name for name, _type in columns] == wanted, table
            differ = [
                (name, generator_types[table][index][1], type_name)
                for index, (name, type_name) in enumerate(columns)
                if generator_types[table][index][1] != type_name
            ]
            assert differ == [], f"{table} 的列类型两条路不一致：{differ}"


@needs_mysql
@pytest.mark.allow_network
def test_every_runtime_module_ddl_runs_twice_on_real_mysql():
    """同构库上的幂等：每个模块的建表/建索引语句在真 MySQL 上跑两遍都不报错。

    起点是 ``sql/init.sql`` 建出的库，所以这里钉的是「重复执行」这一面：建表语句原样再下发一遍
    （幂等靠语句自带的 ``IF NOT EXISTS``），建索引语句走「先删后建」，同名同定义也不撞 1061。
    **不建表**这件事由 ``test_every_runtime_module_builds_its_tables_on_an_empty_mysql``
    负责——空库上真建一遍，两条用例各钉一面，互不顶替。
    """
    from fusion import db as fusion_db

    admin, engine, name = _scratch_mysql("modules")
    try:
        for statement in _statements((BASE / "sql" / "init.sql").read_text(encoding="utf-8")):
            with engine.begin() as conn:
                conn.execute(text(statement))
        for _ in range(2):
            fusion_db.set_engine(None)  # 清掉「同一引擎只跑一次」的缓存，逼它真下发一遍
            for module_name in RUNTIME_MODULES:
                fusion_db.ensure_schema(_module_statements(module_name), engine=engine)
    finally:
        fusion_db.set_engine(None)
        _drop(admin, name)


@needs_mysql
@pytest.mark.allow_network
def test_every_runtime_module_builds_its_tables_on_an_empty_mysql():
    """真 MySQL 空库（不导入 ``sql/init.sql``）上逐个模块建表：表真建出来，键列不是大对象类型。

    这一条补的是「假覆盖」那个洞：在同构库上跑，表早已存在，建表这条路上「真建出来」这一面
    从来没被验过，1170（键列上的 TEXT）也就抓不到。这里不导建库脚本，
    只让底座表按 ORM 定义建出来（生产部署也是这么建的，与 ``init.sql`` 无关），
    然后逐模块跑 ``ensure_schema``，断言三件事：

    ① 每个模块的表都在 ``information_schema.tables`` 里——真建出来了；
    ② 库里没有任何一个键列落在 TEXT/BLOB 家族——1170 那一族不会再有；
    ③ 键列的 VARCHAR 宽度与生成器产出的宽度逐列相等（含五列复合键收窄到 153 的那种）。
    """
    from api import database
    from fusion import db as fusion_db
    from scripts import gen_sql_init

    admin, engine, name = _scratch_mysql("empty")
    try:
        database.Base.metadata.create_all(engine)
        for module_name in RUNTIME_MODULES:
            fusion_db.set_engine(None)  # 清掉「同一引擎只跑一次」的缓存
            fusion_db.ensure_schema(_module_statements(module_name), engine=engine)

        with engine.begin() as conn:
            present = {
                str(row[0])
                for row in conn.execute(
                    text(
                        "SELECT table_name FROM information_schema.tables "
                        "WHERE table_schema = DATABASE()"
                    )
                )
            }
            columns = {
                (str(row[0]), str(row[1])): (str(row[2]), row[3])
                for row in conn.execute(
                    text(
                        "SELECT table_name, column_name, data_type, character_maximum_length "
                        "FROM information_schema.columns WHERE table_schema = DATABASE()"
                    )
                )
            }
            keyed = {
                (str(row[0]), str(row[1]))
                for row in conn.execute(
                    text(
                        "SELECT DISTINCT table_name, column_name FROM information_schema.statistics "
                        "WHERE table_schema = DATABASE()"
                    )
                )
            }

        absent = [
            f"{module_name}:{table}"
            for module_name in RUNTIME_MODULES
            for table in _module_tables(module_name)
            if table not in present
        ]
        assert absent == [], "空库上这些表没建出来：\n" + "\n".join(absent)

        big_objects = {"tinytext", "text", "mediumtext", "longtext", "tinyblob", "blob", "mediumblob", "longblob"}
        offenders = sorted(
            f"{table}.{column}={columns[(table, column)][0]}"
            for table, column in keyed
            if columns.get((table, column), ("", None))[0] in big_objects
        )
        assert offenders == [], "键列还是大对象类型（MySQL 报 1170）：\n" + "\n".join(offenders)

        generator_types, _clauses = gen_sql_init.script_shape(
            (BASE / "sql" / "init.sql").read_text(encoding="utf-8")
        )
        wanted = {
            (table, column): int(type_name[len("VARCHAR(") : -1])
            for table, found in generator_types.items()
            for column, type_name in found
            if type_name.startswith("VARCHAR(")
        }
        wrong = sorted(
            f"{table}.{column}={columns.get((table, column))}，生成器 {width}"
            for (table, column), width in wanted.items()
            if (table, column) in keyed and columns.get((table, column)) != ("varchar", width)
        )
        assert wrong == [], "键列的 varchar 宽度与生成器不一致：\n" + "\n".join(wrong)

        # 四个模块的键列一律 VARCHAR(191)：单列键与两列键都够用不到 3072 字节上限。
        for module_name in (
            "admin.store",
            "admin.accounts_schema",
            "fusion.news.scheduler",
            "fusion.macro.snapshot",
        ):
            tables = set(_module_tables(module_name))
            widths = {
                columns[(table, column)]
                for table, column in keyed
                if table in tables and (table, column) in wanted
            }
            assert widths == {("varchar", 191)}, f"{module_name} 的键列宽度不是 191：{widths}"
    finally:
        fusion_db.set_engine(None)
        _drop(admin, name)


# ─── 判据七：键列自己就该是键能用的类型，不靠收窄兜 ─────────────────────────
#: ``fusion_trade_log.confirm_token`` 上有一条唯一索引（一单一令牌）。TEXT 建唯一索引
#: 没有限制，MySQL 8 上却是 1170（``BLOB/TEXT column … used in key specification without a key
#: length``）。方言翻译层已删除，下发的就是声明本身——没有「事后收窄」兜底，声明写 TEXT 就是
#: 1170（单条入口 :func:`fusion.db.apply_statement` 原样下发，跨语句收窄也早不存在）。
#: 所以这里钉两件事：声明与建库脚本同型；真 MySQL 上单条入口也能把唯一索引建出来。
CONFIRM_TOKEN_TABLE = "fusion_trade_log"
CONFIRM_TOKEN_COLUMN = "confirm_token"
CONFIRM_TOKEN_WIDTH = 191


def _table_columns(statement_text: str, table: str) -> dict:
    """建表文本里某张表的「列 → 定义」：只取列定义，键子句与注释不参与比对。"""
    from admin import sqlfile

    statements = [
        item
        for item in sqlfile.split_statements(statement_text)
        if item.upper().startswith("CREATE TABLE")
    ]
    tables, _indexes = sqlfile.parse(statements)
    return {column: definition for column, definition in tables[table]}


def test_confirm_token_declaration_matches_the_init_script():
    """``confirm_token`` 在运行期建表语句与建库脚本里同型：都写成能建唯一索引的 VARCHAR(191)。

    改前读数：``fusion/trading/audit.py`` 写的是 ``TEXT``，``sql/init.sql`` 写的是
    ``VARCHAR(191)``——同一列两份真相，靠整批收窄把运行期那侧盖住。
    """
    from fusion.trading import audit

    runtime = _table_columns("\n;\n".join(audit.DDL), CONFIRM_TOKEN_TABLE)[CONFIRM_TOKEN_COLUMN]
    script = _table_columns(
        (BASE / "sql" / "init.sql").read_text(encoding="utf-8"), CONFIRM_TOKEN_TABLE
    )[CONFIRM_TOKEN_COLUMN]
    runtime, script = runtime.upper(), script.upper()
    assert runtime.startswith(f"VARCHAR({CONFIRM_TOKEN_WIDTH})"), runtime
    assert script.startswith(f"VARCHAR({CONFIRM_TOKEN_WIDTH})"), script


@needs_mysql
@pytest.mark.allow_network
def test_confirm_token_unique_index_builds_from_the_declaration_alone_on_real_mysql():
    """真 MySQL：单条入口先建表、再建那条唯一索引，不许撞 1170。

    这一条走的是「声明即自洽」的路：不把整批交给翻译入口，跨语句收窄看不见这条键，
    列类型只能靠自己写的 ``VARCHAR(191)``。把声明改回 ``TEXT``，这里就是 1170。
    """
    from fusion import db as fusion_db
    from fusion.trading import audit

    admin, engine, name = _scratch_mysql("confirm_token")
    try:
        create = [item for item in audit.DDL if item.strip().upper().startswith("CREATE TABLE")][0]
        unique = [item for item in audit.DDL if "UNIQUE INDEX" in item.upper()][0]
        with engine.begin() as conn:
            fusion_db.apply_statement(conn, create)
            fusion_db.apply_statement(conn, unique)
        with engine.begin() as conn:
            column = conn.execute(
                text(
                    "SELECT data_type, character_maximum_length FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name = :table AND column_name = :column"
                ),
                {"table": CONFIRM_TOKEN_TABLE, "column": CONFIRM_TOKEN_COLUMN},
            ).fetchone()
            shown = conn.execute(text(f"SHOW INDEX FROM {CONFIRM_TOKEN_TABLE}")).fetchall()
        assert tuple(column)[:2] == ("varchar", CONFIRM_TOKEN_WIDTH), column
        keyed = [row for row in shown if row[2] == "uk_trade_confirm_token"]
        assert keyed, f"没建出 uk_trade_confirm_token：{[(row[2], row[1]) for row in shown]}"
        assert [int(row[1]) for row in keyed] == [0], "唯一索引的 Non_unique 不是 0（非唯一兜不住并发窗口）"
    finally:
        _drop(admin, name)


@needs_mysql
@pytest.mark.allow_network
def test_confirm_token_unique_index_rejects_a_replayed_token_on_real_mysql():
    """真 MySQL：同一令牌插两条，第二条被唯一索引拦住；两条 NULL 照常共存。

    这是那条索引存在的理由（``token_used`` 是先查后写，中间有窗口）。这一条走的是生产路径
    （整批 ``ensure_schema``），**不负责**抓 1170——整批翻译会把 ``TEXT`` 收窄，声明写错也能过；
    抓 1170 的是上一条（单条入口 + 静态钉声明），两条各钉一面，不许互相顶替。
    """
    from sqlalchemy.exc import IntegrityError

    from fusion import db as fusion_db
    from fusion.trading import audit

    rows = (
        {"user_id": "u-1", "confirm_token": "token-replay-0001"},
        {"user_id": "u-1", "confirm_token": "token-replay-0001"},
        {"user_id": "u-1", "confirm_token": None},
        {"user_id": "u-1", "confirm_token": None},
    )
    insert = (
        f"INSERT INTO {CONFIRM_TOKEN_TABLE} (user_id, symbol, side, qty, status, confirm_token, created_at) "
        "VALUES (:user_id, '600519', 'buy', 100, 'submitted', :confirm_token, '2026-11-16T00:00:00+00:00')"
    )

    admin, engine, name = _scratch_mysql("confirm_replay")
    try:
        fusion_db.set_engine(None)
        fusion_db.ensure_schema(audit.DDL, engine=engine)
        with engine.begin() as conn:
            conn.execute(text(insert), rows[0])
        with pytest.raises(IntegrityError) as caught:
            with engine.begin() as conn:
                conn.execute(text(insert), rows[1])
        assert "Duplicate entry" in str(caught.value) or "1062" in str(caught.value), caught.value
        with engine.begin() as conn:
            conn.execute(text(insert), rows[2])
            conn.execute(text(insert), rows[3])
            total = conn.execute(
                text(f"SELECT COUNT(*) FROM {CONFIRM_TOKEN_TABLE} WHERE confirm_token IS NULL")
            ).scalar()
        assert int(total) == 2, total
    finally:
        fusion_db.set_engine(None)
        _drop(admin, name)
