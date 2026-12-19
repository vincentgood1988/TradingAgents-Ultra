"""逐笔残行与净额缺列两条 OCR 意见的回归用例。"""

from __future__ import annotations

from typing import Any, Dict, List

import pandas as pd


# ---------------------------------------------------------------------------
# 条目 1：分页逐笔里一条残行不许作废整页本来有效的记录
# ---------------------------------------------------------------------------

MINUTE_BODY = (
    '{"data":{"sh600519":{"data":{"data":["0930 1688.00 100 16880000","0931 1689.50 300 50685000"]}}}}'
)

#: 末条记录被截断（只剩两个字段）：其余两条是完整的买卖各一笔。
TICK_BODY_PARTIAL_TAIL = 'detail=[0, "0/09:30/1688.00/0.00/100/100.00/B|1/09:31/1689.50/0.01/200/202.00/S|2/09:3"]'

#: 整页一条都读不出来：对方版式变了，不是「当日没有逐笔」。
TICK_BODY_ALL_PARTIAL = 'detail=[0, "0/09:30/1688.00"]'

TICK_BODY_CLEAN = 'detail=[0, "0/09:30/1688.00/0.00/100/100.00/B"]'


class _Response:
    def __init__(self, text: str, status_code: int = 200) -> None:
        self.status_code = status_code
        self.text = text
        self.content = text.encode("utf-8")


class _TickHttp:
    """分钟线照常回，逐笔回预置文本。"""

    def __init__(self, tick_text: str) -> None:
        self.tick_text = tick_text
        self.calls: List[str] = []

    def get(self, url, params=None, headers=None, timeout=None):
        from fusion.monitor import quotes

        self.calls.append(url)
        return _Response(self.tick_text if url == quotes.TICK_URL else MINUTE_BODY)


def _tick_summary(tick_text: str) -> Dict[str, Any]:
    from fusion.monitor import quotes

    adapter = quotes.MonitorTencentAdapter(http=_TickHttp(tick_text))
    adapter.max_retries = 0
    return adapter._tick_summary("sh600519")


def test_item_01_partial_trailing_record_keeps_the_readable_records(caplog):
    """末页最后一条被截断：旧实现整页返回 ``None``，把两条有效记录一起丢掉。"""
    from fusion.monitor import quotes

    with caplog.at_level("WARNING", logger=quotes.logger.name):
        records = quotes.parse_ticks(TICK_BODY_PARTIAL_TAIL)

    assert records is not None
    assert [(row["time"], row["side"]) for row in records] == [("09:30", "B"), ("09:31", "S")]
    assert any("残行" in record.getMessage() for record in caplog.records), (
        [record.getMessage() for record in caplog.records]
    )


def test_item_01_tick_summary_keeps_the_valid_trades_when_the_last_row_is_partial():
    """落到逐笔摘要：两条有效成交照旧计入，缺值标记为假——旧实现读成「逐笔结构不符」。"""
    summary = _tick_summary(TICK_BODY_PARTIAL_TAIL)

    assert summary == {
        "count": 2,
        "buy_amount": 100.0,
        "sell_amount": 202.0,
        "missing": False,
    }


def test_item_01_page_without_a_single_readable_record_is_still_a_structure_mismatch(caplog):
    """口径锁：整页一条都读不出来仍是结构不符，不许折成「今日零笔」。"""
    from fusion.monitor import quotes

    with caplog.at_level("WARNING", logger=quotes.logger.name):
        summary = _tick_summary(TICK_BODY_ALL_PARTIAL)

    assert quotes.parse_ticks(TICK_BODY_ALL_PARTIAL) is None
    assert summary == {"count": 0, "buy_amount": 0.0, "sell_amount": 0.0, "missing": True}
    assert any("结构与预期不符" in record.getMessage() for record in caplog.records)


def test_item_01_clean_page_writes_no_partial_row_warning(caplog):
    """口径锁：没有残行时不许多出一条警告，否则真结构变更被噪声淹没。"""
    from fusion.monitor import quotes

    with caplog.at_level("WARNING", logger=quotes.logger.name):
        summary = _tick_summary(TICK_BODY_CLEAN)

    assert summary == {"count": 1, "buy_amount": 100.0, "sell_amount": 0.0, "missing": False}
    assert not [record for record in caplog.records if "残行" in record.getMessage()]


# ---------------------------------------------------------------------------
# 条目 2：净额缺列时按买卖派生，不许当成净额 0 参与排序
# ---------------------------------------------------------------------------

