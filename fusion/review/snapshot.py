"""复盘快照：从成交读起，算完落到复盘快照与逐笔归因两张表。

三条硬约束：

- **只读业务事实**：成交、报告、候选池、盯盘事件、宏观快照五处全部只做 SELECT，
  复盘不改任何业务表的现状；
- **只写自己的两张表**：``fusion_review_snapshot`` 与 ``fusion_attribution``，
  同一区间重跑先清旧行再写新行，不堆历史；
- **可逐笔回溯**：每条归因都挂在具体委托号上（``trade_id``），关联不到分析报告的成交
  单列「无分析来源」一档，不反推、不补一份最像的报告。

已平仓的判定按先进先出配对：先按时间顺序攒买入lot，卖出时按 lot 顺序消耗并加权算成本，
配不上的卖出只计入「未匹配」一栏，不进指标分母。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import text

from fusion import db
from fusion.trading import audit as trade_audit

from . import attribution, metrics

logger = logging.getLogger(__name__)

#: 同一个读库缺口只提示一次，避免逐笔归因把同一行日志刷满。
_warned_reads: set = set()

TABLE = "fusion_review_snapshot"
ATTRIBUTION_TABLE = "fusion_attribution"
TRADE_TABLE = "fusion_trade_log"
POOL_TABLE = "fusion_stock_pool"
REPORT_TABLE = "reports"
MACRO_TABLE = "fusion_macro_snapshot"
EVENT_TABLE = "fusion_monitor_event"

SCOPES: Sequence[str] = ("all", "strategy", "analyst", "market_phase")

#: 反哺建议的最小分组样本与胜率差距阈值（百分点）。
MIN_GROUP = 3
GAP_PCT = 5.0

#: 区间内没有已平仓成交时的说明；总览与反哺建议共用这一句，两处口径保持一致。
EMPTY_TRADES_NOTE = "区间内没有已平仓成交，暂无可给的建议。"

#: 复盘默认区间长度（自然日）。
DEFAULT_RANGE_DAYS = 30

#: 快照可写列（顺序固定）。
COLUMNS: Sequence[str] = (
    "user_id",
    "period_start",
    "period_end",
    "scope",
    "scope_key",
    "trade_count",
    "win_count",
    "win_rate",
    "avg_return_pct",
    "profit_loss_ratio",
    "max_win",
    "max_loss",
    "avg_holding_days",
    "metrics_json",
    "summary",
    "generated_at",
)

#: 归因可写列（顺序固定）。
ATTRIBUTION_COLUMNS: Sequence[str] = (
    "snapshot_id",
    "trade_id",
    "report_id",
    "pool_id",
    "expected",
    "actual",
    "verdict",
    "reason",
    "analyst_json",
    "manual_edited",
    "created_at",
)

DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_review_snapshot (
        id                INTEGER NOT NULL AUTO_INCREMENT,
        user_id           VARCHAR(153) NOT NULL,
        period_start      VARCHAR(153) NOT NULL,
        period_end        VARCHAR(153) NOT NULL,
        scope             VARCHAR(153) DEFAULT 'all',
        scope_key         VARCHAR(153),
        trade_count       INTEGER DEFAULT 0,
        win_count         INTEGER DEFAULT 0,
        win_rate          REAL,
        avg_return_pct    REAL,
        profit_loss_ratio REAL,
        max_win           REAL,
        max_loss          REAL,
        avg_holding_days  REAL,
        metrics_json      TEXT,
        summary           TEXT,
        generated_at      TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6),
        UNIQUE(user_id, period_start, period_end, scope, scope_key),
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE INDEX idx_review_period
        ON fusion_review_snapshot(user_id, period_end)
    """,
    """
    CREATE TABLE IF NOT EXISTS fusion_attribution (
        id            INTEGER NOT NULL AUTO_INCREMENT,
        snapshot_id   INTEGER NOT NULL,
        trade_id      INTEGER NOT NULL,
        report_id     TEXT,
        pool_id       INTEGER,
        expected      TEXT,
        actual        TEXT,
        verdict       TEXT    NOT NULL,
        reason        TEXT,
        analyst_json  TEXT,
        manual_edited INTEGER DEFAULT 0,
        created_at    TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6),
        UNIQUE(snapshot_id, trade_id),
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE INDEX idx_attribution_trade
        ON fusion_attribution(trade_id)
    """,
)


def set_engine(engine: Any) -> None:
    """注入引擎（测试或独立进程使用）；传 None 回到底座引擎。"""
    db.set_engine(engine)


