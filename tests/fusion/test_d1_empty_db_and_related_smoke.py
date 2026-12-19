"""D1：空库从零建表 + 四类缺陷涉及的表读写冒烟（真 MySQL 8）。

``sql/init.sql`` 是生产建库的唯一入口，``mysql_engine`` 夹具先在**空库**上把这份脚本整份跑一遍，
再让每个模块照运行时的方式读写自己的表。这里钉的是一类宽松库上永远看不见的回归：
语句里的列名撞上 MySQL 8 保留字（``rank`` / ``key``）就是 1064 —— 线上
``GET /v1/fusion/sector/rotation`` 的 500 正是 ``SELECT {', '.join(COLUMNS)}`` 拼出来的。

没有 ``MYSQL_TEST_URL`` 就整条失败（夹具里判失败），不假装通过。
"""

from __future__ import annotations

import re

import pytest
from sqlalchemy import inspect

from admin import channel_store, store
from fusion import db as fusion_db
from fusion.activity import snapshot as activity_snapshot
from fusion.longhubang import score as lhb_score
from fusion.news import topic as news_topic
from fusion.review import snapshot as review_snapshot
from fusion.sector import heat as sector_heat

#: 四条缺陷涉及的表 → 模块自己的列清单（顺序即写入口径）。
RELATED_TABLES = {
    "fusion_sector_signal": sector_heat.COLUMNS,
    "fusion_review_snapshot": review_snapshot.COLUMNS,
    "fusion_attribution": review_snapshot.ATTRIBUTION_COLUMNS,
    "fusion_activity_snapshot": activity_snapshot.COLUMNS,
    "fusion_longhubang_score": lhb_score.SCORE_COLUMNS,
    "fusion_news_topic": news_topic.TOKEN_COLUMNS,
}


def _table_columns(engine, table: str) -> list:
    """库里的列名清单（按定义顺序）。"""
    return [column["name"] for column in inspect(engine).get_columns(table)]


def test_init_sql_builds_every_related_table(mysql_engine):
    """空库 + ``sql/init.sql`` 之后，六张相关表都在，且模块列清单里的列一个不缺。"""
    present = set(inspect(mysql_engine).get_table_names())
    missing_tables = sorted(set(RELATED_TABLES) - present)
    assert missing_tables == [], f"建库脚本里没有这些表：{missing_tables}"
    assert "admin_config" in present
    lacking = {
        table: sorted(set(columns) - set(_table_columns(mysql_engine, table)))
        for table, columns in RELATED_TABLES.items()
    }
    assert {table: names for table, names in lacking.items() if names} == {}, (
        f"表建出来了但缺列（模块列清单与建库脚本不一致）：{lacking}"
    )


def test_sector_signal_write_and_load(mysql_engine):
    """板块信号：写入走 ``upsert_sql``、读回走 ``SELECT`` 列清单 —— 线上 500 那一条语句。"""
    day = "2026-11-06"
    rows = [
        {
            "trade_date": day,
            "sector_code": "银行",
            "sector_name": "银行",
            "direction": "in",
            "heat": 77.7,
            "rotation_score": 61.5,
            "change_pct": 1.05,
            "net_inflow": 9.6e9,
            "net_inflow_5d": 1.15e10,
            "turnover": None,
            "breadth": 0.5,
            "concentration": None,
            "rank": 1,
            "prev_rank": 3,
            "rotation_state": "主线",
            "source": "d1_smoke",
        },
        {
            "trade_date": day,
            "sector_code": "半导体",
            "sector_name": "半导体",
            "direction": "out",
            "heat": 7.7,
            "rotation_score": 22.1,
            "change_pct": -2.4,
            "net_inflow": -8.68e9,
            "net_inflow_5d": -1.02e10,
            "turnover": None,
            "breadth": 0.2,
            "concentration": None,
            "rank": 2,
            "prev_rank": 1,
            "rotation_state": "退潮",
            "source": "d1_smoke",
        },
    ]
    assert sector_heat.replace_day(day, rows, engine=mysql_engine) == 2

    loaded = sector_heat.load_day(day, engine=mysql_engine)
    assert [item["sector_code"] for item in loaded] == ["银行", "半导体"]
    assert [item["rank"] for item in loaded] == [1, 2]
    assert loaded[0]["detail"]["amount_unit"] == sector_heat.UNIT_YUAN
    assert loaded[0]["heat"] == pytest.approx(77.7)
    assert sector_heat.latest_trade_date(engine=mysql_engine) == day
    assert list(sector_heat.load_recent(3, engine=mysql_engine)) == [day]


def test_review_snapshot_write_and_load(mysql_engine):
    """复盘快照与逐笔归因：两张表的列清单都在 SQL 里现拼，覆盖 INSERT 列位。"""
    snapshot = {
        "user_id": "u-d1",
        "period_start": "2026-11-01",
        "period_end": "2026-11-06",
        "scope": "all",
        "scope_key": "",
        "trade_count": 3,
        "win_count": 2,
        "win_rate": 0.667,
        "avg_return_pct": 1.8,
        "profit_loss_ratio": 1.5,
        "max_win": 4.2,
        "max_loss": -1.7,
        "avg_holding_days": 2.0,
        "metrics_json": fusion_db.dump_json({"win_count": 2}),
        "summary": "3 笔，胜 2 笔",
        "generated_at": "2026-11-06T15:00:00+00:00",
    }
    attribution = {
        "trade_id": 101,
        "report_id": "r-1",
        "pool_id": 7,
        "expected": "涨",
        "actual": "涨",
        "verdict": "命中",
        "reason": "主线延续",
        "analyst_json": [],
        "manual_edited": 0,
    }
    result = review_snapshot.persist(
        "u-d1", "2026-11-01", "2026-11-06", [snapshot], [attribution], engine=mysql_engine
    )
    assert result["attribution_count"] == 1
    stored = review_snapshot.latest_snapshot(
        "u-d1", "2026-11-01", "2026-11-06", engine=mysql_engine
    )
    assert stored is not None and stored["trade_count"] == 3
    assert stored["summary"] == "3 笔，胜 2 笔"


