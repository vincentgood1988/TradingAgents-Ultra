"""把建表语句切成可执行片段，并读出其中的表、列与索引：只做文本处理，不连库。

建索引语句的口径引用 ``fusion.db``，与真正下发语句的那一端共用一份，不另立一套。
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence, Tuple

from fusion import db as fusion_db

#: 建表语句的抬头：表名两侧允许反引号，结尾停在表体那个左括号上，表体由计数配对截取。
TABLE_HEAD_RE = re.compile(
    r"^CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+`?([A-Za-z_][A-Za-z0-9_]*)`?\s*\(",
    re.IGNORECASE,
)
#: 建索引语句的口径只有一份，落在真正下发语句的那一端（``fusion.db``）：这里引用它，
#: 解析与执行不会各有一套。``IF NOT EXISTS`` 在口径里可有可无——MySQL 8 不认这个子句，
#: 下发前一律由 ``fusion.db.create_index_sql`` 重拼，库里见不到它。
INDEX_RE = fusion_db.INDEX_STATEMENT_RE
COLUMN_RE = re.compile(r"^`?([A-Za-z_][A-Za-z0-9_]*)`?\s+([\s\S]+)$")

#: 键与约束子句的抬头，一律整词认：``UNIQUE (`` / ``UNIQUE KEY`` / ``KEY (`` / ``INDEX 名字 (``。
#: 只做前缀匹配的话，``unique_key TEXT``、``check_sum INT``、``index_name VARCHAR(64)``
#: 这些「列名以关键字开头」的列会被当成子句整条丢掉。
CLAUSE_RE = re.compile(
    r"^(?:"
    r"PRIMARY\s+KEY\b"
    r"|UNIQUE\s+KEY\b"
    r"|UNIQUE\s+INDEX\b"
    r"|UNIQUE\s*\("
    r"|FOREIGN\s+KEY\b"
    r"|FULLTEXT\s+KEY\b"
    r"|SPATIAL\s+KEY\b"
    r"|CONSTRAINT\b"
    r"|CHECK\s*\("
    r"|KEY\s*\("
    r"|KEY\s+`?[A-Za-z_][A-Za-z0-9_]*`?\s*\("
    r"|INDEX\s*\("
    r"|INDEX\s+`?[A-Za-z_][A-Za-z0-9_]*`?\s*\("
    r")",
    re.IGNORECASE,
)


def is_clause(item: str) -> bool:
    """一条表体条目是不是键/索引/约束声明。

    反引号包起来的永远是列名（列名可以就叫 key）；其余按整词认抬头，
    列名以关键字开头（``unique_key``、``check_sum``）仍算列。
    """
    raw = item.lstrip()
    if raw.startswith("`"):
        return False
    return CLAUSE_RE.match(raw) is not None


#: 列定义里类型那一段的终点：这些整词开始的都是约束或选项，不属于类型本身。
#: ``CHARACTER`` 不在这一档：``CHARACTER VARYING(64)``、``CHARACTER(1)``、``NATIONAL CHARACTER VARYING(64)``
#: 的类型本来就以它开头，整词终结会把类型截成空串或 ``NATIONAL``。
#: ``BINARY`` 在这一档：它紧跟类型，是修饰比较口径的写法（``VARCHAR(64) BINARY``、``TEXT BINARY``），
#: 留在类型里会把声明归一成 ``VARCHAR(64)BINARY``，与库里报的 ``varchar`` 对不上。
TYPE_END_WORDS = frozenset(
    {
        "BINARY",
        "NOT",
        "NULL",
        "DEFAULT",
        "PRIMARY",
        "UNIQUE",
        "KEY",
        "COMMENT",
        "AUTO_INCREMENT",
        "COLLATE",
        "GENERATED",
        "REFERENCES",
        "CHECK",
        "CONSTRAINT",
        "ON",
    }
)

#: 条件终结词：只有后面紧跟搭档词时才收尾。``CHARACTER SET utf8mb4`` 里的 ``SET`` 后面是字符集，
#: 不是类型的一部分，所以这两处一起收；``CHARACTER VARYING`` / ``CHARACTER(1)`` 不受影响。
TYPE_END_AFTER = {"CHARACTER": "SET"}

#: 只有类型已经写过内容时才收尾的终结词：``BINARY`` 本身也是合法类型名（``BINARY(16)``、``BINARY``），
#: 排在列定义开头时它就是类型；跟在类型后面时才只是修饰词（``VARCHAR(64) BINARY``、``TEXT BINARY``），
#: 不当终结词就会把修饰词并进类型名，声明归一成 ``VARCHAR(64)BINARY``，与库里报的 ``varchar`` 对不上。
TYPE_END_IF_TYPED = frozenset({"BINARY"})


def _next_word(body: str, index: int) -> str:
    """``index`` 之后的第一个整词（大写）；后面没有词就返回空串。"""
    while index < len(body) and body[index].isspace():
        index += 1
    end = index
    while end < len(body) and (body[end].isalnum() or body[end] == "_"):
        end += 1
    return body[index:end].upper()


def _ends_type_after(body: str, index: int, word: str) -> bool:
    """``word`` 是条件终结词、且后面紧跟它的搭档词时为真：``CHARACTER SET`` 收在 ``SET`` 之前。"""
    following = TYPE_END_AFTER.get(word)
    if following is None:
        return False
    return _next_word(body, index) == following


def _ends_type_here(body: str, index: int, end: int, word: str) -> bool:
    """``body[index:end]`` 这个词是不是类型的终点；``BINARY`` 只在类型已有内容时才算。"""
    if word in TYPE_END_IF_TYPED and not body[:index].strip():
        return False
    return word in TYPE_END_WORDS or _ends_type_after(body, end, word)


def _type_text(definition: str) -> str:
    """列定义里类型那一段：扫到第一个整词的约束关键字为止，括号里的类型参数整段算类型。

    引号里的词不算关键字：``ENUM('not','null')`` 的两个取值不许把类型截断。
    """
    body = definition.strip()
    index = 0
    while index < len(body):
        char = body[index]
        if char in QUOTE_CHARS:
            index = skip_quoted(body, index)
            continue
        if char == "(":
            end = paired_paren(body, index)
            if end < 0:
                return body[:index]
            index = end + 1
            continue
        if char.isalpha() or char == "_":
            end = index
            while end < len(body) and (body[end].isalnum() or body[end] == "_"):
                end += 1
            word = body[index:end].upper()
            if _ends_type_here(body, index, end, word):
                return body[:index]
            index = end
            continue
        index += 1
    return body


def _upper_outside_quotes(text: str) -> str:
    """引号外的字母转大写，引号里的字面量原样保留：枚举取值的写法不是类型差异。"""
    kept: List[str] = []
    index = 0
    while index < len(text):
        if text[index] in QUOTE_CHARS:
            end = skip_quoted(text, index)
            kept.append(text[index:end])
            index = end
            continue
        kept.append(text[index].upper())
        index += 1
    return "".join(kept)


def normalize_type(definition: str) -> str:
    """列定义的类型归一：大小写不敏感、空白差异不算差异，宽度差异照登。

    ``VARCHAR(64)`` 与 ``varchar( 64 )`` 归一成同一个 ``VARCHAR(64)``；``LONGTEXT`` 不折成
    ``TEXT``——窄回去的列必须能被比对出来，所以 TEXT 家族的各档宽度各算一种类型。
    """
    text = re.sub(r"\s+", " ", _type_text(definition)).strip()
    text = re.sub(r"\s*([(),])\s*", r"\1", text)
    return _upper_outside_quotes(text)


Shape = Tuple[Dict[str, List[Tuple[str, str]]], List[Tuple[str, str, List[str], bool]]]


class SqlTextError(RuntimeError):
    """语句无法解析成表、列或索引。"""


#: 三种引号：字符串字面量与标识符都按配对引号整段跳过。
QUOTE_CHARS = ("'", '"', "`")

#: 这两种引号里反斜杠是转义符；反引号是标识符，没有反斜杠转义。
ESCAPE_QUOTES = ("'", '"')


def skip_quoted(body: str, index: int) -> int:
    """``body[index]`` 是引号，返回配对引号之后的下标；成对书写的引号与反斜杠转义都认。

    单双引号里 ``\'`` / ``\"`` / ``\\`` 是转义（MySQL 默认模式），不算字面量的结尾：
    认错结尾会让引号状态泄漏到下一行，后面的行尾注释与语句分号一起被吞进「字符串」里，
    一整段脚本变成一条语句。反引号是标识符，MySQL 里没有反斜杠转义，只认成对写法。

    两种读法会打架：``'C:\'`` 在 MySQL 里是没关的引号，在不认反斜杠转义的普通字符串里
    却是完整的字面量。按「能让字面量正常收尾」的那种读法取：先按转义扫，扫到正文结尾
    还没收尾就退回不认转义重扫一遍。这样两种口径都不会把引号状态漏到下一行。
    """
    quote = body[index]
    if quote not in ESCAPE_QUOTES:
        return _scan_quoted(body, index, escape=False)
    end = _scan_quoted(body, index, escape=True)
    if end < len(body):
        return end
    return _scan_quoted(body, index, escape=False)


def _scan_quoted(body: str, index: int, escape: bool) -> int:
    """``escape`` 为真时把反斜杠当转义；返回配对引号之后的下标，扫到结尾还没配上就答正文长度。"""
    quote = body[index]
    cursor = index + 1
    while cursor < len(body):
        char = body[cursor]
        if escape and char == "\\" and cursor + 1 < len(body):
            cursor += 2
            continue
        if char == quote:
            if cursor + 1 < len(body) and body[cursor + 1] == quote:
                cursor += 2
                continue
            return cursor + 1
        cursor += 1
    return len(body)


def first_unquoted(body: str, char: str) -> int:
    """第一个不在引号里的 ``char`` 下标；找不到返回 -1。

    带括号的表名（```t(x)```）会被当成整段标识符跳过去，不会认成表体左括号。
    """
    index = 0
    while index < len(body):
        if body[index] in QUOTE_CHARS:
            index = skip_quoted(body, index)
            continue
        if body[index] == char:
            return index
        index += 1
    return -1


def strip_line_comment(line: str) -> str:
    """剥掉**单行**里的 ``--`` 注释，字符串字面量与反引号标识符里的 ``--`` 原样保留。

    只对单行成立：字符串字面量可以跨行，跨行的正文要用 ``strip_comments`` 整段扫描。
    """
    index = 0
    while index < len(line):
        if line[index] in QUOTE_CHARS:
            index = skip_quoted(line, index)
            continue
        if line[index] == "-" and line.startswith("--", index):
            return line[:index]
        index += 1
    return line


def strip_comments(raw: str) -> str:
    """整段扫描去掉 ``--`` 行尾注释，引号里的 ``--`` 与换行原样保留。

    引号状态跨行保持：字符串字面量可以写到下一行，逐行判断引号开合会把第二行开头的
    ``--`` 当成注释起点，字面量被拦腰截断，后面的解析全错。
    """
    source = str(raw)
    kept: List[str] = []
    index = 0
    while index < len(source):
        char = source[index]
        if char in QUOTE_CHARS:
            end = skip_quoted(source, index)
            kept.append(source[index:end])
            index = end
            continue
        if char == "-" and source.startswith("--", index):
            newline = source.find("\n", index)
            index = len(source) if newline < 0 else newline
            continue
        kept.append(char)
        index += 1
    return "".join(kept)


def split_statements(raw: str) -> List[str]:
    """按分号切分并压成单行；注释与切分同一遍走查，引号状态跨行保持。

    注释里的分号与字符串字面量里的分号都不是语句边界：``DEFAULT 'x;y'`` 仍是一条语句。
    引号里的空白原样保留（跨行字面量的内容不改），引号外的空白压成一个空格。
    """
    source = str(raw)
    parts: List[str] = []
    current: List[str] = []
    pending_space = False
    index = 0

    def flush() -> None:
        body = "".join(current).strip()
        if body:
            parts.append(body)
        current.clear()

    while index < len(source):
        char = source[index]
        if char in QUOTE_CHARS:
            end = skip_quoted(source, index)
            if pending_space and current:
                current.append(" ")
            pending_space = False
            current.append(source[index:end])
            index = end
            continue
        if char == "-" and source.startswith("--", index):
            newline = source.find("\n", index)
            index = len(source) if newline < 0 else newline + 1
            pending_space = bool(current)
            continue
        if char == ";":
            flush()
            pending_space = False
            index += 1
            continue
        if char.isspace():
            pending_space = bool(current)
            index += 1
            continue
        if pending_space and current:
            current.append(" ")
        pending_space = False
        current.append(char)
        index += 1
    flush()
    return parts


def split_top_level(body: str) -> List[str]:
    """按最外层逗号切分列定义；括号内与引号里的逗号都不切。"""
    parts: List[str] = []
    depth = 0
    current: List[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char in QUOTE_CHARS:
            end = skip_quoted(body, index)
            current.append(body[index:end])
            index = end
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
        index += 1
    if "".join(current).strip():
        parts.append("".join(current))
    return parts


def paired_paren(body: str, start: int) -> int:
    """``body[start]`` 是 ``(``，按计数找配对的 ``)`` 下标；没配上返回 -1。

    引号里的括号不计数：``DEFAULT ')'`` 这种字面量里的右括号不许提前收尾。
    起点不是左括号就直接判失败，不从别的位置起算。
    """
    if start < 0 or start >= len(body) or body[start] != "(":
        return -1
    depth = 0
    index = start
    while index < len(body):
        char = body[index]
        if char in QUOTE_CHARS:
            index = skip_quoted(body, index)
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1


def table_items(statement: str) -> Tuple[Optional[str], List[str]]:
    """一条建表语句 → (表名, 最外层条目)；不是建表语句返回 (None, [])。

    表体按括号计数截到配对的那个 ``)``，后面的表选项（``ENGINE=InnoDB``、
    ``/*!50100 PARTITION BY HASH (id) */``）不再被当成表体内容。
    """
    body = statement.strip()
    head = TABLE_HEAD_RE.match(body)
    if not head:
        return None, []
    open_at = head.end() - 1
    if body[open_at] != "(":
        raise SqlTextError(f"{head.group(1)} 的表体左括号定位失败：{body[:80]}")
    close_at = paired_paren(body, open_at)
    if close_at < 0:
        raise SqlTextError(f"{head.group(1)} 的表体括号没有配对：{body[:80]}")
    inside = body[open_at + 1 : close_at]
    return head.group(1), [item.strip() for item in split_top_level(inside) if item.strip()]


def shape(statements: Sequence[str]) -> Tuple[
    Dict[str, List[Tuple[str, str]]], List[Tuple[str, str, List[str], bool]], Dict[str, List[str]]
]:
    """一条语句一遍读完：列定义、索引、表体里的键与约束条目。

    语句只切一次、只解析一次；``parse`` 与 ``clauses`` 都建在它上面，两处口径不会走岔。
    """
    tables: Dict[str, List[Tuple[str, str]]] = {}
    indexes: List[Tuple[str, str, List[str], bool]] = []
    clauses_found: Dict[str, List[str]] = {}
    for statement in statements:
        body = statement.strip()
        name, items = table_items(body)
        if name is not None:
            columns: List[Tuple[str, str]] = []
            for item in items:
                if is_clause(item):
                    continue
                column = COLUMN_RE.match(item)
                if not column:
                    raise SqlTextError(f"{name} 的列定义无法识别：{item[:60]}")
                columns.append((column.group(1), column.group(2).strip()))
            if not columns:
                raise SqlTextError(f"{name} 没有解析出任何列")
            tables[name] = columns
            clauses_found[name] = [item for item in items if is_clause(item)]
            continue
        index = INDEX_RE.match(body)
        if index:
            names = [part.strip() for part in index.group(4).split(",") if part.strip()]
            indexes.append((index.group(3), index.group(2), names, bool(index.group(1))))
            continue
        raise SqlTextError(f"语句无法识别：{body[:80]}")
    return tables, indexes, clauses_found


def parse(statements: Sequence[str]) -> Shape:
    """读出语句里的表与索引；遇到认不出的语句直接抛错，不猜。"""
    tables, indexes, _clauses = shape(statements)
    return tables, indexes


def clauses(statements: Sequence[str]) -> Dict[str, List[str]]:
    """每张表里除列定义以外的条目（主键、唯一键、KEY、约束），按书写顺序。"""
    return shape(statements)[2]


def column_names(statements: Sequence[str]) -> Dict[str, List[str]]:
    """每张表声明了哪些列，按定义顺序。"""
    tables, _indexes = parse(statements)
    return {name: [column for column, _definition in columns] for name, columns in tables.items()}


def missing_tables(statements: Sequence[str], tables: Sequence[str]) -> List[str]:
    """语句里没有声明的表名。"""
    declared = set(column_names(statements))
    return [name for name in tables if name not in declared]


__all__ = [
    "Shape",
    "SqlTextError",
    "clauses",
    "column_names",
    "first_unquoted",
    "is_clause",
    "missing_tables",
    "normalize_type",
    "paired_paren",
    "parse",
    "shape",
    "skip_quoted",
    "split_statements",
    "split_top_level",
    "strip_comments",
    "strip_line_comment",
    "table_items",
]