def ensure_schema(engine: Any = None) -> Any:
    return db.ensure_schema(DDL, engine=engine)


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_fetch(sql: str, params: Mapping[str, Any], engine: Any) -> List[Dict[str, Any]]:
    """读一张可能尚不存在的表：缺表按空集处理，让复盘在空库上也能出空结果。"""
    try:
        return db.fetch_all(sql, params, engine=engine)
    except Exception as exc:  # 表未建、列缺失都退化为空集，不阻断复盘
        marker = sql.split("\n")[0][:80]
        if marker not in _warned_reads:
            _warned_reads.add(marker)
            logger.warning("复盘读库跳过（%s）：%s", type(exc).__name__, marker)
        return []


def _in_clause(prefix: str, values: Sequence[Any]) -> Tuple[str, Dict[str, Any]]:
    placeholders = ", ".join(f":{prefix}{index}" for index in range(len(values)))
    return placeholders, {f"{prefix}{index}": value for index, value in enumerate(values)}


def default_range() -> Tuple[str, str]:
    """默认区间：以北京时间为准的最近 30 个自然日。"""
    today = trade_audit.market_day()
    end = datetime.strptime(today, "%Y-%m-%d")
    start = end - timedelta(days=DEFAULT_RANGE_DAYS - 1)
    return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")


