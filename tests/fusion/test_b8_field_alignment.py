"""B8 判据 3：字段对齐的代码侧读数（换手率 / 成交额 / 净额 / 收盘价等）。

完成清单里的对齐表就是本文件的输出：同一只票分别走「交易所官方（主源）」与
「akshare（降级）」两条归一化路径，逐项看字段在不在、单位一不一致、缺值怎么表示。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pandas as pd

from fusion.longhubang import exchange as lhb_exchange
from fusion.longhubang import fetch as lhb_fetch

DAY = "2025-06-10"
REASON = "日换手率达到37.30%的前5只证券"


#: 深交所榜单一行（真实字段名）：成交金额 ``cjje`` 单位亿元，换手率只藏在上榜原因里。
SZSE_RECORD = {
    "dqrq": DAY,
    "zqdm": "300750",
    "zqjc": "宁德时代",
    "plyy": REASON,
    "cjje": "38.846886",
    "bz": 'href="javascript:void(0)" onclick="showDetail(\'2025-06-10\',\'300750\',\'1842\',\'123456\')"',
}

#: 深交所明细 tab2：买 1 / 卖 1 两条席位（金额单位元）。
SZSE_DETAIL = [
    {
        "metadata": {"tabkey": "tab2"},
        "data": [
            {"zsmc": "中信证券股份有限公司上海溧阳路证券营业部", "mmlb": "买入", "mrje": "186000000", "mcje": "0"},
            {"zsmc": "机构专用", "mmlb": "卖出", "mrje": "0", "mcje": "30000000"},
        ],
    }
]

#: 上交所每日交易信息全文的最小片段：榜单行（末列万元）+ 买卖两侧席位。
SSE_LINES = [
    "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券:",
    "(1) 600519 贵州茅台 7.31% 113800476 20849.10",
    "证券代码: 600519                   证券简称: 贵州茅台",
    "买入营业部名称:                       累计买入金额(元):",
    "(1) 中信证券股份有限公司上海溧阳路证券营业部    186000000.00",
    "卖出营业部名称:                       累计卖出金额(元):",
    "(1) 机构专用    30000000.00",
]

#: 同一只票走 akshare 时的原始列（东财口径）：换手率 / 收盘价 / 涨跌幅都单列。
AKSHARE_FRAME = pd.DataFrame(
    [
        {
            "代码": "300750",
            "名称": "宁德时代",
            "上榜日": DAY,
            "上榜原因": REASON,
            "换手率": 37.3,
            "收盘价": 251.5,
            "涨跌幅": 8.12,
            "龙虎榜买入额": 410_000_000.0,
            "龙虎榜卖出额": 120_000_000.0,
            "龙虎榜净买额": 290_000_000.0,
        }
    ]
)


class _SseHttp:
    """假上交所：每日交易信息是 JSONP 包着的全文。"""

    def get(self, url, params=None, headers=None, timeout=None, **kwargs):
        return SimpleNamespace(
            status_code=200, text="cb(" + json.dumps({"fileContents": SSE_LINES}) + ")"
        )


def _exchange_rows():
    """两条官方路径都走真实解析：深市榜单+席位回填、上交所全文（含席位金额回填）。"""
    szse = lhb_exchange._szse_rows([{"data": [SZSE_RECORD]}])
    seats = lhb_exchange._szse_seats(SZSE_DETAIL, szse[0])
    szse_rows, _ = lhb_exchange._renumber(szse, seats, DAY)
    adapter = lhb_exchange.ExchangeLhbAdapter(http=_SseHttp(), interval_sec=0)
    stocks, _records = adapter._fetch_sse(DAY, 5, True)
    return szse_rows[0], stocks[0]


def test_exchange_turnover_comes_only_from_the_reason_text():
    """主源没有「换手率」字段：深市从上榜原因里取，取不到就是 None（不拿别的比率顶替）。"""
    szse, sse = _exchange_rows()
    assert szse["turnover"] == 37.3
    assert sse.get("turnover") is None  # 沪市文本里没有换手率
    assert lhb_exchange._turnover_of("日涨幅偏离值达7%的前5只证券") is None


def test_exchange_amount_units_are_normalised_to_yuan():
    """深市 ``cjje`` 是亿元、沪市榜单末列是万元，两条路径都必须换成元。"""
    szse, sse = _exchange_rows()
    assert szse["turnover_amount"] == 3_884_688_600.0  # 38.846886 亿元 × 1e8
    assert sse["turnover_amount"] == 208_491_000.0  # 20849.10 万元
    assert sse["buy_amt"] == 186_000_000.0
    assert sse["sell_amt"] == 30_000_000.0
    assert sse["net_amt"] == 156_000_000.0


def test_exchange_has_no_close_price_or_pct_change():
    """主源不提供收盘价与涨跌幅：字段干脆不出现，不许填 0 冒充。"""
    szse, sse = _exchange_rows()
    for row in (szse, sse):
        assert "close" not in row
        assert "pct_chg" not in row


def test_akshare_row_carries_the_fields_the_primary_lacks():
    row = lhb_fetch._stock_rows(AKSHARE_FRAME)[0]
    assert row["turnover"] == 37.3
    assert row["close"] == 251.5
    assert row["pct_chg"] == 8.12
    # 金额两边都是元：主源与 akshare 在这三个字段上同口径。
    assert row["buy_amt"] == 410_000_000.0
    assert row["net_amt"] == 290_000_000.0


def test_net_amount_is_buy_minus_sell_on_both_paths():
    """净额口径：两侧都按「买入 - 卖出」，主源按席位合计回填，akshare 直接用东财净买额。"""
    _, sse = _exchange_rows()
    assert sse["net_amt"] == sse["buy_amt"] - sse["sell_amt"]
    row = lhb_fetch._stock_rows(AKSHARE_FRAME)[0]
    assert row["net_amt"] == row["buy_amt"] - row["sell_amt"]


def test_alignment_table_is_printed_for_the_checklist(capsys):
    """把逐项对照打出来（``pytest -s`` 可见），完成清单贴的就是这份读数。"""
    szse, sse = _exchange_rows()
    ak = lhb_fetch._stock_rows(AKSHARE_FRAME)[0]
    fields = ("turnover", "turnover_amount", "close", "pct_chg", "buy_amt", "sell_amt", "net_amt")
    lines = ["字段 | 深市(主源·席位回填) | 沪市(主源·全文) | akshare(降级)"]
    for field in fields:
        lines.append(
            f"{field} | {szse.get(field, '—')} | {sse.get(field, '—')} | {ak.get(field, '—')}"
        )
    print("\n" + "\n".join(lines))
    assert szse["turnover"] == ak["turnover"]
    assert szse["net_amt"] == 156_000_000.0
