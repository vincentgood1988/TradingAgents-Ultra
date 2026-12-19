"""复盘验收用的成交剧本：固定标的、固定费率外的原始读数，便于手算核对。

剧本五笔已平仓 + 一笔配不上买入的卖出，读数为：

- 3 笔盈利（+20% / +10% / +10%）、2 笔亏损（-10% / -10%），胜率 60%；
- 平均收益率 4.0%，平均盈利 233.33 元、平均亏损 -250 元，盈亏比 0.9333；
- 平均持仓天数 4.2 天，最大单笔盈利 +400 元，最大单笔回撤 -300 元。
"""

from __future__ import annotations

import json
from typing import Any, Dict, Optional, Sequence

from sqlalchemy import text

from fusion.trading import audit as trade_audit

#: 剧本五个标的的平仓顺序与建仓日、成交价。
ROUND_TRIPS: Sequence[Dict[str, Any]] = (
    {"symbol": "600519", "qty": 100, "open": 10.0, "close": 12.0, "open_day": "2026-09-01", "close_day": "2026-09-06"},
    {"symbol": "300750", "qty": 100, "open": 20.0, "close": 18.0, "open_day": "2026-09-02", "close_day": "2026-09-04"},
    {"symbol": "601899", "qty": 200, "open": 5.0, "close": 5.5, "open_day": "2026-09-03", "close_day": "2026-09-10"},
    {"symbol": "002415", "qty": 100, "open": 30.0, "close": 27.0, "open_day": "2026-09-04", "close_day": "2026-09-08"},
    {"symbol": "688981", "qty": 100, "open": 40.0, "close": 44.0, "open_day": "2026-09-05", "close_day": "2026-09-08"},
)

#: 剧本里的分析报告：只有三笔带报告，其余两笔按「无分析来源」统计。
REPORTS: Sequence[Dict[str, Any]] = (
    {
        "id": "r-600519",
        "symbol": "600519",
        "decision": "BUY",
        "direction": "看多",
        "confidence": 80,
        "target": 12.0,
        "stop": 9.0,
        "traces": [{"agent": "市场分析", "verdict": "看多"}, {"agent": "基本面分析", "verdict": "看多"}],
    },
    {
        "id": "r-300750",
        "symbol": "300750",
        "decision": "BUY",
        "direction": "偏多",
        "confidence": 50,
        "target": 21.0,
        "stop": 19.0,
        "traces": [{"agent": "市场分析", "verdict": "偏多"}],
    },
    {
        "id": "r-688981",
        "symbol": "688981",
        "decision": "BUY",
        "direction": "偏多",
        "confidence": 65,
        "target": 45.0,
        "stop": 38.0,
        "traces": [{"agent": "市场分析", "verdict": "偏多"}],
    },
)


def add_trade(
    engine: Any,
    symbol: str,
    side: str,
    qty: int,
    price: float,
    moment: str,
    report_id: Optional[str] = None,
    pool_id: Optional[int] = None,
    source: str = "manual",
    status: str = "filled",
    is_sim: bool = True,
) -> int:
    """写一笔委托到成交审计表，返回主键；``moment`` 用北京时间当天 09:30 的 ISO 串。"""
    trade_id = trade_audit.record(
        {
            "user_id": "u1",
            "symbol": symbol,
            "side": side,
            "qty": qty,
            "price": price,
            "amount": round(qty * price, 2),
            "status": status,
            "is_sim": is_sim,
            "source": source,
            "report_id": report_id,
            "pool_id": pool_id,
            "created_at": f"{moment}T01:30:00+00:00",
        },
        engine=engine,
    )
    return int(trade_id or 0)


def add_report(engine: Any, item: Dict[str, Any]) -> None:
    """写一条分析报告；载荷与底座报告表的读取字段对齐。"""
    with engine.begin() as conn:
        conn.execute(
            text(
                "REPLACE INTO reports (id, symbol, trade_date, decision, direction, "
                "confidence, target_price, stop_loss_price, analyst_traces) "
                "VALUES (:id, :symbol, :trade_date, :decision, :direction, :confidence, "
                ":target_price, :stop_loss_price, :analyst_traces)"
            ),
            {
                "id": item["id"],
                "symbol": item["symbol"],
                "trade_date": str(item.get("close_day") or item.get("open_day") or "2026-09-01"),
                "decision": item.get("decision"),
                "direction": item.get("direction"),
                "confidence": item.get("confidence"),
                "target_price": item.get("target"),
                "stop_loss_price": item.get("stop"),
                "analyst_traces": json.dumps(item.get("traces") or [], ensure_ascii=False),
            },
        )


def seed_script(engine: Any, with_unmatched: bool = True) -> Dict[str, int]:
    """按剧本写入五笔已平仓与（可选）一笔配不上买入的卖出，返回各标的的卖出主键。"""
    for item in REPORTS:
        add_report(engine, item)
    reports = {item["symbol"]: item["id"] for item in REPORTS}
    sold: Dict[str, int] = {}
    for item in ROUND_TRIPS:
        symbol = item["symbol"]
        add_trade(engine, symbol, "buy", int(item["qty"]), float(item["open"]), item["open_day"])
        sold[symbol] = add_trade(
            engine,
            symbol,
            "sell",
            int(item["qty"]),
            float(item["close"]),
            item["close_day"],
            report_id=reports.get(symbol),
        )
    if with_unmatched:
        sold["512880"] = add_trade(engine, "512880", "sell", 1000, 1.05, "2026-09-09")
    return sold
