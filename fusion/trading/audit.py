"""交易审计：``fusion_trade_log`` 的建表、写入、状态回写与当日台账统计。

审计口径：

- **全量**：放行与拒单都落一行，拒单行写 ``status='rejected'`` 与 ``error_msg``（写明哪道闸门）；
- **闸门快照**：``gate_snapshot`` 存九道闸门的逐条判定 JSON，不只记结果；
- **溯源**：自动单写 ``watch_id`` / ``event_id`` / ``source='auto'``，人工单 ``source='manual'``；
- **回写**：成交回报只更新本表 ``status``，不回写底座 ``imported_portfolio_positions``。

同模块还声明 ``fusion_sim_account`` 的建表语句（模拟盘资金的每用户一行，主键 ``user_id``）：
这张表跟着本模块一起被 ``scripts/gen_sql_init.py`` 导出，所以 DDL 落在这里；读写不在这里，
在 :class:`fusion.trading.order.TradingService`。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

TABLE = "fusion_trade_log"

#: 委托行取名的两个来源：全用户共享的选股池（`symbol` 有索引）与本用户持仓（`UNIQUE(user_id, symbol)`）。
POOL_TABLE = "fusion_stock_pool"
POSITION_TABLE = "fusion_position"

#: 模拟盘资金表：每用户一行，`user_id` 单列主键。
SIM_ACCOUNT_TABLE = "fusion_sim_account"

#: 模拟盘资金列：用户键 + 初始资金 + 更新时间（写入方只动后两列）。
SIM_ACCOUNT_COLUMNS: Sequence[str] = ("user_id", "initial_cash", "updated_at")

#: 交易日志列：委托要素 + 溯源键 + 闸门快照。
COLUMNS: Sequence[str] = (
    "user_id",
    "symbol",
    "side",
    "qty",
    "price",
    "price_type",
    "amount",
    "status",
    "order_id",
    "is_sim",
    "watch_id",
    "event_id",
    "source",
    "profit_loss",
    "report_id",
    "pool_id",
    "confirm_token",
    "gate_snapshot",
    "error_msg",
    "created_at",
)

DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_trade_log (
        id            INTEGER NOT NULL AUTO_INCREMENT,
        user_id       VARCHAR(191) NOT NULL,
        symbol        TEXT NOT NULL,
        side          TEXT NOT NULL,
        qty           INTEGER NOT NULL,
        price         REAL,
        price_type    TEXT,
        amount        REAL,
        status        TEXT NOT NULL,
        order_id      TEXT,
        is_sim        INTEGER DEFAULT 1,
        watch_id      INTEGER,
        event_id      INTEGER,
        source        TEXT,
        profit_loss   REAL,
        report_id     TEXT,
        pool_id       INTEGER,
        confirm_token VARCHAR(191),
        gate_snapshot TEXT,
        error_msg     TEXT,
        created_at    VARCHAR(191) NOT NULL,
        PRIMARY KEY (id)
    )
    """,
    "CREATE INDEX idx_fusion_trade_log_user ON fusion_trade_log(user_id, created_at)",
    "CREATE INDEX idx_fusion_trade_log_watch ON fusion_trade_log(watch_id, created_at)",
    # 一单一令牌，唯一索引只是并发窗口的兜底，不是「重复提交」的主判据：
    # ``token_used`` 的扫描口径是「本表任意一行带这个令牌」，拒单行（``status='rejected'``）
    # 同样占住令牌——第二次提交先被闸门④按「凭据已被使用」403 挡下，压根走不到唯一键冲突。
    # 这条索引兜的只是「两条请求同时穿过先查后写之间那一步」的窗口，所以它必须保持唯一，
    # 不许改成普通索引、也不许靠调用顺序把它删掉。
    # 不写 ``IF NOT EXISTS``：MySQL 8 不认，存在性由 ``fusion.db.ensure_schema`` 先查后建。
    "CREATE UNIQUE INDEX uk_trade_confirm_token ON fusion_trade_log(confirm_token)",
    # 默认值须与没行时回退的出厂值一致。
    """
    CREATE TABLE IF NOT EXISTS fusion_sim_account (
        user_id      VARCHAR(191) NOT NULL,
        initial_cash REAL DEFAULT 1000000,
        updated_at   TEXT NOT NULL,
        PRIMARY KEY (user_id)
    )
    """,
)

#: 占当日额度与笔数的状态（拒单、撤单不占额度）。
COUNTED_STATUSES: Sequence[str] = ("submitted", "partially_filled", "filled")

#: 二次确认令牌列与它的声明：唯一索引要靠它做键，MySQL 的大对象列做键没有前缀长度就是 1170。
TOKEN_COLUMN = "confirm_token"
TOKEN_COLUMN_TYPE = "VARCHAR(191)"

#: 中国标准时间偏移（A 股无夏令时）。
CST_OFFSET = timedelta(hours=8)


def _db() -> Any:
    from fusion import db as fusion_db

    return fusion_db


