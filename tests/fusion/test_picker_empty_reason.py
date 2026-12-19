"""卡R5：选股返回体的运行期 attempts 与四类 empty_reason（v3 9.3.4 逐字口径）。"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

import pytest
from conftest import stub_financial_snapshot

from fusion.picker import service as service_mod
from fusion.picker.base import PickerDataUnavailable
from fusion.picker.service import StockPickerService
from fusion.picker.sources import AkshareSource


class DownSource:
    name = "wencai"
    available = False

    async def fetch(self, question: str, limit: int) -> List[Dict[str, Any]]:
        raise AssertionError("不可用的通道不应被调用")


class EmptySource:
    name = "wencai"
    available = True

    def __init__(self, attempts: Optional[List[Dict[str, Any]]] = None) -> None:
        self.attempts = list(attempts or [])

    async def fetch(self, question: str, limit: int) -> List[Dict[str, Any]]:
        return []


class EmptyFallback:
    name = "akshare"

    async def fetch(self, filters: Dict[str, Any], limit: int, order_by: Any = None) -> List[Dict[str, Any]]:
        return []


class FailingFallback:
    name = "akshare"

    async def fetch(self, filters: Dict[str, Any], limit: int, order_by: Any = None) -> List[Dict[str, Any]]:
        raise RuntimeError("东财现价表 500")


ROWS = [
    {
        "代码": "600519",
        "名称": "贵州茅台",
        "最新价": 1932.0,
        "区间涨跌幅": 6.5,
        "主力资金净流入": 2.8e8,
    }
]


class RowsSource:
    """主通道替身：本地兜底失败后由它返回候选行。"""

    name = "wencai"
    available = True

    async def fetch(self, question: str, limit: int) -> List[Dict[str, Any]]:
        return list(ROWS)


def _run(service: StockPickerService, strategy_id: str = "main_force") -> Dict[str, Any]:
    return asyncio.run(service.run(strategy_id=strategy_id, top_n=5, persist=False))


def test_defaults_are_resolved_by_chain_not_hardcoded(monkeypatch):
    monkeypatch.setattr(
        service_mod,
        "build_default_sources",
        lambda: {"source": "S", "fallback": "F"},
    )
    svc = StockPickerService()
    assert (svc._source, svc._fallback) == ("S", "F")

    off = StockPickerService(source=None, fallback=None)
    assert off._source is None and off._fallback is None


def test_market_empty_is_the_only_success_empty_reason():
    service = StockPickerService(source=EmptySource(), fallback=EmptyFallback())
    payload = _run(service)

    assert payload["status"] == "success"
    assert payload["count"] == 0
    assert payload["empty_reason"] == "market_empty"
    assert payload["attempts"], "合法空必须带运行期 attempts，证明源确实跑过"


def test_all_sources_failed_raises_sources_failed_not_no_match():
    service = StockPickerService(source=DownSource(), fallback=FailingFallback())
    with pytest.raises(PickerDataUnavailable) as excinfo:
        _run(service)

    assert excinfo.value.empty_reason == "sources_failed"
    assert "取数失败" in str(excinfo.value)
    assert "没有符合" not in str(excinfo.value)


def test_credentials_unconfigured_is_an_error_not_market_empty():
    attempts = [
        {
            "provider": "wencai",
            "ok": False,
            "reason": "unconfigured",
            "credential": ["FUSION_WENCAI_COOKIE"],
            "skipped_for_credential": True,
        }
    ]
    service = StockPickerService(source=EmptySource(attempts=attempts), fallback=None)
    with pytest.raises(PickerDataUnavailable) as excinfo:
        _run(service)

    assert excinfo.value.empty_reason == "credentials_unconfigured"
    assert "凭据" in str(excinfo.value)


def test_columns_missing_is_an_error_not_market_empty(monkeypatch):
    # 数据中心正常回了行、但两列都没有读数：仍按「整表无可用读数」归类。
    stub_financial_snapshot(monkeypatch, {"600001": {"revenue_yoy": None, "profit_yoy": None}})
    rows = [
        {"代码": "600001", "名称": "甲", "最新价": 10.0, "市盈率-动态": 10.0, "总市值": 1e9}
    ]
    service = StockPickerService(
        source=DownSource(), fallback=AkshareSource(loader=lambda: rows)
    )
    with pytest.raises(PickerDataUnavailable) as excinfo:
        _run(service, strategy_id="small_cap")

    assert excinfo.value.empty_reason == "columns_missing"
    assert "业绩快照" in str(excinfo.value)


def test_results_do_not_carry_empty_reason_and_attempts_expose_failed_source():
    """本地兜底失败、主通道成功：结果成功，且 attempts 记下失败的本地源。"""
    service = StockPickerService(source=RowsSource(), fallback=FailingFallback())
    payload = _run(service)

    assert payload["count"] == 1
    assert "empty_reason" not in payload
    assert any(
        item["provider"] == "akshare" and item["ok"] is False and item["reason"] == "error"
        for item in payload["attempts"]
    )


def test_attempts_are_runtime_not_static_declarations():
    """本地兜底失败、主通道成功：attempts 里必须同时能看到失败源与成功源。"""
    service = StockPickerService(source=RowsSource(), fallback=FailingFallback())
    attempts = _run(service)["attempts"]
    providers = {(item["provider"], item["ok"], item["reason"]) for item in attempts}
    assert ("akshare", False, "error") in providers
    assert ("wencai", True, "ok") in providers
