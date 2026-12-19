"""akshare 历史行情列归一与全球新闻签名的验收：纯内存用例，不发任何网络请求。

新浪与腾讯接口同时返回 volume 与 amount，两者一旦映射到同一列名，取列会得到
DataFrame，后续数值转换随即失败，降级链把这一类错误当成网络故障。
"""

from __future__ import annotations

import inspect

import pandas as pd
import pytest

from tradingagents.dataflows.providers.base import BaseMarketDataProvider
from tradingagents.dataflows.providers.cn_akshare_provider import CnAkshareProvider

HIST_COLUMNS = ["Open", "High", "Low", "Close", "Volume"]


def _provider() -> CnAkshareProvider:
    return CnAkshareProvider()


def _frame(rows: list[dict], order: list[str]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=order)


def _sina_frame() -> pd.DataFrame:
    """新浪形态：date/open/high/low/close/volume/amount 同列，amount 为成交额。"""
    return _frame(
        [
            {
                "date": "2026-10-21",
                "open": 1500.0,
                "high": 1520.0,
                "low": 1490.0,
                "close": 1510.0,
                "volume": 32000,
                "amount": 4.8e9,
                "outstanding_share": 1.2e9,
                "turnover": 0.0027,
            },
            {
                "date": "2026-10-22",
                "open": 1510.0,
                "high": 1535.0,
                "low": 1505.0,
                "close": 1530.0,
                "volume": 28000,
                "amount": 4.2e9,
                "outstanding_share": 1.2e9,
                "turnover": 0.0023,
            },
        ],
        [
            "date",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "amount",
            "outstanding_share",
            "turnover",
        ],
    )


def _tencent_frame() -> pd.DataFrame:
    """腾讯形态：同样带 volume 与 amount，但列顺序与新浪不同。"""
    return _frame(
        [
            {
                "date": "2026-10-21",
                "amount": 4.8e9,
                "volume": 32000,
                "close": 1510.0,
                "open": 1500.0,
                "high": 1520.0,
                "low": 1490.0,
            },
            {
                "date": "2026-10-22",
                "amount": 4.2e9,
                "volume": 28000,
                "close": 1530.0,
                "open": 1510.0,
                "high": 1535.0,
                "low": 1505.0,
            },
        ],
        ["date", "amount", "volume", "close", "open", "high", "low"],
    )


def _assert_clean_history(out: pd.DataFrame, expected_volume: list[float]) -> None:
    assert not out.empty
    assert list(out.columns) == ["Date", "Open", "High", "Low", "Close", "Volume"]
    assert not out.columns.duplicated().any()
    assert isinstance(out["Volume"], pd.Series)
    assert out["Volume"].dtype.kind == "f"
    assert out["Volume"].tolist() == expected_volume


def test_sina_frame_with_volume_and_amount_keeps_volume_column_single():
    out = _provider()._normalize_hist_df(_sina_frame())
    _assert_clean_history(out, [32000.0, 28000.0])


def test_tencent_frame_with_volume_and_amount_keeps_volume_column_single():
    out = _provider()._normalize_hist_df(_tencent_frame())
    _assert_clean_history(out, [32000.0, 28000.0])


def test_amount_only_frame_falls_back_to_volume():
    raw = pd.DataFrame(
        [
            {"date": "2026-10-21", "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2, "amount": 123400},
            {"date": "2026-10-22", "open": 10.2, "high": 10.6, "low": 10.0, "close": 10.4, "amount": 223400},
        ],
        columns=["date", "open", "high", "low", "close", "amount"],
    )
    out = _provider()._normalize_hist_df(raw)
    assert not out.empty
    assert out["Volume"].tolist() == [123400.0, 223400.0]


def test_chinese_amount_column_is_not_merged_into_volume():
    raw = pd.DataFrame(
        [
            {"日期": "2026-10-21", "开盘": 1500.0, "最高": 1520.0, "最低": 1490.0, "收盘": 1510.0, "成交量": 32000, "成交额": 4.8e9},
            {"日期": "2026-10-22", "开盘": 1510.0, "最高": 1535.0, "最低": 1505.0, "收盘": 1530.0, "成交量": 28000, "成交额": 4.2e9},
        ],
        columns=["日期", "开盘", "最高", "最低", "收盘", "成交量", "成交额"],
    )
    out = _provider()._normalize_hist_df(raw)
    _assert_clean_history(out, [32000.0, 28000.0])


def test_global_news_accepts_base_contract_arguments(monkeypatch):
    provider = _provider()
    calls: list[dict] = []

    def fake_sina_global_news(page: str = "1", page_size: str = "20", zhibo_id: str = "152", tag_id: str = "0") -> str:
        calls.append({"page": page, "page_size": page_size, "zhibo_id": zhibo_id, "tag_id": tag_id})
        return "## 全球市场快讯（示例）"

    monkeypatch.setattr(provider, "get_sina_global_news", fake_sina_global_news)

    text = provider.get_global_news("2026-10-27", 3, 30)

    assert text.startswith("## ")
    assert calls == [{"page": "1", "page_size": "30", "zhibo_id": "152", "tag_id": "1,4,7"}]


def test_global_news_signature_matches_base_contract():
    expected = list(inspect.signature(BaseMarketDataProvider.get_global_news).parameters)
    actual = list(inspect.signature(CnAkshareProvider.get_global_news).parameters)
    assert actual == expected == ["self", "curr_date", "look_back_days", "limit"]
