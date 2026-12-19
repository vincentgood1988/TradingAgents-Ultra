"""龙虎榜取数改走全局链 + 来源列的单测。

全局链用例把进程级配置换成固定取值，不读库、不读环境；来源列用例在临时 MySQL 库里
验证写入形状（龙虎榜 DDL 直接建在临时库上）。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict

import pytest
from sqlalchemy import text

from admin import sqlfile
from fusion import config as config_module
from fusion.config import FusionConfig
from fusion.longhubang import fetch as lhb_fetch

ROOT = Path(__file__).resolve().parents[1]
INIT_SQL = ROOT / "sql" / "init.sql"
DAY = "2025-06-10"


def _pin_config(monkeypatch, **values: str) -> None:
    """把进程级配置快照换成固定取值，避开真实环境与库里的覆盖层。"""
    config = FusionConfig(values)
    monkeypatch.setattr(config_module, "get_config", lambda *args, **kwargs: config)


def _names(chain) -> tuple:
    return chain.names()


# ---------------------------------------------------------------------------
# 一、链来源切换
# ---------------------------------------------------------------------------


def test_unconfigured_global_chain_keeps_the_factory_order(monkeypatch):
    """全局链未配置：生效链与出厂声明一致，交易所官方仍是主源。"""
    _pin_config(monkeypatch)

    chain = lhb_fetch.load_source_chain()

    assert _names(chain) == ("lhb_exchange", "lhb_akshare", "lhb_tushare")
    assert chain.primary == "lhb_exchange"
    assert chain.fallbacks == ("lhb_akshare", "lhb_tushare")


def test_global_chain_reorders_the_field_sources(monkeypatch):
    """全局链把 tushare 排到 akshare 前面：生效链顺序跟随全局链。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="lhb_tushare,lhb_exchange,lhb_akshare")

    chain = lhb_fetch.load_source_chain()

    assert _names(chain) == ("lhb_tushare", "lhb_exchange", "lhb_akshare")
    assert chain.primary == "lhb_tushare"
    assert chain.fallbacks == ("lhb_exchange", "lhb_akshare")


def test_empty_intersection_falls_back_to_the_module_chain(monkeypatch):
    """全局链一个龙虎榜源都不含：回退模块级旧链，不报错。"""
    _pin_config(
        monkeypatch,
        FUSION_DATA_CHAIN="sina,eastmoney",
        FUSION_LONGHUBANG_FALLBACKS="",
    )

    chain = lhb_fetch.load_source_chain()

    assert _names(chain) == ("lhb_exchange",)


def test_explicit_chain_argument_wins_over_the_global_chain(monkeypatch):
    """入参显式注入的链优先级最高。"""
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="lhb_tushare,lhb_akshare")

    chain = lhb_fetch.load_source_chain("lhb_akshare")

    assert _names(chain) == ("lhb_akshare",)


# ---------------------------------------------------------------------------
# 二、来源列
# ---------------------------------------------------------------------------


def _normalized(statement: str) -> str:
    return " ".join(statement.split())


def _create_table(script: str, table: str) -> str:
    for statement in sqlfile.split_statements(script):
        if statement.upper().startswith("CREATE TABLE") and re.search(
            rf"\b{table}\b", statement
        ):
            return statement
    raise AssertionError(f"{table} 的建表语句不存在")


def test_ddl_and_init_sql_declare_the_source_column():
    assert "source" in lhb_fetch.SEAT_COLUMNS
    assert "source VARCHAR(32)" in _normalized(lhb_fetch.DDL[0])
    assert "source VARCHAR(32)" in _normalized(
        _create_table(INIT_SQL.read_text(encoding="utf-8"), lhb_fetch.LHB_TABLE)
    )


@pytest.fixture
def engine(mysql_scratch):
    """一次用例一个临时 MySQL 库，用完丢掉。"""
    return mysql_scratch("lhb-global-chain")


def _create_seat_table(engine: Any) -> None:
    definitions = ["id INT NOT NULL AUTO_INCREMENT"]
    for name in lhb_fetch.SEAT_COLUMNS:
        if name in ("trade_date", "symbol", "seat"):
            definitions.append(f"{name} VARCHAR(191) NOT NULL")
        elif name == "source":
            definitions.append("source VARCHAR(32)")
        elif name == "updated_at":
            definitions.append("updated_at TEXT")
        elif name in ("name", "reason"):
            definitions.append(f"{name} TEXT")
        else:
            definitions.append(f"{name} REAL")
    with engine.begin() as conn:
        conn.execute(
            text(
                f"CREATE TABLE {lhb_fetch.LHB_TABLE} ("
                + ", ".join(definitions)
                + ", UNIQUE (trade_date, symbol, seat), PRIMARY KEY (id))"
            )
        )


def _seat(seat: str, **overrides: Any) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "trade_date": DAY,
        "symbol": "600519",
        "name": "贵州茅台",
        "seat": seat,
        "buy_amt": 1000.0,
        "sell_amt": 0.0,
        "net_amt": 1000.0,
        "reason": "日涨幅偏离值达7%的前5只证券",
    }
    row.update(overrides)
    return row


def _source_of(engine: Any, seat: str) -> Any:
    with engine.begin() as conn:
        return conn.execute(
            text(
                f"SELECT source FROM {lhb_fetch.LHB_TABLE} WHERE seat = :seat"
            ),
            {"seat": seat},
        ).scalar()


def test_source_column_stores_the_actual_source_and_missing_source_is_null(
    engine, monkeypatch
):
    _create_seat_table(engine)
    monkeypatch.setattr(lhb_fetch, "ensure_schema", lambda engine=None: engine)

    assert (
        lhb_fetch.replace_day(
            DAY, [_seat("甲营业部")], engine=engine, source="lhb_akshare"
        )
        == 1
    )
    assert _source_of(engine, "甲营业部") == "lhb_akshare"
    assert lhb_fetch.load_seats(DAY, engine=engine)[0]["source"] == "lhb_akshare"

    # 同日重抓覆盖：本次调用没给源名，来源列落 NULL，不沿用上一轮的源名。
    assert lhb_fetch.replace_day(DAY, [_seat("甲营业部")], engine=engine) == 1
    assert _source_of(engine, "甲营业部") is None
    assert lhb_fetch.load_seats(DAY, engine=engine)[0]["source"] is None
