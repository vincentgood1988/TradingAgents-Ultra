"""D6-FIX36 第 3 条：配额表必须由生成器进 ``sql/init.sql``，不许手写塞进去。

口径：

- ``fusion_usage_daily`` 走 ``scripts/gen_sql_init.py`` 的 ``DDL_MODULES``（``admin.quota_store``）生成，
  建表语句与 ``quota_store.DDL`` 逐字一致；手写一条在 ``--check`` 下会被判成漂移；
- 运行期 ``quota_store.ensure()`` 那条路径不动：两条路径同构，不是二选一。

守门人仍是既有用例 ``test_committed_script_matches_the_generator``（``--check`` 必须 0），本文件补的是
「这张表是怎么进来的」与「语句是不是同一份」。
"""

from __future__ import annotations

import re
from typing import List

from admin import quota_store
from test_sql_init_generated import generator  # noqa: F401  —— 复用同一份加载器

TABLE = "fusion_usage_daily"
TABLE_HEAD = f"CREATE TABLE IF NOT EXISTS {TABLE}"


def squeeze(statement: str) -> str:
    """去掉全部空白：换行与制表是生成器的排版，不属于语句内容，逐字比对时不看它们。"""
    return "".join(statement.split())


def statement_of(script: str) -> str:
    """从整份脚本里取出这张表的建表语句（到分号为止）。"""
    start = script.index(TABLE_HEAD)
    return script[start : script.index(";", start)]


def test_the_generator_takes_the_table_from_the_quota_module(generator):
    """表的来源是 ``DDL_MODULES`` 里的 ``admin.quota_store``，不是别处另抄的一份。"""
    modules: List[str] = [module for _label, group in generator.DDL_MODULES for module in group]
    assert "admin.quota_store" in modules
    assert any(TABLE_HEAD in item for item in generator.ddl_statements("admin.quota_store"))


def test_committed_script_carries_the_quota_table(generator, committed_sql=None):
    """产物里确有这张表：全新 MySQL 库走 init.sql 建库时不会缺配额表。"""
    script = (generator.TARGET).read_text(encoding="utf-8")
    assert TABLE_HEAD in script


def test_generated_statement_matches_the_module_ddl_verbatim(generator):
    """生成的列清单与 ``quota_store.DDL`` 一字不差：两条建表路径同构。"""
    script = generator.TARGET.read_text(encoding="utf-8")
    head, tail = generator.split_column_list(statement_of(script), TABLE)
    assert head.startswith(TABLE_HEAD)
    # split_column_list 只切到列清单的收尾括号之前，补回它才是完整语句
    assert squeeze(head + ")") == squeeze(quota_store.DDL[0])
    # 表选项是生成器统一加的，列清单之后才有
    assert tail.strip().startswith(")")
    assert "DEFAULT CHARSET=utf8mb4" in tail


def test_removing_the_module_from_the_plan_drops_the_table(generator, monkeypatch):
    """从 ``DDL_MODULES`` 里摘掉这个模块，产物里就没有这张表：证明它是被生成的，不是手写的。"""
    plan = tuple(
        (label, tuple(module for module in group if module != "admin.quota_store"))
        for label, group in generator.DDL_MODULES
    )
    monkeypatch.setattr(generator, "DDL_MODULES", plan)

    text, total = generator.build()
    assert total > 0
    assert TABLE_HEAD not in text


def test_hand_written_table_without_the_module_is_reported_as_drift(generator, tmp_path, monkeypatch):
    """只往 init.sql 里手写这张表、不给 ``DDL_MODULES`` 加模块：``--check`` 必须判红。"""
    script = generator.TARGET.read_text(encoding="utf-8")
    kept = script[script.index(TABLE_HEAD) : script.index(";", script.index(TABLE_HEAD)) + 1]
    without = script.replace(kept, "", 1)
    assert TABLE_HEAD not in without

    target = tmp_path / "init.sql"
    target.write_text(without, encoding="utf-8")
    assert generator.main(["--check", "--target", str(target)]) == 1

    plan = tuple(
        (label, tuple(module for module in group if module != "admin.quota_store"))
        for label, group in generator.DDL_MODULES
    )
    monkeypatch.setattr(generator, "DDL_MODULES", plan)
    # 反过来：手工塞进去的那份留着、模块摘掉，同样判红——两条真源只有同一份才不会漂
    hand = tmp_path / "hand.sql"
    hand.write_text(script, encoding="utf-8")
    assert generator.main(["--check", "--target", str(hand)]) == 1
