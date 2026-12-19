"""换手率快照的口径列：全市场与单只各占一行、迁移折叠、幂等、读路径不按用户过滤。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from activity_data import values as _values

from api.fusion import activity as activity_api
from api.fusion import deps
from api.fusion.router import router as fusion_router
from fusion.activity import snapshot


#: 迁移前第一版：两元唯一键 (user_id, trade_date)，没有 symbol 列。
LEGACY_TWO_KEY_DDL = """
CREATE TABLE fusion_activity_snapshot (
    id                BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    user_id           VARCHAR(191) NOT NULL,
    trade_date        VARCHAR(32)  NOT NULL,
    limit_up_count    INTEGER,
    limit_down_count  INTEGER,
    lianban_dist      TEXT,
    margin_balance    REAL,
    short_balance     REAL,
    margin_change_pct REAL,
    turnover_rate     REAL,
    turnover_ma5      REAL,
    stale             INTEGER DEFAULT 0,
    created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, trade_date)
)
"""

#: 迁移前第二版：三元唯一键 (user_id, trade_date, symbol)，按用户各存一份。
LEGACY_THREE_KEY_DDL = """
CREATE TABLE fusion_activity_snapshot (
    id                BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    user_id           VARCHAR(191) NOT NULL,
    trade_date        VARCHAR(32)  NOT NULL,
    symbol            VARCHAR(32) NOT NULL DEFAULT '',
    limit_up_count    INTEGER,
    limit_down_count  INTEGER,
    lianban_dist      TEXT,
    margin_balance    REAL,
    short_balance     REAL,
    margin_change_pct REAL,
    turnover_rate     REAL,
    turnover_ma5      REAL,
    stale             INTEGER DEFAULT 0,
    created_at        TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(user_id, trade_date, symbol)
)
"""


def _legacy_engine(mysql_scratch, ddl, rows=()):
    """造一个迁移前形态的库；``ddl`` 决定是哪一版（两元键 / 三元键）。"""
    engine = mysql_scratch("legacy-activity")
    with engine.begin() as conn:
        conn.exec_driver_sql(ddl)
        for row in rows:
            conn.execute(
                text(
                    "INSERT INTO fusion_activity_snapshot "
                    "(user_id, trade_date, limit_up_count, turnover_rate, turnover_ma5) "
                    "VALUES (:user_id, :trade_date, :limit_up_count, :turnover_rate, :turnover_ma5)"
                ),
                row,
            )
    return engine


def _five_legacy_rows():
    return [
        {
            "user_id": "u1",
            "trade_date": f"2026-10-{13 + index}",
            "limit_up_count": 40 + index,
            "turnover_rate": 2.0 + index / 10,
            "turnover_ma5": 1.9 + index / 10,
        }
        for index in range(5)
    ]


def test_market_and_stock_rows_coexist_for_same_date(activity_engine):
    """同一个交易日下全市场与单只各占一行，读回来互不覆盖。"""
    snapshot.record(
        trade_date="2026-10-16",
        values=_values(turnover_rate=0.83),
        engine=activity_engine,
    )
    snapshot.record(
        trade_date="2026-10-16",
        values=_values(turnover_rate=0.42),
        engine=activity_engine,
        symbol="600519",
    )
    market = snapshot.load("2026-10-16", engine=activity_engine)
    stock = snapshot.load("2026-10-16", engine=activity_engine, symbol="600519")
    assert market["turnover_rate"] == 0.83
    assert stock["turnover_rate"] == 0.42
    assert market["symbol"] == ""
    assert stock["symbol"] == "600519"
    rows = snapshot.db.fetch_all(
        "SELECT symbol FROM fusion_activity_snapshot WHERE scope = 'market' "
        "AND trade_date = '2026-10-16' ORDER BY symbol",
        engine=activity_engine,
    )
    assert [row["symbol"] for row in rows] == ["", "600519"]


def test_turnover_average_is_isolated_between_market_and_stock(activity_engine):
    """单只与全市场连存 5 天：两份 5 日均值各算各的，互不串味。"""
    days = [f"2026-10-{13 + index}" for index in range(5)]
    for day, market_rate, stock_rate in zip(days, (1.0, 1.1, 1.2, 1.3, 1.4), (9.0, 9.5, 10.0, 10.5, 11.0)):
        snapshot.record(
            trade_date=day, values=_values(turnover_rate=market_rate), engine=activity_engine
        )
        snapshot.record(
            trade_date=day,
            values=_values(turnover_rate=stock_rate),
            engine=activity_engine,
            symbol="600519",
        )
    market = snapshot.load(days[-1], engine=activity_engine)
    stock = snapshot.load(days[-1], engine=activity_engine, symbol="600519")
    assert market["turnover_ma5"] == pytest.approx(round((1.0 + 1.1 + 1.2 + 1.3 + 1.4) / 5, 2))
    assert stock["turnover_ma5"] == pytest.approx(round((9.0 + 9.5 + 10.0 + 10.5 + 11.0) / 5, 2))
    # 单只的 5 日均值里不含任何一个全市场读数，反之亦然
    assert snapshot.turnover_average(days[-1], 11.0, engine=activity_engine, symbol="600519") == pytest.approx(10.0)
    assert snapshot.turnover_average(days[-1], 1.4, engine=activity_engine) == pytest.approx(1.2)


def test_migration_folds_two_key_rows_into_one_market_row_per_day(mysql_scratch, capsys):
    """两元键的库：5 行旧数据 → 5 行新数据、symbol 全为空串、scope 全是 market。"""
    engine = _legacy_engine(mysql_scratch, LEGACY_TWO_KEY_DDL, _five_legacy_rows())
    report = snapshot.migrate(engine=engine)
    assert (report["before"], report["after"], report["applied"]) == (5, 5, True)
    assert report["merged"] == 0
    printed = capsys.readouterr().out
    assert "旧表 5 行 → 新表 5 行" in printed
    with engine.begin() as conn:
        columns = snapshot._table_columns(conn, snapshot.TABLE)
        rows = conn.execute(
            text("SELECT scope, trade_date, symbol, limit_up_count FROM fusion_activity_snapshot")
        ).fetchall()
        backup = conn.execute(
            text(f"SELECT COUNT(*) FROM {snapshot.BACKUP_TABLE}")
        ).scalar()
    assert "scope" in columns
    assert "user_id" not in columns
    assert {row[2] for row in rows} == {""}
    assert {row[0] for row in rows} == {"market"}
    assert len(rows) == 5
    assert sorted(int(row[3]) for row in rows) == [40, 41, 42, 43, 44]
    assert backup == 5
    # 唯一键生效：同 (scope, trade_date, '') 再插一行必须冲突
    with pytest.raises(IntegrityError):
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO fusion_activity_snapshot (scope, trade_date, symbol) "
                    "VALUES ('market', '2026-10-13', '')"
                )
            )
    # 换一只标的就合法：同一天两个口径共存
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO fusion_activity_snapshot (scope, trade_date, symbol) "
                "VALUES ('market', '2026-10-13', '600519')"
            )
        )


def test_migration_folds_per_user_rows_and_keeps_the_newest(mysql_scratch, capsys):
    """按用户各存一份的库：同一 (trade_date, symbol) 折成一行，留最新写入的那份读数。"""
    rows = [
        {"user_id": "u1", "trade_date": "2026-10-16", "limit_up_count": 40, "turnover_rate": 1.0, "turnover_ma5": 1.0},
        {"user_id": "u2", "trade_date": "2026-10-16", "limit_up_count": 88, "turnover_rate": 3.0, "turnover_ma5": 3.0},
        {"user_id": "u1", "trade_date": "2026-10-15", "limit_up_count": 30, "turnover_rate": 0.9, "turnover_ma5": 0.9},
    ]
    engine = _legacy_engine(mysql_scratch, LEGACY_THREE_KEY_DDL, rows)
    report = snapshot.migrate(engine=engine)
    assert (report["before"], report["after"], report["merged"]) == (3, 2, 1)
    printed = capsys.readouterr().out
    assert "折叠 1 行同口径重复" in printed
    latest = snapshot.load_latest(engine=engine)
    assert latest["trade_date"] == "2026-10-16"
    # u2 那行 id 更大：折叠保留的是它
    assert latest["limit_up_count"] == 88
    with engine.begin() as conn:
        left = conn.execute(
            text("SELECT scope, trade_date, symbol FROM fusion_activity_snapshot ORDER BY trade_date")
        ).fetchall()
        backup = conn.execute(text(f"SELECT COUNT(*) FROM {snapshot.BACKUP_TABLE}")).scalar()
    assert [tuple(row) for row in left] == [("market", "2026-10-15", ""), ("market", "2026-10-16", "")]
    # 备份表保留折叠前的全部行：折掉的那行还能人工捞回来
    assert backup == 3


def test_migration_is_idempotent(mysql_scratch):
    """迁移跑第二次：不报错、行数不变、数据不变、不再动备份表。"""
    engine = _legacy_engine(mysql_scratch, LEGACY_TWO_KEY_DDL, _five_legacy_rows())
    first = snapshot.migrate(engine=engine)
    with engine.begin() as conn:
        before_rows = conn.execute(
            text("SELECT id, scope, trade_date, symbol, turnover_rate FROM fusion_activity_snapshot ORDER BY id")
        ).fetchall()
        before_backup = conn.execute(text(f"SELECT COUNT(*) FROM {snapshot.BACKUP_TABLE}")).scalar()
    second = snapshot.migrate(engine=engine)
    with engine.begin() as conn:
        after_rows = conn.execute(
            text("SELECT id, scope, trade_date, symbol, turnover_rate FROM fusion_activity_snapshot ORDER BY id")
        ).fetchall()
        after_backup = conn.execute(text(f"SELECT COUNT(*) FROM {snapshot.BACKUP_TABLE}")).scalar()
    assert first["applied"] is True
    assert second["applied"] is False
    assert second["before"] == second["after"] == 5
    assert second["merged"] == 0
    assert before_rows == after_rows
    assert before_backup == after_backup == 5


def test_read_without_symbol_returns_the_pre_migration_reading(mysql_scratch):
    """不传 symbol 读到的是全市场那条，与迁移前读到的一致。"""
    engine = _legacy_engine(mysql_scratch, LEGACY_TWO_KEY_DDL, _five_legacy_rows())
    # 迁移前先按老形态读一行：迁移之后读到的必须还是这一行的读数
    legacy_row = snapshot.db.fetch_one(
        "SELECT * FROM fusion_activity_snapshot WHERE user_id = 'u1' AND trade_date = '2026-10-17'",
        engine=engine,
    )
    snapshot.migrate(engine=engine)
    latest = snapshot.load_latest(engine=engine)
    assert latest["trade_date"] == legacy_row["trade_date"] == "2026-10-17"
    assert latest["turnover_rate"] == legacy_row["turnover_rate"] == 2.4
    assert latest["turnover_ma5"] == legacy_row["turnover_ma5"] == 2.3
    assert latest["limit_up_count"] == legacy_row["limit_up_count"] == 44
    assert snapshot.load_latest(engine=engine, symbol="600519") is None


def test_unnormalizable_symbol_falls_back_to_market_with_trace(activity_engine):
    """归一化失败的代码按全市场落库，并在返回结构里留痕（不静默）。"""
    row = snapshot.record(
        trade_date="2026-10-16",
        values=_values(turnover_rate=0.83),
        engine=activity_engine,
        symbol="600519.SH",
    )
    assert row["symbol"] == ""
    assert "归一化失败" in row[snapshot.SYMBOL_NOTE_KEY]
    stored = snapshot.load("2026-10-16", engine=activity_engine)
    assert stored["turnover_rate"] == 0.83


def _client(engine, fetchers=None, user_id="u1"):
    app = FastAPI()
    app.include_router(fusion_router)
    app.dependency_overrides[activity_api.get_activity_service] = lambda: activity_api.ActivityService(
        engine=engine, fetchers=fetchers
    )
    app.dependency_overrides[deps.require_user] = lambda: SimpleNamespace(id=user_id)
    return TestClient(app)


def test_route_reads_market_row_by_default_and_symbol_row_when_asked(activity_engine, monkeypatch):
    """端点不传 symbol 读全市场（与改动前一致），传了才按该标的一行取。"""
    monkeypatch.setattr(snapshot, "resolve_trade_date", lambda value=None: "2026-10-16")
    snapshot.record(
        trade_date="2026-10-16", values=_values(turnover_rate=0.83), engine=activity_engine
    )
    snapshot.record(
        trade_date="2026-10-16",
        values=_values(turnover_rate=0.42),
        engine=activity_engine,
        symbol="600519",
    )
    client = _client(activity_engine)
    plain = client.get("/v1/fusion/activity/snapshot").json()
    single = client.get("/v1/fusion/activity/snapshot", params={"symbol": "600519"}).json()
    assert plain["turnover"]["current"] == 0.83
    assert single["turnover"]["current"] == 0.42
    assert set(plain["turnover"]) == {"current", "ma5", "source"}
    assert single["trade_date"] == plain["trade_date"] == "2026-10-16"


def test_two_users_read_the_same_shared_row(activity_engine, monkeypatch):
    """两个不同用户请求同一交易日：读到同一行，``updated_at`` 完全一致。"""
    monkeypatch.setattr(snapshot, "resolve_trade_date", lambda value=None: "2026-10-16")
    snapshot.record(
        trade_date="2026-10-16", values=_values(turnover_rate=0.83), engine=activity_engine
    )
    first = _client(activity_engine, user_id="u1").get("/v1/fusion/activity/snapshot").json()
    second = _client(activity_engine, user_id="u2").get("/v1/fusion/activity/snapshot").json()
    assert first["updated_at"] == second["updated_at"]
    assert first["trade_date"] == second["trade_date"] == "2026-10-16"
    assert first["limit_up"]["count"] == second["limit_up"]["count"] == 42


def test_sync_with_symbol_writes_its_own_row(activity_engine, monkeypatch):
    """实采带 symbol 时，取数通道拿到该代码、落库落成单只那一行，全市场行不受影响。"""
    monkeypatch.setattr(activity_api, "live_enabled", lambda: True)
    monkeypatch.setattr(snapshot, "resolve_trade_date", lambda value=None: "2026-10-16")
    seen = []

    def _turnover(day, **kwargs):
        seen.append(kwargs.get("symbol"))
        return {"turnover_rate": 0.42}

    fetchers = {
        "limit_up_down": lambda day, **_: {"limit_up_count": 42, "limit_down_count": 6, "lianban_dist": {"1": 30}},
        "margin": lambda day, **_: {"margin_balance": 1.7e12, "short_balance": 8.2e10},
        "turnover": _turnover,
    }
    body = _client(activity_engine, fetchers).get(
        "/v1/fusion/activity/snapshot",
        params={"sync": True, "trade_date": "2026-10-16", "symbol": "600519"},
    ).json()
    assert seen == ["600519"]
    assert body["turnover"]["current"] == 0.42
    stored = snapshot.load("2026-10-16", engine=activity_engine, symbol="600519")
    assert stored["turnover_rate"] == 0.42
    assert stored["symbol"] == "600519"
    assert snapshot.load("2026-10-16", engine=activity_engine) is None
