"""回测与复盘的数据源隔离：回测只落进程内作业，复盘只写自己两张表。

两条隔离性判据分别由两侧取证：

- 回测跑完后，隔离库里全部表的内容指纹必须与跑之前一致；
- 复盘结果在回测前后逐字段一致，源表内容不变而复盘自己两张表有新增行；

外加一条静态判据，把「回测不落库」钉在被测模块的源码结构上。
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import inspect, text

from api.services import backtest_service
from fusion import db as fusion_db
from fusion.review import snapshot

import review_data

#: 回测入参：区间内只有一个工作日，桩化后一次作业即可跑完。
BACKTEST_START = "2026-09-01"
BACKTEST_END = "2026-09-05"
BACKTEST_SYMBOL = "600519"
BACKTEST_JOB = "isolation-job"

#: 复盘窗口覆盖剧本五笔已平仓成交。
REVIEW_WINDOW = ("2026-09-01", "2026-09-30")
REVIEW_USER = "u1"

#: 隔离库里必定建好的表：复盘两张自有表 + 成交审计表 + 底座报告表。
REQUIRED_TABLES = ("fusion_attribution", "fusion_review_snapshot", "fusion_trade_log", "reports")

#: 复盘只读的五处业务事实。
SOURCE_TABLES = (
    "fusion_trade_log",
    "fusion_stock_pool",
    "fusion_macro_snapshot",
    "fusion_monitor_event",
    "reports",
)

#: 复盘自己的两张表。
OWN_TABLES = ("fusion_review_snapshot", "fusion_attribution")

#: 自增主键与生成时刻：每次落库都会变，比较业务内容时剔除，其余字段一律逐字段比。
VOLATILE_COLUMNS = frozenset({"id", "snapshot_id", "generated_at", "created_at"})

#: 复盘读取需要、隔离库默认没有的三处业务事实；补齐后五处读取都有数据可读。
SOURCE_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS fusion_stock_pool ("
    "id INTEGER PRIMARY KEY, strategy_id VARCHAR(64), symbol VARCHAR(32), "
    "report_id VARCHAR(64), created_at VARCHAR(64))",
    "CREATE TABLE IF NOT EXISTS fusion_macro_snapshot ("
    "snapshot_date VARCHAR(64) PRIMARY KEY, clock_quadrant VARCHAR(64))",
    "CREATE TABLE IF NOT EXISTS fusion_monitor_event ("
    "id INTEGER PRIMARY KEY, trigger_type VARCHAR(64), price REAL, ai_note TEXT)",
)

#: 补造的业务事实：候选池来源、平仓当天的宏观象限、一条盯盘事件。
POOL_ROW = (1, "momentum", "600519", "r-600519", "2026-09-01T01:30:00+00:00")
MACRO_ROW = ("2026-09-06", "过热")
EVENT_ROW = (1, "price", 12.0, "放量突破前高")

#: 静态判据里不允许出现在被测模块的写库字面量。
FORBIDDEN_SQL = ("INSERT INTO", "CREATE TABLE", "DROP TABLE", "ALTER TABLE", "DELETE FROM", "UPDATE ")
CONNECTION_METHODS = frozenset({"execute", "executemany", "commit", "rollback"})

#: 数据访问层：连驱动带本仓仓储层，被测模块都不该引用（借道它们写库同样算落库）。
ORM_MODULES = frozenset({"sqlalchemy", "peewee", "fusion", "api"})


def _table_names(engine: Any) -> List[str]:
    return sorted(inspect(engine).get_table_names())


def _rows(engine: Any, table: str) -> Tuple[Tuple[Any, ...], ...]:
    """整表内容：按行排序后转元组，顺序无关、内容敏感。"""
    with engine.connect() as conn:
        result = conn.execute(text(f"SELECT * FROM `{table}`"))
        return tuple(sorted(tuple(row) for row in result))


def _rows_or_none(engine: Any, table: str) -> Optional[Tuple[Tuple[Any, ...], ...]]:
    """整表内容；表不存在时返回 None，这样「凭空建表」也会被比对出来。"""
    return _rows(engine, table) if table in _table_names(engine) else None


def _fingerprint(engine: Any) -> Dict[str, Tuple[Tuple[Any, ...], ...]]:
    """库内全部表的「表名 → 行内容」指纹。"""
    return {name: _rows(engine, name) for name in _table_names(engine)}


def _seed_source_facts(engine: Any, trade_id: int) -> None:
    """补齐三张业务表并挂到同一笔成交上，使复盘的候选池 / 宏观 / 盯盘三处读取都有数据可读。"""
    with engine.begin() as conn:
        for statement in SOURCE_SCHEMA:
            conn.execute(text(statement))
        conn.execute(
            text("INSERT INTO fusion_stock_pool (id, strategy_id, symbol, report_id, created_at) "
                 "VALUES (:id, :strategy_id, :symbol, :report_id, :created_at)"),
            dict(zip(("id", "strategy_id", "symbol", "report_id", "created_at"), POOL_ROW)),
        )
        conn.execute(
            text("INSERT INTO fusion_macro_snapshot (snapshot_date, clock_quadrant) "
                 "VALUES (:snapshot_date, :clock_quadrant)"),
            dict(zip(("snapshot_date", "clock_quadrant"), MACRO_ROW)),
        )
        conn.execute(
            text("INSERT INTO fusion_monitor_event (id, trigger_type, price, ai_note) "
                 "VALUES (:id, :trigger_type, :price, :ai_note)"),
            dict(zip(("id", "trigger_type", "price", "ai_note"), EVENT_ROW)),
        )
        conn.execute(
            text("UPDATE fusion_trade_log SET pool_id = :pool_id, event_id = :event_id WHERE id = :trade_id"),
            {"pool_id": POOL_ROW[0], "event_id": EVENT_ROW[0], "trade_id": trade_id},
        )


def _watched_databases(review_engine: Any) -> Dict[str, Any]:
    """观察面：复盘隔离库，外加进程当前注入的全局库（生产写库走这里）。"""
    targets = {"review": review_engine}
    current = fusion_db.get_engine()
    if current is not None and current is not review_engine:
        targets["current"] = current
    return targets


def _business_rows(engine: Any, table: str) -> Tuple[Tuple[Any, ...], ...]:
    """剔除自增主键与生成时刻后的整表内容，用于跨次比较业务事实。"""
    columns = [item["name"] for item in inspect(engine).get_columns(table)]
    keep = [index for index, name in enumerate(columns) if name not in VOLATILE_COLUMNS]
    rows = _rows(engine, table)
    return tuple(sorted(tuple(row[index] for index in keep) for row in rows))


def _run_stub_backtest(monkeypatch: Any) -> List[str]:
    """桩化三处外部依赖后同步跑完一次回测，返回被分析的交易日列表。"""
    analysed: List[str] = []

    def _fake_analysis(symbol: str, trade_date: str, selected_analysts: List[str], config: Dict[str, Any]) -> Dict[str, Any]:
        analysed.append(f"{symbol}@{trade_date}")
        return {"final_trade_decision": "BUY 600519：桩化决策", "decision": "BUY"}

    monkeypatch.setattr(backtest_service, "_run_single_analysis", _fake_analysis)
    monkeypatch.setattr(backtest_service, "_get_price_on", lambda symbol, date: 100.0)
    monkeypatch.setattr(backtest_service, "_get_price_after", lambda symbol, base_date, hold_days: 110.0)

    backtest_service._run_backtest(
        BACKTEST_JOB,
        BACKTEST_SYMBOL,
        BACKTEST_START,
        BACKTEST_END,
        ["market"],
        5,
        7,
        {},
    )
    job = backtest_service.get_job(BACKTEST_JOB) or {}
    try:
        assert job.get("status") == "completed"
        assert analysed == [f"{BACKTEST_SYMBOL}@{BACKTEST_START}"]
        assert job["records"][0]["action"] == "BUY"
        assert job["records"][0]["return_pct"] == 10.0
        assert job["stats"]["total_signals"] == 1
    finally:
        backtest_service.delete_job(BACKTEST_JOB)
    return analysed


def test_backtest_writes_nothing_to_database(review_engine, monkeypatch):
    """回测前后全表内容指纹完全相同。"""
    sold = review_data.seed_script(review_engine)
    _seed_source_facts(review_engine, sold["600519"])
    snapshot.run(REVIEW_USER, *REVIEW_WINDOW, engine=review_engine)

    databases = _watched_databases(review_engine)
    before = {name: _fingerprint(engine) for name, engine in databases.items()}
    assert set(before["review"]) >= set(REQUIRED_TABLES)
    # 非空判据只对 REQUIRED_TABLES 断言：整个隔离库的表名已由上一行覆盖，但库内另有
    # 与复盘无关、出厂即空的表（如 T4-3 的``fusion_sim_account``——用户没改过模拟盘资金时
    # 一行都没有）。本测试守的是「复盘不写库」，不是「全库非空」，故不按整库要求非空。
    assert all(before["review"][table] for table in REQUIRED_TABLES)
    assert len(before) == 2

    _run_stub_backtest(monkeypatch)

    assert {name: _fingerprint(engine) for name, engine in databases.items()} == before


def test_review_result_unaffected_by_backtest(review_engine, monkeypatch):
    """回测前后两次复盘的业务字段与落库内容完全一致。"""
    review_data.seed_script(review_engine)

    first = snapshot.run(REVIEW_USER, *REVIEW_WINDOW, engine=review_engine)
    first_rows = {table: _business_rows(review_engine, table) for table in OWN_TABLES}

    _run_stub_backtest(monkeypatch)

    second = snapshot.run(REVIEW_USER, *REVIEW_WINDOW, engine=review_engine)
    second_rows = {table: _business_rows(review_engine, table) for table in OWN_TABLES}

    assert set(first) == set(second)
    volatile = {"snapshot_id", "generated_at"}
    assert {k: v for k, v in first.items() if k not in volatile} == {
        k: v for k, v in second.items() if k not in volatile
    }
    assert first["snapshot_id"] and second["snapshot_id"] != first["snapshot_id"]
    assert first["trade_count"] == 5
    assert first["attribution_count"] == 6
    assert first["summary"]

    assert first_rows == second_rows
    assert all(rows for rows in first_rows.values())


def test_review_writes_only_its_own_tables(review_engine):
    """复盘不动五处业务事实，只在自身两张表里新增行。"""
    sold = review_data.seed_script(review_engine)
    _seed_source_facts(review_engine, sold["600519"])

    rows = snapshot.closed_trades(REVIEW_USER, *REVIEW_WINDOW, engine=review_engine)
    closed = next(item for item in rows if item["trade_id"] == sold["600519"])
    assert closed["pool"]["strategy_id"] == POOL_ROW[1]
    assert closed["event"]["ai_note"] == EVENT_ROW[3]
    assert closed["market_phase"] == MACRO_ROW[1]

    sources_before = {table: _rows_or_none(review_engine, table) for table in SOURCE_TABLES}
    assert all(sources_before[table] for table in SOURCE_TABLES)
    own_before = {table: _rows(review_engine, table) for table in OWN_TABLES}

    snapshot.run(REVIEW_USER, *REVIEW_WINDOW, engine=review_engine)

    assert {table: _rows_or_none(review_engine, table) for table in SOURCE_TABLES} == sources_before

    own_after = {table: _rows(review_engine, table) for table in OWN_TABLES}
    assert len(own_after["fusion_review_snapshot"]) > len(own_before["fusion_review_snapshot"])
    assert len(own_after["fusion_attribution"]) > len(own_before["fusion_attribution"])

    groups = snapshot.summary(REVIEW_USER, *REVIEW_WINDOW, engine=review_engine)["groups"]
    assert POOL_ROW[1] in {entry["key"] for entry in groups["strategy"]}
    assert MACRO_ROW[1] in {entry["key"] for entry in groups["market_phase"]}


def test_backtest_service_has_no_write_operations():
    """被测模块源码里没有写库字面量、没有连接层调用、也不引用任何数据访问层。"""
    tree = ast.parse(Path(backtest_service.__file__).read_text(encoding="utf-8"))

    literals = [
        node.value.upper()
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    for token in FORBIDDEN_SQL:
        assert not [item for item in literals if token in item], token

    connection_calls = sorted(
        {
            node.func.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in CONNECTION_METHODS
        }
    )
    assert connection_calls == []

    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not (ORM_MODULES & imported)
