"""持仓定时分析任务：``fusion_portfolio_job`` 与 ``fusion_position`` 两张表的读写。

定时分析按**用户级**配置，不按标的：``schedule_cron`` 到点后取该用户当前的底座导入持仓
（``imported_portfolio_positions``，只读）逐只提交底座单标的分析，结果仍由底座落 ``reports``，
本表只记调度态（``last_run_at`` / ``last_status`` / ``last_message``）——不新增 ``symbol`` 列，
避免与底座持仓表双写。

``fusion_position`` 是自动执行成交后的持仓账（加权成本、可卖数量、持有天数、止损止盈价），
与底座导入持仓按 ``(user_id, symbol)`` 软关联、不合并；本文件只提供读写，
下单与成交回写在实盘通道那一层。

调度入口同样只登记任务类型 ``fusion_portfolio_daily``，不自建循环。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

TABLE = "fusion_portfolio_job"
POSITION_TABLE = "fusion_position"

#: ``fusion_position.status`` 表示「持有中」的取值。建仓 / 加仓写 ``holding``（见
#: :func:`upsert_position`），平仓写 ``closed``（见 :func:`close_position`），建表默认值也是它。
HOLDING_STATUS = "holding"

#: 任务类型名（底座调度任务类型注册表里的键）。
TASK_TYPE = "fusion_portfolio_daily"

#: 默认分析时点：每个交易日 15:30 收盘后跑一遍。
DEFAULT_CRON = "30 15 * * 1-5"

#: 任务列。
COLUMNS: Sequence[str] = (
    "user_id",
    "schedule_cron",
    "last_run_at",
    "last_status",
    "last_message",
    "enabled",
    "created_at",
    "updated_at",
)

#: 持仓列。
POSITION_COLUMNS: Sequence[str] = (
    "user_id",
    "symbol",
    "name",
    "quantity",
    "can_sell",
    "cost_price",
    "current_price",
    "profit_loss",
    "profit_loss_pct",
    "holding_days",
    "buy_date",
    "stop_loss_price",
    "take_profit_price",
    "watch_id",
    "last_check_time",
    "status",
    "created_at",
    "updated_at",
    "closed_at",
)

DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_portfolio_job (
        id            INTEGER NOT NULL AUTO_INCREMENT,
        user_id       VARCHAR(191) NOT NULL,
        schedule_cron VARCHAR(191) NOT NULL,
        last_run_at   TEXT,
        last_status   TEXT,
        last_message  TEXT,
        enabled       INTEGER DEFAULT 0,
        created_at    TEXT NOT NULL,
        updated_at    TEXT NOT NULL,
        UNIQUE(user_id, schedule_cron),
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fusion_position (
        id                INTEGER NOT NULL AUTO_INCREMENT,
        user_id           VARCHAR(191) NOT NULL,
        symbol            VARCHAR(191) NOT NULL,
        name              TEXT,
        quantity          INTEGER NOT NULL DEFAULT 0,
        can_sell          INTEGER NOT NULL DEFAULT 0,
        cost_price        REAL,
        current_price     REAL,
        profit_loss       REAL,
        profit_loss_pct   REAL,
        holding_days      INTEGER DEFAULT 0,
        buy_date          TEXT,
        stop_loss_price   REAL,
        take_profit_price REAL,
        watch_id          INTEGER,
        last_check_time   TEXT,
        status            VARCHAR(191) DEFAULT 'holding',
        created_at        TEXT NOT NULL,
        updated_at        TEXT NOT NULL,
        closed_at         TEXT,
        UNIQUE(user_id, symbol),
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE INDEX idx_fusion_position_status
        ON fusion_position(user_id, status)
    """,
)

CRON_FIELDS: Tuple[Tuple[str, int, int], ...] = (
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day", 1, 31),
    ("month", 1, 12),
    ("weekday", 0, 6),
)

#: 中国标准时间偏移（A 股无夏令时）。
CST_OFFSET = timedelta(hours=8)


def _db_module() -> Any:
    from fusion import db as fusion_db

    return fusion_db


