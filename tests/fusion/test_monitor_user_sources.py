"""盯盘用户来源：盯盘条件 / 底座自选股 / 底座导入持仓三表并集，单表失败不拖垮其余来源。"""

from __future__ import annotations

import logging

import pytest
from sqlalchemy import text

from fusion import db as fusion_db
from fusion.monitor import tick, watch

#: 底座两表的临时最小结构；只用到 user_id，其余列建表时按底座同名表保留。
BASE_DDL = (
    """
    CREATE TABLE IF NOT EXISTS watchlist_items (
        id         BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        user_id    VARCHAR(191) NOT NULL,
        symbol     VARCHAR(64) NOT NULL,
        sort_order INTEGER DEFAULT 0,
        created_at VARCHAR(64)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS imported_portfolio_positions (
        id              BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
        user_id         VARCHAR(191) NOT NULL,
        source          VARCHAR(64),
        symbol          VARCHAR(64) NOT NULL,
        security_name   VARCHAR(191),
        current_position REAL DEFAULT 0
    )
    """,
)


def _base_engine(engine):
    with engine.begin() as conn:
        for ddl in BASE_DDL:
            conn.execute(text(ddl))
    return engine


def _insert(engine, table, user_id, symbol="600519"):
    """盯盘条件走既有写入；底座两表按用户口径直插（只读不写的实现不碰它）。"""
    if table == watch.TABLE:
        watch.save_watch(user_id, {"symbol": symbol}, engine=engine)
        return
    with engine.begin() as conn:
        conn.execute(
            text(f"INSERT INTO {table} (user_id, symbol) VALUES (:user_id, :symbol)"),
            {"user_id": user_id, "symbol": symbol},
        )


def test_distinct_users_covers_three_sources(monitor_engine):
    """三种来源各有一个用户：三个都要被轮询到，不能只看盯盘条件。"""
    engine = _base_engine(monitor_engine)
    _insert(engine, watch.TABLE, "A")
    _insert(engine, "watchlist_items", "B")
    _insert(engine, "imported_portfolio_positions", "C")

    assert sorted(tick._distinct_users(engine)) == ["A", "B", "C"]


def test_distinct_users_deduplicates_across_sources(monitor_engine):
    """同一用户同时出现在两张表时只轮询一次。"""
    engine = _base_engine(monitor_engine)
    _insert(engine, watch.TABLE, "A")
    _insert(engine, "watchlist_items", "A")
    _insert(engine, "imported_portfolio_positions", "C")

    users = tick._distinct_users(engine)
    assert sorted(users) == ["A", "C"]
    assert users.count("A") == 1


def test_distinct_users_survives_single_table_failure(monitor_engine, monkeypatch, caplog):
    """自选股读失败时另外两张表照旧返回，且留下 WARNING 痕迹。"""
    engine = _base_engine(monitor_engine)
    _insert(engine, watch.TABLE, "A")
    _insert(engine, "watchlist_items", "B")
    _insert(engine, "imported_portfolio_positions", "C")

    real_fetch_all = fusion_db.fetch_all

    def flaky_fetch_all(sql, params=None, engine=None):
        if "watchlist_items" in sql:
            raise RuntimeError("watchlist_items unavailable")
        return real_fetch_all(sql, params=params, engine=engine)

    monkeypatch.setattr(fusion_db, "fetch_all", flaky_fetch_all)

    with caplog.at_level(logging.WARNING, logger=tick.__name__):
        users = tick._distinct_users(engine)

    assert sorted(users) == ["A", "C"]
    assert "读取 watchlist_items 的用户失败：RuntimeError" in caplog.text


def test_distinct_users_returns_empty_when_all_sources_unavailable(monitor_engine):
    """三张表都不存在时不给假用户，也不抛异常。"""
    assert tick._distinct_users(monitor_engine) == []
