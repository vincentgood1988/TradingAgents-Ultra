"""宏观快照存储（``fusion_macro_snapshot``）。

一张表同时承载 M4（康波 + 时钟 + 政策）、M5（统计局序列）与 W3（``macro_analyst``
的上游上下文）三方消费，按 ``snapshot_date`` 唯一，两条链路写同一行时**合并**而不是互相覆盖。

过期判定按 ``data_date``（数据所属期）而不是 ``snapshot_date``（写库日）：
写库日永远是今天，按它判会把半年前的数据当成最新读数。数据所属期为空时
判为「未知」，既不当作新鲜也不给出可用的新鲜语义。

降级口径：

- 统计局接口取数失败 → 返回**上一快照**并标注 ``stale=true``；
- 本地一条快照都没有 → 返回 ``status=empty`` 与空列表，**不返回空壳数字、不伪造读数**。

本模块只写 ``fusion_macro_snapshot``，不回写底座 ``reports`` 任何列。
"""

from __future__ import annotations

import calendar
import re
import threading
import weakref
from datetime import date, datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence

from sqlalchemy import text

from fusion import db
from fusion.config import get_config

from . import clock, indicators, kondratieff
from . import nbs_api
from .scheduler import BUSINESS_TZ

TABLE = "fusion_macro_snapshot"

#: 数据所属期比今天落后超过这个天数即视为过期（``FUSION_MACRO_STALE_DAYS``）。
DEFAULT_STALE_DAYS = 30

#: 数据所属期列：旧库靠幂等加列补齐，旧行允许为 NULL。
DATA_DATE_COLUMN = "data_date"

#: 逐数据集最新期（``{"pmi": "2026-10", ...}``）：raw 里的同名键，读侧优先于 ``data_date``。
DATASET_PERIODS_KEY = "dataset_periods"

#: 逐数据集本轮取数状态（``{"gdp": "no_value", ...}``）：raw 里的键，与 ``dataset_periods`` 一起落库。
#:
#: 「这一轮请求过、源没有值」与「这一轮压根没请求」在期数列上都是空：只有状态能分开两者。
#: 状态由取数编排（:mod:`fusion.macro.scheduler`）按**真正调用过的源**写，不由读侧猜。
DATASET_STATES_KEY = "dataset_states"

#: 本轮该数据集有行，已进入 ``series``。
DATASET_STATE_HAS_VALUE = "has_value"
#: 本轮请求过该数据集，但任何一级都没交回该数据集的行。
DATASET_STATE_NO_VALUE = "no_value"
#: 本轮没有向任何一级请求该数据集（离线复现、链上没有口径）。
DATASET_STATE_NOT_REQUESTED = "not_requested"

#: ``dataset_periods`` 里「请求过但确实没有值」的文案：不许写成 ``None``。
#:
#: ``None`` 的含义是「这一轮没有这个数据集的读数，也说不清请求过没有」，与「请求过、
#: 源明确没给」是两件事。把后者也写成 ``None``，读侧只能把两种状态混成一种。
DATASET_NO_VALUE_TEXT = "该期无值"

#: 页头「数据截止」取的主指标数据集：主指标没有期数时页头就是「—」，不拿别的数据集顶。
PRIMARY_DATASET = "pmi"

#: 单个数据集最新期落后当月超过这么多个月即判「数据源停更」（``source_stale``）。
SOURCE_STALE_MONTHS = 2

#: 直连清单逐行的停更状态列：``fresh`` / ``stale`` / ``unknown``（演示行是 ``demo``）。
#: ``unknown`` 是「这一级从没采到过或期串解析不出」，页面按「未知」显示，不按健康显示。
SOURCE_STATE_KEY = "source_stale_state"

#: 存第三方原始响应的列：正文会超过 MySQL 的 TEXT 上限，放宽到 LONGTEXT。
LARGE_TEXT_COLUMNS: Sequence[str] = ("raw_json",)

#: 过期判定的三种状态；``unknown`` 表示所属期读不出来，不按新鲜处理。
STALE_FRESH = "fresh"
STALE_EXPIRED = "stale"
STALE_UNKNOWN = "unknown"
STALE_DEMO = "demo"

DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_macro_snapshot (
        id                INTEGER NOT NULL AUTO_INCREMENT,
        snapshot_date     VARCHAR(191) NOT NULL,
        data_date         TEXT,
        kondratiev        TEXT,
        clock_quadrant    TEXT,
        policy            TEXT,
        indicators_json   TEXT,
        industry_map_json TEXT,
        -- 第三方原始响应会超过 64KB：TEXT 在 MySQL 上装不下，放宽到 LONGTEXT（4GB）。
        raw_json          LONGTEXT,
        source            TEXT,
        stale             INTEGER NOT NULL DEFAULT 0,
        updated_at        TEXT,
        UNIQUE(snapshot_date),
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE INDEX idx_fusion_macro_snapshot_date ON fusion_macro_snapshot(snapshot_date)
    """,
)

#: 允许写入的列（顺序固定，供 upsert 使用）。
COLUMNS: Sequence[str] = (
    "snapshot_date",
    DATA_DATE_COLUMN,
    "kondratiev",
    "clock_quadrant",
    "policy",
    "indicators_json",
    "industry_map_json",
    "raw_json",
    "source",
    "stale",
    "updated_at",
)


# ---------------------------------------------------------------------------
# 建表与读写
# ---------------------------------------------------------------------------

_migrated_engines: "weakref.WeakSet[Any]" = weakref.WeakSet()
_migration_lock = threading.Lock()


def ensure_schema(engine: Any = None, apply_ddl: bool = True) -> Any:
    """建表 + 幂等补列；``apply_ddl`` 为真时才补列并把大对象列放宽。

    读路径传 ``False``：补列与放宽都会下发 ``ALTER TABLE``，一次读请求不该为此拿表锁，
    也不该在没有 ALTER 权限的库账号上直接 500。老库缺的列由写路径照旧补上。
    建表语句本身是幂等的「有就不建」，表已在库时一条语句都不下发。
    """
    from admin import large_text

    target = db.ensure_schema(DDL, engine=engine)
    if apply_ddl:
        _ensure_data_date_column(target)
        large_text.widen(target, TABLE, LARGE_TEXT_COLUMNS)
    return target


def _ensure_data_date_column(engine: Any = None) -> None:
    """幂等补列：先读现有列，缺 ``data_date`` 才追加，已有则原样放过。"""
    target = engine if engine is not None else db.get_engine()
    with _migration_lock:
        if target in _migrated_engines:
            return
        if DATA_DATE_COLUMN not in _column_names(target):
            with target.begin() as conn:
                conn.execute(text(f"ALTER TABLE {TABLE} ADD COLUMN {DATA_DATE_COLUMN} TEXT"))
        _migrated_engines.add(target)


def _column_names(engine: Any) -> List[str]:
    """读出目标库的现有列名；读不到直接抛错，绝不当成「表还不存在」。"""
    return db.column_names(engine, TABLE)


def set_engine(engine: Any) -> None:
    """注入引擎（测试或独立进程使用）；传 None 回到底座引擎。"""
    db.set_engine(engine)


def load(snapshot_date: str, engine: Any = None) -> Optional[Dict[str, Any]]:
    """按日读取一行快照；无记录返回 ``None``；读路径不下发任何补列/放宽 DDL。"""
    ensure_schema(engine=engine, apply_ddl=False)
    target = engine if engine is not None else db.get_engine()
    with target.begin() as conn:
        result = conn.execute(
            text(f"SELECT * FROM {TABLE} WHERE snapshot_date = :day"),
            {"day": str(snapshot_date)},
        ).mappings().first()
    return _row_to_dict(result) if result else None


def load_latest(engine: Any = None) -> Optional[Dict[str, Any]]:
    """取最近一条快照；空库返回 ``None``；读路径不下发任何补列/放宽 DDL。"""
    ensure_schema(engine=engine, apply_ddl=False)
    target = engine if engine is not None else db.get_engine()
    with target.begin() as conn:
        result = conn.execute(
            text(f"SELECT * FROM {TABLE} ORDER BY snapshot_date DESC LIMIT 1")
        ).mappings().first()
    return _row_to_dict(result) if result else None


def save(payload: Mapping[str, Any], engine: Any = None) -> Dict[str, Any]:
    """按 ``snapshot_date`` upsert 合并：本次没给的列保留上一版的值。"""
    day = str(payload.get("snapshot_date") or "").strip()
    if not day:
        raise ValueError("snapshot_date 不能为空")
    ensure_schema(engine=engine)
    current = _load_raw(day, engine=engine)
    merged: Dict[str, Any] = {
        "snapshot_date": day,
        DATA_DATE_COLUMN: _data_date_value(payload, current),
        "kondratiev": _json_value(payload, "kondratiev", current),
        "clock_quadrant": _text_value(payload, "clock_quadrant", current),
        "policy": _json_value(payload, "policy", current),
        "indicators_json": _json_value(payload, "indicators", current, column="indicators_json"),
        "industry_map_json": _json_value(payload, "industry_map", current, column="industry_map_json"),
        "raw_json": _json_value(payload, "raw", current, column="raw_json"),
        "source": _text_value(payload, "source", current),
        "stale": _stale_value(payload, current),
        "updated_at": db.now_iso(),
    }
    target = engine if engine is not None else db.get_engine()
    with target.begin() as conn:
        conn.execute(text(db.upsert_sql(TABLE, COLUMNS)), merged)
    return merged


def _stale_value(payload: Mapping[str, Any], current: Mapping[str, Any]) -> int:
    value = payload.get("stale")
    if value is None:
        return int(current.get("stale") or 0)
    return 1 if value else 0


def _load_raw(snapshot_date: str, engine: Any = None) -> Dict[str, Any]:
    """读取库里原始列值（JSON 列保持字符串），供 upsert 合并时原样保留。"""
    target = engine if engine is not None else db.get_engine()
    with target.begin() as conn:
        result = conn.execute(
            text(f"SELECT * FROM {TABLE} WHERE snapshot_date = :day"),
            {"day": str(snapshot_date)},
        ).mappings().first()
    return dict(result) if result else {}


def _json_value(
    payload: Mapping[str, Any],
    key: str,
    current: Mapping[str, Any],
    column: Optional[str] = None,
) -> Optional[str]:
    value = payload.get(key)
    target = column or key
    if value is None:
        return current.get(target) or None
    return db.dump_json(value)


def _data_date_value(payload: Mapping[str, Any], current: Mapping[str, Any]) -> Optional[str]:
    """所属期取值：顶层字段优先，顶层没表态才看 raw 里的同名项，两处都没表态才保留原值。

    「空串」与「没给这个键」是两件事，不许混成一种：

    - **没给这个键**（值为 ``None``）：这次写入不谈所属期（局部合并），保留库里原值；
    - **给了空串**：这一轮真的解析不出所属期（主指标没数），落库记 ``NULL``——
      不拿同一天早先那一轮的期数顶上。那一轮的序列多半已被本轮的序列替换，
      期数与数据从此对不上，页头还会拿着一个旧期数冒充本轮读数。

    顶层给了空串时**不再看 raw**：``raw`` 里那份是同一天早先那一轮留下的同名项
    （老快照的顶层列是 NULL、期数只在 raw 里）。拿它顶上就是本条要禁的「旧期冒充本轮」。
    """
    raw = payload.get("raw")
    nested = raw.get(DATA_DATE_COLUMN) if isinstance(raw, Mapping) else None
    for value in (payload.get(DATA_DATE_COLUMN), nested):
        if value is None:
            continue
        # 给了这个键就是表了态：空串＝这一轮真的解析不出，结论是 NULL，不再往下找。
        return str(value).strip() or None
    return str(current.get(DATA_DATE_COLUMN) or "").strip() or None


def _text_value(payload: Mapping[str, Any], key: str, current: Mapping[str, Any]) -> Optional[str]:
    value = payload.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        return current.get(key) or None
    return str(value)


def _period_text(value: Any) -> Optional[str]:
    """期值归一成 ``str`` 或 ``None``：库边界上的类型不保证，数字与日期都得先归一再交给下游。

    列的契约是 ``Dict[str, Optional[str]]``，但写入侧不校验它。数字原样流下去就有两处后果：
    响应里 ``period`` 变成 JSON 数字（前端拿到不是期串的东西），而 ``202610.0`` 更糟——
    它过不了期码模式，``source_stale_state`` 会把一个有期的数据集判成「未知」。
    非整数的浮点（``2026.5``）不是期数：按「读不出期」返回 ``None``，不落成看着像期数的串。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        # DATE / DATETIME 列把「期间」补成该期 1 号：1 号归回月码，其余留成具体某一天。
        return f"{value.year:04d}-{value.month:02d}" if value.day == 1 else value.isoformat()
    if isinstance(value, float):
        # 浮点只有「整数形态」才算期数（``202610.0``）；``2026.5`` 一类不是期码：
        # 落成 ``"2026.5"`` 会以「看着像个期数、却解析不出」的样子出现在「数据截止」列，
        # 比空着更假。这里按「读不出期」处理，页面显示「—」并把状态记为未知。
        return str(int(value)) if value.is_integer() else None
    if isinstance(value, int):
        return str(value)
    text = str(value).strip()
    return text or None


def _row_to_dict(row: Mapping[str, Any]) -> Dict[str, Any]:
    data = dict(row)
    data["kondratiev"] = db.load_json(data.get("kondratiev"))
    data["policy"] = db.load_json(data.get("policy"))
    indicators_raw = db.load_json(data.get("indicators_json"))
    industry_raw = db.load_json(data.get("industry_map_json"))
    raw = db.load_json(data.get("raw_json"))
    return {
        "snapshot_date": data.get("snapshot_date"),
        "data_date": _period_text(data.get(DATA_DATE_COLUMN) or raw.get("data_date")) or "",
        "kondratiev": data.get("kondratiev") or {},
        "clock_quadrant": data.get("clock_quadrant") or "",
        "policy": data.get("policy") or {},
        "indicators": indicators_raw.get("items") if "items" in indicators_raw else [],
        "industry_map": industry_raw.get("items") if "items" in industry_raw else [],
        "raw": raw,
        "source": data.get("source") or "",
        "stale": bool(data.get("stale")),
        "updated_at": data.get("updated_at"),
        "series": raw.get("series") or [],
        "datasets": raw.get("datasets") or [],
        "errors": raw.get("errors") or [],
        # 旧快照没有这一列：按已入库序列现算，读侧不必区分「新写的」与「旧的」。
        "dataset_periods": raw.get(DATASET_PERIODS_KEY) or {},
        # 旧快照没有状态表：读侧按「没请求过」处理，不替它编一个「无值」。
        DATASET_STATES_KEY: raw.get(DATASET_STATES_KEY) or {},
    }


# ---------------------------------------------------------------------------
# 组帧：九维读数 + 康波 + 时钟 + 政策 + 行业映射
# ---------------------------------------------------------------------------

def compose(
    *,
    values: Optional[Mapping[str, float]] = None,
    series: Optional[Sequence[Mapping[str, Any]]] = None,
    errors: Optional[Sequence[Mapping[str, Any]]] = None,
    source: str = "nbs",
    demo: bool = False,
    year: Optional[int] = None,
    snapshot_date: Optional[str] = None,
    stale: bool = False,
    dataset_states: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """把九维读数组装成一份完整快照（写库与出参共用同一个形状）。

    ``dataset_states`` 由取数编排按「本轮真正请求过哪些数据集」给出：读侧靠它把
    「请求过但源没有值」与「从未请求」分开。不传（如演示数据、单级注入）时保持
    旧口径——期数列只回答有没有读数。
    """
    readings = dict(indicators.default_values())
    readings.update(dict(values or {}))
    cycle = clock.evaluate(readings)
    wave = kondratieff.judge(readings, year=year)
    policy = clock.policy_stance(readings, cycle["quadrant"])
    series_rows = list(series or [])
    error_rows = list(errors or [])
    day = snapshot_date or _today()
    return {
        "snapshot_date": day,
        "data_date": _data_date(series_rows),
        "dataset_periods": nbs_api.dataset_periods(series_rows),
        DATASET_STATES_KEY: dict(dataset_states or {}),
        "demo": demo,
        "source": source,
        "stale": bool(stale),
        "cycle": cycle,
        "kondratiev": wave,
        "policy": policy,
        "indicators": indicators.build_indicators(readings),
        "industry_map": indicators.build_industry_map(readings),
        "series": series_rows,
        "errors": error_rows,
        "datasets": nbs_api.dataset_counts(series_rows, demo=demo),
    }


def record(payload: Mapping[str, Any], engine: Any = None) -> Dict[str, Any]:
    """把组好的快照落库（``indicators`` / ``industry_map`` / ``raw`` 分列存）。"""
    stored = save(
        {
            "snapshot_date": payload.get("snapshot_date"),
            DATA_DATE_COLUMN: payload.get(DATA_DATE_COLUMN),
            "kondratiev": payload.get("kondratiev"),
            "clock_quadrant": (payload.get("cycle") or {}).get("quadrant")
            or payload.get("clock_quadrant"),
            "policy": payload.get("policy"),
            "indicators": {"items": payload.get("indicators") or []},
            "industry_map": {"items": payload.get("industry_map") or []},
            "raw": {
                "series": payload.get("series") or [],
                "errors": payload.get("errors") or [],
                "datasets": payload.get("datasets") or [],
                "data_date": payload.get("data_date"),
                DATASET_PERIODS_KEY: payload.get(DATASET_PERIODS_KEY) or {},
                DATASET_STATES_KEY: payload.get(DATASET_STATES_KEY) or {},
            },
            "source": payload.get("source"),
            "stale": payload.get("stale"),
        },
        engine=engine,
    )
    merged = dict(payload)
    merged["snapshot_date"] = stored.get("snapshot_date")
    merged["updated_at"] = stored.get("updated_at")
    merged["stale"] = bool(stored.get("stale"))
    # 所属期按**落库那一刻**的值回填：本轮解析不出就是空串（库里是 NULL），
    # 不把传进来的那份原值抄回去——回执与行不许各说一套。
    merged[DATA_DATE_COLUMN] = _period_text(stored.get(DATA_DATE_COLUMN)) or ""
    return merged


# ---------------------------------------------------------------------------
# 出参视图
# ---------------------------------------------------------------------------

def _empty_stale_fields(*, stale: bool = False) -> Dict[str, Any]:
    """空库视图的新鲜度字段：没有快照即没有所属期，状态记未知。"""
    return {
        "data_date": "",
        "data_lag_months": None,
        "data_lag_label": "",
        "stale": stale,
        "stale_state": STALE_EXPIRED if stale else STALE_UNKNOWN,
        "stale_limit_days": stale_limit_days(),
    }


def _lag_label(verdict: Mapping[str, Any]) -> str:
    """滞后文案：未知与样例数据不宣称滞后月数。"""
    if verdict["state"] == STALE_UNKNOWN:
        return "数据所属期未知"
    if verdict["state"] == STALE_DEMO:
        return ""
    lag = verdict["lag_months"]
    return f"数据滞后 {lag} 个月" if lag else ""


def _stale_fields(row: Mapping[str, Any], *, demo: bool = False) -> Dict[str, Any]:
    """视图共用的新鲜度字段：状态、所属期、滞后月数与提示语。"""
    verdict = staleness(row, demo=bool(demo))
    stale = not verdict["fresh"]
    return {
        "data_date": verdict["data_date"],
        "data_lag_months": verdict["lag_months"],
        "data_lag_label": _lag_label(verdict),
        "stale": stale,
        "stale_state": verdict["state"],
        "stale_limit_days": verdict["limit_days"],
        "message": message_for(
            stale=stale,
            snapshot_date=row.get("snapshot_date"),
            state=verdict["state"],
            lag_months=verdict["lag_months"],
        ),
    }


def _period_year(value: Any) -> Optional[int]:
    """期串（``202610`` / ``2026-10`` / ``2026Q3``）里的年份；读不出返回 ``None``。"""
    text = str(value or "").strip()[:4]
    return int(text) if len(text) == 4 and text.isdigit() else None


def _row_year(row: Mapping[str, Any]) -> Optional[int]:
    """这份快照的数据**自己所属**的年份；一处都读不出就返回 ``None``。

    只认数据的时间：数据所属期 → 主指标的最新期（与页头「数据截止」同一个定义）→
    全部序列里最大的期码 → 存下的逐数据集最新期。

    ``snapshot_date`` 是**写入**日，不是数据所属的年份：回填/重放一份往年数据的快照，
    写入日永远是今天，拿它锚年会把旧数据判成当前波窗口（回放 2019 年的快照得到 2026 年的
    结论，页面把那份旧读数说成「本轮」）。所以写入日不参与；年份读不出时由调用方按
    「未知」处理（:func:`kondratieff.undetermined`），不拿今天冒充。
    """
    year = _period_year(row.get(DATA_DATE_COLUMN))
    if year is None:
        # 「数据截止」与页头同一个定义（主指标的最新期）：社融那一路的发布月比真实所属期新，
        # 拿全部序列的最大值当锚年，会把四路真实所属期顶走——页头早就不这么算了。
        year = _period_year(_data_date(row.get("series") or ()))
    if year is not None:
        return year
    periods = [item.get("period_code") for item in row.get("series") or ()]
    stored = row.get(DATASET_PERIODS_KEY)
    if isinstance(stored, Mapping):
        periods.extend(stored.values())
    years = [item for item in (_period_year(value) for value in periods) if item is not None]
    return max(years) if years else None


def cycle_view(row: Mapping[str, Any], *, demo: bool = False) -> Dict[str, Any]:
    """``/macro/cycle`` 响应体：周期定位 + 九维指标 + 行业映射 + 逐数据集最新期。"""
    cycle = dict(row.get("cycle") or {}) or cycle_from_row(row)
    # 现算康波时按数据自己的年份锚定：默认年份是「今天」，旧快照会被当成本轮读数；
    # 年份读不出就不判定阶段（``undetermined``），不拿写入日或今天冒充。
    wave = dict(row.get("kondratiev") or {})
    if not wave:
        year = _row_year(row)
        wave = (
            kondratieff.judge(_values_from_row(row), year=year)
            if year is not None
            else kondratieff.undetermined()
        )
    indicators_rows = list(row.get("indicators") or [])
    periods = dataset_periods(row, demo=demo)
    return {
        "status": "ok" if indicators_rows else "empty",
        "demo": bool(demo or row.get("demo")),
        "snapshot_date": row.get("snapshot_date"),
        **_stale_fields(row, demo=demo),
        "as_of": row.get("updated_at"),
        "source": row.get("source") or "",
        "dataset_periods": periods,
        "cycle": cycle,
        "kondratiev": wave,
        "policy": dict(row.get("policy") or {}),
        "indicators": indicators_rows,
        "industry_map": list(row.get("industry_map") or []),
    }


def cycle_from_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """用库里存的象限 + 九维读数复原周期定位卡（不重新判定象限）。"""
    values = _values_from_row(row)
    cycle = clock.evaluate(values)
    quadrant = str(row.get("clock_quadrant") or "")
    phase = clock.PHASES.get(quadrant)
    if not phase:
        return cycle
    cycle.update(
        {
            "quadrant": quadrant,
            "subtitle": f"增长{phase['growth']} + 通胀{phase['inflation']}",
            "growth": phase["growth"],
            "inflation": phase["inflation"],
            "asset": phase["asset"],
            "sectors": phase["sectors"],
            "position": phase["position"],
            "phases": clock.phase_steps(quadrant),
            "conclusion": clock.conclusions(quadrant),
        }
    )
    return cycle


def stat_view(
    row: Mapping[str, Any], *, demo: bool = False, include_series: bool = True
) -> Dict[str, Any]:
    """``/macro/stat`` 响应体：直连清单 + 序列 + 九维指标。

    ``include_series`` 分开两种用途：落快照（``scheduler.stat_body``）必须留全量序列，
    内部重算 ``datasets`` 与回放都靠它；接口响应只要清单与指标，序列正文按
    2706 条、约 581 KB 的比例占满传输，故由调用方传 ``False`` 换成空列表。

    省的是**传输**：``series_rows`` 在进程内照旧要读出来（``datasets`` 为空时还得靠它
    重算清单），这里只决定回不回收进响应体。字段本身一律保留、只改值，
    调用方不会因字段消失而 ``KeyError``。
    """
    raw = dict(row.get("raw") or {})
    series_rows = list(row.get("series") or raw.get("series") or [])
    datasets = list(row.get("datasets") or raw.get("datasets") or [])
    if not datasets:
        datasets = nbs_api.dataset_counts(series_rows, demo=demo)
    view_row = {**dict(row), "series": series_rows}
    periods = dataset_periods(view_row, demo=demo)
    return {
        "status": "ok" if series_rows or row.get("indicators") else "empty",
        "demo": bool(demo or row.get("demo")),
        "snapshot_date": row.get("snapshot_date"),
        **_stale_fields(row, demo=demo),
        "as_of": row.get("updated_at"),
        "source": row.get("source") or "nbs",
        "dataset_periods": periods,
        "datasets": dataset_rows(datasets, periods, demo=demo),
        "total_rows": sum(int(item.get("count") or 0) for item in datasets),
        "series": series_rows if include_series else [],
        "indicators": list(row.get("indicators") or []),
        "errors": list(row.get("errors") or raw.get("errors") or []),
    }


def empty_cycle(message: str) -> Dict[str, Any]:
    """无任何快照时的响应：状态与提示都明说，不给数字。"""
    return {
        "status": "empty",
        "demo": False,
        "snapshot_date": None,
        **_empty_stale_fields(),
        "as_of": None,
        "source": "",
        "message": message,
        "dataset_periods": _empty_dataset_periods(),
        "cycle": {},
        "kondratiev": {},
        "policy": {},
        "indicators": [],
        "industry_map": [],
    }


def empty_stat(message: str, *, stale: bool = False) -> Dict[str, Any]:
    """无任何快照时的直连响应：清单保留、计数为 0，序列为空。"""
    return {
        "status": "empty",
        "demo": False,
        "snapshot_date": None,
        **_empty_stale_fields(stale=stale),
        "as_of": None,
        "source": "nbs",
        "message": message,
        "dataset_periods": _empty_dataset_periods(),
        "datasets": dataset_rows(nbs_api.dataset_counts([]), _empty_dataset_periods()),
        "total_rows": 0,
        "series": [],
        "indicators": [],
        "errors": [],
    }


def _empty_dataset_periods() -> Dict[str, Optional[str]]:
    """空库视图的逐数据集最新期：五项都在、值都是 ``None``（缺数不是缺字段）。"""
    return {key: None for key in nbs_api.DATASET_MAP}


def stale_fallback(row: Mapping[str, Any], message: str) -> Dict[str, Any]:
    """把上一快照原样回放，只改 ``stale`` 与提示语。"""
    view = dict(row)
    view["stale"] = True
    view["message"] = message
    return view


# ---------------------------------------------------------------------------
# W3：上游上下文（供 macro_analyst 注入）
# ---------------------------------------------------------------------------

def context_text(row: Mapping[str, Any]) -> str:
    """把周期定位结果压成一段可前置到 prompt 的中文上下文。"""
    cycle = dict(row.get("cycle") or {})
    wave = dict(row.get("kondratiev") or {})
    policy = dict(row.get("policy") or {})
    if not cycle and not wave:
        return ""
    day = row.get("snapshot_date") or ""
    lines = [
        f"【宏观周期定位】快照日 {day}（{row.get('data_date') or ''}）",
        f"康波长波：{wave.get('phase') or '—'}（{wave.get('window') or ''}）",
        f"投资时钟：{cycle.get('quadrant') or '—'}（{cycle.get('subtitle') or ''}），"
        f"资产偏好：{cycle.get('asset') or '—'}",
        f"政策取向：货币 {policy.get('monetary') or '—'} / 财政 {policy.get('fiscal') or '—'}"
        f"（{policy.get('tone') or ''}）",
    ]
    readings = [
        f"{item.get('label')} {item.get('display')}" for item in row.get("indicators") or []
    ]
    if readings:
        lines.append("宏观读数：" + "、".join(readings))
    if row.get("stale"):
        lines.append("注意：本快照为上一期回落值（stale=true）。")
    lag = data_lag_months(row)
    if lag:
        lines.append(f"数据所属期 {row.get('data_date') or '未知'}，滞后 {lag} 个月。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 时间与工具
# ---------------------------------------------------------------------------

def _today_date() -> date:
    """北京时间的今天：宿主时区是 UTC，直接用 ``date.today()`` 会在 08:00 前差一天。

    时区常量复用 :mod:`fusion.macro.scheduler` 里已有的 ``BUSINESS_TZ``，不另造一份。
    """
    return datetime.now(BUSINESS_TZ).date()


def _today() -> str:
    """北京时间的今天（ISO 日期串）；与 :func:`_today_date` 同一份口径。"""
    return _today_date().isoformat()


def _data_date(series: Sequence[Mapping[str, Any]]) -> str:
    """页头「数据截止」：取主指标（PMI）的最新期。

    旧口径取全部序列 ``period_code`` 的最大值，社融一路的发布月会把四路真实所属期盖住
    （``2026-04`` 盖住 ``2025-08``）。主指标当期没有数据时页头留空、前端显示「—」，
    不拿别的数据集的最新期顶上去冒充主指标。
    """
    periods = nbs_api.dataset_periods(series)
    return str(periods.get(PRIMARY_DATASET) or "")


def dataset_periods(row: Mapping[str, Any], *, demo: bool = False) -> Dict[str, Optional[str]]:
    """逐数据集最新期：本轮**有这个数据集的行**才用现算，没有就退回快照里存的那份。

    存的那份是写入时刻的事实，序列是同一份事实的原始形态；两者都在时以序列为准，
    免得一份旧快照的 ``dataset_periods`` 与它的 ``series`` 各说一套。

    判据**逐数据集**，不是「有序列就整表用现算」：``series`` 非空不等于五个数据集都采到了。
    部分回填/重放时可能只有 PMI 行存活，其余数据集在 ``series`` 里一条都没有——那几格的
    ``None`` 不是「这一轮没采到」的结论，而是「这一轮没有这些数据集的行」，该回落到存的
    上一次期数。

    反过来，**有行**的数据集里 ``nbs_api.dataset_periods`` 给出的 ``None`` 就是结论，不许
    回落：拿存的上一次期数顶上去，行与已入库条数是这一轮的、期列却是上一轮的，页头与
    直连清单一起说假话。

    ``dataset_states`` 里记着「本轮请求过、这一级没有值」的数据集给 :data:`DATASET_NO_VALUE_TEXT`：
    那也是结论，同样不许拿存的上一次期数冒充本轮读数。没有状态表（旧快照）或状态是
    「没请求过」时仍按上面的回落口径处理。
    """
    series = list(row.get("series") or [])
    computed = nbs_api.dataset_periods(series, demo=demo) if series else {}
    present = {str(item.get("dataset") or "") for item in series}
    stored = dict(row.get(DATASET_PERIODS_KEY) or {})
    states = dict(row.get(DATASET_STATES_KEY) or {})
    periods: Dict[str, Optional[str]] = {}
    for key in nbs_api.DATASET_MAP:
        # 演示样例是视觉稿钉死的整表口径，不按「这一轮有没有行」逐格裁。
        if demo or key in present:
            periods[key] = computed.get(key)
        elif states.get(key) == DATASET_STATE_NO_VALUE:
            # 本轮明确请求过、任何一级都没有值：这是结论，不许拿存的上一次期数顶上。
            periods[key] = DATASET_NO_VALUE_TEXT
        else:
            # 本轮没请求过（或旧快照没有状态）：沿用存的那份，None 表示仍然说不清。
            periods[key] = _period_text(stored.get(key))
    return periods


def source_stale_state(period: Any, today: Optional[date] = None) -> str:
    """该数据集最新期的三态：``fresh`` / ``stale`` / ``unknown``。

    读不出所属期（从没采到过、期串解析不出）是 ``unknown``，既不是 ``fresh`` 也不是
    ``stale``：一个从没采到过的数据集挂在页面上时，与健康数据集长得一样就是假读数。
    ``source_stale()`` 的既有口径（未知不标停更）不变，未知这一档只由本函数表达。
    """
    end = period_end(period)
    if end is None:
        return STALE_UNKNOWN
    reference = today or _today_date()
    months = (reference.year - end.year) * 12 + (reference.month - end.month)
    return STALE_EXPIRED if months > SOURCE_STALE_MONTHS else STALE_FRESH


def source_stale(period: Any, today: Optional[date] = None) -> bool:
    """该数据集的最新期是否已落后当月超过 :data:`SOURCE_STALE_MONTHS` 个月。

    读不出所属期按「不知道」处理：不标停更，也不宣称新鲜——这一档由
    :func:`source_stale_state` 的 ``unknown`` 表达，两套口径不许互相顶替。
    """
    return source_stale_state(period, today) == STALE_EXPIRED


def dataset_rows(
    datasets: Sequence[Mapping[str, Any]],
    periods: Mapping[str, Optional[str]],
    *,
    today: Optional[date] = None,
    demo: bool = False,
) -> List[Dict[str, Any]]:
    """直连清单逐行补上「最新期 + 是否停更」：两个字段都按数据集各自算。

    演示样例不判停更：它的期数是视觉稿钉死的固定样例（``2026-02``），按真实日历一比就
    全都成了「落后 9 个月」，页面会拿一排假告警盖住真正的口径。样例数据本身已有
    ``demo`` 标记，停更这一档留空。
    """
    rows: List[Dict[str, Any]] = []
    for item in datasets:
        key = str(item.get("key") or "")
        period = periods.get(key)
        rows.append(
            {
                **dict(item),
                "period": period,
                "source_stale": False if demo else source_stale(period, today),
                # 布尔那一列表达不了「未知」：从没采到过的数据集在这里与健康数据集同形，
                # 故逐行再给一个三态，读侧据此显示「未知」。
                SOURCE_STATE_KEY: STALE_DEMO if demo else source_stale_state(period, today),
            }
        )
    return rows


def _values_from_row(row: Mapping[str, Any]) -> Dict[str, float]:
    return indicators.indicator_values(row.get("indicators") or [])


def age_days(row: Mapping[str, Any], today: Optional[date] = None) -> Optional[int]:
    """快照日距今的天数；日期不可解析时返回 ``None``。"""
    raw = str(row.get("snapshot_date") or "")
    try:
        day = datetime.strptime(raw[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    return ((today or _today_date()) - day).days


_MONTH_PATTERN = re.compile(r"^(\d{4})[-/]?(\d{2})$")
_QUARTER_PATTERN = re.compile(r"^(\d{4})[BbQq]([1-4])$")
_YEAR_PATTERN = re.compile(r"^(\d{4})$")


def period_end(raw: Any) -> Optional[date]:
    """数据所属期 → 该期最后一天：``2026-04`` 记 4 月 30 日，季度与年同理。"""
    text_value = str(raw or "").strip()
    if not text_value:
        return None
    try:
        return datetime.strptime(text_value[:10], "%Y-%m-%d").date()
    except ValueError:
        pass
    match = _MONTH_PATTERN.match(text_value)
    if match and 1 <= int(match.group(2)) <= 12:
        return _month_end(int(match.group(1)), int(match.group(2)))
    match = _QUARTER_PATTERN.match(text_value)
    if match:
        return _month_end(int(match.group(1)), int(match.group(2)) * 3)
    match = _YEAR_PATTERN.match(text_value)
    if match:
        return _month_end(int(match.group(1)), 12)
    return None


def _month_end(year: int, month: int) -> Optional[date]:
    try:
        return date(year, month, calendar.monthrange(year, month)[1])
    except ValueError:
        return None


def data_age_days(row: Mapping[str, Any], today: Optional[date] = None) -> Optional[int]:
    """数据所属期（按期末）距今天数；读不出所属期返回 ``None``。"""
    end = period_end(row.get(DATA_DATE_COLUMN))
    if end is None:
        return None
    return ((today or _today_date()) - end).days


def data_lag_months(row: Mapping[str, Any], today: Optional[date] = None) -> Optional[int]:
    """数据所属期滞后月数（不足一个月记 0）；读不出所属期返回 ``None``。"""
    end = period_end(row.get(DATA_DATE_COLUMN))
    if end is None:
        return None
    reference = today or _today_date()
    months = (reference.year - end.year) * 12 + (reference.month - end.month)
    return max(0, months)


def stale_limit_days() -> int:
    """数据所属期允许落后的天数上限（``FUSION_MACRO_STALE_DAYS``）。"""
    return max(1, get_config().get_int("FUSION_MACRO_STALE_DAYS", DEFAULT_STALE_DAYS))


def staleness(row: Mapping[str, Any], today: Optional[date] = None, *, demo: bool = False) -> Dict[str, Any]:
    """按数据所属期判定新鲜度：显式标记 → 过期；读不出所属期 → 未知；其余比天数。"""
    lag = data_lag_months(row, today)
    limit = stale_limit_days()
    verdict: Dict[str, Any] = {
        "state": STALE_FRESH,
        "fresh": True,
        "data_date": str(row.get(DATA_DATE_COLUMN) or ""),
        "lag_months": lag,
        "limit_days": limit,
        "reason": "",
    }
    if demo or row.get("demo"):
        verdict.update({"state": STALE_DEMO, "reason": "demo"})
        return verdict
    if row.get("stale"):
        verdict.update({"state": STALE_EXPIRED, "fresh": False, "reason": "flag"})
        return verdict
    age = data_age_days(row, today)
    if age is None:
        verdict.update({"state": STALE_UNKNOWN, "fresh": False, "reason": "unknown_data_date"})
        return verdict
    if age > limit:
        verdict.update({"state": STALE_EXPIRED, "fresh": False, "reason": "data_date"})
    return verdict


def is_stale(row: Mapping[str, Any], today: Optional[date] = None) -> bool:
    """数据是否过期：未知所属期同样不算新鲜，只有明确判定新鲜才返回 ``False``。"""
    return not staleness(row, today)["fresh"]


def message_for(
    *,
    stale: bool,
    snapshot_date: Optional[str] = None,
    state: Optional[str] = None,
    lag_months: Optional[int] = None,
) -> str:
    """降级提示语：过期就说清是回落、滞后还是未知，不给出可用的新鲜语义。"""
    if not stale:
        return ""
    if state == STALE_UNKNOWN:
        return f"数据所属期未知，无法判定新鲜度（快照 {snapshot_date or '—'}），标注 stale=true"
    if lag_months:
        return f"数据滞后 {lag_months} 个月（快照 {snapshot_date or '—'}），标注 stale=true"
    return f"快照已过期，不作为最新读数使用（快照 {snapshot_date or '—'}），标注 stale=true"