def ensure_schema(engine: Any = None) -> Any:
    return _db_module().ensure_schema(DDL, engine)


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _field_matches(spec: str, value: int, low: int, high: int) -> bool:
    for chunk in spec.split(","):
        part = chunk.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, step_raw = part.split("/", 1)
            step = _as_int(step_raw, 1)
            if step <= 0:
                continue
        if part in ("*", ""):
            start, end = low, high
        elif "-" in part:
            left, right = part.split("-", 1)
            start, end = _as_int(left, low), _as_int(right, high)
        else:
            start = end = _as_int(part, low - 1)
        if start < low or end > high or start > end:
            continue
        if start <= value <= end and (value - start) % step == 0:
            return True
    return False


def validate_cron(expr: Any) -> str:
    """校验 5 段 cron（分 时 日 月 周）；段数与取值范围不对直接抛 ``ValueError``。"""
    text = " ".join(str(expr or "").split())
    if not text:
        raise ValueError("分析周期不能为空")
    fields = text.split(" ")
    if len(fields) != 5:
        raise ValueError("分析周期需为 5 段 cron（分 时 日 月 周）")
    for (name, low, high), spec in zip(CRON_FIELDS, fields):
        if not any(_field_matches(spec, probe, low, high) for probe in range(low, min(high, low + 60) + 1)):
            raise ValueError(f"分析周期的 {name} 段超出取值范围 {low}-{high}")
    return text


def market_time(moment: Optional[datetime] = None) -> datetime:
    """统一到北京时间（A 股无夏令时，固定 +8 小时）。"""
    current = moment or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc) + CST_OFFSET


def cron_matches(expr: Any, moment: Optional[datetime] = None) -> bool:
    """给定时刻是否命中该 cron（按北京时间判断）。"""
    try:
        fields = validate_cron(expr).split(" ")
    except ValueError:
        return False
    local = market_time(moment)
    weekday = (local.weekday() + 1) % 7
    probes = (local.minute, local.hour, local.day, local.month, weekday)
    return all(
        _field_matches(spec, value, low, high)
        for spec, value, (_name, low, high) in zip(fields, probes, CRON_FIELDS)
    )


def _job_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    job = dict(row)
    job["enabled"] = bool(job.get("enabled"))
    return job


def list_jobs(user_id: str, engine: Any = None) -> List[Dict[str, Any]]:
    ensure_schema(engine)
    rows = _db_module().fetch_all(
        f"SELECT * FROM {TABLE} WHERE user_id = :user_id ORDER BY id",
        {"user_id": str(user_id)},
        engine=engine,
    )
    return [_job_row(row) for row in rows]


def get_job(user_id: str, job_id: Any, engine: Any = None) -> Optional[Dict[str, Any]]:
    row = _db_module().fetch_one(
        f"SELECT * FROM {TABLE} WHERE id = :job_id AND user_id = :user_id",
        {"job_id": job_id, "user_id": str(user_id)},
        engine=engine,
    )
    return _job_row(row) if row else None


def create_job(
    user_id: str,
    schedule_cron: Any = DEFAULT_CRON,
    enabled: bool = False,
    engine: Any = None,
) -> Dict[str, Any]:
    """新建任务；同一用户同一周期只保留一条（重复提交即返回已有任务）。"""
    cron = validate_cron(schedule_cron)
    ensure_schema(engine)
    db = _db_module()
    existing = db.fetch_one(
        f"SELECT * FROM {TABLE} WHERE user_id = :user_id AND schedule_cron = :cron",
        {"user_id": str(user_id), "cron": cron},
        engine=engine,
    )
    if existing:
        update_job(user_id, existing["id"], {"enabled": bool(enabled)}, engine=engine)
        return get_job(user_id, existing["id"], engine=engine) or {}
    now = db.now_iso()
    job_id = db.insert_row(
        TABLE,
        {
            "user_id": str(user_id),
            "schedule_cron": cron,
            "last_run_at": None,
            "last_status": "pending",
            "last_message": "",
            "enabled": 1 if enabled else 0,
            "created_at": now,
            "updated_at": now,
        },
        COLUMNS,
        engine=engine,
    )
    return get_job(user_id, job_id, engine=engine) or {}


