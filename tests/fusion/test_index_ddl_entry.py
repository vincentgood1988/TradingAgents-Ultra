"""建索引入口回归闸：全仓不再手写 ``INDEX … IF NOT EXISTS``，入口一律「先删后建」。

这道闸钉的是 B1 收尾遗留的那次生产事故：MySQL 8 不支持 ``CREATE INDEX IF NOT EXISTS``
（别的库才支持），测试若跑在能认它的库上，门禁全绿、线上却 1064。

现行口径（``fusion/db.py``）：``rebuild_index`` 不查存在性、不比定义，一律按本次声明重建——
删旧与加新同处一条 ``ALTER TABLE … DROP INDEX …, ADD INDEX …``。所以同一批语句连跑两遍都是重建：
第二遍既不报「已存在」，也不因为「库里已经有了」就把语句吞掉。

为什么必须是同一条语句：DDL 隐式提交，``with conn.begin()`` 包不住它；拆成「先 DROP 再 CREATE」
两条时，CREATE 一失败（列不存在 1072、语法错）旧索引已经永久没了，那张表就裸着。真库那一面
由 ``MYSQL_TEST_URL`` 的两条用例验：连跑两遍都重建、建不成时旧索引原样还在。

注意：``ALTER TABLE`` 是 MySQL 口径。所以「连跑两遍」这条用记账连接验语句序列（不连库），
真库那一面由真 MySQL 临时库那几条用例验。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import List
from unittest.mock import MagicMock

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError

from fusion import db as fusion_db
from tests.fusion.conftest import temporary_mysql_database

BASE = Path(__file__).resolve().parents[2]

#: 卡面的那条命令按字面量抓：``INDEX IF NOT EXISTS`` 一个字都不许留。
LITERAL = "INDEX IF NOT EXISTS"

#: 空白容错口径：``CREATE INDEX`` 与 ``IF NOT EXISTS`` 之间可以是任意空白（含换行、多空格）。
SPACED = re.compile(r"INDEX\s+IF\s+NOT\s+EXISTS", re.IGNORECASE)

#: 只扫本项目自己的代码：``templates/`` 是参照仓库、``.venv/`` 是第三方包，两个都不归本仓改。
SCANNED_DIRS = ("fusion", "admin", "api", "scripts", "tests/fusion", "scheduler", "docs")

#: 闸自身：这两份用例必须把要抓的字符串写出来才能验「有没有它」，按名单排除；
#: 其余文件（含测试夹具）一律不排除——``tests/fusion`` 里那条旧夹具正是在这一轮被改掉的。
GATE_FILES = {"tests/fusion/test_index_ddl_entry.py", "tests/fusion/test_sql_dialect_gate.py"}


def _python_files(root: Path = BASE) -> List[Path]:
    files: List[Path] = []
    for name in SCANNED_DIRS:
        base = root / name
        if not base.is_dir():
            continue
        files.extend(sorted(base.rglob("*.py")))
    return [
        path
        for path in files
        if "__pycache__" not in path.parts
        and path.relative_to(root).as_posix() not in GATE_FILES
    ]


def hits(pattern: re.Pattern, root: Path = BASE) -> List[str]:
    found = []
    for path in _python_files(root):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line):
                found.append(f"{path.relative_to(root).as_posix()}:{number}: {line.strip()[:120]}")
    return found


def test_no_index_ddl_keeps_if_not_exists():
    """回归闸：本项目代码里 ``INDEX IF NOT EXISTS`` 命中为 0（字面量与空白容错两种口径都要 0）。"""
    literal = hits(re.compile(re.escape(LITERAL), re.IGNORECASE))
    spaced = hits(SPACED)
    assert literal == [], "字面量口径仍有命中：\n" + "\n".join(literal)
    assert spaced == [], "多空格 / 换行写法的命中：\n" + "\n".join(spaced)


def test_gate_is_not_vacuous(tmp_path):
    """闸不是空转：种一条 ``CREATE UNIQUE INDEX IF NOT EXISTS`` 进去必须被抓到。"""
    planted = tmp_path / "fusion"
    planted.mkdir()
    source = 'DDL = """CREATE UNIQUE INDEX IF NOT EXISTS uk_probe ON probe(id)"""\n'
    (planted / "bad.py").write_text(source, encoding="utf-8")
    assert len(hits(SPACED, tmp_path)) == 1
    assert len(hits(re.compile(re.escape(LITERAL), re.IGNORECASE), tmp_path)) == 1


def test_index_statement_spec_reads_both_forms():
    """建索引语句的两种写法读成同一个定义：老写法读得出来，才能被改写成合法写法下发。"""
    plain = fusion_db.index_statement_spec("CREATE UNIQUE INDEX uk_a ON probe(a, b)")
    legacy = fusion_db.index_statement_spec("CREATE UNIQUE INDEX IF NOT EXISTS uk_a ON probe(a, b)")
    assert plain == legacy == ("probe", "uk_a", ("a", "b"), True)
    assert fusion_db.index_statement_spec("CREATE TABLE probe (id INTEGER)") is None


def test_create_index_sql_never_carries_if_not_exists():
    """下发的建索引语句里不带 ``IF NOT EXISTS``，列名一律加反引号（保留字列名在 MySQL 上也成立）。"""
    sql = fusion_db.create_index_sql("probe", "idx_words", ("key", "rank"))
    assert sql == "CREATE INDEX idx_words ON probe(`key`, `rank`)"
    assert "IF NOT EXISTS" not in sql


class _RecordingConnection:
    """只记语句的连接替身：验「发了哪些语句、按什么顺序」，不连库、不看方言。

    ``rebuild_index`` 的 ``target`` 收引擎也收连接，连接这一支靠 ``isinstance(Connection)`` 认；
    这里用带 spec 的替身就是为了过那道判定，同时把 ``execute`` 的入参原样留下来。
    """

    def __init__(self) -> None:
        self.spec = MagicMock(spec=Connection)
        self.spec.execute.return_value = MagicMock()

    @property
    def connection(self) -> MagicMock:
        return self.spec

    @property
    def statements(self) -> List[str]:
        return [str(call.args[0]) for call in self.spec.execute.call_args_list]


def test_rebuild_index_drops_then_creates_every_time():
    """连跑两遍都是「删旧加新」：第二遍不返回 False，也不因为「库里已经有了」就吞掉语句。

    两遍记下来的语句必须逐条相等且都带 ``DROP INDEX``——把 ``fusion/db.py`` 里那句
    ``DROP INDEX`` 去掉，第一遍就少半条、第二遍直接撞同名索引，这条随即判红。
    """
    probe = _RecordingConnection()
    for _ in range(2):
        fusion_db.rebuild_index(probe.connection, "probe", "idx_probe_key", ("key",))
    assert probe.statements == [
        "ALTER TABLE probe DROP INDEX idx_probe_key, ADD INDEX idx_probe_key (`key`)",
        "ALTER TABLE probe DROP INDEX idx_probe_key, ADD INDEX idx_probe_key (`key`)",
    ]


def test_rebuild_index_carries_the_declared_definition_every_time():
    """定义变了也照样重建：第二遍下发的一定是这次声明的那条，不比库里旧定义、也不停手。"""
    probe = _RecordingConnection()
    fusion_db.rebuild_index(probe.connection, "probe", "idx_probe_ab", ("a",))
    fusion_db.rebuild_index(probe.connection, "probe", "idx_probe_ab", ("a", "b"), unique=True)
    assert probe.statements[1:] == [
        "ALTER TABLE probe DROP INDEX idx_probe_ab, ADD UNIQUE INDEX idx_probe_ab (`a`, `b`)",
    ]


def test_apply_statement_always_sends_the_create_table_statement(mysql_scratch):
    """建表语句原样下发：表已在也照发（幂等靠语句自带的 ``IF NOT EXISTS``），不再先查、不再跳过。"""
    engine = mysql_scratch("apply-ct")
    issued: List[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _record(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        issued.append(statement)

    def _columns(conn) -> list:
        return [
            row[0]
            for row in conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name = 'probe' "
                    "ORDER BY ordinal_position"
                )
            )
        ]

    create = (
        "CREATE TABLE IF NOT EXISTS probe "
        "(id INT NOT NULL AUTO_INCREMENT, note TEXT NOT NULL, PRIMARY KEY (id))"
    )
    with engine.begin() as conn:
        conn.execute(text(create))
        columns_before = _columns(conn)
        issued.clear()

        fusion_db.apply_statement(conn, create)

        assert [item for item in issued if item.strip().upper().startswith("CREATE TABLE")] == [create]
        # 多下发一遍没有多出东西：还是一张表、零行，表定义一个字没变。
        assert conn.execute(text("SELECT COUNT(*) FROM probe")).scalar() == 0
        assert conn.execute(
            text(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = 'probe'"
            )
        ).scalar() == 1
        assert _columns(conn) == columns_before


# ─── 真 MySQL 8：卡面点名的「连真库跑两遍」 ────────────────────────────────

def _indexes_of(engine, table: str) -> dict:
    """``SHOW INDEX`` 读成「索引名 → [(列序, Non_unique, 列名), …]」，主键不计。

    列序按 0 表名、1 Non_unique、2 索引名、3 Seq_in_index、4 列名。
    """
    with engine.begin() as conn:
        rows = conn.execute(text(f"SHOW INDEX FROM {table}")).fetchall()
    found: dict = {}
    for row in rows:
        if str(row[2]) == "PRIMARY":  # 主键也是索引，这几条用例不验它
            continue
        found.setdefault(str(row[2]), []).append((int(row[3]), int(row[1]), str(row[4])))
    return found


@pytest.mark.allow_network
def test_rebuild_index_on_real_mysql_runs_twice():
    """真 MySQL 8：同一批索引连跑两遍都成功，第二遍之后 ``SHOW INDEX`` 仍看得到这两条。

    唯一索引与非唯一索引一起过：第二遍若没先删，撞的是 1061（同名索引已存在），
    这里第二遍就过不去；跑完再按 ``SHOW INDEX`` 核对唯一性与列序，不靠已删的反射读定义那套。
    """
    with temporary_mysql_database("rebuild", install_schema=False) as engine:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE probe_words (id INT NOT NULL AUTO_INCREMENT, "
                    "`key` VARCHAR(191) NOT NULL, `rank` INT NULL, PRIMARY KEY (id))"
                )
            )
        for _ in range(2):
            fusion_db.rebuild_index(engine, "probe_words", "idx_words", ("key", "rank"))
            fusion_db.rebuild_index(engine, "probe_words", "uk_words", ("key",), unique=True)
        found = _indexes_of(engine, "probe_words")

    assert sorted(found) == ["idx_words", "uk_words"], sorted(found)
    assert [item[2] for item in sorted(found["idx_words"])] == ["key", "rank"]
    assert [item[2] for item in sorted(found["uk_words"])] == ["key"]
    assert {item[1] for item in found["idx_words"]} == {1}, "idx_words 不该是唯一索引"
    assert {item[1] for item in found["uk_words"]} == {0}, "uk_words 必须是唯一索引"


@pytest.mark.allow_network
def test_rebuild_index_keeps_the_old_index_when_the_new_definition_fails():
    """建不成新定义时旧索引不许丢：删旧与加新同处一条 ``ALTER TABLE``，失败就整条不生效。

    旧实现是「先 ``DROP INDEX`` 再 ``CREATE INDEX``」两条语句，DDL 隐式提交让 ``begin()`` 包不住：
    ``CREATE`` 报 1072（列不存在）时旧索引已经删掉、没人补回来，这张表就在启动路径
    （``init_db`` → ``ensure_wallet_schema``）上裸着跑。这里把「库里没有的列」交给 ``rebuild_index``：
    必须先抛，且事后 ``SHOW INDEX`` 仍是原来那条（名字、唯一性、列清单一个都没变）。
    """
    with temporary_mysql_database("atomic", install_schema=False) as engine:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE probe_cards (id INT NOT NULL AUTO_INCREMENT, "
                    "user_id VARCHAR(64) NOT NULL, PRIMARY KEY (id))"
                )
            )
            conn.execute(text("CREATE UNIQUE INDEX uk_cards_user ON probe_cards(user_id)"))
        before = _indexes_of(engine, "probe_cards")
        with pytest.raises(DBAPIError):
            fusion_db.rebuild_index(
                engine, "probe_cards", "uk_cards_user", ("no_such_column",), unique=True
            )
        after = _indexes_of(engine, "probe_cards")

    assert before == {"uk_cards_user": [(1, 0, "user_id")]}, before
    assert after == before, "建索引失败后旧索引必须原样还在，否则这张表在这段时间里裸奔"
