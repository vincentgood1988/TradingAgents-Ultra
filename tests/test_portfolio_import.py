import asyncio
import logging
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from api.database import Base
from api.services import scheduled_service
from tests.conftest import create_user_token


@pytest.fixture
def db(mysql_scratch):
    engine = mysql_scratch("portfolio-import")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    try:
        yield session
    finally:
        session.close()


def _ensure_trading_schema(engine) -> None:
    """在会话开始查导入表之前建好 ``fusion_position``，避免中途 DDL 让事务失效。"""
    from fusion.portfolio import job as portfolio_job

    portfolio_job.ensure_schema(engine)


def _seed_trading_position(
    engine,
    user_id: str,
    symbol: str,
    *,
    name: str = "",
    quantity: int = 0,
    can_sell: int = 0,
    cost_price: float = 0.0,
    current_price: float | None = None,
) -> None:
    """在临时库里造一行 ``fusion_position``（成交驱动的净持仓）。"""
    from fusion import db as fusion_db
    from fusion.portfolio import job as portfolio_job

    portfolio_job.ensure_schema(engine)
    portfolio_job.upsert_position(
        user_id,
        {
            "symbol": symbol,
            "name": name,
            "quantity": quantity,
            "can_sell": can_sell,
            "price": cost_price,
        },
        engine=engine,
    )
    # ``upsert_position`` 会把现价写成成本价；这里按用例显式覆盖（含置空）。
    fusion_db.update_row(
        portfolio_job.POSITION_TABLE,
        {"current_price": current_price},
        {"user_id": user_id, "symbol": symbol},
        engine=engine,
    )


def _positions_by_source(db, user_id: str) -> dict[str, list[dict]]:
    from api.services import portfolio_import_service

    grouped: dict[str, list[dict]] = {}
    for item in portfolio_import_service.list_imported_positions(db, user_id):
        grouped.setdefault(item["source"], []).append(item)
    return grouped