def update_job(user_id: str, job_id: Any, payload: Mapping[str, Any], engine: Any = None) -> Optional[Dict[str, Any]]:
    """改周期 / 启停；只覆盖显式传入的字段。"""
    ensure_schema(engine)
    db = _db_module()
    current = get_job(user_id, job_id, engine=engine)
    if current is None:
        return None
    values: Dict[str, Any] = {}
    if payload.get("schedule_cron") is not None:
        cron = validate_cron(payload.get("schedule_cron"))
        # 表上有 ``UNIQUE(user_id, schedule_cron)``：先查重再更新，撞键时给的是一句可读的 400。
        # 交给 ``update_row`` 去撞约束只会冒 IntegrityError——路由只接 ValueError，那是 500。
        duplicated = db.fetch_one(
            f"SELECT id FROM {TABLE} WHERE user_id = :user_id AND schedule_cron = :cron AND id != :job_id",
            {"user_id": str(user_id), "cron": cron, "job_id": job_id},
            engine=engine,
        )
        if duplicated:
            raise ValueError("分析周期与已有任务重复，请改用其它周期")
        values["schedule_cron"] = cron
    if payload.get("enabled") is not None:
        values["enabled"] = 1 if payload.get("enabled") else 0
    if not values:
        return current
    values["updated_at"] = db.now_iso()
    db.update_row(TABLE, values, {"id": job_id, "user_id": str(user_id)}, engine=engine)
    return get_job(user_id, job_id, engine=engine)


def delete_job(user_id: str, job_id: Any, engine: Any = None) -> bool:
    ensure_schema(engine)
    removed = _db_module().execute(
        f"DELETE FROM {TABLE} WHERE id = :job_id AND user_id = :user_id",
        {"job_id": job_id, "user_id": str(user_id)},
        engine=engine,
    )
    return removed > 0


def list_positions(user_id: str, status: Optional[str] = None, engine: Any = None) -> List[Dict[str, Any]]:
    """自动执行持仓账；``status`` 留空取全部。"""
    ensure_schema(engine)
    sql = f"SELECT * FROM {POSITION_TABLE} WHERE user_id = :user_id"
    params: Dict[str, Any] = {"user_id": str(user_id)}
    if status:
        sql += " AND status = :status"
        params["status"] = status
    sql += " ORDER BY symbol"
    return [dict(row) for row in _db_module().fetch_all(sql, params, engine=engine)]


def upsert_position(user_id: str, payload: Mapping[str, Any], engine: Any = None) -> Dict[str, Any]:
    """建仓 / 加仓：数量累加、成本取加权均价、买入日记最近一次买入日（T+1 据此判可卖）。"""
    symbol = str(payload.get("symbol") or "").strip()
    if not symbol:
        raise ValueError("标的代码不能为空")
    quantity = _as_int(payload.get("quantity"))
    price = _as_float(payload.get("price")) or 0.0
    if quantity <= 0:
        raise ValueError("成交数量必须为正整数")
    ensure_schema(engine)
    db = _db_module()
    now = db.now_iso()
    existing = db.fetch_one(
        f"SELECT * FROM {POSITION_TABLE} WHERE user_id = :user_id AND symbol = :symbol",
        {"user_id": str(user_id), "symbol": symbol},
        engine=engine,
    )
    if existing:
        total_quantity = _as_int(existing.get("quantity")) + quantity
        old_cost = _as_float(existing.get("cost_price")) or 0.0
        weighted = (old_cost * _as_int(existing.get("quantity")) + price * quantity) / total_quantity
        old_buy_date = str(existing.get("buy_date") or "")
        # 加仓前的旧仓可卖量：账上 ``can_sell`` 只在买入时记 0、卖出时递减，过了 T+1
        # 也不会自己滚到 ``quantity``（解锁只在 ``_sellable`` 里算）。所以旧仓已过 T+1
        # 就按它的全部数量算，否则沿用账上记的值——加仓当天买的那部分一样进不来。
        old_sellable = (
            _as_int(existing.get("quantity"))
            if old_buy_date and old_buy_date < market_time().date().isoformat()
            else _as_int(existing.get("can_sell"))
        )
        values = {
            "quantity": total_quantity,
            "cost_price": round(weighted, 4),
            "current_price": price,
            "status": "holding",
            "updated_at": now,
            # 加仓当天买入的部分按 T+1 不可卖：买入日刷新到今天，可卖量保持旧仓的可卖量。
            "buy_date": payload.get("buy_date") or old_buy_date,
            "can_sell": old_sellable,
        }
        for key in ("stop_loss_price", "take_profit_price", "watch_id", "name"):
            if payload.get(key) is not None:
                values[key] = payload.get(key)
        db.update_row(POSITION_TABLE, values, {"id": existing["id"]}, engine=engine)
        return position(user_id, symbol, engine=engine) or {}
    db.insert_row(
        POSITION_TABLE,
        {
            "user_id": str(user_id),
            "symbol": symbol,
            "name": payload.get("name"),
            "quantity": quantity,
            "can_sell": _as_int(payload.get("can_sell")),
            "cost_price": round(price, 4),
            "current_price": price,
            "profit_loss": 0.0,
            "profit_loss_pct": 0.0,
            "holding_days": 0,
            "buy_date": payload.get("buy_date") or date.today().isoformat(),
            "stop_loss_price": payload.get("stop_loss_price"),
            "take_profit_price": payload.get("take_profit_price"),
            "watch_id": payload.get("watch_id"),
            "last_check_time": now,
            "status": "holding",
            "created_at": now,
            "updated_at": now,
        },
        POSITION_COLUMNS,
        engine=engine,
    )
    return position(user_id, symbol, engine=engine) or {}


