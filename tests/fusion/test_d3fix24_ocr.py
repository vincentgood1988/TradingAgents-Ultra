"""D3-FIX24：r37 判红的三条逐条落地。

约定与 D3-FIX18/19/20/21/22/23 同：用例名一律 ``test_item_<编号>_`` 开头，定性表
（``docs/D3-FIX24-定性表.md``）逐条引用这些名字，并贴上退回修前代码跑出的读数。
"""

from __future__ import annotations

import contextlib
import inspect
import logging

import pytest

from api.fusion import macro as macro_api
from conftest import temporary_mysql_database
from fusion.macro import nbs_api, scheduler as macro_scheduler, snapshot


def _body(**overrides):
    """一份形状完整的 ``/macro/stat`` 响应体（与落快照那条路拿到的同形）。"""
    body = snapshot.compose(series=nbs_api.demo_series(), source="nbs")
    body.update(overrides)
    return body


@pytest.fixture
def fresh_database():
    """按名字开临时真库：一条用例里开几套就删几套，退出时一起收干净。

    每条路径一套独立的库：业务日只能来自它自己那次写入，不受别的用例干扰。
    """
    with contextlib.ExitStack() as stack:
        def _fresh(name):
            engine = stack.enter_context(
                temporary_mysql_database("d3fix24-" + name, install_schema=False)
            )
            snapshot.ensure_schema(engine=engine)
            macro_scheduler.ensure_stat_schema(engine=engine)
            return engine
        yield _fresh


def _task_entry(fresh, body, trade_date=None, name="task"):
    """任务路径：先落宏观快照，再补统计快照；返回统计快照行里的业务日（没写就是 ``None``）。"""
    engine = fresh(name)
    stored = snapshot.record(body, engine=engine)
    written = macro_scheduler._store_stat_snapshot(stored, engine=engine, trade_date=trade_date)
    if written is None:
        return None
    return macro_scheduler.load_stat_snapshot(engine=engine)["trade_date"]


def _direct_entry(fresh, body, trade_date=None, name="direct"):
    """直写路径：``record_stat_snapshot`` 自己定业务日后追加一行。"""
    engine = fresh(name)
    row = macro_scheduler.record_stat_snapshot(body, trade_date=trade_date, engine=engine)
    return None if row is None else row["trade_date"]


# ---------------------------------------------------------------------------
# 条目 1：两条入口对「什么算合法业务日来源」同一份判据
# ---------------------------------------------------------------------------

def test_item_01_neither_entry_takes_the_snapshot_day_as_the_business_day(fresh_database, caplog):
    """只有 ``snapshot_date`` 的响应：两条入口都不写行，业务日同为「没有」。

    ``snapshot_date`` 是快照行的写入日，不是这批数据属于哪一天。修前直写入口拿它兜底、
    任务入口拒绝它，同一份 body 经两条入口得出两个答案（``2026-08-15`` 与「没有」）。
    """
    body = _body(data_date="")
    body["snapshot_date"] = "2026-08-15"

    with caplog.at_level(logging.WARNING, logger=macro_scheduler.__name__):
        direct = _direct_entry(fresh_database, body)
        task = _task_entry(fresh_database, body)

    assert direct is None and task is None, (direct, task)
    messages = [item.getMessage() for item in caplog.records]
    assert any("snapshot_date" in text and "写入日" in text for text in messages), messages


def test_item_01_both_entries_keep_the_period_when_it_is_present(fresh_database):
    """所属期在的响应：两条入口都按所属期写，钉住的业务日顶不掉它（回放旧响应靠这条）。"""
    body = _body(data_date="2026-08")
    body["snapshot_date"] = "2026-09-01"

    direct = _direct_entry(fresh_database, body, trade_date="2026-05-06")
    task = _task_entry(fresh_database, body, trade_date="2026-05-06")

    assert direct == task == "2026-08", (direct, task)


def test_item_01_both_entries_fall_back_to_the_same_pinned_day(fresh_database):
    """所属期缺失、调用方钉住了业务日：两条入口都按钉住的那天写。"""
    body = _body(data_date="")
    body["snapshot_date"] = "2026-08-15"

    direct = _direct_entry(fresh_database, body, trade_date="2026-05-06")
    task = _task_entry(fresh_database, body, trade_date="2026-05-06")

    assert direct == task == "2026-05-06", (direct, task)


