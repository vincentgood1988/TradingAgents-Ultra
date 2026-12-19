"""委托列表补名称：选股池优先、持仓兜底、两处都没有为 None。"""

from __future__ import annotations

from sqlalchemy import text

from fusion.picker import repository as picker_repository
from fusion.trading import audit


def _record(engine, symbol: str) -> None:
    audit.record(
        {"user_id": "u1", "symbol": symbol, "side": "buy", "qty": 100, "status": "filled"},
        engine=engine,
    )


def test_list_trades_fills_name_from_pool_then_position(trading_engine):
    engine = trading_engine
    picker_repository.ensure_schema(engine)
    for symbol in ("600519", "000001", "300750"):
        _record(engine, symbol)
    with engine.begin() as conn:
        # 同一标的两条池子记录：按 id 倒序取最新一条。
        conn.execute(text(
            "INSERT INTO fusion_stock_pool (strategy_id, symbol, name, created_at) "
            "VALUES ('old', '600519', '旧名', NOW(6))"
        ))
        conn.execute(text(
            "INSERT INTO fusion_stock_pool (strategy_id, symbol, name, created_at) "
            "VALUES ('new', '600519', '贵州茅台', NOW(6))"
        ))
        # 池子里只有空名，按「取不到」处理，继续落到持仓。
        conn.execute(text(
            "INSERT INTO fusion_stock_pool (strategy_id, symbol, name, created_at) "
            "VALUES ('empty', '000001', '', NOW(6))"
        ))
        conn.execute(text(
            "INSERT INTO fusion_position (user_id, symbol, name, quantity, created_at, updated_at) "
            "VALUES ('u1', '000001', '平安银行', 0, NOW(6), NOW(6))"
        ))

    rows = {row["symbol"]: row for row in audit.list_trades("u1", engine=engine)}

    assert rows["600519"]["name"] == "贵州茅台"
    assert rows["000001"]["name"] == "平安银行"
    assert rows["300750"]["name"] is None
