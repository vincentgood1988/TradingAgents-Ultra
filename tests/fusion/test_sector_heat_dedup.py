"""板块横截面去重：剥离 Ⅱ/Ⅲ 等罗马后缀后的名称前缀 + 涨跌幅两位小数判等。

净流入退出判等键，缺资金流也能合并；涨跌幅缺失的行不参与判重、原样保留。
读路径用同一套键折叠历史脏行，输出里的 ``sector_name`` 保持原始名称。
"""

from __future__ import annotations

import pytest

from fusion.sector import heat, rotation


def _board(name: str, rank: int | None, change_pct: float | None = 1.23) -> dict:
    row = {
        "sector_code": f"BK-{name}",
        "sector_name": name,
        "change_pct": change_pct,
        "turnover": 2.5,
        "up_count": 30,
        "down_count": 12,
        "leader": "示例股",
        "leader_pct": 5.0,
    }
    if rank is not None:
        row["rank"] = rank
    return row


def _flow(name: str, net_inflow: float | None, change_pct: float | None = None) -> dict:
    row = {"sector_code": f"BK-{name}", "sector_name": name, "net_inflow": net_inflow}
    if change_pct is not None:
        row["change_pct"] = change_pct
    return row


def test_dedup_prefix_strips_suffix_and_takes_length_based_prefix():
    """后缀剥离后：≥4 字取前 4 字、<4 字取前 2 字；输出名不受影响。"""
    assert heat.dedup_prefix("综合Ⅱ") == "综合"
    assert heat.dedup_prefix("综合 Ⅲ ") == "综合"
    assert heat.dedup_prefix("综合Ⅱ级") == "综合"
    assert heat.dedup_prefix("综合Ⅳ级") == "综合"
    assert heat.dedup_prefix("综合Ⅴ级") == "综合"
    assert heat.dedup_prefix("综合Ⅰ级") == "综合"
    assert heat.dedup_prefix("半导体") == "半导"
    assert heat.dedup_prefix("医疗器械") == "医疗器械"
    assert heat.dedup_prefix("") == ""


def test_short_names_with_roman_suffix_merge_to_one():
    """综合 / 综合Ⅱ / 综合Ⅲ 同涨跌幅 → 只留 1 条，留下的是 rank 最小的原值。"""
    board = [_board("综合", 3), _board("综合Ⅱ", 4), _board("综合Ⅲ", 5)]

    out = heat.merge_cross_section(board, [])

    assert len(out) == 1, "短名剥后缀后同前缀同涨跌幅必须合并"
    out_name = out[0]["sector_name"]
    assert out_name in {"综合", "综合Ⅱ", "综合Ⅲ"}
    assert out_name == "综合", "rank 靠前的原值胜出，名字不改写"


def test_long_names_with_roman_suffix_merge_to_one():
    """半导体 / 半导体Ⅱ / 半导体Ⅲ：前 4 字相同、数值相同 → 只留 1 条。"""
    board = [_board("半导体", 7), _board("半导体Ⅱ", 8), _board("半导体Ⅲ", 9)]

    out = heat.merge_cross_section(board, [])

    assert len(out) == 1
    out_name = out[0]["sector_name"]
    assert out_name in {"半导体", "半导体Ⅱ", "半导体Ⅲ"}
    assert out_name == "半导体"


def test_two_char_name_uses_first_two_chars():
    """白酒不足 4 字：剥后缀后前 2 字相同 + 涨跌幅相同 → 判重。"""
    board = [_board("白酒", 1), _board("白酒Ⅱ", 2)]

    out = heat.merge_cross_section(board, [])

    assert len(out) == 1
    out_name = out[0]["sector_name"]
    assert out_name in {"白酒", "白酒Ⅱ"}
    assert out_name == "白酒"


def test_missing_inflow_still_merges_for_short_names():
    """净流入不参与判等：综合 / 综合Ⅱ 都没有资金流，同涨跌幅仍合并。"""
    board = [_board("综合", 3), _board("综合Ⅱ", 4)]

    out = heat.merge_cross_section(board, [])

    assert len(out) == 1, "缺资金流不再跳过判重"
    assert out[0]["net_inflow"] is None
    out_name = out[0]["sector_name"]
    assert out_name == "综合", "留下的名称与原始行逐字相等"