def ensure_schema(engine: Any = None) -> Any:
    """建表、再建索引；两件事都幂等。

    令牌列的类型与唯一索引都写在 :data:`DDL` 里：SQL 变更只走建表语句（``sql/init.sql``
    由同一份 DDL 生成），代码里不带任何运行期 ``ALTER``——老库的那一次列类型迁移是线上
    手工做过的，不靠启动时自动补。
    """
    target = engine if engine is not None else _db().get_engine()
    return _db().ensure_schema(DDL, target)


def market_day(moment: Optional[datetime] = None) -> str:
    """按北京时间取自然日（``YYYY-MM-DD``），日累计与笔数熔断都按它切分。"""
    current = moment or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return (current.astimezone(timezone.utc) + CST_OFFSET).strftime("%Y-%m-%d")


def day_start_utc(day: Optional[str] = None) -> str:
    """北京自然日零点对应的 UTC 时刻（``created_at`` 存 UTC ISO 字符串）。"""
    label = day or market_day()
    local_midnight = datetime.strptime(label, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return (local_midnight - CST_OFFSET).isoformat()


def record(trade: Mapping[str, Any], engine: Any = None) -> Optional[int]:
    """落一行交易日志；``gate_snapshot`` 由调用方传入九道闸门快照。"""
    ensure_schema(engine)
    row: Dict[str, Any] = {name: trade.get(name) for name in COLUMNS}
    row["created_at"] = row.get("created_at") or _db().now_iso()
    row["is_sim"] = 1 if trade.get("is_sim", True) else 0
    row["source"] = str(trade.get("source") or "manual")
    return _db().insert_row(TABLE, row, COLUMNS, engine=engine)


def update_trade(trade_id: Any, values: Mapping[str, Any], engine: Any = None) -> int:
    """按主键回写（成交回报只改状态、券商单号与拒单原因）。"""
    ensure_schema(engine)
    payload = {name: value for name, value in values.items() if name in COLUMNS}
    if not payload:
        return 0
    return _db().update_row(TABLE, payload, {"id": trade_id}, engine=engine)


def get_trade(trade_id: Any, user_id: Optional[str] = None, engine: Any = None) -> Optional[Dict[str, Any]]:
    sql = f"SELECT * FROM {TABLE} WHERE id = :trade_id"
    params: Dict[str, Any] = {"trade_id": trade_id}
    if user_id is not None:
        sql += " AND user_id = :user_id"
        params["user_id"] = str(user_id)
    ensure_schema(engine)
    row = _db().fetch_one(sql, params, engine=engine)
    return to_public(row) if row else None


def find_by_order(order_id: Any, user_id: Optional[str] = None, engine: Any = None) -> Optional[Dict[str, Any]]:
    sql = f"SELECT * FROM {TABLE} WHERE order_id = :order_id"
    params: Dict[str, Any] = {"order_id": str(order_id)}
    if user_id is not None:
        sql += " AND user_id = :user_id"
        params["user_id"] = str(user_id)
    ensure_schema(engine)
    row = _db().fetch_one(sql + " ORDER BY id DESC LIMIT 1", params, engine=engine)
    return to_public(row) if row else None


def list_trades(
    user_id: str,
    limit: int = 50,
    symbol: Optional[str] = None,
    engine: Any = None,
) -> List[Dict[str, Any]]:
    """按时间倒序列出该用户的委托记录（页面「委托与成交」表）。

    每项在 :func:`to_public` 之外补一个 ``name``：按本页出现的标的集合批量取名，
    选股池优先、未命中的再查本用户持仓；两处都没有时为 ``None``（前端只显示代码）。
    """
    sql = f"SELECT * FROM {TABLE} WHERE user_id = :user_id"
    params: Dict[str, Any] = {"user_id": str(user_id), "limit": max(1, int(limit))}
    if symbol:
        sql += " AND symbol = :symbol"
        params["symbol"] = str(symbol)
    ensure_schema(engine)
    rows = _db().fetch_all(sql + " ORDER BY id DESC LIMIT :limit", params, engine=engine)
    items = [to_public(row) for row in rows]
    symbols = sorted({str(item.get("symbol") or "") for item in items} - {""})
    names = _symbol_names(user_id, symbols, engine=engine)
    for item in items:
        item["name"] = names.get(str(item.get("symbol") or ""))
    return items


def _symbol_names(user_id: str, symbols: Sequence[str], engine: Any = None) -> Dict[str, str]:
    """按标的集合批量取名：选股池里取最新一条，未命中的再查本用户持仓；取不到就不返回。"""
    names: Dict[str, str] = {}
    if not symbols:
        return names
    # 两张表都由各自模块按需建；读委托列表不能因为「选股还没跑过」而失败，所以先按同一口径确保存在。
    from fusion.picker import repository as picker_repository
    from fusion.portfolio import job as portfolio_job

    picker_repository.ensure_schema(engine)
    portfolio_job.ensure_schema(engine)
    placeholders, params = _in_clause("symbol", symbols)
    rows = _db().fetch_all(
        f"SELECT symbol, name FROM {POOL_TABLE} WHERE symbol IN ({placeholders}) "
        "AND name IS NOT NULL AND name <> '' ORDER BY id DESC",
        params,
        engine=engine,
    )
    _collect_names(rows, names)
    missing = [symbol for symbol in symbols if symbol not in names]
    if not missing:
        return names
    placeholders, params = _in_clause("symbol", missing)
    params["user_id"] = str(user_id)
    rows = _db().fetch_all(
        f"SELECT symbol, name FROM {POSITION_TABLE} WHERE user_id = :user_id "
        f"AND symbol IN ({placeholders}) AND name IS NOT NULL AND name <> ''",
        params,
        engine=engine,
    )
    _collect_names(rows, names)
    return names


def _in_clause(prefix: str, symbols: Sequence[str]) -> Tuple[str, Dict[str, str]]:
    """生成 ``IN`` 的具名占位符与参数，避开逐行查库；单页最多 200 笔，参数个数不设分片。"""
    placeholders = ", ".join(f":{prefix}_{index}" for index in range(len(symbols)))
    params = {f"{prefix}_{index}": value for index, value in enumerate(symbols)}
    return placeholders, params


def _collect_names(rows: Sequence[Mapping[str, Any]], names: Dict[str, str]) -> None:
    """把查询结果并进名字表：同一标的先到先得，空名与空白名按「取不到」处理。"""
    for row in rows:
        symbol = str(row.get("symbol") or "")
        name = str(row.get("name") or "").strip()
        if symbol and name:
            names.setdefault(symbol, name)


def token_used(token: str, engine: Any = None) -> bool:
    """二次确认凭据是否已被用过（一单一令牌，防重复提交）。"""
    if not token:
        return False
    ensure_schema(engine)
    row = _db().fetch_one(
        f"SELECT id FROM {TABLE} WHERE confirm_token = :token LIMIT 1",
        {"token": str(token)},
        engine=engine,
    )
    return row is not None


def day_totals(user_id: str, day: Optional[str] = None, engine: Any = None) -> Dict[str, Any]:
    """当日台账：委托金额合计、自动单笔数与总笔数（拒单、撤单不占额度）。"""
    ensure_schema(engine)
    placeholders = ", ".join(":status_{}".format(index) for index, _ in enumerate(COUNTED_STATUSES))
    params: Dict[str, Any] = {"user_id": str(user_id), "start": day_start_utc(day)}
    params.update({"status_{}".format(index): value for index, value in enumerate(COUNTED_STATUSES)})
    row = _db().fetch_one(
        f"SELECT COALESCE(SUM(amount), 0) AS amount, COUNT(*) AS total, "
        f"COALESCE(SUM(CASE WHEN source = 'auto' THEN 1 ELSE 0 END), 0) AS auto_orders "
        f"FROM {TABLE} WHERE user_id = :user_id AND created_at >= :start "
        f"AND status IN ({placeholders})",
        params,
        engine=engine,
    )
    record = row or {}
    return {
        "day": day or market_day(),
        "amount": round(float(record.get("amount") or 0.0), 2),
        "total": int(record.get("total") or 0),
        "auto_orders": int(record.get("auto_orders") or 0),
    }


def to_public(row: Mapping[str, Any]) -> Dict[str, Any]:
    """对外结构：``is_sim`` 转布尔、金额转数值，闸门快照解码成列表。"""
    item = dict(row)
    item["is_sim"] = bool(item.get("is_sim"))
    for name in ("price", "amount", "profit_loss"):
        if item.get(name) is not None:
            item[name] = float(item[name])
    item["qty"] = int(item.get("qty") or 0)
    item["gates"] = _decode_gates(item.pop("gate_snapshot", None))
    item["price_type"] = str(item.get("price_type") or "limit")
    item["price_type_label"] = "市价" if item["price_type"] == "market" else "限价"
    item["status_label"] = STATUS_LABELS.get(str(item.get("status")), str(item.get("status") or ""))
    item["source_label"] = "自动" if item.get("source") == "auto" else "手动"
    item["side_label"] = "买入" if item.get("side") == "buy" else "卖出"
    return item


#: 状态中文名（页面状态徽标与筛选用）。
STATUS_LABELS: Dict[str, str] = {
    "submitted": "待成交",
    "partially_filled": "部分成交",
    "filled": "已成交",
    "cancelled": "已撤单",
    "rejected": "已拒单",
    "filled_pending_sync": "待对账",
}


def _decode_gates(raw: Any) -> List[Dict[str, Any]]:
    if not raw:
        return []
    data = _db().load_json(raw) if isinstance(raw, str) else raw
    gates = data.get("gates") if isinstance(data, dict) else None
    return list(gates or [])


__all__ = [
    "COLUMNS",
    "COUNTED_STATUSES",
    "DDL",
    "STATUS_LABELS",
    "TABLE",
    "day_start_utc",
    "day_totals",
    "ensure_schema",
    "find_by_order",
    "get_trade",
    "list_trades",
    "market_day",
    "record",
    "to_public",
    "token_used",
    "update_trade",
]
