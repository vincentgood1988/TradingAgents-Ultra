"""候选池持久化验收：表前缀、覆盖写、报告编号回填。"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import inspect, text

from fusion.picker import repository
from fusion.picker.base import SelectionResult
from fusion.picker.service import StockPickerService
from fusion.picker.sources import AkshareSource


class StubSource:
    name = "wencai"
    available = True

    def __init__(self, rows):
        self.rows = rows

    async def fetch(self, question, limit):
        return list(self.rows)[:limit]


def _result(symbol="600519", name="贵州茅台", **extra):
    return SelectionResult(
        symbol=symbol,
        name=name,
        strategy_id="main_force",
        score=6.5,
        match_reason="主力净流入 2.8 亿",
        buy_condition="回踩不破买入",
        sell_condition="跌破 20 日均线减仓",
        extra=extra,
    )


def test_schema_uses_fusion_prefix_only(isolated_pool_engine):
    repository.ensure_schema()
    names = set(inspect(isolated_pool_engine).get_table_names())
    assert {"fusion_stock_pool", "fusion_picker_runs"} <= names
    assert all(name.startswith("fusion_") for name in names)


def test_pool_write_is_idempotent_per_symbol(isolated_pool_engine):
    repository.replace_pool("main_force", [_result()], source="wencai")
    repository.replace_pool("main_force", [_result(score=7.2)], source="wencai")
    rows = repository.list_pool("main_force")
    assert len(rows) == 1
    assert rows[0]["score"] == pytest.approx(7.2)


def test_pool_rows_keep_strategy_fields(isolated_pool_engine):
    repository.replace_pool("main_force", [_result(区间涨跌幅=6.5)], source="wencai")
    row = repository.list_pool("main_force")[0]
    assert row["symbol"] == "600519"
    assert row["match_reason"] == "主力净流入 2.8 亿"
    assert row["trade_win_rate"] is None
    assert row["report_id"] is None
    assert row["source"] == "wencai"


def test_attach_report_fills_trace_key(isolated_pool_engine):
    repository.replace_pool("main_force", [_result()], source="wencai")
    changed = repository.attach_report("600519", "report-123", strategy_id="main_force")
    assert changed == 1
    row = repository.list_pool("main_force")[0]
    assert row["report_id"] == "report-123"
    assert row["analyzed_at"]


def test_run_ledger_records_success(isolated_pool_engine):
    service = StockPickerService(
        source=StubSource([{"股票代码": "600519", "股票简称": "贵州茅台", "区间涨跌幅": 4.2}]),
        fallback=None,
    )
    payload = asyncio.run(service.run(strategy_id="main_force", top_n=3))
    assert payload["run_id"] > 0
    run = service.latest_run("main_force")
    assert run["status"] == "success"
    assert run["result_count"] == 1


def test_run_ledger_records_failure(isolated_pool_engine):
    class Broken:
        name = "wencai"
        available = True

        async def fetch(self, question, limit):
            raise RuntimeError("登录态过期")

    class BrokenFallback:
        name = "akshare"

        async def fetch(self, filters, limit, order_by=None):
            raise RuntimeError("现价表 500")

    service = StockPickerService(source=Broken(), fallback=BrokenFallback())
    with pytest.raises(Exception):
        asyncio.run(service.run(strategy_id="low_price_bull"))
    run = service.latest_run("low_price_bull")
    assert run["status"] == "failed"
    assert "登录态过期" in run["error_msg"]


def test_pool_symbols_returns_codes_for_batch(isolated_pool_engine):
    repository.replace_pool("main_force", [_result(), _result("300750", "宁德时代")], source="wencai")
    assert set(repository.pool_symbols("main_force", limit=5)) == {"600519", "300750"}


def test_pool_limit_is_respected(isolated_pool_engine):
    repository.replace_pool(
        "main_force",
        [_result("600519"), _result("300750", "宁德时代"), _result("601899", "紫金矿业")],
        source="wencai",
    )
    assert len(repository.list_pool("main_force", limit=2)) == 2


def test_ddl_statements_are_all_prefixed():
    statements = "\n".join(repository.DDL)
    for line in statements.splitlines():
        if "CREATE TABLE" in line:
            assert "fusion_" in line, line
    assert len(repository.DDL) == 3


def test_pool_table_columns_match_contract(isolated_pool_engine):
    repository.ensure_schema()
    columns = {item["name"] for item in inspect(isolated_pool_engine).get_columns("fusion_stock_pool")}
    expected = (
        "strategy_id symbol name score match_reason buy_condition sell_condition "
        "trade_win_rate extra_json source snapshot_json report_id analyzed_at created_at"
    ).split()
    assert set(expected) <= columns