def test_item_01_the_pinned_day_may_ride_in_the_body(fresh_database):
    """钉住的业务日有两个递送口子：参数，或响应体自带的 ``trade_date`` 键。

    直写入口的历史调用（补录脚本、``record_stat_snapshot({"trade_date": ...})`` 这类）
    把业务日放在 body 里，这条通路必须继续成立——它不是第三个来源，是同一条来源的另一个口子。
    """
    body = {"trade_date": "2026-01-06", "snapshot_date": "2026-01-07", "series": [{"indicator": "M4"}]}

    assert _direct_entry(fresh_database, body) == "2026-01-06"

    # 同一个 body 经任务路径（那条路自己带一份快照）也按 body 里的那一天写。
    stored = {"trade_date": "2026-01-06", "data_date": "", "series": [{"indicator": "M4"}]}
    engine = fresh_database("task-body-day")
    written = macro_scheduler._store_stat_snapshot(stored, engine=engine)
    assert written is not None
    assert macro_scheduler.load_stat_snapshot(engine=engine)["trade_date"] == "2026-01-06"


def test_item_01_one_resolver_decides_for_both_entries(fresh_database, monkeypatch):
    """两条入口都走同一个判据：换成桩之后两条路径的业务日一起变，没有第二份判定。"""
    assert not hasattr(macro_scheduler, "_stat_trade_date"), "旧的任务路径专用判定必须并进公共判据"
    seen = []

    def stub(payload, trade_date=None):
        seen.append(payload.get("data_date"))
        return "2026-01-09"

    monkeypatch.setattr(macro_scheduler, "_stat_business_day", stub)
    body = _body(data_date="2026-08")

    assert _direct_entry(fresh_database, body) == "2026-01-09"
    assert _task_entry(fresh_database, body) == "2026-01-09"
    assert seen, "判据一次都没被调用：业务日不是走 _stat_business_day 定的"


# ---------------------------------------------------------------------------
# 条目 2：失败文案与真实链序一致
# ---------------------------------------------------------------------------

#: 三级链每一级的展示名：与 :data:`fusion.macro.scheduler.DATASET_CHAIN` 一一对应。
LEVEL_NAMES = {
    macro_scheduler.PROVIDER_NBS: "统计局",
    macro_scheduler.PROVIDER_ASTOCK: "a-stock-data",
    macro_scheduler.PROVIDER_AKSHARE: "akshare",
}


def test_item_02_source_down_names_every_level_of_the_chain_in_order():
    """失败文案点名三级、且按 ``DATASET_CHAIN`` 的级序排：修前漏掉的正是 a-stock-data。"""
    text = macro_api.SOURCE_DOWN
    positions = [text.find(LEVEL_NAMES[provider]) for provider in macro_scheduler.DATASET_CHAIN]

    assert all(position >= 0 for position in positions), text
    assert positions == sorted(positions), text
    # 唯一带社融口径的那一级：漏了它，用户会以为只有两个源（修前就是这句）。
    assert "a-stock-data" in text, text


# ---------------------------------------------------------------------------
# 条目 3：凡描述取数来源的地方都与三级链一致
# ---------------------------------------------------------------------------

SOURCE_DESCRIPTIONS = {
    "模块说明": lambda: macro_api.__doc__ or "",
    "MacroService": lambda: macro_api.MacroService.__doc__ or "",
    "MacroService.stat": lambda: macro_api.MacroService.stat.__doc__ or "",
    "MacroService._sync": lambda: macro_api.MacroService._sync.__doc__ or "",
    "read_macro_stat": lambda: macro_api.read_macro_stat.__doc__ or "",
    "sync 查询描述": lambda: inspect.signature(macro_api.read_macro_stat)
    .parameters["sync"]
    .default.description,
}


@pytest.mark.parametrize("label", sorted(SOURCE_DESCRIPTIONS))
def test_item_03_every_source_description_names_the_three_level_chain(label):
    """每处「数从哪来」的说明都点名三级：统计局 → a-stock-data → akshare。"""
    text = SOURCE_DESCRIPTIONS[label]()
    for name in ("统计局", "a-stock-data", "akshare"):
        assert name in text, (label, text)


def test_item_03_no_description_claims_a_single_statistics_bureau_round():
    """修前 ``_sync`` 写「实采一轮统计局数据」：实际走的是逐数据集三级链，这句必须消失。"""
    for label, read in SOURCE_DESCRIPTIONS.items():
        assert "实采一轮统计局数据" not in read(), label
