"""盯盘标的管理：``fusion_monitor_watch`` 的建表、读写与默认监控集合。

一条盯盘配置就是「一个用户 + 一个标的 + 一组阈值」；阈值分两处存放：

- 价格主链路（进场区间 / 止盈 / 止损）走独立列，便于按价格直接筛选；
- 弹窗里其余的阈值（涨跌幅上下限、量比、换手率、组合方式、冷却时间、逐项开关）
  收在 ``conditions_json`` 一列，避免为每个阈值各加一列；
- 另有 ``last_price``（判定上穿 / 下穿的上一 tick 成交价）与 ``last_notified_at``
  （推送节流时间戳）两列，都是运行态而不是用户配置。

默认监控集合的口径：用户没有为某个标的建盯盘配置时，底座自选股
（``watchlist_items``）与底座导入持仓（``imported_portfolio_positions``）里的标的
按 :data:`DEFAULT_WATCH` 参与轮询；这两张底座表只读不写。
"""

from __future__ import annotations

import copy
import json
import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .condition import CONDITIONS, default_conditions, describe, merge_conditions

logger = logging.getLogger(__name__)

TABLE = "fusion_monitor_watch"

#: 单条配置的默认值；``auto_execute`` 必须为关闭，命中默认只发通知。
DEFAULT_WATCH: Dict[str, Any] = {
    "symbol": "",
    "entry_low": None,
    "entry_high": None,
    "take_profit": None,
    "stop_loss": None,
    "enabled": True,
    "auto_execute": False,
    "position_size_pct": 20.0,
    "conditions": default_conditions(),
}

#: 写入列（``id`` 自增，不在此列）。
COLUMNS: Sequence[str] = (
    "user_id",
    "symbol",
    "entry_low",
    "entry_high",
    "take_profit",
    "stop_loss",
    "enabled",
    "auto_execute",
    "position_size_pct",
    "conditions_json",
    "last_price",
    "last_notified_at",
    "created_at",
    "updated_at",
)

DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_monitor_watch (
        id                 INTEGER NOT NULL AUTO_INCREMENT,
        user_id            VARCHAR(191) NOT NULL,
        symbol             VARCHAR(191) NOT NULL,
        entry_low          REAL,
        entry_high         REAL,
        take_profit        REAL,
        stop_loss          REAL,
        enabled            INTEGER DEFAULT 1,
        auto_execute       INTEGER DEFAULT 0,
        position_size_pct  REAL DEFAULT 20,
        conditions_json    TEXT,
        last_price         REAL,
        last_notified_at   TEXT,
        created_at         TEXT NOT NULL,
        updated_at         TEXT NOT NULL,
        UNIQUE(user_id, symbol),
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE INDEX idx_fusion_monitor_watch_user
        ON fusion_monitor_watch(user_id, enabled)
    """,
)

#: 底座自选股与底座导入持仓（只读，用于兜底监控集合与持仓联动）。
BASE_WATCHLIST_SQL = "SELECT symbol FROM watchlist_items WHERE user_id = :user_id"
BASE_POSITION_SQL = (
    "SELECT symbol, security_name, current_position, available_position, average_cost, market_value "
    "FROM imported_portfolio_positions WHERE user_id = :user_id"
)


def _db_module() -> Any:
    """延迟取共用数据库工具：常量与校验不因此把驱动拖进 import 期。"""
    from fusion import db as fusion_db

    return fusion_db


def ensure_schema(engine: Any = None) -> Any:
    return _db_module().ensure_schema(DDL, engine)


def _as_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def normalize_symbol(raw: Any) -> str:
    """统一成 6 位代码；兼容 ``600519.SH`` / ``SH600519`` / ``600519``。"""
    from fusion.picker.base import normalize_symbol as _normalize

    return _normalize(raw)


def _row_to_watch(row: Mapping[str, Any]) -> Dict[str, Any]:
    """库行 → 对外结构：布尔还原、条件 JSON 解码、补一句触发条件说明。"""
    watch = dict(row)
    watch["enabled"] = bool(watch.get("enabled"))
    watch["auto_execute"] = bool(watch.get("auto_execute"))
    raw_conditions = watch.get("conditions_json")
    conditions = default_conditions()
    if raw_conditions:
        try:
            decoded = json.loads(raw_conditions)
        except (TypeError, ValueError):
            decoded = {}
        if isinstance(decoded, Mapping):
            conditions = merge_conditions(decoded)
    watch["conditions"] = conditions
    watch["condition_text"] = describe(watch, conditions)
    watch["persisted"] = True
    return watch


def validate(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """校验并归一化一条配置；越界直接抛 ``ValueError``，不做静默截断。"""
    symbol = normalize_symbol(payload.get("symbol"))
    if not symbol:
        raise ValueError("标的代码无法识别")
    watch: Dict[str, Any] = copy.deepcopy(DEFAULT_WATCH)
    watch["symbol"] = symbol
    for key in ("entry_low", "entry_high", "take_profit", "stop_loss"):
        value = _as_float(payload.get(key))
        if value is not None and value <= 0:
            raise ValueError(f"{key} 必须为正数")
        watch[key] = value
    if watch["entry_low"] is not None and watch["entry_high"] is not None:
        if watch["entry_low"] > watch["entry_high"]:
            raise ValueError("进场区间下沿不得高于上沿")
    if watch["stop_loss"] is not None and watch["take_profit"] is not None:
        if watch["stop_loss"] >= watch["take_profit"]:
            raise ValueError("止损价必须低于止盈价")
    if "enabled" in payload:
        watch["enabled"] = bool(payload.get("enabled"))
    if "auto_execute" in payload:
        watch["auto_execute"] = bool(payload.get("auto_execute"))
    raw_size = payload.get("position_size_pct")
    if raw_size is not None:
        size = _as_float(raw_size)
        if size is None:
            raise ValueError("单标的仓位上限须为数值：大于 0 且不超过 100")
        if size <= 0 or size > 100:
            raise ValueError("单标的仓位上限须大于 0 且不超过 100")
        watch["position_size_pct"] = size
    watch["conditions"] = merge_conditions(payload.get("conditions"))
    return watch


def save_watch(user_id: str, payload: Mapping[str, Any], engine: Any = None) -> Dict[str, Any]:
    """新增或覆盖一条配置（``user_id + symbol`` 唯一）。

    ``enabled=False`` 只用于停止已有配置：库里没有这一行时一律拒绝。否则一次停止动作
    就会凭空造出一条 ``enabled=0`` 的记录，把兜底集合里该标的永久压住；而库里没有行
    与「新建一条暂停配置」在数据上无法区分，所以新建只能从 ``enabled`` 为真开始。

    这一判断是「先读后写」的最佳努力：并发新增同一标的时由 ``UNIQUE(user_id, symbol)``
    兜住重复行，停用与新增撞在一起仍可能各写一次，最终以最后一次写为准。
    """
    watch = validate(payload)
    db = _db_module()
    ensure_schema(engine)
    now = db.now_iso()
    existing = db.fetch_one(
        f"SELECT id FROM {TABLE} WHERE user_id = :user_id AND symbol = :symbol",
        {"user_id": str(user_id), "symbol": watch["symbol"]},
        engine=engine,
    )
    if existing is None and not watch["enabled"]:
        raise ValueError("该标的还没有盯盘配置：库里没有行可停；新增监控请从 enabled 为真开始")
    values = {
        "entry_low": watch["entry_low"],
        "entry_high": watch["entry_high"],
        "take_profit": watch["take_profit"],
        "stop_loss": watch["stop_loss"],
        "enabled": 1 if watch["enabled"] else 0,
        "auto_execute": 1 if watch["auto_execute"] else 0,
        "position_size_pct": watch["position_size_pct"],
        "conditions_json": json.dumps(watch["conditions"], ensure_ascii=False),
        "updated_at": now,
    }
    if existing:
        db.update_row(TABLE, values, {"id": existing["id"]}, engine=engine)
        watch_id = existing["id"]
    else:
        row = dict(values)
        row.update({"user_id": str(user_id), "symbol": watch["symbol"], "created_at": now})
        watch_id = db.insert_row(TABLE, row, COLUMNS, engine=engine)
    return get_watch(user_id, watch_id, engine=engine) or {}


def get_watch(user_id: str, watch_id: Any, engine: Any = None) -> Optional[Dict[str, Any]]:
    db = _db_module()
    row = db.fetch_one(
        f"SELECT * FROM {TABLE} WHERE id = :watch_id AND user_id = :user_id",
        {"watch_id": watch_id, "user_id": str(user_id)},
        engine=engine,
    )
    return _row_to_watch(row) if row else None


def list_watches(
    user_id: str,
    engine: Any = None,
    enabled_only: bool = False,
) -> List[Dict[str, Any]]:
    """列出某用户的配置；``enabled_only`` 只看开启中的行。"""
    db = _db_module()
    ensure_schema(engine)
    sql = f"SELECT * FROM {TABLE} WHERE user_id = :user_id"
    if enabled_only:
        sql += " AND enabled = 1"
    sql += " ORDER BY symbol"
    return [_row_to_watch(row) for row in db.fetch_all(sql, {"user_id": str(user_id)}, engine=engine)]


def delete_watch(user_id: str, watch_id: Any, engine: Any = None) -> bool:
    db = _db_module()
    ensure_schema(engine)
    removed = db.execute(
        f"DELETE FROM {TABLE} WHERE id = :watch_id AND user_id = :user_id",
        {"watch_id": watch_id, "user_id": str(user_id)},
        engine=engine,
    )
    return removed > 0


def update_runtime(
    watch_id: Any,
    engine: Any = None,
    last_price: Optional[float] = None,
    notified_at: Optional[str] = None,
) -> int:
    """回写运行态：上一 tick 成交价与推送节流时间戳。"""
    values: Dict[str, Any] = {}
    if last_price is not None:
        values["last_price"] = float(last_price)
    if notified_at is not None:
        values["last_notified_at"] = notified_at
    if not values:
        return 0
    db = _db_module()
    values["updated_at"] = db.now_iso()
    return db.update_row(TABLE, values, {"id": watch_id}, engine=engine)


#: 最近一次底座读取的失败原因（空串表示本轮没出错）。
#: 上层（``run_tick``）每轮开始时清一次，读不到底座就在返回值里显式告知，不再静默按空集合处理。
_LAST_BASE_ERROR: str = ""


def reset_base_error() -> None:
    """每轮盯盘开始时调用，清掉上一轮的失败记录。"""
    global _LAST_BASE_ERROR
    _LAST_BASE_ERROR = ""


def base_error() -> str:
    """本轮是否有底座读取失败；空串表示正常。"""
    return _LAST_BASE_ERROR


def _record_base_error(reason: str) -> None:
    """记下一条底座读取失败原因：自选股与持仓两处都失败时两条都留，不互相覆盖。"""
    global _LAST_BASE_ERROR
    if not _LAST_BASE_ERROR:
        _LAST_BASE_ERROR = reason
    elif reason not in _LAST_BASE_ERROR:
        _LAST_BASE_ERROR = f"{_LAST_BASE_ERROR}；{reason}"


def base_watch_symbols(user_id: str, engine: Any = None) -> List[str]:
    """底座自选股里的标的（只读）；表不存在时返回空列表，失败原因留在 :func:`base_error`。"""
    try:
        rows = _db_module().fetch_all(BASE_WATCHLIST_SQL, {"user_id": str(user_id)}, engine=engine)
    except Exception as exc:  # 底座表缺失或引擎未就绪时不阻塞盯盘
        logger.warning("读取底座自选股失败，按空集合降级：%s", type(exc).__name__)
        _record_base_error(f"自选股底座读取失败（{type(exc).__name__}）")
        return []
    symbols: List[str] = []
    for row in rows:
        code = normalize_symbol(row.get("symbol"))
        if code and code not in symbols:
            symbols.append(code)
    return symbols


def base_positions(user_id: str, engine: Any = None) -> List[Dict[str, Any]]:
    """底座导入持仓（只读，持仓唯一事实源仍在该表）；表不存在时返回空列表，
    失败原因同样留在 :func:`base_error`。"""
    try:
        rows = _db_module().fetch_all(BASE_POSITION_SQL, {"user_id": str(user_id)}, engine=engine)
    except Exception as exc:
        logger.warning("读取底座持仓失败，按空集合降级：%s", type(exc).__name__)
        _record_base_error(f"持仓底座读取失败（{type(exc).__name__}）")
        return []
    return [dict(row) for row in rows]


def default_watches(user_id: str, engine: Any = None) -> List[Dict[str, Any]]:
    """没有显式配置时，用底座自选股 + 底座持仓拼出兜底监控集合。"""
    configured = {item["symbol"] for item in list_watches(user_id, engine=engine)}
    candidates: List[str] = []
    for symbol in base_watch_symbols(user_id, engine=engine) + [
        normalize_symbol(item.get("symbol")) for item in base_positions(user_id, engine=engine)
    ]:
        if symbol and symbol not in candidates:
            candidates.append(symbol)
    watches: List[Dict[str, Any]] = []
    for symbol in candidates:
        if symbol in configured:
            continue
        watch = copy.deepcopy(DEFAULT_WATCH)
        watch.update({"symbol": symbol, "persisted": False, "condition_text": describe(watch)})
        watches.append(watch)
    return watches


def effective_watches(user_id: str, engine: Any = None) -> List[Dict[str, Any]]:
    """本轮要轮询的全部标的：显式配置优先，兜底集合补位。"""
    watches = list_watches(user_id, engine=engine, enabled_only=True)
    known = {item["symbol"] for item in watches}
    for item in default_watches(user_id, engine=engine):
        if item["symbol"] not in known:
            watches.append(item)
    return watches


def condition_catalog() -> List[Dict[str, Any]]:
    """12 项条件的展示清单（前端齿轮弹窗直接渲染）。"""
    return [item.to_dict() for item in CONDITIONS.values()]


def auto_execute_switch(watch: Mapping[str, Any], module_switch: bool) -> Dict[str, Any]:
    """自动执行的双开关串联判定：标的开关 + 全局开关同时为真才放行。"""
    target_on = bool(watch.get("auto_execute"))
    allowed = bool(module_switch) and target_on
    if not module_switch:
        reason = "全局自动执行开关未开启"
    elif not target_on:
        reason = "该标的自动执行未开启"
    else:
        reason = ""
    return {"allowed": allowed, "target_on": target_on, "module_on": bool(module_switch), "reason": reason}
