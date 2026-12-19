"""cn_market_data 类目的 provider 链：默认配置首跳 cn_akshare，不落到 yfinance。

五个 A 股情绪/资金流方法只由 cn_akshare 实现，链首一旦错位就会多一次无效尝试。

同一文件里另有 ``/v1/market/hot-stocks`` 的进程内 TTL 缓存验收（T7-1）：热榜与下面这条链
同属 A 股行情取数，用例共用「只替换取数函数、不发真实请求」的口径。
"""

from __future__ import annotations

import inspect

import pandas as pd
import pytest

from tradingagents.dataflows import interface
from tradingagents.dataflows.interface import (
    _resolve_vendor_chain,
    get_category_for_method,
    get_vendor,
)
from tradingagents.default_config import DEFAULT_CONFIG

CATEGORY = "cn_market_data"
METHOD = "get_lhb_detail"


def test_default_config_declares_cn_market_data_chain():
    assert DEFAULT_CONFIG["data_vendors"][CATEGORY] == "cn_akshare"


def test_category_lookup_maps_lhb_detail_to_cn_market_data():
    assert get_category_for_method(METHOD) == CATEGORY


def test_get_vendor_returns_cn_akshare_not_yfinance():
    vendor = get_vendor(CATEGORY)
    assert vendor != "yfinance", vendor
    assert vendor == "cn_akshare"


def test_resolved_chain_starts_with_cn_akshare():
    chain = _resolve_vendor_chain(METHOD, get_vendor(CATEGORY))
    assert chain[0] == "cn_akshare", chain


def test_every_category_tool_resolves_to_cn_akshare_head():
    tools = interface.TOOLS_CATEGORIES[CATEGORY]["tools"]
    assert METHOD in tools
    for tool in tools:
        assert get_category_for_method(tool) == CATEGORY, tool
        chain = _resolve_vendor_chain(tool, get_vendor(CATEGORY))
        assert chain[0] == "cn_akshare", (tool, chain)


# ── /v1/market/hot-stocks：进程内 TTL 缓存（T7-1）────────────────────────────────

#: 热榜桩返回的东财表：列名与 akshare 实际下发的一致，两行足够判条数与顺序。
EM_FRAME = pd.DataFrame(
    [
        {"代码": "600000", "股票名称": "浦发银行", "最新价": 10.5, "涨跌额": 0.2, "涨跌幅": 1.94},
        {"代码": "000001", "股票名称": "平安银行", "最新价": 11.2, "涨跌额": -0.1, "涨跌幅": -0.88},
    ]
)

#: 加缓存之前的真实读数：同一份 ``EM_FRAME`` 喂给改动前的 ``get_hot_stocks("em", 2)``
#: 拿到的响应体，逐字段照抄在这里当快照 —— 缓存只该改「打几次」，不该改「返回什么」。
EXPECTED_EM_PAYLOAD = {
    "stocks": [
        {
            "rank": 1,
            "symbol": "600000.SH",
            "name": "浦发银行",
            "price": 10.5,
            "change": 0.2,
            "change_pct": 1.94,
            "extra": "",
        },
        {
            "rank": 2,
            "symbol": "000001.SZ",
            "name": "平安银行",
            "price": 11.2,
            "change": -0.1,
            "change_pct": -0.88,
            "extra": "",
        },
    ],
    "total": 2,
    "source": "em",
    "requested_source": "em",
    "fallback": False,
}


class _AkStub:
    """akshare 桩：热榜用到的三个数据函数各记调用次数，一个请求都不发。"""

    def __init__(self) -> None:
        self.calls = {"em": 0, "xq": 0, "ths": 0}

    def stock_hot_rank_em(self, symbol=None):
        self.calls["em"] += 1
        return EM_FRAME.copy()

    def stock_hot_follow_xq(self, symbol=None):
        self.calls["xq"] += 1
        return EM_FRAME.copy()

    def stock_rank_lxsz_ths(self, symbol=None):
        self.calls["ths"] += 1
        return EM_FRAME.copy()


class _BrokenAk:
    """akshare 桩：三个数据函数全部抛错，用来验「失败不进缓存」。"""

    def __init__(self) -> None:
        self.calls = 0

    def _fail(self, *args, **kwargs):
        self.calls += 1
        raise RuntimeError("upstream boom")

    stock_hot_rank_em = _fail
    stock_hot_follow_xq = _fail
    stock_rank_lxsz_ths = _fail


