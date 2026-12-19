"""行业成分股本地化：映射表读取、白名单三分支与取数脚本的重复执行。"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from fusion import db
from fusion.picker import industry_map_store as store
from fusion.picker import sources
from fusion.picker.base import PickerUnavailable, StrategyError
from fusion.picker.sources import PickerDataUnavailable, industry_code_whitelist
from scripts import sync_industry_map

SEMICONDUCTOR = {"600001", "600002", "600003"}
BANK = {"000001"}
MEDICINE = {"600276", "000538"}


@pytest.fixture
def engine(mysql_scratch):
    """临时 MySQL 库：注入融合层引擎，再让映射表自己的 DDL 建表。"""
    created = mysql_scratch("industry-map")
    db.set_engine(created)
    store.ensure_schema(created)
    try:
        yield created
    finally:
        db.set_engine(None)


def _count(engine, table: str) -> int:
    with engine.begin() as conn:
        return int(conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar() or 0)


# ── 映射表读取 ──────────────────────────────────────────────


def test_empty_table_reads_as_empty_mapping(engine):
    assert store.load_industry_map(engine) == {}


def test_missing_table_reads_as_empty_mapping_without_raising(mysql_scratch):
    created = mysql_scratch("industry-map-missing")
    assert store.load_industry_map(created) == {}


def test_rows_group_into_board_to_six_digit_codes(engine):
    sync_industry_map.write_board(engine, "半导体", "BK1036", SEMICONDUCTOR | {"SZ000002"})

    assert store.load_industry_map(engine) == {
        "半导体": SEMICONDUCTOR | {"000002"},
    }


def test_read_error_is_not_swallowed_as_empty(monkeypatch, mysql_scratch):
    def boom(conn, name):
        raise RuntimeError("连接被重置")

    monkeypatch.setattr(store.db, "table_exists", boom)
    with pytest.raises(RuntimeError, match="连接被重置"):
        store.load_industry_map(mysql_scratch("industry-map-error"))


# ── 白名单三分支 ────────────────────────────────────────────


def test_hit_returns_the_board_code_set(engine):
    sync_industry_map.write_board(engine, "半导体", "BK1036", SEMICONDUCTOR)
    sync_industry_map.write_board(engine, "银行", "BK0475", BANK)

    assert industry_code_whitelist(["半导体"]) == SEMICONDUCTOR
    assert industry_code_whitelist(["半导体", "银行"]) == SEMICONDUCTOR | BANK


def test_unknown_industry_raises_strategy_error_naming_it(engine):
    sync_industry_map.write_board(engine, "半导体", "BK1036", SEMICONDUCTOR)

    with pytest.raises(StrategyError) as excinfo:
        industry_code_whitelist(["不存在的行业"])

    assert type(excinfo.value) is StrategyError
    assert not isinstance(excinfo.value, PickerUnavailable)
    assert "不存在的行业" in str(excinfo.value)


def test_common_alias_resolves_to_the_board_full_name(engine):
    """「医药」是通行叫法：归一到「医药生物」后取到的成分股必须与全名一致。"""
    sync_industry_map.write_board(engine, "医药生物", "BK0465", MEDICINE)

    assert industry_code_whitelist(["医药"]) == MEDICINE
    assert industry_code_whitelist(["医药生物"]) == MEDICINE


def test_colloquial_alias_table_covers_the_required_words():
    """口语词至少覆盖需求列出的这几组，目标必须是真实板块全名。"""
    assert sources.INDUSTRY_ALIASES["食品"] == "食品饮料"
    assert sources.INDUSTRY_ALIASES["白酒"] == "白酒Ⅱ"
    assert sources.INDUSTRY_ALIASES["银行"] == "银行"
    assert sources.INDUSTRY_ALIASES["汽车"] == "汽车整车"
    assert sources.INDUSTRY_ALIASES["光伏"] == "光伏设备"
    assert sources.INDUSTRY_ALIASES["军工"] == "国防军工"


def test_food_alias_returns_the_board_and_keeps_the_mapping(engine):
    """「食品」走别名命中「食品饮料」；返回值携带「输入词 → 板块」映射。"""
    sync_industry_map.write_board(engine, "食品饮料", "BK0438", {"600519", "603345"})

    whitelist = industry_code_whitelist(["食品"])

    assert whitelist == {"600519", "603345"}
    assert whitelist.matches == (sources.IndustryMatch("食品", "食品饮料", 1),)
    assert whitelist.matches[0].badge_text() == "食品 → 食品饮料"


def test_unique_containment_candidate_is_used_directly(monkeypatch):
    monkeypatch.setattr(
        sources,
        "load_industry_map",
        lambda: {"休闲食品": {"000001"}, "半导体": {"600001"}},
    )

    resolution = sources.resolve_industries(["休闲"])

    assert resolution.whitelist == {"000001"}
    assert resolution.matches == (sources.IndustryMatch("休闲", "休闲食品", 1, fuzzy=True),)
    assert resolution.matches[0].badge_text() == "休闲 → 休闲食品（模糊匹配，候选 1 个）"


def test_multiple_containment_candidates_pick_the_biggest_board(monkeypatch):
    """多候选取成分股数量最多的板块，并把候选数如实记进映射，不许静默。"""
    monkeypatch.setattr(
        sources,
        "load_industry_map",
        lambda: {
            "休闲食品": {"000001", "000002", "000003"},
            "休闲服务": {"000004"},
            "半导体": {"600001"},
        },
    )

    resolution = sources.resolve_industries(["休闲"])

    assert resolution.whitelist == {"000001", "000002", "000003"}
    match = resolution.matches[0]
    assert (match.board, match.candidates, match.fuzzy) == ("休闲食品", 2, True)


def test_whitelist_return_value_carries_the_resolution_mapping(monkeypatch):
    """模糊匹配不得静默：白名单返回值本身要能取到「输入词 → 板块 + 候选数」。"""
    monkeypatch.setattr(
        sources,
        "load_industry_map",
        lambda: {
            "休闲食品": {"000001", "000002"},
            "休闲服务": {"000003"},
        },
    )

    whitelist = sources.industry_code_whitelist(["休闲"])

    assert whitelist == {"000001", "000002"}
    assert [item.to_dict() for item in whitelist.matches] == [
        {"input": "休闲", "board": "休闲食品", "candidates": 2, "fuzzy": True}
    ]


def test_zero_containment_candidates_keep_the_existing_error_text(monkeypatch):
    monkeypatch.setattr(sources, "load_industry_map", lambda: {"半导体": {"600001"}})

    with pytest.raises(StrategyError) as excinfo:
        sources.resolve_industries(["新能源"])

    message = str(excinfo.value)
    assert message == (
        "行业「新能源」不在东财行业板块列表中，无法解析；"
        + sources._industry_choices_text()
    )
    assert "可用简称" in message and "可用大类" in message


def test_unknown_after_alias_still_raises_and_lists_available_aliases(engine):
    sync_industry_map.write_board(engine, "半导体", "BK1036", SEMICONDUCTOR)

    with pytest.raises(StrategyError) as excinfo:
        industry_code_whitelist(["新能源"])

    message = str(excinfo.value)
    assert "新能源" in message
    assert "可用简称" in message
    assert "医药→医药生物" in message


def test_empty_mapping_raises_picker_data_unavailable(engine):
    with pytest.raises(PickerDataUnavailable) as excinfo:
        industry_code_whitelist(["半导体"])

    message = str(excinfo.value)
    assert "映射表为空" in message
    assert "sync_industry_map" in message


def test_missing_table_raises_picker_data_unavailable(mysql_scratch):
    created = mysql_scratch("industry-map-missing-2")
    db.set_engine(created)
    try:
        with pytest.raises(PickerDataUnavailable) as excinfo:
            industry_code_whitelist(["半导体"])
    finally:
        db.set_engine(None)

    assert "映射表为空" in str(excinfo.value)


def test_read_failure_raises_picker_data_unavailable(monkeypatch):
    def boom():
        raise RuntimeError("连接被重置")

    monkeypatch.setattr(sources, "load_industry_map", boom)
    with pytest.raises(PickerDataUnavailable) as excinfo:
        industry_code_whitelist(["半导体"])

    message = str(excinfo.value)
    assert "成分股映射表读取失败" in message
    assert "连接被重置" in message


# ── 取数脚本：可重复执行、单板块失败不中断 ──────────────────


class FakeAk:
    """替身 akshare：板块列表与成分股都从内存取，``fail`` 里的板块抛错。"""

    def __init__(self, boards, members, fail=()):
        self.boards = boards
        self.members = members
        self.fail = set(fail)
        self.calls = []

    def stock_board_industry_name_em(self):
        return [
            {"板块名称": name, "板块代码": code} for name, code in self.boards
        ]

    def stock_board_industry_cons_em(self, symbol):
        self.calls.append(symbol)
        if symbol in self.fail:
            raise RuntimeError(f"{symbol} 取数失败")
        return [{"代码": code} for code in self.members.get(symbol, [])]


def _fake_ak():
    return FakeAk(
        boards=[("半导体", "BK1036"), ("银行", "BK0475"), ("失败板块", "BK9999")],
        members={
            "半导体": ["600001", "SZ000002", "600003"],
            "银行": ["000001"],
        },
        fail={"失败板块"},
    )


def test_sync_reports_three_counts_and_skips_single_board_failure(engine):
    summary = sync_industry_map.sync(ak=_fake_ak(), engine=engine)

    assert summary == {"boards_ok": 2, "boards_failed": 1, "rows": 4}
    assert _count(engine, store.MEMBER_TABLE) == 4
    assert _count(engine, store.BOARD_TABLE) == 2


def test_sync_is_repeatable_without_duplicate_rows(engine):
    sync_industry_map.sync(ak=_fake_ak(), engine=engine)
    summary = sync_industry_map.sync(ak=_fake_ak(), engine=engine)

    assert summary == {"boards_ok": 2, "boards_failed": 1, "rows": 4}
    assert _count(engine, store.MEMBER_TABLE) == 4
    assert _count(engine, store.BOARD_TABLE) == 2
    assert store.load_industry_map(engine)["半导体"] == {"600001", "600003", "000002"}


def test_empty_constituents_does_not_wipe_existing_members(engine):
    """接口抖动返回空表时按失败处理：已有成分股原样保留，不许被整块删空。"""
    sync_industry_map.sync(ak=_fake_ak(), engine=engine)

    starved = FakeAk(
        boards=[("半导体", "BK1036"), ("银行", "BK0475"), ("失败板块", "BK9999")],
        members={"半导体": [], "银行": ["000001"]},
        fail={"失败板块"},
    )
    summary = sync_industry_map.sync(ak=starved, engine=engine)

    assert summary == {"boards_ok": 1, "boards_failed": 2, "rows": 1}
    assert store.load_industry_map(engine)["半导体"] == {"600001", "600003", "000002"}


def test_empty_board_list_is_not_reported_as_success(engine):
    with pytest.raises(RuntimeError, match="板块列表返回空表"):
        sync_industry_map.sync(ak=FakeAk(boards=[], members={}), engine=engine)


def test_sync_limit_only_touches_leading_boards(engine):
    summary = sync_industry_map.sync(ak=_fake_ak(), engine=engine, limit=1)

    assert summary == {"boards_ok": 1, "boards_failed": 0, "rows": 3}
    assert set(store.load_industry_map(engine)) == {"半导体"}
