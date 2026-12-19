"""生成器的键列形态：声明成 LONGTEXT 又参与键的列必须在导出时停下来点名，不许生成导入即死的脚本。

C-1 之后口径变了：模块声明直接写 MySQL 语法、原样导出，生成器不再做方言翻译，
「按键推定类型」（收窄 TEXT、还原 LONGTEXT）那一层已经不存在。判据随之落到**脚本正文**上：
:func:`gen_sql_init.longtext_key_columns` 读导出结果，键列落在 LONGTEXT 上就点名表.列，
``build()`` 见到非空清单抛 ``SqlShapeError``、``main()`` 以退出码 3 收场。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import List, Tuple

import pytest

PROJECT = Path(__file__).resolve().parents[2]
SCRIPT = PROJECT / "scripts" / "gen_sql_init.py"


def load_generator():
    spec = importlib.util.spec_from_file_location("gen_sql_init_shape_module", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


@pytest.fixture(scope="module")
def generator():
    return load_generator()


#: 键的三种写法：列上内联 UNIQUE、表级 UNIQUE 约束、另起一条 CREATE UNIQUE INDEX。
#: 三种都要抓到：判据读的是脚本正文里的建表语句与建索引语句，两条来源都得算进键集合。
KEYED_BY_INLINE_UNIQUE: Tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS probe_key_longtext ("
    "id INTEGER NOT NULL, x LONGTEXT NOT NULL, UNIQUE (x))",
)
KEYED_BY_TABLE_CONSTRAINT: Tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS probe_key_longtext ("
    "id INTEGER NOT NULL, x LONGTEXT NOT NULL, CONSTRAINT uk_probe_x UNIQUE (x))",
)
KEYED_BY_CREATE_INDEX: Tuple[str, ...] = (
    "CREATE TABLE IF NOT EXISTS probe_key_longtext ("
    "id INTEGER NOT NULL, x LONGTEXT NOT NULL)",
    "CREATE UNIQUE INDEX uk_probe_key_longtext_x ON probe_key_longtext (x)",
)
KEYED_FORMS = {
    "inline_unique": KEYED_BY_INLINE_UNIQUE,
    "table_constraint": KEYED_BY_TABLE_CONSTRAINT,
    "create_index": KEYED_BY_CREATE_INDEX,
}


def _build_with_probe(generator, monkeypatch, statements: Tuple[str, ...]):
    """把探针当成一个模块喂给整套生成流程：建表语句与建索引语句都按真实路径过一遍。

    只替换模块清单与取语句的函数，``build()`` 的其余部分（并入 KEY 子句、逐表导出、最后
    那道键列判据）都是生产那一套——三种键写法因此都能验到「导出真的会停」。
    """
    real_statements = generator.ddl_statements
    monkeypatch.setattr(generator, "DDL_MODULES", (("探针", ("probe_shape_module",)),))
    monkeypatch.setattr(
        generator,
        "ddl_statements",
        lambda name: list(statements) if name == "probe_shape_module" else real_statements(name),
    )
    return generator.build()


def _problems(generator, statements: Tuple[str, ...]) -> List[str]:
    """按生成器的口径判一份脚本正文：返回导入即死的键列清单，空表示这份正文能导。

    语句按脚本里的样子逐条以 ``;`` 收尾再拼——判据读的是导出的正文，不是内存里的语句元组。
    """
    return generator.longtext_key_columns("\n".join(f"{statement};" for statement in statements))


@pytest.mark.parametrize("form", sorted(KEYED_FORMS))
def test_longtext_key_column_is_refused(generator, monkeypatch, form):
    """声明成 LONGTEXT 又参与键：判据点名表.列并说明索引不接受大对象，脚本不许产出。"""
    problems = _problems(generator, KEYED_FORMS[form])
    assert len(problems) == 1, problems
    message = problems[0]
    assert "probe_key_longtext.x" in message
    assert "LONGTEXT" in message
    assert "同时参与索引" in message
    assert "无前缀的大对象" in message
    # 判据不只停在函数上：整套生成（含把 CREATE INDEX 并进 KEY 子句）必须真的停下来。
    with pytest.raises(generator.SqlShapeError) as caught:
        _build_with_probe(generator, monkeypatch, KEYED_FORMS[form])
    assert "probe_key_longtext.x" in str(caught.value)


def test_longtext_primary_key_column_is_refused(generator):
    """主键也是键：LONGTEXT 列做主键同样不接受无前缀的大对象索引。"""
    statements = (
        "CREATE TABLE IF NOT EXISTS probe_key_longtext ("
        "x LONGTEXT NOT NULL, note TEXT, PRIMARY KEY (x))",
    )
    problems = _problems(generator, statements)
    assert len(problems) == 1, problems
    assert "probe_key_longtext.x" in problems[0]


def test_longtext_off_key_is_kept_verbatim(generator):
    """不参与任何键的 LONGTEXT 列照原样导出，宽度一根都不许丢。"""
    statements = (
        "CREATE TABLE IF NOT EXISTS probe_plain_longtext ("
        "id INTEGER NOT NULL PRIMARY KEY, x LONGTEXT NOT NULL, note TEXT)",
    )
    assert _problems(generator, statements) == []
    script = generator.render_declared(statements[0])
    assert "x LONGTEXT" in script
    assert "x VARCHAR" not in script
    assert "note TEXT" in script


def test_plain_text_key_column_is_exported_as_declared(generator):
    """键列的类型由声明负责：写 ``VARCHAR(191)`` 就导出 ``VARCHAR(191)``，生成器不再按键推定类型。

    生成器只拦 LONGTEXT 这种「写出来就导不进」的形态；普通 TEXT 进键同样报 1170，
    那道闸落在真库上（``test_sql_dialect_gate`` 用 ``sql/init.sql`` 建库后逐列查键类型）。
    """
    narrowed = (
        "CREATE TABLE IF NOT EXISTS probe_text_key ("
        "id INTEGER NOT NULL, x VARCHAR(191) NOT NULL, UNIQUE (x))",
    )
    script = generator.render_declared(narrowed[0])
    assert "x VARCHAR(191)" in script
    assert "x LONGTEXT" not in script
    # 写 TEXT 就导出 TEXT：生成器不再按键偷偷改类型，键列的宽度由声明自己写死。
    wide = (
        "CREATE TABLE IF NOT EXISTS probe_text_key ("
        "id INTEGER NOT NULL, x TEXT NOT NULL, UNIQUE (x))",
    )
    assert "x TEXT" in generator.render_declared(wide[0])


def test_real_longtext_columns_are_still_widened(generator):
    """现网四个 LONGTEXT 列都不在键上：整套生成照旧导出 LONGTEXT，一条都不能被新判据误伤。"""
    text, _total = generator.build()
    for table, column in (
        ("payment_order", "raw_payload"),
        ("fusion_macro_snapshot", "raw_json"),
        ("fusion_macro_stat_snapshot", "payload_json"),
        ("fusion_news_sentiment_snapshot", "payload_json"),
    ):
        body = text.split(f"CREATE TABLE IF NOT EXISTS {table} ", 1)[1].split(";", 1)[0]
        line = [item for item in body.splitlines() if item.strip().startswith(column)][0]
        assert "LONGTEXT" in line.upper(), f"{table}.{column} 没有导出成 LONGTEXT：{line}"


def test_main_exits_non_zero_when_a_key_column_is_longtext(generator, monkeypatch, capsys):
    """报错要传到 main()：非零退出码 + stderr 点名，不许悄悄跳过或换成折中类型。"""
    probe = (
        "CREATE TABLE IF NOT EXISTS probe_key_longtext ("
        "id INTEGER NOT NULL, x LONGTEXT NOT NULL, UNIQUE (x))",
    )
    real_collect = generator.collect

    def with_probe():
        base_groups, _groups = real_collect()
        return base_groups, [("探针", list(probe))]

    monkeypatch.setattr(generator, "collect", with_probe)
    code = generator.main(["--count"])
    assert code == 3
    message = capsys.readouterr().err
    assert "probe_key_longtext.x" in message
    assert "生成失败" in message


def test_committed_script_is_not_drifted(generator):
    """生成口径没变：已提交的脚本仍与生成器逐表一致，drift=0、退出码 0。"""
    assert generator.main(["--check"]) == 0
