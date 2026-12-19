"""B8-FIX14：第十五轮复盘意见的回归用例。

每条用例对应一条意见：退回修前实现必须变红，修好之后才绿。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

DAY = "2026-11-05"


# ---------------------------------------------------------------------------
# 条目 1：样本里一条平台都读不出时，抬头不许写「0 平台」
# ---------------------------------------------------------------------------

def _rows_without_platform() -> List[Dict[str, Any]]:
    return [
        {"title": "只留标题的回放行", "hot_value": 100.0},
        {"title": "另一条同样没带 platform 的行", "hot_value": 90.0},
    ]


def test_item_01_empty_sample_does_not_claim_zero_platforms():
    """空样本：抬头不写家数，改说「平台未标注」（修前实得「## 0 平台新闻舆情摘要」）。"""
    from fusion.news import sentiment

    text = sentiment.as_analyst_input([])
    head = text.splitlines()[0]

    assert head == "## 新闻舆情摘要（样本 0 条，平台未标注）"
    assert "0 平台" not in text


def test_item_01_rows_without_platform_field_do_not_claim_zero_platforms():
    """有行但一行都没带 platform：同样不能说「0 平台」，样本条数照写。"""
    from fusion.news import sentiment

    text = sentiment.as_analyst_input(_rows_without_platform())
    head = text.splitlines()[0]

    assert head == "## 新闻舆情摘要（样本 2 条，平台未标注）"
    assert "0 平台" not in text


def test_item_01_symbol_still_shows_up_when_platforms_are_missing():
    """带标的与不带标的两种收尾都要拼得通顺，不受家数分支影响。"""
    from fusion.news import sentiment

    text = sentiment.as_analyst_input([], symbol="600519")

    assert text.splitlines()[0] == "## 新闻舆情摘要（样本 0 条，平台未标注，标的 600519）"


def test_item_01_header_keeps_the_sample_platform_count_when_present():
    """口径锁：这批行带平台时照旧写家数（修前修后都绿，管的是别把家数一起改掉）。"""
    from fusion.news import sentiment

    rows = [
        {"platform": "cls", "title": "财联社的一条更新", "hot_value": 100.0},
        {"platform": "eastmoney", "title": "东财的一条更新", "hot_value": 90.0},
    ]

    text = sentiment.as_analyst_input(rows)

    assert text.startswith("## 2 平台新闻舆情摘要（样本 2 条）")


# ---------------------------------------------------------------------------
# 条目 2：有行却取不到证券代码 → _szse_rows 返回 None（不是 []）
# ---------------------------------------------------------------------------

def _szse_payload(records: List[Any]) -> List[Dict[str, Any]]:
    return [{"data": records}]


def test_item_02_rows_without_symbols_are_reported_as_structure_change():
    """``zqdm`` 改名：有行、一行都取不到证券代码 → ``None``（修前实得 ``[]``）。"""
    from fusion.longhubang.exchange import _szse_rows

    payload = _szse_payload(
        [
            {"zqjc": "宁德时代", "dqrq": DAY, "plyy": "日涨幅偏离值达到7%的前5只证券", "cjje": "1.2"},
            {"zqjc": "安阳钢铁", "dqrq": DAY, "plyy": "日涨幅偏离值达到7%的前5只证券", "cjje": "0.9"},
        ]
    )

    assert _szse_rows(payload) is None


def test_item_02_rows_that_are_not_mappings_count_as_unreadable_rows():
    """整段是字符串而不是字典，同样是「有行读不出」→ ``None``。"""
    from fusion.longhubang.exchange import _szse_rows

    assert _szse_rows(_szse_payload(["300750", "600569"])) is None


def test_item_02_empty_data_list_is_still_a_valid_empty_result():
    """口径锁：``data`` 是空数组（这天真的没有龙虎榜）仍返回 ``[]``，不许改成 ``None``。"""
    from fusion.longhubang.exchange import _szse_rows

    assert _szse_rows(_szse_payload([])) == []


def test_item_02_readable_rows_survive_a_partial_parse():
    """口径锁：能读出代码的行照旧交付，坏行不连累整份榜单。"""
    from fusion.longhubang.exchange import _szse_rows

    payload = _szse_payload(
        [
            {"zqdm": "300750", "zqjc": "宁德时代", "dqrq": DAY, "plyy": "日涨幅偏离值达到7%的前5只证券", "cjje": "1.2"},
            {"zqjc": "读不出代码的一行", "dqrq": DAY, "plyy": "日涨幅偏离值达到7%的前5只证券", "cjje": "0.9"},
        ]
    )

    rows = _szse_rows(payload)

    assert [row["symbol"] for row in rows] == ["300750"]


# ---------------------------------------------------------------------------
# 条目 3：同一条链路上的后果——深市这一腿必须记成失败、榜单必须标残缺
# ---------------------------------------------------------------------------

class _Response:
    def __init__(self, text: str = "", status: int = 200) -> None:
        self.content = None
        self.text = text
        self.status_code = status