def test_same_prefix_same_change_merges_and_keeps_smaller_rank():
    """照明设备Ⅱ / Ⅲ：前缀、涨跌幅全等 → 合成一条，留下 rank=26 的那条。"""
    board = [_board("照明设备Ⅱ", 26), _board("照明设备Ⅲ", 27)]
    flow = [_flow("照明设备Ⅱ", 3.2e8), _flow("照明设备Ⅲ", 3.2e8)]

    out = heat.merge_cross_section(board, flow)

    assert len(out) == 1, "两条重复行应当合成一条"
    out_name = out[0]["sector_name"]
    assert out_name == "照明设备Ⅱ", "留下的是 rank=26 的那条"
    # 保留行自己那段资金流口径不被丢掉
    assert out[0]["net_inflow"] == pytest.approx(3.2e8)
    assert out[0]["change_pct"] == pytest.approx(1.23)


def test_rank_missing_falls_back_to_input_order():
    """两条都没有 rank：按入参先后留第一条，不反向、不随机。"""
    board = [_board("照明设备Ⅱ", None), _board("照明设备Ⅲ", None)]
    flow = [_flow("照明设备Ⅱ", 3.2e8), _flow("照明设备Ⅲ", 3.2e8)]

    out = heat.merge_cross_section(board, flow)

    assert len(out) == 1
    assert out[0]["sector_name"] == "照明设备Ⅱ"


def test_better_rank_arriving_later_replaces_the_earlier_kept_row():
    """rank 26 排在入参最后：先入选的 28 / 27 都要被丢掉，只留一条 rank=26。"""
    board = [_board("照明设备Ⅳ", 28), _board("照明设备Ⅲ", 27), _board("照明设备Ⅱ", 26)]
    flow = [
        _flow("照明设备Ⅳ", 3.2e8),
        _flow("照明设备Ⅲ", 3.2e8),
        _flow("照明设备Ⅱ", 3.2e8),
    ]

    out = heat.merge_cross_section(board, flow)

    assert len(out) == 1, "链式替换后只剩一条"
    assert out[0]["sector_name"] == "照明设备Ⅱ", "rank=26 虽排最后，仍是唯一保留的那条"


def test_missing_change_pct_is_not_duplicate():
    """两条涨跌幅都缺（None）：不参与判重，原样保留。"""
    board = [_board("照明设备Ⅱ", 26, change_pct=None), _board("照明设备Ⅲ", 27, change_pct=None)]
    flow = [_flow("照明设备Ⅱ", 3.2e8), _flow("照明设备Ⅲ", 3.2e8)]

    out = heat.merge_cross_section(board, flow)

    assert len(out) == 2, "涨跌幅缺失不因 None == None 误合"
    assert [item["sector_name"] for item in out] == ["照明设备Ⅱ", "照明设备Ⅲ"]
    assert all(item["change_pct"] is None for item in out)


def test_float_noise_in_change_pct_merges_and_keeps_smaller_rank():
    """涨跌幅只差在小数末位（1234.5 与 1234.5000001）：同一板块的两种口径，必须合。"""
    board = [
        _board("照明设备Ⅱ", 26, change_pct=1234.5),
        _board("照明设备Ⅲ", 27, change_pct=1234.5000001),
    ]

    out = heat.merge_cross_section(board, [])

    assert len(out) == 1, "精度噪声不算实质差异，应当合并"
    assert out[0]["sector_name"] == "照明设备Ⅱ", "留 rank 较小的那条"


def test_substantially_different_inflow_still_merges():
    """净流入退出判等键：前缀与涨跌幅相同即合并，资金流差多少都不影响。"""
    board = [_board("照明设备Ⅱ", 26), _board("照明设备Ⅲ", 27)]
    flow = [_flow("照明设备Ⅱ", 1234.5), _flow("照明设备Ⅲ", 1300.0)]

    out = heat.merge_cross_section(board, flow)

    assert len(out) == 1, "净流入不参与判等"
    assert out[0]["sector_name"] == "照明设备Ⅱ"


def test_different_prefix_or_change_does_not_merge():
    """前缀不同（医疗器械 / 医疗美容）或涨跌幅不同（白酒 / 白酒Ⅱ）都不合并。"""
    board = [
        _board("医疗器械", 1),
        _board("医疗美容", 2),
        _board("白酒", 3, change_pct=1.23),
        _board("白酒Ⅱ", 4, change_pct=2.34),
    ]

    out = heat.merge_cross_section(board, [])

    assert [item["sector_name"] for item in out] == ["医疗器械", "医疗美容", "白酒", "白酒Ⅱ"]


