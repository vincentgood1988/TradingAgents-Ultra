"""D1 门禁第二十二轮 2 条复核意见的判别性用例：每条一个 ``test_item_NN_`` 前缀。

两条都钉「解析失败静默变成一次成功的空结果」与「席位少掉时看不出成因」这一类：修好之前
的代码上这些用例是红的，读到的正是把解析口径失效混成「这个窗口没数据」的那种结果。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

#: 中债表构造复用既有用例里的那一份：同一种表头拼法写两遍就是两份要一起改的代码。
from test_d1fix2_ocr import _bond_html


# ---------------------------------------------------------------------------
# 条目 1：中债表里国债行齐全、却一条都读不出数 —— 与「一行国债都没有」同一种处置
# ---------------------------------------------------------------------------

def _treasury_row(day: str, value: str) -> List[str]:
    return ["中债国债收益率曲线", day, "1.1", "1.2", "1.3", "1.4", "1.5", "1.6", value, "2.0"]


#: 日期列整列不可解析：两行都是国债曲线行、列数也够，只是日期位读不出一组数字。
BOND_BAD_DATES = [_treasury_row("无", "1.70"), _treasury_row("—", "1.75")]

#: 10Y 那一整列读不出有限数：日期读得出，收益率位是空值 / NaN。
BOND_BAD_VALUES = [_treasury_row("2026-09-09", ""), _treasury_row("2026-09-30", "nan")]


def test_item_01_all_treasury_rows_with_unreadable_dates_is_a_parse_error():
    """旧实现返回 ``[]``：上层按 ``empty_series`` 记成「这个窗口没数据」，口径失效被吃掉。"""
    from fusion.macro.official_api import parse_yield_table

    with pytest.raises(ValueError) as caught:
        parse_yield_table(_bond_html(BOND_BAD_DATES))

    assert "国债数据全部读不出" in str(caught.value)


def test_item_01_all_treasury_rows_with_non_finite_values_is_a_parse_error():
    """10Y 列整列读不出数同样是「读不出」，不是「这个月没有收益率」。"""
    from fusion.macro.official_api import parse_yield_table

    with pytest.raises(ValueError) as caught:
        parse_yield_table(_bond_html(BOND_BAD_VALUES))

    assert "国债数据全部读不出" in str(caught.value)


def test_item_01_one_readable_treasury_row_is_still_enough():
    """口径锁：只要有一行读得出就照常返回，读不出的行按跳过处理，不整表报错。"""
    from fusion.macro.official_api import parse_yield_table

    html = _bond_html([_treasury_row("无", "1.70"), _treasury_row("2026-09-30", "1.75")])

    assert parse_yield_table(html) == [{"period_code": "202609", "value": 1.75}]


# ---------------------------------------------------------------------------
# 条目 2：席位行金额读不出 —— 成因要跟着榜单行出去，不能只留在日志里
# ---------------------------------------------------------------------------

#: 沪市每日交易信息片段：买入分区标题在，第一条席位行的金额位只有一个 ``,``。
SSE_SEAT_BAD_AMOUNT = [
    "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
    "(1) 600569 安阳钢铁 10.18% 113800476 20849.10",
    "证券代码: 600569 证券简称: 安阳钢铁",
    "买入营业部名称",
    "(1) 某证券营业部          ,",
    "(2) 另一证券营业部          1234.00",
]


class _SseFileHttp:
    """上交所每日交易信息替身：只回这一份文件，别家交易所不参与。"""

    def __init__(self, lines: List[str]) -> None:
        self._lines = lines

    def get(self, url: str, params=None, headers=None, timeout=None):
        text = "cb(" + json.dumps({"fileContents": list(self._lines)}, ensure_ascii=False) + ")"
        return SimpleNamespace(status_code=200, text=text, content=text.encode("utf-8"))


def _sse_rows(lines: List[str]) -> List[Dict[str, Any]]:
    from fusion.config import FusionConfig
    from fusion.longhubang.exchange import ExchangeLhbAdapter

    adapter = ExchangeLhbAdapter(
        FusionConfig({"FUSION_ENABLE_LONGHUBANG": "true"}),
        http=_SseFileHttp(lines),
        interval_sec=0.0,
    )
    adapter.max_retries = 0
    rows, _records = adapter._fetch_sse("2026-11-06", 5, True)
    return rows


def test_item_02_adapter_row_carries_the_bad_amount_count():
    """旧实现的行上没有这个键：读回执的人分不出「金额坏了」与「版式换了标题」。"""
    rows = _sse_rows(SSE_SEAT_BAD_AMOUNT)

    assert rows[0]["seats_bad_amount"] == 1
    assert rows[0]["seats_unmatched"] == 0, "这不是「缺买卖分区标题」，两种留痕要分开"
    # 同区还有一条读得出的席位行：席位没缺，缺的是一条记录，条数就是刚才那一个。
    assert rows[0]["seats_missing"] is False


def test_item_02_whole_block_of_bad_amounts_reports_both_facts():
    """整块席位行金额都读不出：条数给全，``seats_missing`` 同时点出「这一只没有席位记录」。"""
    all_bad = [line.replace("          1234.00", "          ..") for line in SSE_SEAT_BAD_AMOUNT]

    rows = _sse_rows(all_bad)

    assert rows[0]["seats_bad_amount"] == 2
    assert rows[0]["seats_missing"] is True


def test_item_02_normal_layout_reports_zero_bad_amount():
    """口径锁：金额都读得出时这个计数为 0，席位照常归位。"""
    normal = [line.replace("          ,", "          1234.00") for line in SSE_SEAT_BAD_AMOUNT]

    rows = _sse_rows(normal)

    assert rows[0]["seats_bad_amount"] == 0
    assert rows[0]["seats_missing"] is False