def check_range(start: Any, end: Any) -> Tuple[str, str]:
    """校验区间；任一为空用默认区间补齐，格式或顺序不对直接抛 ``ValueError``。"""
    if not start and not end:
        return default_range()
    fallback_start, fallback_end = default_range()
    begin = str(start or fallback_start).strip()[:10]
    finish = str(end or fallback_end).strip()[:10]
    for label in (begin, finish):
        try:
            datetime.strptime(label, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(f"日期格式应为 YYYY-MM-DD：{label}") from exc
    if begin > finish:
        raise ValueError(f"区间起点晚于终点：{begin} > {finish}")
    return begin, finish


def _day_of(raw: Any) -> str:
    """把 UTC 时间戳换成北京自然日；已是日期串的原样返回。"""
    text_value = str(raw or "")
    if len(text_value) == 10 and text_value[4] == "-":
        return text_value
    try:
        moment = datetime.fromisoformat(text_value.replace("Z", "+00:00"))
    except ValueError:
        return text_value[:10]
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return trade_audit.market_day(moment)


def load_trades(user_id: str, engine: Any = None) -> List[Dict[str, Any]]:
    """取该用户全部已成交委托（买卖都要，配对需要两侧）。"""
    rows = _safe_fetch(
        f"SELECT id, user_id, symbol, side, qty, price, amount, is_sim, source, watch_id, "
        f"event_id, report_id, pool_id, profit_loss, created_at FROM {TRADE_TABLE} "
        f"WHERE user_id = :user_id AND status = 'filled' ORDER BY created_at ASC, id ASC",
        {"user_id": str(user_id)},
        engine,
    )
    for row in rows:
        row["trade_day"] = _day_of(row.get("created_at"))
    return rows


def _enrich(raw_rows: Sequence[Mapping[str, Any]], engine: Any) -> Dict[int, Dict[str, Any]]:
    """按 report_id / pool_id / event_id 补上当时的分析结论、候选池来源与触发事件。"""
    report_ids = sorted({str(row["report_id"]) for row in raw_rows if row.get("report_id")})
    pool_ids = sorted({_as_int(row["pool_id"]) for row in raw_rows if row.get("pool_id")})
    event_ids = sorted({_as_int(row["event_id"]) for row in raw_rows if row.get("event_id")})
    days = sorted({str(row.get("trade_day")) for row in raw_rows if row.get("trade_day")})

    reports: Dict[str, Dict[str, Any]] = {}
    if report_ids:
        placeholders, params = _in_clause("r", report_ids)
        for row in _safe_fetch(
            f"SELECT id, symbol, trade_date, decision, direction, confidence, target_price, "
            f"stop_loss_price, analyst_traces FROM {REPORT_TABLE} WHERE id IN ({placeholders})",
            params,
            engine,
        ):
            reports[str(row.get("id"))] = dict(row)

    pools: Dict[int, Dict[str, Any]] = {}
    if pool_ids:
        placeholders, params = _in_clause("p", pool_ids)
        for row in _safe_fetch(
            f"SELECT id, strategy_id, symbol, report_id, created_at FROM {POOL_TABLE} "
            f"WHERE id IN ({placeholders})",
            params,
            engine,
        ):
            pools[_as_int(row.get("id"))] = dict(row)
    names = _strategy_names(engine)
    for row in pools.values():
        row["strategy_name"] = names.get(str(row.get("strategy_id")), "")

    phases: Dict[str, str] = {}
    if days:
        placeholders, params = _in_clause("d", days)
        for row in _safe_fetch(
            f"SELECT snapshot_date, clock_quadrant FROM {MACRO_TABLE} "
            f"WHERE snapshot_date IN ({placeholders})",
            params,
            engine,
        ):
            phase = str(row.get("clock_quadrant") or "").strip()
            if phase:
                phases[str(row.get("snapshot_date"))] = phase

    events: Dict[int, Dict[str, Any]] = {}
    if event_ids:
        placeholders, params = _in_clause("e", event_ids)
        for row in _safe_fetch(
            f"SELECT id, trigger_type, price, ai_note FROM {EVENT_TABLE} "
            f"WHERE id IN ({placeholders})",
            params,
            engine,
        ):
            events[_as_int(row.get("id"))] = dict(row)

    enriched: Dict[int, Dict[str, Any]] = {}
    for row in raw_rows:
        trade_id = _as_int(row.get("id"))
        enriched[trade_id] = {
            "report": reports.get(str(row.get("report_id"))) if row.get("report_id") else None,
            "pool": pools.get(_as_int(row.get("pool_id"))) if row.get("pool_id") else None,
            "event": events.get(_as_int(row.get("event_id"))) if row.get("event_id") else None,
            "market_phase": phases.get(str(row.get("trade_day"))),
        }
    return enriched


def _strategy_names(engine: Any) -> Dict[str, str]:
    """策略代号 → 中文名；读不到配置时退回代号，不编造名字。"""
    try:
        from fusion.picker.base import load_strategy_specs

        return {key: spec.name for key, spec in load_strategy_specs().items()}
    except Exception as exc:  # 配置缺失只影响展示名
        logger.warning("策略名读取跳过：%s", type(exc).__name__)
        return {}


def closed_trades(user_id: str, start: str, end: str, engine: Any = None) -> List[Dict[str, Any]]:
    """区间内的已平仓交易：先按先进先出配对，再补当时的论据与市场阶段。"""
    raw = load_trades(user_id, engine)
    extra = _enrich(raw, engine)
    lots: Dict[str, List[Dict[str, Any]]] = {}
    closed: List[Dict[str, Any]] = []
    for row in raw:
        symbol = str(row.get("symbol") or "")
        qty = _as_int(row.get("qty"))
        price = metrics.as_float(row.get("price"))
        side = str(row.get("side") or "").lower()
        if side == "buy" and qty > 0 and price is not None:
            lots.setdefault(symbol, []).append(
                {"qty": qty, "price": price, "day": str(row.get("trade_day")), "trade_id": _as_int(row.get("id"))}
            )
            continue
        if side != "sell" or qty <= 0 or price is None:
            continue
        close_day = str(row.get("trade_day"))
        if close_day < start or close_day > end:
            continue
        matched_qty = 0
        cost_amount = 0.0
        open_day = ""
        queue = lots.get(symbol, [])
        while qty - matched_qty > 0 and queue:
            lot = queue[0]
            take = min(qty - matched_qty, lot["qty"])
            cost_amount += take * lot["price"]
            matched_qty += take
            open_day = open_day or str(lot["day"])
            lot["qty"] -= take
            if lot["qty"] <= 0:
                queue.pop(0)
        record: Dict[str, Any] = {
            "trade_id": _as_int(row.get("id")),
            "symbol": symbol,
            "side": side,
            "qty": qty,
            "price": price,
            "amount": metrics.as_float(row.get("amount")),
            "is_sim": bool(row.get("is_sim")),
            "source": str(row.get("source") or "manual"),
            "watch_id": row.get("watch_id"),
            "event_id": row.get("event_id"),
            "report_id": row.get("report_id"),
            "pool_id": row.get("pool_id"),
            "open_date": open_day or None,
            "close_date": close_day,
            "cost_price": round(cost_amount / matched_qty, 4) if matched_qty else None,
            "holding_days": _days_between(open_day, close_day),
            "profit_loss": None,
            "return_pct": None,
            "matched": matched_qty > 0,
        }
        if matched_qty and cost_amount > 0:
            avg_cost = cost_amount / matched_qty
            record["profit_loss"] = round((price - avg_cost) * matched_qty, 2)
            record["return_pct"] = round((price - avg_cost) / avg_cost * 100, 4)
        elif metrics.as_float(row.get("profit_loss")) is not None:
            record["profit_loss"] = metrics.as_float(row.get("profit_loss"))
        record.update(extra.get(record["trade_id"], {}))
        closed.append(record)
    closed.sort(key=lambda item: (str(item.get("close_date")), item["trade_id"]), reverse=True)
    return closed


def _days_between(open_day: Any, close_day: Any) -> Optional[int]:
    try:
        begin = datetime.strptime(str(open_day)[:10], "%Y-%m-%d")
        finish = datetime.strptime(str(close_day)[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        return None
    return max(0, (finish - begin).days)


def evaluate(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """区间评估：五项指标、持仓分布、三维分组与模拟盘 / 实盘拆分。"""
    items = list(rows)
    overall = metrics.summarize(items)
    groups = attribution.group_all(items)
    priced = metrics.priced_rows(items)
    sim = sum(1 for row in priced if row.get("is_sim"))
    return {
        "metrics": overall["metrics"],
        "holding_distribution": overall["holding_distribution"],
        "sample_sufficient": overall["sample_sufficient"],
        "min_sample": overall["min_sample"],
        "unmatched_count": overall["unmatched_count"],
        "definitions": overall["definitions"],
        "groups": groups,
        "accounts": {"sim": sim, "live": len(priced) - sim},
    }


def summary_text(payload: Mapping[str, Any]) -> str:
    """区间结论：样本不足只报笔数，样本够则按分组读数陈述强弱两档。"""
    stats = payload.get("metrics", {})
    count = _as_int(stats.get("trade_count"))
    if not payload.get("sample_sufficient"):
        return f"已平仓 {count} 笔，少于 {payload.get('min_sample')} 笔，本次只出指标、不出结论。"
    parts = [f"已平仓 {count} 笔"]
    if stats.get("win_rate") is not None:
        parts.append(f"胜率 {stats['win_rate']}%")
    if stats.get("avg_return_pct") is not None:
        parts.append(f"平均收益率 {stats['avg_return_pct']:+.2f}%")
    if stats.get("profit_loss_ratio") is not None:
        parts.append(f"盈亏比 {stats['profit_loss_ratio']} 倍")
    line = "，".join(parts) + "。"
    for dimension, entries in (payload.get("groups") or {}).items():
        rated = [entry for entry in entries if entry.get("win_rate") is not None and entry.get("trade_count")]
        if len(rated) < 2:
            continue
        best = max(rated, key=lambda entry: entry["win_rate"])
        worst = min(rated, key=lambda entry: entry["win_rate"])
        short = attribution.DIMENSIONS[dimension]["short"]
        line += (
            f"{short}维度最强的一档是 {best['label']}（{best['win_rate']}%，{best['trade_count']} 笔），"
            f"最弱的一档是 {worst['label']}（{worst['win_rate']}%，{worst['trade_count']} 笔）。"
        )
    return line


def _snapshot_row(
    user_id: str,
    start: str,
    end: str,
    scope: str,
    scope_key: Optional[str],
    stats: Mapping[str, Any],
    metrics_json: Mapping[str, Any],
    summary: Optional[str],
    generated_at: str,
) -> Dict[str, Any]:
    return {
        "user_id": str(user_id),
        "period_start": start,
        "period_end": end,
        "scope": scope,
        "scope_key": scope_key,
        "trade_count": _as_int(stats.get("trade_count")),
        "win_count": _as_int(stats.get("win_count")),
        "win_rate": stats.get("win_rate"),
        "avg_return_pct": stats.get("avg_return_pct"),
        "profit_loss_ratio": stats.get("profit_loss_ratio"),
        "max_win": stats.get("max_win"),
        "max_loss": stats.get("max_loss"),
        "avg_holding_days": stats.get("avg_holding_days"),
        "metrics_json": db.dump_json(dict(metrics_json)),
        "summary": summary,
        "generated_at": generated_at,
    }


def persist(
    user_id: str,
    start: str,
    end: str,
    snapshots: Sequence[Mapping[str, Any]],
    attributions: Sequence[Mapping[str, Any]],
    engine: Any = None,
) -> Dict[str, Any]:
    """同一区间先清旧行再写新行；逐笔归因挂到 ``scope='all'`` 的那条快照上。"""
    target = ensure_schema(engine)
    key = {"user_id": str(user_id), "period_start": start, "period_end": end}
    with target.begin() as conn:
        old = conn.execute(
            text(f"SELECT id FROM {TABLE} WHERE user_id = :user_id AND period_start = :period_start "
                 f"AND period_end = :period_end"),
            key,
        ).fetchall()
        old_ids = [_as_int(item[0]) for item in old]
        if old_ids:
            placeholders, extra = _in_clause("s", old_ids)
            conn.execute(
                text(f"DELETE FROM {ATTRIBUTION_TABLE} WHERE snapshot_id IN ({placeholders})"),
                extra,
            )
            conn.execute(
                text(f"DELETE FROM {TABLE} WHERE user_id = :user_id AND period_start = :period_start "
                     f"AND period_end = :period_end"),
                key,
            )
        names = ", ".join(f":{name}" for name in COLUMNS)
        insert_snapshot = text(f"INSERT INTO {TABLE} ({db.quote_columns(COLUMNS)}) VALUES ({names})")
        anchor = None
        for row in snapshots:
            result = conn.execute(insert_snapshot, {name: row.get(name) for name in COLUMNS})
            if str(row.get("scope")) == "all":
                anchor = _as_int(getattr(result, "lastrowid", None))
        attr_names = ", ".join(f":{name}" for name in ATTRIBUTION_COLUMNS)
        insert_attr = text(
            f"INSERT INTO {ATTRIBUTION_TABLE} ({db.quote_columns(ATTRIBUTION_COLUMNS)}) "
            f"VALUES ({attr_names})"
        )
        written = 0
        stamp = db.now_iso()
        if anchor is not None:
            for row in attributions:
                payload = {name: row.get(name) for name in ATTRIBUTION_COLUMNS}
                payload["snapshot_id"] = anchor
                analysts = payload.get("analyst_json")
                payload["analyst_json"] = analysts if isinstance(analysts, str) else db.dump_json(analysts or [])
                payload["manual_edited"] = _as_int(payload.get("manual_edited"))
                payload["created_at"] = payload.get("created_at") or stamp
                conn.execute(insert_attr, payload)
                written += 1
    return {"snapshot_id": anchor, "attribution_count": written}


def run(
    user_id: str,
    start: Any = None,
    end: Any = None,
    scope: str = "all",
    engine: Any = None,
) -> Dict[str, Any]:
    """跑一次复盘：算完写快照与逐笔归因，返回主快照编号。"""
    if scope not in SCOPES:
        raise ValueError(f"未知复盘范围：{scope}")
    period_start, period_end = check_range(start, end)
    rows = closed_trades(user_id, period_start, period_end, engine)
    payload = evaluate(rows)
    stamp = db.now_iso()
    summary = summary_text(payload)
    snapshots: List[Dict[str, Any]] = [
        _snapshot_row(
            user_id,
            period_start,
            period_end,
            "all",
            None,
            payload["metrics"],
            {
                "holding_distribution": payload["holding_distribution"],
                "metrics": payload["metrics"],
                "groups": payload["groups"],
                "accounts": payload["accounts"],
                "sample_sufficient": payload["sample_sufficient"],
                "min_sample": payload["min_sample"],
                "unmatched_count": payload["unmatched_count"],
            },
            summary,
            stamp,
        )
    ]
    for dimension, entries in payload["groups"].items():
        if scope != "all" and scope != dimension:
            continue
        for entry in entries:
            snapshots.append(
                _snapshot_row(
                    user_id,
                    period_start,
                    period_end,
                    dimension,
                    str(entry["key"]),
                    entry,
                    {"label": entry["label"], "note": attribution.DIMENSIONS[dimension]["note"]},
                    None,
                    stamp,
                )
            )
    written = persist(
        user_id,
        period_start,
        period_end,
        snapshots,
        attribution.build_attributions(rows),
        engine,
    )
    return {
        "status": "success",
        "snapshot_id": written["snapshot_id"],
        "period_start": period_start,
        "period_end": period_end,
        "scope": scope,
        "trade_count": payload["metrics"]["trade_count"],
        "attribution_count": written["attribution_count"],
        "summary": summary,
        "generated_at": stamp,
    }


def latest_snapshot(
    user_id: str,
    start: Optional[str] = None,
    end: Optional[str] = None,
    snapshot_id: Optional[int] = None,
    engine: Any = None,
) -> Optional[Dict[str, Any]]:
    """取一条快照：给了编号按编号，否则按区间取最新的一条 ``scope='all'``。"""
    ensure_schema(engine)
    params: Dict[str, Any] = {"user_id": str(user_id)}
    sql = f"SELECT * FROM {TABLE} WHERE user_id = :user_id"
    if snapshot_id is not None:
        sql += " AND id = :snapshot_id"
        params["snapshot_id"] = _as_int(snapshot_id)
    else:
        sql += " AND scope = 'all'"
        if start:
            sql += " AND period_start = :period_start"
            params["period_start"] = start
        if end:
            sql += " AND period_end = :period_end"
            params["period_end"] = end
    rows = _safe_fetch(sql + " ORDER BY id DESC LIMIT 1", params, engine)
    return rows[0] if rows else None


def _public_snapshot(row: Mapping[str, Any]) -> Dict[str, Any]:
    stored = db.load_json(row.get("metrics_json"))
    extremes = stored.get("metrics") or {}
    return {
        "snapshot_id": _as_int(row.get("id")),
        "period_start": row.get("period_start"),
        "period_end": row.get("period_end"),
        "scope": row.get("scope"),
        "scope_key": row.get("scope_key"),
        "trade_count": _as_int(row.get("trade_count")),
        "win_count": _as_int(row.get("win_count")),
        "metrics": {
            "trade_count": _as_int(row.get("trade_count")),
            "win_count": _as_int(row.get("win_count")),
            "win_rate": row.get("win_rate"),
            "avg_return_pct": row.get("avg_return_pct"),
            "profit_loss_ratio": row.get("profit_loss_ratio"),
            "max_win": row.get("max_win"),
            "max_loss": row.get("max_loss"),
            "avg_holding_days": row.get("avg_holding_days"),
            "max_win_pct": extremes.get("max_win_pct"),
            "max_loss_pct": extremes.get("max_loss_pct"),
            "avg_win": extremes.get("avg_win"),
            "avg_loss": extremes.get("avg_loss"),
            "loss_count": extremes.get("loss_count"),
            "flat_count": extremes.get("flat_count"),
            "total_profit_loss": extremes.get("total_profit_loss"),
        },
        "holding_distribution": stored.get("holding_distribution", []),
        "groups": stored.get("groups", {}),
        "accounts": stored.get("accounts", {}),
        "sample_sufficient": bool(stored.get("sample_sufficient")),
        "min_sample": stored.get("min_sample", metrics.MIN_SAMPLE),
        "unmatched_count": stored.get("unmatched_count", 0),
        "definitions": metrics.METRICS,
        "summary": row.get("summary"),
        "generated_at": row.get("generated_at"),
        "persisted": True,
    }


def summary(user_id: str, start: Any = None, end: Any = None, engine: Any = None) -> Dict[str, Any]:
    """区间总览：有快照读快照，没有就按当前成交现算一份（不落库、不改任何记录）。

    区间内一笔已平仓成交都没有时状态标 ``empty`` 并附一句说明：笔数类读数为 0，
    胜率、收益率一类留空，不拿 0 顶替算不出来的指标。

    两条路径按同一口径判空：快照分支读快照里存下的 ``trade_count``，现算分支看成交是否为空。
    空区间同样会落一条快照，故快照分支不判空就仍会读成成功；快照确实存在过时照常回
    ``snapshot_id``，只是标 ``empty``。
    """
    period_start, period_end = check_range(start, end)
    stored = latest_snapshot(user_id, period_start, period_end, engine=engine)
    if stored:
        snapshot_view = _public_snapshot(stored)
        if not snapshot_view.get("trade_count"):
            return {
                "status": "empty",
                "note": EMPTY_TRADES_NOTE,
                **snapshot_view,
            }
        return {"status": "success", **snapshot_view}
    rows = closed_trades(user_id, period_start, period_end, engine)
    payload = evaluate(rows)
    result: Dict[str, Any] = {
        "status": "success",
        "snapshot_id": None,
        "period_start": period_start,
        "period_end": period_end,
        "scope": "all",
        "scope_key": None,
        "trade_count": payload["metrics"]["trade_count"],
        "win_count": payload["metrics"]["win_count"],
        "metrics": payload["metrics"],
        "holding_distribution": payload["holding_distribution"],
        "groups": payload["groups"],
        "accounts": payload["accounts"],
        "sample_sufficient": payload["sample_sufficient"],
        "min_sample": payload["min_sample"],
        "unmatched_count": payload["unmatched_count"],
        "definitions": metrics.METRICS,
        "summary": summary_text(payload),
        "generated_at": None,
        "persisted": False,
    }
    if not rows:
        result["status"] = "empty"
        result["note"] = EMPTY_TRADES_NOTE
    return result


def attributions(
    user_id: str,
    snapshot_id: Optional[int] = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """逐笔归因明细，按当时的论据与实际走势并列返回；没有快照就给空列表。"""
    ensure_schema(engine)
    anchor = latest_snapshot(user_id, snapshot_id=snapshot_id, engine=engine)
    if not anchor:
        return {
            "status": "empty",
            "snapshot_id": None,
            "count": 0,
            "items": [],
            "message": "该区间还没有复盘快照，先跑一次复盘。",
        }
    rows = _safe_fetch(
        f"SELECT * FROM {ATTRIBUTION_TABLE} WHERE snapshot_id = :snapshot_id ORDER BY id ASC",
        {"snapshot_id": _as_int(anchor.get("id"))},
        engine,
    )
    trade_ids = sorted({_as_int(row.get("trade_id")) for row in rows})
    trades: Dict[int, Dict[str, Any]] = {}
    if trade_ids:
        placeholders, params = _in_clause("t", trade_ids)
        for row in _safe_fetch(
            f"SELECT id, symbol, side, qty, price, is_sim, created_at FROM {TRADE_TABLE} "
            f"WHERE id IN ({placeholders})",
            params,
            engine,
        ):
            trades[_as_int(row.get("id"))] = dict(row)
    items: List[Dict[str, Any]] = []
    for row in rows:
        trade = trades.get(_as_int(row.get("trade_id")), {})
        analysts = row.get("analyst_json")
        if isinstance(analysts, str):
            try:
                import json

                analysts = json.loads(analysts)
            except ValueError:
                analysts = []
        items.append(
            {
                "trade_id": _as_int(row.get("trade_id")),
                "symbol": trade.get("symbol"),
                "side": trade.get("side"),
                "qty": _as_int(trade.get("qty")),
                "price": metrics.as_float(trade.get("price")),
                "is_sim": bool(trade.get("is_sim")),
                "created_at": trade.get("created_at"),
                "report_id": row.get("report_id"),
                "pool_id": row.get("pool_id"),
                "expected": row.get("expected"),
                "actual": row.get("actual"),
                "verdict": row.get("verdict"),
                "verdict_label": attribution.VERDICTS.get(str(row.get("verdict")), "无法归因"),
                "reason": row.get("reason"),
                "analysts": analysts or [],
                "manual_edited": bool(row.get("manual_edited")),
            }
        )
    return {
        "status": "success",
        "snapshot_id": _as_int(anchor.get("id")),
        "period_start": anchor.get("period_start"),
        "period_end": anchor.get("period_end"),
        "count": len(items),
        "items": items,
    }


def trade_trail(
    user_id: str,
    start: Any = None,
    end: Any = None,
    limit: int = 100,
    include_open: bool = True,
    engine: Any = None,
) -> Dict[str, Any]:
    """逐笔回溯：区间内的成交带上报告与本池来处，卖出再加命中结论。"""
    period_start, period_end = check_range(start, end)
    closed = closed_trades(user_id, period_start, period_end, engine)
    by_trade = {item["trade_id"]: item for item in closed}
    raw = load_trades(user_id, engine)
    extra = _enrich(raw, engine)
    items: List[Dict[str, Any]] = []
    for row in raw:
        day = str(row.get("trade_day"))
        if day < period_start or day > period_end:
            continue
        side = str(row.get("side") or "").lower()
        if side != "sell" and not include_open:
            continue
        trade_id = _as_int(row.get("id"))
        detail = extra.get(trade_id, {})
        closed_row = by_trade.get(trade_id)
        record = {
            "trade_id": trade_id,
            "symbol": row.get("symbol"),
            "side": side,
            "qty": _as_int(row.get("qty")),
            "price": metrics.as_float(row.get("price")),
            "amount": metrics.as_float(row.get("amount")),
            "is_sim": bool(row.get("is_sim")),
            "source": str(row.get("source") or "manual"),
            "created_at": row.get("created_at"),
            "trade_date": day,
            "report_id": row.get("report_id"),
            "pool_id": row.get("pool_id"),
            "watch_id": row.get("watch_id"),
            "event_id": row.get("event_id"),
            "expected": attribution.expected_text({**row, **detail}),
            "closed": closed_row is not None,
            "return_pct": closed_row.get("return_pct") if closed_row else None,
            "profit_loss": closed_row.get("profit_loss") if closed_row else None,
            "holding_days": closed_row.get("holding_days") if closed_row else None,
            "verdict": None,
            "verdict_label": "未平仓",
        }
        if closed_row is not None:
            verdict = attribution.verdict_of(closed_row)
            record["verdict"] = verdict["verdict"]
            record["verdict_label"] = attribution.VERDICTS.get(verdict["verdict"], "无法归因")
            record["actual"] = verdict["actual"]
            record["reason"] = verdict["reason"]
        pool = detail.get("pool") or {}
        record["pool_label"] = (
            f"候选池 #{_as_int(pool.get('id'))} · {str(pool.get('created_at') or '')[:10]}"
            if pool
            else None
        )
        items.append(record)
    items.sort(key=lambda item: (str(item.get("trade_date")), item["trade_id"]), reverse=True)
    clipped = items[: max(1, int(limit))]
    return {
        "status": "success",
        "period_start": period_start,
        "period_end": period_end,
        "count": len(clipped),
        "total": len(items),
        "items": clipped,
    }


def feedback(user_id: str, start: Any = None, end: Any = None, engine: Any = None) -> Dict[str, Any]:
    """反哺建议：只出建议文本，不写配置、不改策略与提示词。"""
    period_start, period_end = check_range(start, end)
    rows = closed_trades(user_id, period_start, period_end, engine)
    payload = evaluate(rows)
    stats = payload["metrics"]
    base_rate = stats.get("win_rate")
    suggestions: List[Dict[str, Any]] = []
    if not stats.get("trade_count") or base_rate is None:
        return {
            "status": "empty",
            "period_start": period_start,
            "period_end": period_end,
            "count": 0,
            "suggestions": [],
            "note": EMPTY_TRADES_NOTE,
            "applied": False,
        }
    for dimension, entries in payload["groups"].items():
        for entry in entries:
            item = _feedback_item(dimension, entry, float(base_rate))
            if item:
                suggestions.append(item)
    return {
        "status": "success",
        "period_start": period_start,
        "period_end": period_end,
        "count": len(suggestions),
        "baseline_win_rate": base_rate,
        "sample_sufficient": payload["sample_sufficient"],
        "suggestions": suggestions,
        "note": "建议只作参考，不会自动改任何参数；改参数需人工确认并留痕后才会生效。",
        "applied": False,
    }


#: 三类动作的展示名：只出建议，不落配置。
ACTION_LABELS: Dict[str, str] = {
    "raise": "建议提高权重",
    "lower": "建议降低权重",
    "filter": "建议加过滤条件",
}


def _feedback_item(
    dimension: str,
    entry: Mapping[str, Any],
    base_rate: float,
) -> Optional[Dict[str, Any]]:
    """把一档分组读数翻成一条建议；样本太小或读数不构成差距就不出建议。"""
    count = _as_int(entry.get("trade_count"))
    if count < MIN_GROUP:
        return None
    win_rate = metrics.as_float(entry.get("win_rate"))
    hit_rate = metrics.as_float(entry.get("stance_hit_rate"))
    avg_return = metrics.as_float(entry.get("avg_return_pct"))
    gap = (win_rate - base_rate) if win_rate is not None else None
    action = ""
    if gap is not None and gap >= GAP_PCT:
        action = "raise"
    elif gap is not None and gap <= -GAP_PCT:
        action = "lower"
    elif gap is not None and gap > -GAP_PCT and avg_return is not None and avg_return < 0:
        action = "filter"
    if not action:
        return None
    label = str(entry.get("label") or entry.get("key"))
    if win_rate is None:
        return None
    compare = "高于" if win_rate >= base_rate else "低于"
    headline = f"{label} 区间胜率 {win_rate}%，{compare}整体 {base_rate}%，{ACTION_LABELS[action]}"
    detail = f"该档 {count} 笔已平仓、{_as_int(entry.get('win_count'))} 笔盈利"
    if avg_return is not None:
        detail += f"，平均收益率 {avg_return:+.2f}%"
    if hit_rate is not None:
        detail += f"，观点命中率 {hit_rate}%"
    detail += "；改参需人工确认后才生效。"
    return {
        "dimension": dimension,
        "dimension_label": attribution.DIMENSIONS[dimension]["label"],
        "key": entry.get("key"),
        "label": label,
        "action": action,
        "action_label": ACTION_LABELS[action],
        "headline": headline,
        "detail": detail,
        "trade_count": count,
        "win_rate": win_rate,
        "avg_return_pct": avg_return,
        "stance_hit_rate": hit_rate,
    }