def position(user_id: str, symbol: str, engine: Any = None) -> Optional[Dict[str, Any]]:
    row = _db_module().fetch_one(
        f"SELECT * FROM {POSITION_TABLE} WHERE user_id = :user_id AND symbol = :symbol",
        {"user_id": str(user_id), "symbol": symbol},
        engine=engine,
    )
    return dict(row) if row else None


def mark_to_market(user_id: str, symbol: str, price: float, engine: Any = None) -> Optional[Dict[str, Any]]:
    """按最新价重算浮动盈亏；成本或数量缺失时只更新现价。

    只给持有中的持仓过账：``status`` 不是 ``holding`` 时直接返回 ``None``，一个字段都不写。
    平仓后 ``quantity`` 已置 0，再按现价重算会写出「盈亏 0 元 + 收益率仍按成本算」的自相矛盾读数。
    返回值契约：可能返回 ``None``（无持仓 / 非持有中）。
    """
    current = position(user_id, symbol, engine=engine)
    if current is None:
        return None
    if str(current.get("status") or "") != HOLDING_STATUS:
        return None
    cost = _as_float(current.get("cost_price")) or 0.0
    quantity = _as_int(current.get("quantity"))
    profit = round((price - cost) * quantity, 2) if cost else None
    pct = round((price - cost) / cost * 100, 2) if cost else None
    values = {
        "current_price": price,
        "profit_loss": profit,
        "profit_loss_pct": pct,
        "last_check_time": _db_module().now_iso(),
        "updated_at": _db_module().now_iso(),
    }
    _db_module().update_row(
        POSITION_TABLE,
        values,
        # 带上状态兜住并发：入口判定到写库之间被平仓的话，这条 UPDATE 影响 0 行而不是写回盈亏。
        {"user_id": str(user_id), "symbol": symbol, "status": HOLDING_STATUS},
        engine=engine,
    )
    return position(user_id, symbol, engine=engine)


def close_position(user_id: str, symbol: str, engine: Any = None) -> Optional[Dict[str, Any]]:
    """平仓：``status=closed`` 并记平仓时间。"""
    now = _db_module().now_iso()
    _db_module().update_row(
        POSITION_TABLE,
        {"status": "closed", "quantity": 0, "can_sell": 0, "closed_at": now, "updated_at": now},
        {"user_id": str(user_id), "symbol": symbol},
        engine=engine,
    )
    return position(user_id, symbol, engine=engine)


def holdings(user_id: str, engine: Any = None) -> List[Dict[str, Any]]:
    """底座导入持仓（只读，任务取标的范围用）。"""
    from fusion.monitor.watch import base_positions

    return base_positions(user_id, engine=engine)