def test_collapse_duplicates_keeps_best_rank_and_is_idempotent():
    """读路径折叠：同键只留 rank 最靠前的一条（缺 rank 按出现先后），幂等，不改入参。"""
    rows = [
        {"trade_date": "2026-11-20", "sector_name": "综合Ⅱ", "change_pct": -4.87, "rank": 1},
        {"trade_date": "2026-11-20", "sector_name": "综合Ⅲ", "change_pct": -4.87, "rank": 2},
        {"trade_date": "2026-11-20", "sector_name": "综合", "change_pct": -4.87, "rank": 3},
        {"trade_date": "2026-11-20", "sector_name": "银行", "change_pct": 0.36, "rank": 4},
    ]

    once = heat.collapse_duplicates(rows)
    twice = heat.collapse_duplicates(once)

    assert [item["sector_name"] for item in once] == ["综合Ⅱ", "银行"]
    assert twice == once, "再折叠一次结果不变（幂等）"
    out_name = once[0]["sector_name"]
    assert out_name == "综合Ⅱ", "留下名次最靠前那条的原始名称，逐字不改"
    assert len(rows) == 4 and rows[0]["sector_name"] == "综合Ⅱ", "不修改入参"


def test_collapse_duplicates_prefers_best_rank_when_input_is_unsorted():
    """入参不是 rank 升序时，仍留名次最小的那条，不看出参先后。"""
    rows = [
        {"sector_name": "综合Ⅲ", "change_pct": -4.87, "rank": 9},
        {"sector_name": "综合Ⅱ", "change_pct": -4.87, "rank": 2},
        {"sector_name": "综合", "change_pct": -4.87, "rank": 5},
    ]

    out = heat.collapse_duplicates(rows)

    assert len(out) == 1
    assert out[0]["sector_name"] == "综合Ⅱ"
    assert out[0]["rank"] == 2


def test_collapse_duplicates_lets_ranked_row_beat_unranked_row():
    """名次缺失视为最差：后来居上的有名次行替换掉先到的无名次行。"""
    rows = [
        {"sector_name": "综合Ⅱ", "change_pct": -4.87},
        {"sector_name": "综合", "change_pct": -4.87, "rank": 7},
    ]

    out = heat.collapse_duplicates(rows)

    assert len(out) == 1
    assert out[0]["sector_name"] == "综合"
    assert out[0]["rank"] == 7


def test_collapse_duplicates_keeps_rows_without_change_pct():
    """读路径同样不拿 None == None 判重：涨跌幅缺失的行原样保留。"""
    rows = [
        {"sector_name": "综合Ⅱ", "change_pct": None},
        {"sector_name": "综合Ⅲ", "change_pct": None},
    ]

    out = heat.collapse_duplicates(rows)

    assert [item["sector_name"] for item in out] == ["综合Ⅱ", "综合Ⅲ"]


def test_build_payload_collapses_historical_duplicate_rows():
    """接口组装前折叠：历史库里三条综合行只上屏一条，名称保持原值。"""
    rows = [
        {"sector_name": "综合Ⅱ", "sector_code": "综合Ⅱ", "change_pct": -4.87, "rank": 1},
        {"sector_name": "综合Ⅲ", "sector_code": "综合Ⅲ", "change_pct": -4.87, "rank": 2},
        {"sector_name": "银行", "sector_code": "银行", "change_pct": 0.36, "rank": 3, "net_inflow": 1.0e8},
    ]

    payload = rotation.build_payload("2026-11-20", rows)

    names = [card["sector_name"] for card in payload["sectors"]]
    assert names == ["综合Ⅱ", "银行"]
    assert payload["summary"]["total"] == 2


def test_analyze_payload_collapses_the_same_duplicate_rows():
    """研判视图与轮动视图读同一天数据，折叠后板块数必须一致。"""
    rows = [
        {"sector_name": "综合Ⅱ", "sector_code": "综合Ⅱ", "change_pct": -4.87, "rank": 1},
        {"sector_name": "综合Ⅲ", "sector_code": "综合Ⅲ", "change_pct": -4.87, "rank": 2},
        {"sector_name": "银行", "sector_code": "银行", "change_pct": 0.36, "rank": 3, "net_inflow": 1.0e8},
    ]

    rotation_payload = rotation.build_payload("2026-11-20", rows)
    analyze_payload = rotation.analyze_payload("2026-11-20", rows)

    assert analyze_payload["summary"]["total"] == rotation_payload["summary"]["total"] == 2
    names = [card["sector_name"] for card in analyze_payload["items"]]
    assert names == ["综合Ⅱ", "银行"]