@pytest.fixture()
def hot(monkeypatch):
    """``api.main`` 的热榜端点：每个用例都从「缓存空、akshare 未导入」起步。"""
    import api.main as api_main

    monkeypatch.setattr(api_main, "_hot_stocks_cache", {})
    monkeypatch.setattr(api_main, "_AK_MODULE", None)
    return api_main


def test_same_source_and_limit_calls_akshare_once(hot, monkeypatch):
    """判据①：同一个 (source, limit) 连打 3 次，akshare 数据函数只该被调用 1 次。

    修前实测同一条路径是 3 次（每来一个请求就外呼一次三源链），所以这条用例修前必红。
    """
    ak = _AkStub()
    monkeypatch.setattr(hot, "_AK_MODULE", ak)

    payloads = [hot.get_hot_stocks(source="em", limit=2) for _ in range(3)]

    assert ak.calls["em"] == 1
    assert payloads[0] == payloads[1] == payloads[2] == EXPECTED_EM_PAYLOAD


def test_cache_expires_after_ttl_and_fetches_again(hot, monkeypatch):
    """判据②：过了 TTL 必须重新取数 —— 证明这是 60 s 缓存，不是永久缓存。"""
    assert hot.HOT_STOCKS_CACHE_TTL == 60.0  # 任务卡指定 60 s
    ak = _AkStub()
    monkeypatch.setattr(hot, "_AK_MODULE", ak)
    key = ("em", 2)

    hot.get_hot_stocks(source="em", limit=2)
    assert ak.calls["em"] == 1

    # 把这一条的取数时刻往前拨过 TTL，等价于「60 s 之后又打了一次」。
    stored_at, payload = hot._hot_stocks_cache[key]
    hot._hot_stocks_cache[key] = (stored_at - hot.HOT_STOCKS_CACHE_TTL - 1.0, payload)
    hot.get_hot_stocks(source="em", limit=2)
    assert ak.calls["em"] == 2

    # 重新取回的那一份同样进缓存：紧接着再打一次不再外呼。
    hot.get_hot_stocks(source="em", limit=2)
    assert ak.calls["em"] == 2


def test_payload_is_field_for_field_unchanged(hot, monkeypatch):
    """判据③：返回体与加缓存前的快照逐字段相等，缓存命中那一份也一样。"""
    ak = _AkStub()
    monkeypatch.setattr(hot, "_AK_MODULE", ak)

    fresh = hot.get_hot_stocks(source="em", limit=2)
    cached = hot.get_hot_stocks(source="em", limit=2)

    assert fresh == cached == EXPECTED_EM_PAYLOAD
    assert set(fresh) == {"stocks", "total", "source", "requested_source", "fallback"}
    assert set(fresh["stocks"][0]) == {
        "rank",
        "symbol",
        "name",
        "price",
        "change",
        "change_pct",
        "extra",
    }


def test_cache_key_is_source_plus_limit(hot, monkeypatch):
    """缓存键是 (source, limit)：条数或源不同就是另一条，不许互相串用。"""
    ak = _AkStub()
    monkeypatch.setattr(hot, "_AK_MODULE", ak)

    hot.get_hot_stocks(source="em", limit=2)
    hot.get_hot_stocks(source="em", limit=2)
    hot.get_hot_stocks(source="em", limit=3)
    hot.get_hot_stocks(source="xq", limit=2)

    assert ak.calls == {"em": 2, "xq": 1, "ths": 0}
    assert sorted(hot._hot_stocks_cache) == [("em", 2), ("em", 3), ("xq", 2)]


def test_all_sources_failing_is_never_cached(hot, monkeypatch):
    """三源全失败是 503 而且要照旧重试：失败结果不进缓存，否则一次抖动会挂满整个 TTL。"""
    from fastapi import HTTPException

    ak = _BrokenAk()
    monkeypatch.setattr(hot, "_AK_MODULE", ak)

    for _ in range(2):
        with pytest.raises(HTTPException) as failure:
            hot.get_hot_stocks(source="em", limit=2)
        assert failure.value.status_code == 503

    assert ak.calls == 6  # 两次请求 × 三源，一次都没被缓存挡掉
    assert hot._hot_stocks_cache == {}


def test_akshare_import_is_not_in_the_endpoint_body(hot):
    """判据④：``import akshare`` 已移出函数体（改成进程内缓存的惰性导入）。"""
    body = inspect.getsource(hot.get_hot_stocks)

    assert "import akshare" not in body
    assert "_akshare()" in body