def _run_coroutine(factory: Callable[[], Any]) -> Any:
    """在同步入口里执行协程：无运行中的事件循环就直接跑，否则换线程跑。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(factory())).result()


def analysis_trade_date(trade_date: Optional[str] = None, moment: Optional[datetime] = None) -> str:
    """这次分析真正落在哪个交易日：显式日期优先，否则取市场时区今天，再按交易日历回退。

    两条定时路径的认领键都用它，非交易日才能落到同一个格子里。
    """
    from api.main import _resolve_scheduled_trade_date

    day = trade_date or market_time(moment).date().isoformat()
    return _resolve_scheduled_trade_date(day)


def submit_symbols(user_id: str, symbols: Sequence[str], trade_date: Optional[str] = None) -> Dict[str, Any]:
    """默认提交器：逐只复用底座单标的分析，返回每只的作业号或失败原因。

    走 ``_create_analysis_job``（底座内层建作业）而不是对外 ``analyze()``：内层不判额度、
    不扣配额，定时分析两路径统一为免费。配额闸只在对外请求入口保留。
    """
    from api.database import SessionLocal, UserDB
    from api.main import AnalyzeRequest, _create_analysis_job

    with SessionLocal() as session:
        exists = session.query(UserDB.id).filter(UserDB.id == user_id).first()
    if exists is None:
        raise RuntimeError(f"用户不存在：{user_id}")
    user = SimpleNamespace(id=user_id)

    async def _submit_all() -> Dict[str, Any]:
        submitted: Dict[str, Any] = {}
        for symbol in symbols:
            payload: Dict[str, Any] = {"symbol": symbol}
            if trade_date:
                payload["trade_date"] = trade_date
            try:
                response = await _create_analysis_job(AnalyzeRequest(**payload), user)
                submitted[symbol] = {"job_id": str(getattr(response, "job_id", "")), "status": "submitted"}
            except Exception as exc:
                submitted[symbol] = {"job_id": None, "status": "failed", "error": type(exc).__name__}
        return submitted

    return _run_coroutine(_submit_all)


def _submitted_statuses(submitted: Any) -> List[str]:
    """执行器返回值 → 每一条的状态读数；返回值不合契约时抛 ``TypeError``。

    执行器的契约是「symbol → 那一条读数（Mapping，带 ``status``）」。旧写法直接
    ``item.get("status")``，一个返回 ``None`` / 字符串的提交器抛 ``AttributeError``，
    被 ``run_job`` 的 ``except Exception`` 折成一条 ``failed`` 运行记录 —— 执行器写坏
    与「上游真的失败」在台账上长得一模一样，事后查不出是谁的问题。
    所以违约就地抛 ``TypeError``：``run_daily`` 按单条任务失败记 ``error``，日志里是
    ``TypeError``，而 ``last_status`` 不被改写（这条运行根本没发生，不是失败）。
    """
    if not isinstance(submitted, Mapping):
        raise TypeError(f"提交器返回值必须是 Mapping，实际是 {type(submitted).__name__}")
    statuses: List[str] = []
    for symbol, item in submitted.items():
        if not isinstance(item, Mapping):
            raise TypeError(
                f"提交器返回的 {symbol!r} 必须是 Mapping，实际是 {type(item).__name__}"
            )
        statuses.append(str(item.get("status") or ""))
    return statuses


def _dedup_message(deduped: Mapping[str, Mapping[str, Any]]) -> str:
    """「被覆盖」说明：点名标的与覆盖方，页面/平台任务摘要直接可读。"""
    if not deduped:
        return ""
    from api.services import portfolio_run_claim as claims

    grouped: Dict[str, List[str]] = {}
    for symbol, item in deduped.items():
        label = claims.SOURCE_LABELS.get(str(item.get("covered_by") or ""), "另一条路径")
        grouped.setdefault(label, []).append(str(symbol))
    parts = [f"{label}（{'、'.join(symbols)}）" for label, symbols in grouped.items()]
    return "以下持仓今天已被" + "；".join(parts) + "覆盖，本次未重复分析"


def _finish_claims(
    engine: Any,
    user_id: str,
    symbols: Sequence[str],
    run_date: str,
    *,
    status: str,
    submitted: Optional[Mapping[str, Any]] = None,
) -> None:
    """回写本次认领结果；逐只按提交器返回的状态落 ``submitted`` 或 ``failed``。"""
    from api.services import portfolio_run_claim as claims

    for symbol in symbols:
        item = (submitted or {}).get(symbol) or {}
        item_status = str(item.get("status") or "")
        if status == claims.STATUS_SUBMITTED and item_status == "submitted":
            claims.finish(
                engine,
                user_id=user_id,
                symbol=symbol,
                trade_date=run_date,
                source=claims.SOURCE_FUSION,
                status=claims.STATUS_SUBMITTED,
                job_id=str(item.get("job_id") or "") or None,
            )
        else:
            claims.finish(
                engine,
                user_id=user_id,
                symbol=symbol,
                trade_date=run_date,
                source=claims.SOURCE_FUSION,
                status=claims.STATUS_FAILED,
            )


def run_job(
    user_id: str,
    job_id: Any,
    submitter: Optional[Callable[..., Any]] = None,
    trade_date: Optional[str] = None,
    engine: Any = None,
    now: Optional[datetime] = None,
    dedup: bool = False,
) -> Dict[str, Any]:
    """跑一次任务：取该用户持仓 → 逐只提交分析 → 回写 ``last_run_at`` / ``last_status``。

    ``dedup=True`` 只用于自动调度：同一 (用户, 标的, 交易日) 先认领再提交，另一条定时路径
    已认领的标的直接记 ``deduped`` 并带上覆盖说明，不再分析。手动触发（默认）保留用户
    显式重跑的语义，不去重。
    """
    job = get_job(user_id, job_id, engine=engine)
    if job is None:
        return {"status": "missing", "message": "任务不存在"}
    symbols = [str(item.get("symbol")).split(".")[0] for item in holdings(user_id, engine=engine)]
    symbols = list(dict.fromkeys(code for code in symbols if code))
    run_date = analysis_trade_date(trade_date, now)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    db = _db_module()
    if not symbols:
        db.update_row(
            TABLE,
            {
                "last_run_at": stamp,
                "last_status": "empty",
                "last_message": "当前没有持仓",
                "updated_at": db.now_iso(),
            },
            {"id": job["id"]},
            engine=engine,
        )
        return {"status": "empty", "job_id": job["id"], "total": 0, "submitted": {}, "message": "当前没有持仓"}

    deduped: Dict[str, Any] = {}
    to_run = symbols
    if dedup:
        from api.services import portfolio_run_claim as claims

        to_run = []
        for symbol in symbols:
            outcome = claims.claim(
                engine,
                user_id=str(user_id),
                symbol=symbol,
                trade_date=run_date,
                source=claims.SOURCE_FUSION,
            )
            if outcome["claimed"]:
                to_run.append(symbol)
                continue
            deduped[symbol] = {
                "job_id": outcome.get("job_id"),
                "status": "deduped",
                "covered_by": outcome.get("source"),
                "message": claims.describe(outcome),
            }

    if not to_run:
        message = _dedup_message(deduped)
        db.update_row(
            TABLE,
            {
                "last_run_at": stamp,
                "last_status": "skipped",
                "last_message": message,
                "updated_at": db.now_iso(),
            },
            {"id": job["id"]},
            engine=engine,
        )
        return {
            "status": "skipped",
            "job_id": job["id"],
            "total": len(symbols),
            "symbols": symbols,
            "submitted": deduped,
            "message": message,
            "last_run_at": stamp,
        }

    worker = submitter if submitter is not None else submit_symbols
    try:
        submitted = worker(user_id, to_run, run_date)
    except Exception as exc:
        if dedup:
            _finish_claims(engine, str(user_id), to_run, run_date, status="failed")
        logger.warning("持仓定时分析提交失败：%s", type(exc).__name__)
        submitted = {}
        status = "failed"
        message = f"提交失败：{type(exc).__name__}"
    else:
        # 判据看「有没有一条真的提交成功」，不看返回的字典空不空：默认提交器按 symbol 建键，
        # 全失败时回的是 {symbol: {"status": "failed"}, ...}，永远非空；只判空的话这里走不到，
        # 全失败的运行会被记成 partial（与上一批想修的是同一处）。
        # 读执行器返回值这一步放在成功分支里：它不是「提交失败」，返回值不合契约要按执行器违约
        # 传出去，不能被上面那支 except 折成一条 failed 记录。返回空字典是「一条都没交」，
        # 记 failed 是实情，不另立状态。
        try:
            statuses = _submitted_statuses(submitted)
        except TypeError:
            if dedup:
                _finish_claims(engine, str(user_id), to_run, run_date, status="failed")
            raise
        if dedup:
            _finish_claims(engine, str(user_id), to_run, run_date, status="submitted", submitted=submitted)
        if not any(item == "submitted" for item in statuses):
            # 一条都没提交成功：不许记成 partial（更不许记成 success）
            status = "failed"
        elif all(item == "submitted" for item in statuses):
            # 有标的被另一条路径覆盖时整轮不是「全部提交」，记 partial 才带得上覆盖说明。
            status = "partial" if deduped else "success"
        else:
            status = "partial"
        if deduped:
            message = _dedup_message(deduped)
        elif status == "failed":
            message = "提交失败"
        else:
            message = ""
    submitted.update(deduped)
    db.update_row(
        TABLE,
        {
            "last_run_at": stamp,
            "last_status": status,
            "last_message": message,
            "updated_at": db.now_iso(),
        },
        {"id": job["id"]},
        engine=engine,
    )
    return {
        "status": status,
        "job_id": job["id"],
        "total": len(symbols),
        "symbols": symbols,
        "submitted": submitted,
        "message": message,
        "last_run_at": stamp,
    }


def due_jobs(moment: Optional[datetime] = None, engine: Any = None) -> List[Dict[str, Any]]:
    """到点且今天还没跑过的任务。"""
    ensure_schema(engine)
    rows = _db_module().fetch_all(f"SELECT * FROM {TABLE} WHERE enabled = 1", engine=engine)
    today = market_time(moment).date().isoformat()
    due: List[Dict[str, Any]] = []
    for row in rows:
        job = _job_row(row)
        if not cron_matches(job.get("schedule_cron"), moment):
            continue
        last_run = str(job.get("last_run_at") or "")
        if last_run:
            if last_run.endswith("Z"):
                last_run = last_run[:-1] + "+00:00"
            try:
                last_dt: Optional[datetime] = datetime.fromisoformat(last_run)
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
            except ValueError:
                last_dt = None
            if last_dt is not None and market_time(last_dt).date().isoformat() == today:
                continue
        due.append(job)
    return due


def run_daily(
    moment: Optional[datetime] = None,
    submitter: Optional[Callable[..., Any]] = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """任务体：把到点的任务逐个跑一遍；单条失败不影响其余任务。"""
    jobs = due_jobs(moment, engine=engine)
    results: List[Dict[str, Any]] = []
    for job in jobs:
        try:
            results.append(
                run_job(
                    job["user_id"],
                    job["id"],
                    submitter=submitter,
                    engine=engine,
                    now=moment,
                    dedup=True,
                )
            )
        except Exception as exc:
            logger.warning("持仓任务 %s 执行失败：%s", job.get("id"), type(exc).__name__)
            results.append({"status": "failed", "job_id": job.get("id"), "error": type(exc).__name__})
    statuses = [str(item.get("status") or "") for item in results]
    if not jobs:
        status = "empty"
    elif all(item == "skipped" for item in statuses):
        status = "skipped"
    elif any(item == "failed" for item in statuses) and not any(
        item in ("success", "partial") for item in statuses
    ):
        status = "failed"
    else:
        status = "success"
    message = "；".join(
        dict.fromkeys(str(item.get("message") or "") for item in results if item.get("message"))
    )
    return {
        "status": status,
        "task_type": TASK_TYPE,
        "due": len(jobs),
        "results": results,
        "message": message,
    }


def register(registry: Any = None) -> Any:
    """把 ``fusion_portfolio_daily`` 登记进底座任务类型注册表（导入本模块时执行一次）。"""
    if registry is None:
        import scheduler as base_scheduler

        registry = base_scheduler
    registry.register_task_handler(TASK_TYPE, run_daily)
    return registry


register()