class _Frame:
    """``pandas.DataFrame`` 的最小替身：榜单解析只读 ``empty`` 与 ``to_dict``。"""

    def __init__(self, rows: List[dict]) -> None:
        self._rows = list(rows)
        self.empty = not self._rows

    def to_dict(self, orient: str = "records") -> List[dict]:
        assert orient == "records"
        return [dict(row) for row in self._rows]


def _rows(rows: List[dict]) -> List[dict]:
    from fusion.longhubang.fetch import _stock_rows

    return _stock_rows(_Frame(rows))


def test_item_02_net_column_absent_is_derived_from_buy_minus_sell():
    """源给买卖、不给净额：净额是这两列的差，旧实现记成 0。"""
    row = _rows(
        [
            {
                "代码": "600000",
                "龙虎榜买入额": 400000000.0,
                "龙虎榜卖出额": 120000000.0,
                "龙虎榜成交额": 520000000.0,
            }
        ]
    )[0]

    assert row["net_amt"] == 280000000.0
    assert row["amount_missing"] is False


def test_item_02_row_with_derived_net_outranks_a_small_net_row():
    """排序：净额靠派生的行按真实净额比上年净额 5000 万的行重，旧实现被排到后面。"""
    from fusion.longhubang.exchange import lhb_sort_key

    rows = _rows(
        [
            {
                "代码": "600000",
                "龙虎榜买入额": 400000000.0,
                "龙虎榜卖出额": 0.0,
                "龙虎榜成交额": 400000000.0,
            },
            {
                "代码": "600519",
                "龙虎榜买入额": 50000000.0,
                "龙虎榜卖出额": 0.0,
                "龙虎榜净买额": 50000000.0,
                "龙虎榜成交额": 50000000.0,
            },
        ]
    )

    assert [row["symbol"] for row in sorted(rows, key=lhb_sort_key)] == ["600000", "600519"]


def test_item_02_top_n_keeps_the_row_whose_net_is_derived():
    """链路层：净额靠派生的行旧实现排在榜尾，``top_n=1`` 直接把它截掉。"""
    from fusion.longhubang.fetch import AkshareLhbAdapter

    class _FakeAk:
        def stock_lhb_detail_em(self, start_date=None, end_date=None):
            return pd.DataFrame(
                [
                    {
                        "代码": "600000",
                        "名称": "重仓股",
                        "上榜日": "2026-02-10",
                        "龙虎榜买入额": 400000000.0,
                        "龙虎榜卖出额": 0.0,
                        "龙虎榜成交额": 400000000.0,
                    },
                    {
                        "代码": "600519",
                        "名称": "轻仓股",
                        "上榜日": "2026-02-10",
                        "龙虎榜买入额": 50000000.0,
                        "龙虎榜卖出额": 0.0,
                        "龙虎榜净买额": 50000000.0,
                        "龙虎榜成交额": 50000000.0,
                    },
                ]
            )

    adapter = AkshareLhbAdapter(loader=_FakeAk())
    adapter.max_retries = 0
    payload = adapter._fetch("2026-02-10", top_n=1, include_seats=False)

    assert [row["symbol"] for row in payload["stocks"]] == ["600000"]
    assert payload["stocks"][0]["net_amt"] == 400000000.0


def test_item_02_unreadable_net_without_buy_sell_is_marked_missing():
    """既没有净额列、也没有买卖列：净额读不出来，缺值标记必须留着（旧实现标成已知）。"""
    row = _rows([{"代码": "600519", "龙虎榜成交额": 200000000.0}])[0]

    assert row["amount_missing"] is True
    assert row["net_amt"] == 0.0
    assert row["turnover_amount"] == 200000000.0


def test_item_02_rows_with_unreadable_net_keep_the_turnover_order():
    """缺净额的行按成交额排：旧实现把它们当成净额 0、顺序退化成输入顺序。"""
    from fusion.longhubang.exchange import lhb_sort_key

    rows = _rows(
        [
            {"代码": "600000", "龙虎榜成交额": 100000000.0},
            {"代码": "600519", "龙虎榜成交额": 200000000.0},
        ]
    )

    assert [row["symbol"] for row in sorted(rows, key=lhb_sort_key)] == ["600519", "600000"]


def test_item_02_source_net_column_still_wins_when_present():
    """口径锁：净额列读得出来就照它的读数走，不拿买卖差覆盖（净额 0 是真读数）。"""
    row = _rows(
        [
            {
                "代码": "600000",
                "龙虎榜买入额": 400000000.0,
                "龙虎榜卖出额": 0.0,
                "龙虎榜净买额": 0.0,
                "龙虎榜成交额": 400000000.0,
            }
        ]
    )[0]

    assert row["net_amt"] == 0.0
    assert row["amount_missing"] is False