class TestPortfolioImportService:
    def test_sync_positions_stores_positions(self, db):
        from api.services import portfolio_import_service

        result = portfolio_import_service.sync_positions(
            db=db,
            user_id="user1",
            positions=[
                {"symbol": "600519.SH", "name": "贵州茅台", "current_position": 500, "average_cost": 1700.0, "market_value": 850000.0},
                {"symbol": "300750.SZ", "name": "宁德时代", "current_position": 200, "average_cost": 205.5, "market_value": 41100.0},
            ],
            auto_apply_scheduled=True,
        )

        assert result["summary"]["positions"] == 2
        by_symbol = {item["symbol"]: item for item in result["positions"]}
        assert by_symbol["600519.SH"]["current_position"] == pytest.approx(500.0)
        assert by_symbol["600519.SH"]["average_cost"] == pytest.approx(1700.0)

    def test_sync_positions_auto_creates_scheduled_tasks(self, db):
        from api.services import portfolio_import_service

        portfolio_import_service.sync_positions(
            db=db,
            user_id="user-auto-scheduled",
            positions=[
                {"symbol": "600519.SH", "current_position": 500, "market_value": 850000.0},
                {"symbol": "300750.SZ", "current_position": 200, "market_value": 41100.0},
            ],
            auto_apply_scheduled=True,
        )

        tasks = scheduled_service.list_scheduled(db, "user-auto-scheduled")
        assert [item["symbol"] for item in tasks] == ["600519.SH", "300750.SZ"]

    def test_sync_positions_normalizes_bare_codes(self, db):
        from api.services import portfolio_import_service

        result = portfolio_import_service.sync_positions(
            db=db,
            user_id="user-bare",
            positions=[
                {"symbol": "600519", "current_position": 100},
                {"symbol": "000858", "current_position": 200},
            ],
        )

        symbols = [p["symbol"] for p in result["positions"]]
        assert "600519.SH" in symbols
        assert "000858.SZ" in symbols

    def test_sync_positions_deduplicates(self, db):
        from api.services import portfolio_import_service

        result = portfolio_import_service.sync_positions(
            db=db,
            user_id="user-dedup",
            positions=[
                {"symbol": "600519.SH", "current_position": 100},
                {"symbol": "600519.SH", "current_position": 200},
            ],
        )

        assert result["summary"]["positions"] == 1

    def test_clear_imported_portfolio(self, db):
        from api.services import portfolio_import_service

        portfolio_import_service.sync_positions(
            db=db,
            user_id="user-clear",
            positions=[{"symbol": "600519.SH", "current_position": 100}],
        )
        portfolio_import_service.clear_imported_portfolio(db, "user-clear")
        state = portfolio_import_service.get_import_state(db, "user-clear")
        assert state["summary"]["positions"] == 0

    def test_scheduled_job_uses_imported_position_context(self, db):
        from api.main import _run_scheduled_job
        from api.services import portfolio_import_service

        portfolio_import_service.sync_positions(
            db=db,
            user_id="user1",
            positions=[
                {"symbol": "600519.SH", "name": "贵州茅台", "current_position": 500, "average_cost": 1700.0, "market_value": 850000.0},
            ],
            auto_apply_scheduled=True,
        )
        task = next(item for item in scheduled_service.list_scheduled(db, "user1") if item["symbol"] == "600519.SH")

        captured = {}

        async def fake_run_job(job_id, request, *args, **kwargs):
            captured["request"] = request

        class FakeDbCtx:
            def __enter__(self):
                return db

            def __exit__(self, exc_type, exc_val, exc_tb):
                if exc_type is not None:
                    db.rollback()

        with patch("api.main._run_job", side_effect=fake_run_job), patch(
            "api.main.get_db_ctx",
            return_value=FakeDbCtx(),
        ), patch("tradingagents.dataflows.trade_calendar.is_cn_trading_day", return_value=True):
            asyncio.run(
                _run_scheduled_job(
                    {
                        "id": task["id"],
                        "user_id": "user1",
                        "symbol": "600519.SH",
                        "horizon": "short",
                    },
                    "2026-03-30",
                )
            )

        request = captured["request"]
        assert request.current_position == pytest.approx(500.0)
        assert request.average_cost == pytest.approx(1700.0)
        assert "持仓导入" in (request.user_notes or "")

    def test_scheduled_job_marks_failed_when_underlying_job_fails(self, db):
        from api.main import _run_scheduled_job, _set_job

        item = scheduled_service.create_scheduled(db, "user-failed", "300750.SZ", "short")

        class FakeDbCtx:
            def __enter__(self):
                return db

            def __exit__(self, exc_type, exc_val, exc_tb):
                if exc_type is not None:
                    db.rollback()

        async def fake_run_job(job_id, request, *args, **kwargs):
            _set_job(job_id, status="failed", error="ModuleNotFoundError: missing module")

        with patch("api.main._run_job", side_effect=fake_run_job), patch(
            "api.main.get_db_ctx",
            return_value=FakeDbCtx(),
        ), patch("tradingagents.dataflows.trade_calendar.is_cn_trading_day", return_value=True):
            asyncio.run(
                _run_scheduled_job(
                    {
                        "id": item["id"],
                        "user_id": "user-failed",
                        "symbol": "300750.SZ",
                        "horizon": "short",
                    },
                    "2026-03-30",
                )
            )

        scheduled = scheduled_service.get_scheduled(db, "user-failed", item["id"])
        assert scheduled["last_run_status"] == "failed"
        assert scheduled["consecutive_failures"] == 1


