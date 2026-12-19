"""Tests for realtime quote provider integration."""
import json
import pytest
from unittest.mock import patch
import pandas as pd


def test_akshare_get_realtime_quotes_returns_structured_json():
    """CnAkshareProvider.get_realtime_quotes returns JSON with expected fields."""
    from tradingagents.dataflows.providers.cn_akshare_provider import CnAkshareProvider

    mock_df = pd.DataFrame({
        "代码": ["600519", "000001"],
        "名称": ["贵州茅台", "平安银行"],
        "最新价": [1800.0, 12.5],
        "今开": [1790.0, 12.3],
        "最高": [1810.0, 12.6],
        "最低": [1785.0, 12.2],
        "昨收": [1795.0, 12.4],
        "成交量": [50000, 800000],
        "成交额": [90000000, 10000000],
    })

    provider = CnAkshareProvider()
    # Mock Sina to fail so it falls back to Eastmoney mock
    with patch.object(provider, "_fetch_quotes_sina", return_value="{}"), \
         patch.object(provider, "_ak") as mock_ak:
        mock_ak.return_value.stock_zh_a_spot_em.return_value = mock_df
        result = provider.get_realtime_quotes(["600519.SH", "000001.SZ"])

    data = json.loads(result)
    assert "600519.SH" in data
    q = data["600519.SH"]
    assert q["price"] == 1800.0
    assert q["previous_close"] == 1795.0
    assert q["change"] == 5.0
    assert q["change_pct"] == pytest.approx(0.2786, abs=0.001)
    assert q["open"] == 1790.0
    assert q["volume"] == 50000
    assert "000001.SZ" in data


def test_fetch_realtime_row_uses_eastmoney_spot_table(monkeypatch):
    """当天行补齐走东财现价表，不再依赖雪球 token。"""
    from types import SimpleNamespace

    from tradingagents.dataflows.providers.cn_akshare_provider import CnAkshareProvider
    from tradingagents.dataflows.trade_calendar import cn_today_str

    spot = pd.DataFrame({
        "代码": ["600519"],
        "今开": [1790.0],
        "最高": [1810.0],
        "最低": [1785.0],
        "最新价": [1800.0],
        "成交量": [50000],
    })
    provider = CnAkshareProvider()
    monkeypatch.setattr(provider, "_ak", lambda: SimpleNamespace(stock_zh_a_spot_em=lambda: spot))
    monkeypatch.setattr(CnAkshareProvider, "_spot_cache", None)

    row = provider._fetch_realtime_row_unlocked("600519.SH")

    assert row.iloc[0]["Date"] == pd.Timestamp(cn_today_str())
    assert row.iloc[0]["Open"] == 1790.0
    assert row.iloc[0]["Close"] == 1800.0
    assert row.iloc[0]["Volume"] == 50000


def test_fetch_realtime_row_for_etf_uses_sina_not_full_spot(monkeypatch):
    """东财 A 股现价表不含 ETF：ETF 走新浪单标的行情，不拉全市场快照。"""
    from types import SimpleNamespace

    from tradingagents.dataflows.providers.cn_akshare_provider import CnAkshareProvider

    calls = []

    def fake_sina(code_to_original):
        calls.append(dict(code_to_original))
        return json.dumps({
            "510300.SH": {
                "price": 3.9,
                "open": 3.8,
                "high": 3.95,
                "low": 3.79,
                "volume": 1000,
            }
        })

    def boom():
        raise AssertionError("ETF 不该拉全市场 A 股快照")

    provider = CnAkshareProvider()
    monkeypatch.setattr(provider, "_fetch_quotes_sina", fake_sina)
    monkeypatch.setattr(provider, "_ak", lambda: SimpleNamespace(stock_zh_a_spot_em=boom))

    row = provider._fetch_realtime_row_unlocked("510300.SH")

    assert calls == [{"510300": "510300.SH"}]
    assert row.iloc[0]["Open"] == 3.8
    assert row.iloc[0]["Close"] == 3.9
    assert row.iloc[0]["Volume"] == 1000


def test_akshare_get_realtime_quotes_empty_symbols():
    from tradingagents.dataflows.providers.cn_akshare_provider import CnAkshareProvider

    provider = CnAkshareProvider()
    result = provider.get_realtime_quotes([])
    assert json.loads(result) == {}


def test_route_to_vendor_resolves_realtime_quotes():
    """route_to_vendor can route get_realtime_quotes to the correct category."""
    from tradingagents.dataflows.interface import get_category_for_method
    category = get_category_for_method("get_realtime_quotes")
    assert category == "realtime_data"