class _SymbollessSzseClient:
    """深交所榜单回来了，但每一行都没有 ``zqdm``（字段改名）。"""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def get(self, url: str, params: Optional[Dict[str, Any]] = None, headers: Any = None, timeout: Any = None):
        self.calls.append(dict(params or {}))
        body = _szse_payload(
            [
                {"zqjc": "宁德时代", "dqrq": DAY, "plyy": "日涨幅偏离值达到7%的前5只证券", "cjje": "1.2"},
                {"zqjc": "安阳钢铁", "dqrq": DAY, "plyy": "日涨幅偏离值达到7%的前5只证券", "cjje": "0.9"},
            ]
        )
        return _Response(json.dumps(body))


def _adapter(client: Any) -> Any:
    from fusion.longhubang.exchange import ExchangeLhbAdapter

    adapter = ExchangeLhbAdapter(http=client, interval_sec=0.0)
    adapter.max_retries = 0
    return adapter


def test_item_03_symbol_less_szse_rows_fail_the_leg_instead_of_passing_as_empty(monkeypatch):
    """深市这一腿按上游失败记账、榜单标残缺（修前 warning 为空、``degraded`` 是 ``False``）。"""
    from fusion.longhubang import exchange

    adapter = _adapter(_SymbollessSzseClient())
    monkeypatch.setattr(adapter, "_fetch_sse", lambda day, limit, include_seats: ([], []))

    payload = adapter._fetch(DAY, top_n=5, include_seats=False)

    assert payload["stocks"] == []
    assert payload["degraded"] is True
    assert payload["missing_markets"] == ["szse"]
    assert [item["error"] for item in payload["warnings"]] == ["FUSION_UPSTREAM_ERROR"]


def test_item_03_symbol_less_szse_rows_are_not_read_as_an_empty_session(monkeypatch):
    """反面：同一份榜单真的没有行时，不算失败（口径锁，修前修后都绿）。"""
    from fusion.longhubang import exchange

    class _EmptyClient:
        def get(self, url, params=None, headers=None, timeout=None):
            return _Response(json.dumps(_szse_payload([])))

    adapter = _adapter(_EmptyClient())
    monkeypatch.setattr(adapter, "_fetch_sse", lambda day, limit, include_seats: ([], []))

    payload = adapter._fetch(DAY, top_n=5, include_seats=False)

    assert payload["warnings"] == []
    assert payload["degraded"] is False


# ---------------------------------------------------------------------------
# 条目 3（链路读数）：主源只覆盖一家交易所时，回执必须写出缺哪家
# ---------------------------------------------------------------------------

SSE_ONE_BLOCK = [
    "一、有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券：",
    "(1) 600569 安阳钢铁 10.18% 113800476 20849.10",
    "证券代码: 600569 证券简称: 安阳钢铁",
    "买入营业部名称",
    "(1) 某证券营业部          1234.00",
]


class _SzseBrokenSseGoodClient:
    """深交所榜单有行、每行都没有 ``zqdm``；沪市给一份正常的单块文本。"""

    def __init__(self, records: List[Any]) -> None:
        self.records = records

    def get(self, url: str, params: Any = None, headers: Any = None, timeout: Any = None):
        if "showTradePublicFile" in url:
            body = {"fileContents": SSE_ONE_BLOCK}
            text = f"cb({json.dumps(body, ensure_ascii=False)})"
            return _Response(text)
        return _Response(json.dumps(_szse_payload(self.records), ensure_ascii=False))


def _service(monkeypatch, client: Any) -> Any:
    from fusion.longhubang import fetch as lhb_fetch

    monkeypatch.setattr(lhb_fetch, "is_trade_day", lambda day: True)
    registry = lhb_fetch.build_registry(loader=None, exchange_http=client)
    registry.get("lhb_exchange").max_retries = 0
    return lhb_fetch.LonghubangService(registry=registry, chain="lhb_exchange")


def test_item_03_service_receipts_the_missing_market_instead_of_plain_success(monkeypatch):
    """回执不许只写「抓取完成」：缺的那家交易所必须点名（修前 ``degraded`` 是 ``False``）。"""
    client = _SzseBrokenSseGoodClient(
        [{"zqjc": "宁德时代", "dqrq": DAY, "plyy": "日涨幅偏离值达到7%的前5只证券", "cjje": "1.2"}]
    )
    service = _service(monkeypatch, client)

    body = service.fetch(DAY, top_n=5, include_seats=False, persist=False)

    assert body["status"] == "success"
    assert body["count"] == 1
    assert body["degraded"] is True
    assert body["missing_markets"] == ["szse"]
    assert "深交所" in body["message"]


def test_item_03_service_receipt_stays_clean_when_the_board_is_really_empty(monkeypatch):
    """口径锁：深交所这天真没有行时不算失败，回执照旧不带缺口。"""
    service = _service(monkeypatch, _SzseBrokenSseGoodClient([]))

    body = service.fetch(DAY, top_n=5, include_seats=False, persist=False)

    assert body["status"] == "success"
    assert body["degraded"] is False
    assert body["missing_markets"] == []
    assert body["message"] == "抓取完成"