class TestSyncFromTrading:
    def test_replaces_trading_snapshot_with_mapped_fields(self, db):
        from api.services import portfolio_import_service

        engine = db.get_bind()
        _ensure_trading_schema(engine)
        _seed_trading_position(
            engine, "user-c4", "600519.SH", name="贵州茅台",
            quantity=500, can_sell=200, cost_price=1700.0, current_price=1710.0,
        )
        _seed_trading_position(
            engine, "user-c4", "300750.SZ", name="宁德时代",
            quantity=200, can_sell=200, cost_price=205.5, current_price=None,
        )

        result = portfolio_import_service.sync_from_trading(db, "user-c4")

        assert result == {"ok": True, "synced": 2, "source": "trading"}
        trading = {item["symbol"]: item for item in _positions_by_source(db, "user-c4")["trading"]}
        assert trading["600519.SH"]["name"] == "贵州茅台"
        assert trading["600519.SH"]["current_position"] == pytest.approx(500.0)
        assert trading["600519.SH"]["available_position"] == pytest.approx(200.0)
        assert trading["600519.SH"]["average_cost"] == pytest.approx(1700.0)
        assert trading["600519.SH"]["market_value"] == pytest.approx(500 * 1710.0)
        # 现价缺失：市值留空，不拿成本价顶替
        assert trading["300750.SZ"]["market_value"] is None

    def test_repeated_sync_keeps_the_same_snapshot(self, db):
        from api.services import portfolio_import_service

        engine = db.get_bind()
        _ensure_trading_schema(engine)
        _seed_trading_position(
            engine, "user-c4-repeat", "600519.SH", name="贵州茅台",
            quantity=500, can_sell=200, cost_price=1700.0, current_price=1710.0,
        )

        first = portfolio_import_service.sync_from_trading(db, "user-c4-repeat")
        before = _positions_by_source(db, "user-c4-repeat")["trading"]
        second = portfolio_import_service.sync_from_trading(db, "user-c4-repeat")
        after = _positions_by_source(db, "user-c4-repeat")["trading"]

        assert first == second == {"ok": True, "synced": 1, "source": "trading"}
        keys = ("symbol", "name", "current_position", "available_position", "average_cost", "market_value")
        assert [{key: item[key] for key in keys} for item in after] == [
            {key: item[key] for key in keys} for item in before
        ]
        assert len(after) == 1

    def test_sync_fills_missing_name_from_snapshot(self, db):
        """同步时 name 为 NULL 且本地快照能反查到 → 导入持仓名称被补齐。"""
        from api.database import PickerSnapshotDB

        from api.services import portfolio_import_service

        engine = db.get_bind()
        _ensure_trading_schema(engine)
        _seed_trading_position(
            engine, "user-c4-named", "600519.SH", name="",
            quantity=500, can_sell=500, cost_price=1700.0,
        )
        db.add(PickerSnapshotDB(trade_date="2026-12-03", symbol="600519", name="贵州茅台"))
        db.commit()

        portfolio_import_service.sync_from_trading(db, "user-c4-named")

        trading = _positions_by_source(db, "user-c4-named")["trading"]
        assert trading[0]["name"] == "贵州茅台"

    def test_sync_falls_back_to_older_name_when_latest_row_is_empty(self, db):
        """最新交易日该代码名称为空 → 用更早交易日的真实名称，而不是直接留空。"""
        from api.database import PickerSnapshotDB

        from api.services import portfolio_import_service

        engine = db.get_bind()
        _ensure_trading_schema(engine)
        _seed_trading_position(
            engine, "user-c4-fallback", "600519.SH", name="",
            quantity=500, can_sell=500, cost_price=1700.0,
        )
        db.add_all([
            PickerSnapshotDB(trade_date="2026-12-03", symbol="600519", name="贵州茅台"),
            PickerSnapshotDB(trade_date="2026-12-04", symbol="600519", name=None),
        ])
        db.commit()

        portfolio_import_service.sync_from_trading(db, "user-c4-fallback")

        trading = _positions_by_source(db, "user-c4-fallback")["trading"]
        assert trading[0]["name"] == "贵州茅台"

    def test_sync_survives_missing_snapshot_table(self, db, caplog):
        """反查表不存在：同步照常完成，名称留空，并记一条含表名与代码的日志。"""
        from api.database import ImportedPortfolioPositionDB, PickerSnapshotDB

        from api.services import portfolio_import_service

        engine = db.get_bind()
        _ensure_trading_schema(engine)
        _seed_trading_position(
            engine, "user-c4-no-snapshot", "600519.SH", name="",
            quantity=500, can_sell=500, cost_price=1700.0,
        )
        PickerSnapshotDB.__table__.drop(engine, checkfirst=True)

        with caplog.at_level(logging.WARNING):
            result = portfolio_import_service.sync_from_trading(db, "user-c4-no-snapshot")

        assert result == {"ok": True, "synced": 1, "source": "trading"}
        messages = [record.getMessage() for record in caplog.records]
        assert any(
            "fusion_picker_snapshot" in message and "600519" in message
            for message in messages
        ), messages
        row = (
            db.query(ImportedPortfolioPositionDB)
            .filter(ImportedPortfolioPositionDB.user_id == "user-c4-no-snapshot")
            .one()
        )
        assert row.security_name is None

    def test_sync_keeps_name_empty_when_snapshot_misses(self, db):
        """同步时 name 为 NULL 且反查未命中 → 仍为空，不报错、不拿代码冒充名称。"""
        from api.database import ImportedPortfolioPositionDB

        from api.services import portfolio_import_service

        engine = db.get_bind()
        _ensure_trading_schema(engine)
        _seed_trading_position(
            engine, "user-c4-unnamed", "600519.SH", name="",
            quantity=500, can_sell=500, cost_price=1700.0,
        )

        result = portfolio_import_service.sync_from_trading(db, "user-c4-unnamed")

        assert result == {"ok": True, "synced": 1, "source": "trading"}
        row = (
            db.query(ImportedPortfolioPositionDB)
            .filter(ImportedPortfolioPositionDB.user_id == "user-c4-unnamed")
            .one()
        )
        assert row.security_name is None

    def test_manual_source_is_not_touched(self, db):
        from api.services import portfolio_import_service

        engine = db.get_bind()
        _ensure_trading_schema(engine)
        portfolio_import_service.sync_positions(
            db=db,
            user_id="user-c4-manual",
            positions=[{"symbol": "000858.SZ", "name": "五粮液", "current_position": 100, "average_cost": 150.0}],
            source="manual",
            auto_apply_scheduled=False,
        )
        # sync_positions 尾部的 SELECT 会开着一个 REPEATABLE READ 事务；先收口，
        # 否则下面另一个连接刚写入的 fusion_position 行在当前快照里看不到。
        db.commit()
        _seed_trading_position(
            engine, "user-c4-manual", "600519.SH", name="贵州茅台",
            quantity=500, can_sell=200, cost_price=1700.0, current_price=1710.0,
        )

        result = portfolio_import_service.sync_from_trading(db, "user-c4-manual")

        # manual 行不能把「同步条数」撑大
        assert result["synced"] == 1
        grouped = _positions_by_source(db, "user-c4-manual")
        assert [item["symbol"] for item in grouped["manual"]] == ["000858.SZ"]
        assert grouped["manual"][0]["current_position"] == pytest.approx(100.0)
        assert [item["symbol"] for item in grouped["trading"]] == ["600519.SH"]

    def test_without_positions_returns_zero_and_clears_trading_snapshot(self, db):
        from api.services import portfolio_import_service

        _ensure_trading_schema(db.get_bind())
        portfolio_import_service.sync_positions(
            db=db,
            user_id="user-c4-empty",
            positions=[{"symbol": "600519.SH", "current_position": 500}],
            source="trading",
            auto_apply_scheduled=False,
        )

        result = portfolio_import_service.sync_from_trading(db, "user-c4-empty")

        assert result == {"ok": True, "synced": 0, "source": "trading"}
        assert _positions_by_source(db, "user-c4-empty").get("trading", []) == []

    def test_endpoint_returns_synced_count(self, db):
        from types import SimpleNamespace

        from fastapi.testclient import TestClient

        from api import main as api_main

        engine = db.get_bind()
        _ensure_trading_schema(engine)
        _seed_trading_position(
            engine, "user-c4-endpoint", "600519.SH", name="贵州茅台",
            quantity=500, can_sell=200, cost_price=1700.0, current_price=1710.0,
        )

        overrides = api_main.app.dependency_overrides
        saved = dict(overrides)
        overrides[api_main._require_api_user] = lambda: SimpleNamespace(id="user-c4-endpoint")
        overrides[api_main.get_db] = lambda: db
        try:
            response = TestClient(api_main.app, raise_server_exceptions=False).post(
                "/v1/portfolio/sync-from-trading"
            )
        finally:
            overrides.clear()
            overrides.update(saved)

        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True, "synced": 1, "source": "trading"}
        assert [item["symbol"] for item in _positions_by_source(db, "user-c4-endpoint")["trading"]] == ["600519.SH"]


class TestPortfolioImportApi:
    def test_sync_endpoint_stores_positions(self):
        from api.main import app

        client = TestClient(app, raise_server_exceptions=False)
        token = create_user_token("portfolio-import")
        headers = {"Authorization": f"Bearer {token}"}

        response = client.post(
            "/v1/portfolio/imports",
            headers=headers,
            json={
                "positions": [
                    {"symbol": "600519.SH", "name": "贵州茅台", "current_position": 500, "average_cost": 1700.0},
                    {"symbol": "300750.SZ", "name": "宁德时代", "current_position": 200, "average_cost": 205.5},
                ],
                "auto_apply_scheduled": True,
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["summary"]["positions"] == 2
        assert any(item["symbol"] == "600519.SH" for item in body["positions"])

        scheduled = client.get("/v1/scheduled", headers=headers)
        assert scheduled.status_code == 200
        scheduled_symbols = [item["symbol"] for item in scheduled.json()["items"]]
        assert scheduled_symbols == ["600519.SH", "300750.SZ"]
