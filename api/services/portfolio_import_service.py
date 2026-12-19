"""Generic portfolio position import service.

Manages imported holdings from any source. Positions are stored as snapshots
in ``ImportedPortfolioPositionDB`` with a configurable ``source`` tag.
No dependency on any specific broker SDK.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Iterable
from uuid import uuid4

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from api.database import ImportedPortfolioPositionDB
from api.services import scheduled_service
from tradingagents.agents.utils.context_utils import normalize_user_context


logger = logging.getLogger(__name__)

_CODE_RE = re.compile(r"^(\d{6})\.(SH|SZ|BJ)$")

#: 实盘持仓同步到导入持仓时使用的来源标签；手工录入固定是 ``manual``，两者互不覆盖。
TRADING_SOURCE = "trading"

#: 名称反查的本地表：选股精算快照，一个交易日一只股票一行，带 ``name``。
SNAPSHOT_TABLE = "fusion_picker_snapshot"


def lookup_security_names(codes: Iterable[str], db: Any = None) -> dict[str, str]:
    """按 6 位代码批量反查标的名称：读本地快照表，优先取每个代码最新交易日的非空名称。

    最新交易日该代码没有名称时，回退到更早交易日的真实名称；任何一天都没有就返回空。
    ``db`` 传 SQLAlchemy ``Session``（导入链路）或引擎（下单链路）都行；不传走底座默认库。
    表不存在、查询报错、名称列为空都返回空字典，不抛异常 —— 调用方（成交落库 / 持仓同步）
    不能因为名称取不到而失败。查库失败记一条 warning，写明表名与代码，不静默吞掉。

    返回键是 6 位代码（``600519.SH`` 归一成 ``600519``）：与 ``fusion_picker_snapshot.symbol``
    和下单归一后的代码同口径。
    """
    wanted = sorted({code for code in (_bare_code(item) for item in codes) if code})
    if not wanted:
        return {}
    statement = text(
        "SELECT snapshot.symbol, snapshot.name "
        f"FROM {SNAPSHOT_TABLE} snapshot "
        "JOIN ("
        f"    SELECT symbol, MAX(trade_date) AS trade_date FROM {SNAPSHOT_TABLE} "
        "    WHERE symbol IN :codes AND name IS NOT NULL AND name <> '' "
        "    GROUP BY symbol"
        ") latest ON latest.symbol = snapshot.symbol AND latest.trade_date = snapshot.trade_date"
    ).bindparams(bindparam("codes", expanding=True))
    try:
        rows = _run_name_query(statement, wanted, db)
    except Exception as exc:  # 名称取不到不能反过来打断成交或同步
        logger.warning(
            "反查标的名称失败（表 %s，代码 %s）：%s: %s",
            SNAPSHOT_TABLE,
            ",".join(wanted),
            type(exc).__name__,
            exc,
        )
        return {}
    names: dict[str, str] = {}
    for symbol, name in rows:
        value = str(name or "").strip()
        if symbol and value:
            names[str(symbol)] = value
    return names


def _run_name_query(statement: Any, codes: list[str], db: Any) -> list:
    """在 Session 或引擎上执行一次只读查询，返回原始行。"""
    if isinstance(db, Session):
        return db.execute(statement, {"codes": codes}).fetchall()
    if db is None:
        from api.database import engine as default_engine

        db = default_engine
    with db.connect() as conn:
        return conn.execute(statement, {"codes": codes}).fetchall()


def _bare_code(value: Any) -> str | None:
    """``600519.SH`` / ``SH600519`` / ``600519`` → ``600519``；不是 6 位数字返回 ``None``。"""
    text_value = str(value or "").strip().upper()
    if not text_value:
        return None
    if "." in text_value:
        text_value = text_value.split(".", 1)[0]
    elif len(text_value) > 6 and text_value[:2] in ("SH", "SZ", "BJ"):
        text_value = text_value[2:]
    return text_value if re.fullmatch(r"\d{6}", text_value) else None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def sync_positions(
    db: Session,
    user_id: str,
    positions: list[dict[str, Any]],
    source: str = "manual",
    auto_apply_scheduled: bool = True,
) -> dict[str, Any]:
    """Replace the position snapshot for *source* with *positions*.

    Each item in *positions* should contain at minimum ``symbol`` (e.g.
    ``"600519.SH"``).  Optional fields: ``name``, ``current_position``,
    ``available_position``, ``average_cost``, ``market_value``,
    ``current_position_pct``.
    """
    if not isinstance(positions, list):
        raise ValueError("positions 必须为列表")

    source = (source or "manual").strip()
    now = datetime.now(timezone.utc)

    # Normalize & deduplicate
    cleaned: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in positions:
        symbol = _normalize_code(raw.get("symbol"))
        if symbol is None:
            continue
        if symbol in seen:
            continue
        seen.add(symbol)
        cleaned.append({
            "symbol": symbol,
            "name": (raw.get("name") or "").strip() or None,
            "current_position": _to_float(raw.get("current_position")),
            "available_position": _to_float(raw.get("available_position")),
            "average_cost": _to_float(raw.get("average_cost")),
            "market_value": _to_float(raw.get("market_value")),
            "current_position_pct": _to_float(raw.get("current_position_pct")),
        })

    # Compute position_pct if not provided but market_value is available
    total_mv = sum(p["market_value"] or 0 for p in cleaned if (p["market_value"] or 0) > 0)
    if total_mv > 0:
        for p in cleaned:
            if p["current_position_pct"] is None and p["market_value"] and p["market_value"] > 0:
                p["current_position_pct"] = round((p["market_value"] / total_mv) * 100, 4)

    if not cleaned:
        raise ValueError("没有有效的持仓记录，请检查输入格式")

    # Replace snapshot for this source
    db.query(ImportedPortfolioPositionDB).filter(
        ImportedPortfolioPositionDB.user_id == user_id,
        ImportedPortfolioPositionDB.source == source,
    ).delete()

    for p in cleaned:
        db.add(ImportedPortfolioPositionDB(
            id=uuid4().hex,
            user_id=user_id,
            source=source,
            symbol=p["symbol"],
            security_name=p["name"],
            current_position=p["current_position"],
            available_position=p["available_position"],
            average_cost=p["average_cost"],
            market_value=p["market_value"],
            current_position_pct=p["current_position_pct"],
            trade_points_json=[],
            trade_points_count=0,
            latest_trade_at=None,
            latest_trade_action=None,
            last_imported_at=now,
        ))

    scheduled_sync: dict[str, list] = {"created": [], "existing": [], "skipped_limit": []}
    if auto_apply_scheduled:
        ordered = [p["symbol"] for p in cleaned if (p["current_position"] or 0) > 0]
        scheduled_sync = scheduled_service.ensure_scheduled_for_symbols(
            db=db,
            user_id=user_id,
            symbols=ordered,
        )

    db.commit()
    return get_import_state(db, user_id, scheduled_sync=scheduled_sync)


def sync_from_trading(db: Session, user_id: str) -> dict[str, Any]:
    """把实盘净持仓同步成导入持仓的 ``trading`` 快照。

    读 ``fusion_position`` 的 ``holding`` 行（成交驱动的净持仓：买入加、卖出减），
    映射成导入持仓字段后按 ``trading`` 来源整体替换；``manual`` 来源原样保留。
    实盘已无净持仓时清空上一份 ``trading`` 快照并返回 0，不报错。
    """
    rows = _list_trading_positions(db, user_id)
    positions = [
        _trading_row_to_import(row)
        for row in rows
        if (_to_float(row.get("quantity")) or 0) > 0
    ]
    _fill_missing_names(db, positions)

    if not positions:
        # 整体替换语义：实盘已无净持仓时，上一份 trading 快照也要清空。
        # 不能直接交给 sync_positions()，它把空列表当输入错误。
        db.query(ImportedPortfolioPositionDB).filter(
            ImportedPortfolioPositionDB.user_id == user_id,
            ImportedPortfolioPositionDB.source == TRADING_SOURCE,
        ).delete()
        db.commit()
        return {"ok": True, "synced": 0, "source": TRADING_SOURCE}

    state = sync_positions(
        db=db,
        user_id=user_id,
        positions=positions,
        source=TRADING_SOURCE,
        # 这是手动桥接，不挂定时任务：建仓分析任务不在本端点职责内。
        auto_apply_scheduled=False,
    )
    # 只数本次写入的 trading 行：summary 里还混着 manual 快照，不能拿来当同步条数。
    synced = sum(1 for item in state["positions"] if item.get("source") == TRADING_SOURCE)
    return {"ok": True, "synced": synced, "source": TRADING_SOURCE}


def _list_trading_positions(db: Session, user_id: str) -> list[dict[str, Any]]:
    """读 ``fusion_position`` 的持有行。

    底座服务不能 import 融合层（架构门禁），这里按表口径直查；``status = 'holding'``
    与 ``fusion.portfolio.job.HOLDING_STATUS`` 同义，已平仓行 quantity 为 0、不参与同步。
    """
    rows = db.execute(
        text(
            "SELECT symbol, name, quantity, can_sell, cost_price, current_price "
            "FROM fusion_position "
            "WHERE user_id = :user_id AND status = 'holding' "
            "ORDER BY symbol"
        ),
        {"user_id": user_id},
    ).mappings().all()
    return [dict(row) for row in rows]


def _fill_missing_names(db: Session, positions: list[dict[str, Any]]) -> None:
    """导入行缺名称时按代码反查补上，就地把 ``name`` 写好；查不到留空，不报错。

    只补空值，不覆盖 ``fusion_position.name`` 已有的名称。前端既有规则照旧：仍为空时显示代码。
    """
    missing = [item.get("symbol") for item in positions if not (item.get("name") or "").strip()]
    if not missing:
        return
    names = lookup_security_names(missing, db=db)
    for item in positions:
        if (item.get("name") or "").strip():
            continue
        code = _bare_code(item.get("symbol"))
        if code and names.get(code):
            item["name"] = names[code]


def _trading_row_to_import(row: dict[str, Any]) -> dict[str, Any]:
    """``fusion_position`` → 导入持仓字段；现价缺失时市值留空，不用成本价顶替。"""
    quantity = _to_float(row.get("quantity"))
    current_price = _to_float(row.get("current_price"))
    return {
        "symbol": row.get("symbol"),
        "name": row.get("name"),
        "current_position": quantity,
        "available_position": _to_float(row.get("can_sell")),
        "average_cost": _to_float(row.get("cost_price")),
        "market_value": (
            quantity * current_price
            if quantity is not None and current_price is not None
            else None
        ),
    }


def get_import_state(
    db: Session,
    user_id: str,
    scheduled_sync: dict[str, Any] | None = None,
) -> dict[str, Any]:
    positions = list_imported_positions(db, user_id)
    return {
        "auto_apply_scheduled": True,
        "last_synced_at": _latest_imported_at(positions),
        "last_error": None,
        "summary": {"positions": len(positions)},
        "scheduled_sync": scheduled_sync or {"created": [], "existing": [], "skipped_limit": []},
        "positions": positions,
    }


def list_imported_positions(db: Session, user_id: str) -> list[dict[str, Any]]:
    """List all imported positions for a user, regardless of source."""
    rows = (
        db.query(ImportedPortfolioPositionDB)
        .filter(ImportedPortfolioPositionDB.user_id == user_id)
        .order_by(
            ImportedPortfolioPositionDB.market_value.desc(),
            ImportedPortfolioPositionDB.current_position.desc(),
            ImportedPortfolioPositionDB.symbol,
        )
        .all()
    )
    return [
        {
            "symbol": row.symbol,
            "name": row.security_name or row.symbol,
            "source": row.source,
            "current_position": row.current_position,
            "available_position": row.available_position,
            "average_cost": row.average_cost,
            "market_value": row.market_value,
            "current_position_pct": row.current_position_pct,
            "trade_points_count": row.trade_points_count or 0,
            "last_imported_at": row.last_imported_at.isoformat() if row.last_imported_at else None,
        }
        for row in rows
    ]


def build_scheduled_user_context(db: Session, user_id: str, symbol: str) -> dict[str, Any]:
    """Build user context for a scheduled analysis from any imported source."""
    row = (
        db.query(ImportedPortfolioPositionDB)
        .filter(
            ImportedPortfolioPositionDB.user_id == user_id,
            ImportedPortfolioPositionDB.symbol == (symbol or "").strip().upper(),
        )
        .first()
    )
    if not row:
        return {}

    payload: dict[str, Any] = {
        "objective": "持有处理" if (row.current_position or 0) > 0 else "观察",
        "current_position": row.current_position,
        "current_position_pct": row.current_position_pct,
        "average_cost": row.average_cost,
        "user_notes": f"来源：持仓导入（{row.source}）",
    }
    return normalize_user_context(payload)


def clear_imported_portfolio(db: Session, user_id: str) -> None:
    """Clear all imported positions for a user, regardless of source."""
    db.query(ImportedPortfolioPositionDB).filter(
        ImportedPortfolioPositionDB.user_id == user_id,
    ).delete()
    db.commit()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _normalize_code(value: Any) -> str | None:
    text = str(value or "").strip().upper()
    if not text:
        return None
    if _CODE_RE.match(text):
        return text
    if re.match(r"^\d{6}$", text):
        if text.startswith("6"):
            return f"{text}.SH"
        if text.startswith(("0", "3")):
            return f"{text}.SZ"
        if text.startswith(("4", "8")):
            return f"{text}.BJ"
    return None


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except Exception:
        return None


def _latest_imported_at(positions: list[dict[str, Any]]) -> str | None:
    dates = [p["last_imported_at"] for p in positions if p.get("last_imported_at")]
    return max(dates) if dates else None