def test_activity_snapshot_write_and_load(mysql_engine):
    """资金活跃度快照：写入 + 回读，覆盖迁移搬数用的同名列清单。"""
    saved = activity_snapshot.save(
        {
            "trade_date": "2026-11-06",
            "limit_up_count": 42,
            "limit_down_count": 3,
            "lianban_dist": {"2": 5},
            "margin_balance": 1.8e12,
            "short_balance": 9.1e10,
            "margin_change_pct": 0.4,
            "turnover_rate": 1.2,
            "turnover_ma5": 1.1,
        },
        engine=mysql_engine,
    )
    assert saved["limit_up_count"] == 42
    assert saved["scope"] == activity_snapshot.MARKET_SCOPE
    assert saved["symbol"] == activity_snapshot.MARKET_SYMBOL
    loaded = activity_snapshot.load("2026-11-06", engine=mysql_engine)
    assert loaded is not None and loaded["margin_balance"] == pytest.approx(1.8e12)


def test_activity_copy_source_quotes_every_column():
    """迁移取数表达式（间接拼列，静态闸扫不到）逐列带反引号，两个口径列仍是字面量别名。"""
    source = activity_snapshot._copy_source(("symbol",))
    pieces = [piece.strip() for piece in source.split(",")]
    assert len(pieces) == len(activity_snapshot.COPY_COLUMNS)
    for name, piece in zip(activity_snapshot.COPY_COLUMNS, pieces):
        if name == "scope":
            assert piece == "'market' AS scope", piece
            continue
        if name == "symbol":
            assert piece == fusion_db.quote_ident("symbol"), f"有 symbol 列时不该补字面量：{piece}"
            continue
        assert piece == fusion_db.quote_ident(name), f"{name} 没有加反引号：{piece}"
    # 老库没有 symbol 列时补空串：它那一版的全部行本来就是全市场口径
    legacy = [piece.strip() for piece in activity_snapshot._copy_source(()).split(",")]
    assert legacy[activity_snapshot.COPY_COLUMNS.index("symbol")] == "'' AS symbol"


def test_longhubang_score_write_and_load(mysql_engine):
    """龙虎榜打分：写入按排名、读回按 ``ORDER BY `rank```，两处都撞过保留字。"""
    results = lhb_score.score_day(
        "2026-11-06",
        [
            {"symbol": "600519", "seat": "机构专用", "buy_amt": 3.0e8, "sell_amt": 2.0e7},
            {"symbol": "000001", "seat": "某游资", "buy_amt": 1.0e8, "sell_amt": 9.0e7},
        ],
        stocks=[
            {"symbol": "600519", "name": "贵州茅台", "reason": "机构专用买入"},
            {"symbol": "000001", "name": "平安银行", "reason": "知名游资"},
        ],
    )
    assert lhb_score.replace_scores("2026-11-06", results, engine=mysql_engine) == 2
    loaded = lhb_score.load_scores("2026-11-06", engine=mysql_engine)
    assert [item["rank"] for item in loaded] == [1, 2]
    assert loaded[0]["symbol"] == results[0].symbol


def test_news_topic_write_and_load(mysql_engine):
    """新闻话题榜：``rank`` 列在写入与读回两处都要带上反引号。"""
    stamp = "2026-11-06T21:00:00+00:00"
    stored = news_topic.store_topics(
        [
            {"topic": "算力租赁", "keywords": ["算力", "租赁"], "weighted_heat": 88.0,
             "heat": 91.0, "freq": 12, "platform_count": 4, "sentiment": 0.6, "rank": 1},
            {"topic": "固态电池", "keywords": ["固态电池"], "weighted_heat": 70.0,
             "heat": 75.0, "freq": 9, "platform_count": 3, "sentiment": 0.2, "rank": 2},
        ],
        stamp,
        engine=mysql_engine,
    )
    assert stored == 2
    loaded = news_topic.load_topics(stamp, engine=mysql_engine)
    assert [item["rank"] for item in loaded] == [1, 2]
    assert loaded[0]["topic"] == "算力租赁"


def test_payment_channel_config_key_predicate(mysql_engine):
    """支付渠道的 ``WHERE `key` LIKE`` 谓词：裸写 ``key`` 在 MySQL 8 上就是 1064。"""
    store.config_set(channel_store.enabled_key("manual"), "1", engine=mysql_engine)
    store.config_set(channel_store.field_key("manual", "api_token"), "placeholder", engine=mysql_engine)

    assert channel_store._updated_at("manual", engine=mysql_engine) is not None
    described = channel_store.describe("manual", engine=mysql_engine)
    assert described["enabled"] is True
    assert described["requires_credentials"] is False
