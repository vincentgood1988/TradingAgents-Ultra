"""选股精算快照落库：``fusion_picker_snapshot`` 的每日同步服务。

一行为「某交易日的某只股票」，列覆盖默认五策略用到的全部 17 个过滤键（价格、市盈率、
市净率、总市值、成交额、ST / 科创板 / 北交所标记、营收与净利两项同比、主力净流入、五日涨幅、
股息率、资产负债率与行业归属）。取数全部复用既有实现，本模块只负责拼行、整体替换与逐列
统计：

- 行情宽表：``fusion.picker.sources._default_spot_loader``，与选股侧同一份现价表；
- 估值三列：现价表有市盈率 / 市净率 / 总市值时直接用；降级到新浪等缺这三列的源时，
  按交易日从东财数据中心估值快照（``RPT_VALUEANALYSIS_DET``）补齐；
- 营收 / 净利同比：``fetch_performance_snapshot``（akshare 业绩报表）；
- 主力净流入：``fetch_fund_flow_snapshot``（同花顺个股资金流）；
- 资产负债率与股息率：``fetch_ratio_snapshot``。前者走东财数据中心资产负债表
  （akshare ``stock_zcfz_em`` → ``RPT_DMSK_FN_BALANCE``，实测响应字段是 ``DEBT_ASSET_RATIO``，
  akshare 映射成中文列「资产负债率」），后者走东财分红送配表（``stock_fhps_em`` →
  ``RPT_SHAREBONUS_DET``，实测响应字段是 ``DIVIDENT_RATIO``，akshare 映射成
  「现金分红-股息率」；该值是小数的分红率，既有实现已折算成百分数）；
- 五日涨幅：先读本地 ``fusion_daily_kline`` 的 ``pct_chg`` 连乘，不拿收盘价反推；本地
  覆盖不到的代码再按腾讯日K补（最近 6 个前复权收盘价，只用于最新交易日），两条都
  失败或非最新交易日才留空；
- 行业归属：``fusion_industry_member`` 反查，一只股票所属的多个板块名按「、」拼接；行业表
  由 ``scripts/sync_industry_map.py`` 维护，本模块只读不写，读取时区分「表缺失」与「表为空」。

写入按 ``trade_date`` 整体替换（先删该日、再批量插入），同一天重跑行数不变。任一列整列为空
时该列照写 ``NULL``，但返回值会点名；不允许静默成功，也不因为某一列没取到就整日不落库。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from sqlalchemy import text

from fusion import db
from fusion.picker.base import as_number, normalize_symbol, pick_value
from fusion.picker.fin_snapshot import (
    fetch_five_day_returns_tencent,
    fetch_fund_flow_snapshot,
    fetch_performance_snapshot,
    fetch_valuation_snapshot,
)
from fusion.picker.industry_map_store import load_industry_map
from fusion.picker.sources import fetch_five_day_returns_local, fetch_ratio_snapshot
from fusion.trading_days import is_trade_day, normalize_trade_date, resolve_trade_date

logger = logging.getLogger(__name__)

#: 任务类型名（底座任务类型注册表里的键）；本卡按需求书固定用这个名字。
TASK_TYPE = "picker_snapshot_sync"

TABLE = "fusion_picker_snapshot"

#: 单个事务最多写入的行数；分批写入后峰值只与批大小有关，与当日总行数无关。
BATCH_SIZE = 500

#: 一次同步写入的全部数据列（``id`` 自增，不在写入列里）。
COLUMNS: Sequence[str] = (
    "trade_date",
    "symbol",
    "name",
    "industry",
    "price",
    "pe",
    "pb",
    "market_cap",
    "amount",
    "pct_chg_5d",
    "is_st",
    "is_star",
    "is_bse",
    "revenue_yoy",
    "profit_yoy",
    "debt_ratio",
    "dividend_yield",
    "fund_flow",
    "created_at",
)

#: 落库后要逐列统计非空行数的列：``trade_date`` / ``symbol`` 必填，不参与缺列判定。
DATA_COLUMNS: Sequence[str] = (
    "name",
    "industry",
    "price",
    "pe",
    "pb",
    "market_cap",
    "amount",
    "pct_chg_5d",
    "is_st",
    "is_star",
    "is_bse",
    "revenue_yoy",
    "profit_yoy",
    "debt_ratio",
    "dividend_yield",
    "fund_flow",
)

#: ``LOCAL_FILTER_KEYS`` 全集 → 本表承担该键的列。逐列核验收据按这张表给出 17 项。
FILTER_COLUMNS: Dict[str, str] = {
    "max_price": "price",
    "min_price": "price",
    "max_pe": "pe",
    "max_pb": "pb",
    "max_market_cap": "market_cap",
    "min_market_cap": "market_cap",
    "min_amount": "amount",
    "exclude_st": "is_st",
    "exclude_star": "is_star",
    "exclude_bse": "is_bse",
    "营收同比增长": "revenue_yoy",
    "净利润同比增长": "profit_yoy",
    "主力净流入": "fund_flow",
    "区间涨幅": "pct_chg_5d",
    "股息率": "dividend_yield",
    "资产负债率": "debt_ratio",
    "industries": "industry",
}

#: 建表语句：与 ``sql/init.sql`` 和 ``api.database.PickerSnapshotDB`` 同一份列定义。
DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_picker_snapshot (
        id             INTEGER NOT NULL AUTO_INCREMENT,
        trade_date     VARCHAR(10) NOT NULL,
        symbol         VARCHAR(10) NOT NULL,
        name           VARCHAR(80),
        industry       TEXT,
        price          REAL,
        pe             REAL,
        pb             REAL,
        market_cap     REAL,
        amount         REAL,
        pct_chg_5d     REAL,
        is_st          BOOL NOT NULL,
        is_star        BOOL NOT NULL,
        is_bse         BOOL NOT NULL,
        revenue_yoy    REAL,
        profit_yoy     REAL,
        debt_ratio     REAL,
        dividend_yield REAL,
        fund_flow      REAL,
        created_at     DATETIME(6) NOT NULL,
        PRIMARY KEY (id),
        UNIQUE KEY `uq_picker_snapshot_symbol_day` (`symbol`, `trade_date`),
        KEY `idx_picker_snapshot_day` (`trade_date`)
    )
    """,
)

#: 科创板代码段：688xxx。
STAR_PREFIXES: Tuple[str, ...] = ("688",)

#: 北交所代码段：4 / 8 开头的存量与精选层代码，以及 920 新段。
BSE_PREFIXES: Tuple[str, ...] = ("4", "8", "920")

STATUS_SUCCESS = "success"
STATUS_PARTIAL = "partial"
STATUS_EMPTY = "empty"
STATUS_SKIPPED = "skipped"
STATUS_ERROR = "error"

#: 北京时间固定 UTC+8，判定「今天是不是交易日」不能跟容器时区走。
_CST = timezone(timedelta(hours=8))


def ensure_schema(engine: Any = None) -> Any:
    """建选股快照表；同一引擎只下发一次。"""
    return db.ensure_schema(DDL, engine=engine)


def _records(table: Any) -> List[Dict[str, Any]]:
    """把 DataFrame / 行字典列表统一成行字典列表；拿不到行就返回空表。"""
    if table is None:
        return []
    to_dict = getattr(table, "to_dict", None)
    if callable(to_dict):
        try:
            rows = to_dict("records")
        except Exception:
            return []
        return [dict(row) for row in rows if isinstance(row, Mapping)]
    if isinstance(table, Mapping):
        return [dict(table)]
    if isinstance(table, (list, tuple)):
        return [dict(row) for row in table if isinstance(row, Mapping)]
    return []


def _china_today() -> str:
    """北京时间当天，``YYYY-MM-DD``。"""
    return datetime.now(_CST).date().isoformat()


def _industry_text_by_symbol(mapping: Mapping[str, Iterable[str]]) -> Dict[str, str]:
    """``{板块名: {代码}}`` → ``{代码: "板块A、板块B"}``，多板块一个都不丢。"""
    boards: Dict[str, Set[str]] = {}
    for board, codes in mapping.items():
        name = str(board or "").strip()
        if not name:
            continue
        for raw in codes or ():
            code = normalize_symbol(raw)
            if code:
                boards.setdefault(code, set()).add(name)
    return {code: "、".join(sorted(names)) for code, names in boards.items()}


def _load_spot_rows() -> Any:
    """全市场现价宽表：与选股侧同一个入口、同一份字段执行器。"""
    from fusion.picker.sources import _default_spot_loader

    return _default_spot_loader()


def _load_source(name: str, getter: Any) -> Tuple[Any, str]:
    """取一个可选源；失败收敛成空表并留一条告警，不拖垮整日落库。"""
    try:
        return getter(), ""
    except Exception as exc:  # noqa: BLE001 - 单源失败只影响对应列
        logger.warning("选股快照的%s取数失败：%s: %s", name, type(exc).__name__, exc)
        return {}, f"{name}取数失败（{type(exc).__name__}）"


def _load_industry_source(
    engine: Any = None,
) -> Tuple[Mapping[str, Iterable[str]], str, str]:
    """读行业成分股映射，并把「表缺失」「表为空」与读取失败区分开。

    返回 ``(映射, 状态, 回执)``，状态取 ``ok`` / ``missing`` / ``empty`` / ``error``。
    表不存在与表存在但没有行必须给出不同回执，不能都收敛成一句「没读到」。
    """
    try:
        target = engine if engine is not None else db.get_engine()
        with target.begin() as conn:
            if not db.table_exists(conn, INDUSTRY_MEMBER_TABLE):
                return (
                    {},
                    "missing",
                    f"行业成分股映射表 {INDUSTRY_MEMBER_TABLE} 不存在（表缺失），"
                    "industry 整列为空",
                )
            total = int(
                conn.execute(
                    text(f"SELECT COUNT(*) FROM {INDUSTRY_MEMBER_TABLE}")
                ).scalar()
                or 0
            )
        if not total:
            return (
                {},
                "empty",
                f"行业成分股映射表 {INDUSTRY_MEMBER_TABLE} 存在但表为空（表为空），"
                "industry 整列为空",
            )
        mapping = load_industry_map(engine=engine)
    except Exception as exc:  # noqa: BLE001 - 读不到行业表只影响 industry 列
        logger.warning("选股快照的行业映射读取失败：%s: %s", type(exc).__name__, exc)
        return (
            {},
            "error",
            f"行业成分股映射读取失败（{type(exc).__name__}），industry 整列为空",
        )
    if not mapping:
        return (
            {},
            "empty",
            f"行业成分股映射表 {INDUSTRY_MEMBER_TABLE} 有 {total} 行但没有可解析映射"
            "（表为空），industry 整列为空",
        )
    return mapping, "ok", ""


#: 估值三列在现价表里的候选列名；降级到新浪时三列都不存在。
VALUATION_SPOT_KEYS: Dict[str, Tuple[str, ...]] = {
    "pe": ("市盈率-动态", "市盈率"),
    "pb": ("市净率",),
    "market_cap": ("总市值",),
}

#: 行业成分股映射表；本模块只读，建表与灌数由 ``scripts/sync_industry_map.py`` 负责。
INDUSTRY_MEMBER_TABLE = "fusion_industry_member"


def _prefer(
    primary: Optional[float],
    fallback: Optional[float],
    counts: Dict[str, Dict[str, int]],
    column: str,
    primary_source: str,
    fallback_source: str,
) -> Optional[float]:
    """主源有值记主源，否则用补源；两者都无值返回 ``None``，由调用方落 ``NULL``。"""
    if primary is not None:
        counts[column][primary_source] = counts[column].get(primary_source, 0) + 1
        return primary
    if fallback is not None:
        counts[column][fallback_source] = counts[column].get(fallback_source, 0) + 1
    return fallback


def _count(
    counts: Dict[str, Dict[str, int]], column: str, source: str, value: Any
) -> Any:
    """按来源累加一列的有效读数；``None`` 不计入。"""
    if value is not None:
        counts[column][source] = counts[column].get(source, 0) + 1
    return value


#: 来源标签的固定顺序：主源在前、补源在后，不随首行命中顺序漂移。
SOURCE_ORDER: Tuple[str, ...] = (
    "spot",
    "datacenter",
    "local",
    "tencent_kline",
    "network",
    "performance",
    "ratio",
    "fund_flow",
    "industry_map",
)


def _source_label(counts: Mapping[str, int]) -> str:
    """一列实际用到的来源：``spot+datacenter`` / ``local+tencent_kline`` / ``none``。"""
    labels = [source for source in SOURCE_ORDER if counts.get(source)]
    labels.extend(
        source for source, count in counts.items() if count and source not in SOURCE_ORDER
    )
    return "+".join(labels) if labels else "none"


def _spot_missing_valuation(spot: Sequence[Mapping[str, Any]]) -> bool:
    """现价表是否至少有一只股票缺估值读数；整表都有值时不必再打补源接口。"""
    for item in spot:
        for keys in VALUATION_SPOT_KEYS.values():
            if as_number(pick_value(item, keys)) is None:
                return True
    return False


def _build_rows(
    day: str,
    spot: Sequence[Mapping[str, Any]],
    performance: Mapping[str, Mapping[str, Any]],
    fund_flow: Mapping[str, Any],
    ratio: Mapping[str, Mapping[str, Any]],
    five_day: Mapping[str, Any],
    five_day_tencent: Mapping[str, Any],
    valuation: Mapping[str, Mapping[str, Any]],
    industries: Mapping[str, str],
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, int]]]:
    """按现价表的股票列表拼出整日快照；同一代码只保留第一行。

    估值三列与五日涨幅都按「主源优先、补源补缺」逐值取值，并记录每列实际的来源。
    """
    rows: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    counts: Dict[str, Dict[str, int]] = {name: {} for name in DATA_COLUMNS}
    for item in spot:
        code = normalize_symbol(pick_value(item, ("代码", "股票代码")))
        if not code or code in seen:
            continue
        seen.add(code)
        name = str(pick_value(item, ("名称", "股票简称")) or "").strip()
        perf = performance.get(code) or {}
        ratio_row = ratio.get(code) or {}
        valuation_row = valuation.get(code) or {}

        pe = _prefer(
            as_number(pick_value(item, VALUATION_SPOT_KEYS["pe"])),
            as_number(valuation_row.get("pe")),
            counts,
            "pe",
            "spot",
            "datacenter",
        )
        pb = _prefer(
            as_number(pick_value(item, VALUATION_SPOT_KEYS["pb"])),
            as_number(valuation_row.get("pb")),
            counts,
            "pb",
            "spot",
            "datacenter",
        )
        market_cap = _prefer(
            as_number(pick_value(item, VALUATION_SPOT_KEYS["market_cap"])),
            as_number(valuation_row.get("market_cap")),
            counts,
            "market_cap",
            "spot",
            "datacenter",
        )
        pct_chg_5d = _prefer(
            as_number(five_day.get(code)),
            as_number(five_day_tencent.get(code)),
            counts,
            "pct_chg_5d",
            "local",
            "tencent_kline",
        )

        price = as_number(pick_value(item, ("最新价", "现价")))
        amount = as_number(pick_value(item, ("成交额",)))
        is_st = bool("ST" in name.upper() or "退" in name)
        is_star = code.startswith(STAR_PREFIXES)
        is_bse = code.startswith(BSE_PREFIXES)
        revenue_yoy = as_number(perf.get("revenue_yoy"))
        profit_yoy = as_number(perf.get("profit_yoy"))
        debt_ratio = as_number(ratio_row.get("debt_ratio"))
        dividend_yield = as_number(ratio_row.get("dividend"))
        fund_flow_value = as_number(fund_flow.get(code))
        industry = industries.get(code)

        _count(counts, "name", "spot", name or None)
        _count(counts, "industry", "industry_map", industry)
        _count(counts, "price", "spot", price)
        _count(counts, "amount", "spot", amount)
        _count(counts, "is_st", "spot", is_st)
        _count(counts, "is_star", "spot", is_star)
        _count(counts, "is_bse", "spot", is_bse)
        _count(counts, "revenue_yoy", "performance", revenue_yoy)
        _count(counts, "profit_yoy", "performance", profit_yoy)
        _count(counts, "debt_ratio", "ratio", debt_ratio)
        _count(counts, "dividend_yield", "ratio", dividend_yield)
        _count(counts, "fund_flow", "fund_flow", fund_flow_value)

        rows.append(
            {
                "trade_date": day,
                "symbol": code,
                "name": name or None,
                "industry": industry,
                "price": price,
                "pe": pe,
                "pb": pb,
                "market_cap": market_cap,
                "amount": amount,
                "pct_chg_5d": pct_chg_5d,
                "is_st": is_st,
                "is_star": is_star,
                "is_bse": is_bse,
                "revenue_yoy": revenue_yoy,
                "profit_yoy": profit_yoy,
                "debt_ratio": debt_ratio,
                "dividend_yield": dividend_yield,
                "fund_flow": fund_flow_value,
            }
        )
    return rows, counts



def _insert_statement() -> str:
    names = db.quote_columns(COLUMNS)
    placeholders = ", ".join(f":{name}" for name in COLUMNS)
    return f"INSERT INTO {TABLE} ({names}) VALUES ({placeholders})"


def replace_day(day: str, rows: Sequence[Mapping[str, Any]], engine: Any = None) -> int:
    """按交易日整体替换：先删该日，再按 ``BATCH_SIZE`` 分批插入；返回实际写入行数。

    删除与第一批插入在同一事务里，中途失败不会留下空日；任一批失败只回滚该批并抛错，
    已提交的批次不回滚，异常前会记下真实的已提交行数。
    """
    target = ensure_schema(engine=engine)
    stamp = datetime.now(timezone.utc)
    payload = []
    for row in rows:
        item = {name: row.get(name) for name in COLUMNS}
        item["created_at"] = stamp
        payload.append(item)
    batches = [payload[start : start + BATCH_SIZE] for start in range(0, len(payload), BATCH_SIZE)] or [[]]
    written = 0
    try:
        for index, batch in enumerate(batches):
            with target.begin() as conn:
                if index == 0:
                    conn.execute(
                        text(f"DELETE FROM {TABLE} WHERE trade_date = :trade_date"),
                        {"trade_date": day},
                    )
                if batch:
                    conn.execute(text(_insert_statement()), batch)
            written += len(batch)
    except Exception:
        logger.error("交易日 %s 快照写入失败：已提交 %d 行，失败批次已回滚", day, written)
        raise
    return written


def column_counts(day: str, engine: Any = None) -> Dict[str, int]:
    """某交易日落库后逐列的非空行数（含 ``rows`` 总行数）。"""
    target = ensure_schema(engine=engine)
    selects = ", ".join(f"COUNT(`{name}`) AS `{name}`" for name in DATA_COLUMNS)
    row = db.fetch_one(
        f"SELECT COUNT(*) AS total, {selects} FROM {TABLE} WHERE trade_date = :trade_date",
        {"trade_date": day},
        engine=target,
    ) or {}
    counts = {"rows": int(row.get("total") or 0)}
    counts.update({name: int(row.get(name) or 0) for name in DATA_COLUMNS})
    return counts


def _payload(
    status: str,
    *,
    day: str = "",
    snapshot_rows: int = 0,
    written_rows: int = 0,
    counts: Optional[Mapping[str, int]] = None,
    missing: Sequence[str] = (),
    sources: Optional[Mapping[str, str]] = None,
    industry_status: str = "",
    message: str = "",
) -> Dict[str, Any]:
    """任务回执：状态、快照/落库行数、逐列读数、缺失列与取数来源。"""
    values = dict(counts or {})
    return {
        "task_type": TASK_TYPE,
        "status": status,
        "trade_date": day,
        "snapshot_rows": int(snapshot_rows),
        "written_rows": int(written_rows),
        "columns": {name: int(values.get(name) or 0) for name in DATA_COLUMNS},
        "filter_counts": {
            key: int(values.get(column) or 0) for key, column in FILTER_COLUMNS.items()
        },
        "missing_columns": list(missing),
        "column_sources": (
            {name: str(sources.get(name) or "none") for name in DATA_COLUMNS}
            if sources is not None
            else {}
        ),
        "industry_status": industry_status,
        "message": message,
    }


def sync_day(
    trade_date: Any = None,
    engine: Any = None,
    *,
    spot_rows: Any = None,
    performance: Optional[Mapping[str, Mapping[str, Any]]] = None,
    fund_flow: Optional[Mapping[str, Any]] = None,
    ratio: Optional[Mapping[str, Mapping[str, Any]]] = None,
    five_day: Optional[Mapping[str, Any]] = None,
    five_day_tencent: Optional[Mapping[str, Any]] = None,
    valuation: Optional[Mapping[str, Mapping[str, Any]]] = None,
    industry_map: Optional[Mapping[str, Iterable[str]]] = None,
) -> Dict[str, Any]:
    """同步一个交易日的全市场选股快照；取不到的列照写 ``NULL`` 并在回执里点名。

    参数除 ``trade_date`` / ``engine`` 外都可注入，便于离线复跑与用例断言；不传就按
    既有实现取数。现价表为空时保留该日既有数据，不删表。
    现价表降级到新浪等缺估值列的源时，按交易日从东财数据中心补；本地日线覆盖不到的
    五日涨幅按腾讯日K补。两条补源都失败才留 ``NULL``。
    """
    if trade_date is None:
        day = normalize_trade_date(resolve_trade_date(None))
    else:
        day = normalize_trade_date(trade_date)
    if not day:
        return _payload(STATUS_ERROR, message=f"交易日无法解析：{trade_date!r}，未落库")

    warnings: List[str] = []
    try:
        spot = _records(spot_rows if spot_rows is not None else _load_spot_rows())
    except Exception as exc:  # noqa: BLE001 - 现价表失败时保留该日既有数据
        logger.warning("选股快照的现价表取数失败：%s: %s", type(exc).__name__, exc)
        return _payload(
            STATUS_ERROR,
            day=day,
            message=f"现价表取数失败（{type(exc).__name__}），保留既有数据：{exc}",
        )
    if not spot:
        return _payload(STATUS_EMPTY, day=day, message="现价表为空，未落库（保留该日既有数据）")

    symbols: List[str] = []
    for item in spot:
        code = normalize_symbol(pick_value(item, ("代码", "股票代码")))
        if code and code not in symbols:
            symbols.append(code)

    if performance is None:
        performance, warning = _load_source("业绩快照", fetch_performance_snapshot)
        warnings.append(warning)
    if fund_flow is None:
        fund_flow, warning = _load_source("资金流快照", fetch_fund_flow_snapshot)
        warnings.append(warning)
    if ratio is None:
        ratio, warning = _load_source("比率快照", fetch_ratio_snapshot)
        warnings.append(warning)
    if five_day is None:
        five_day, warning = _load_source(
            "本地五日涨幅", lambda: fetch_five_day_returns_local(symbols, day, engine=engine)
        )
        warnings.append(warning)

    # 五日涨幅补源：本地覆盖不到的代码走腾讯日K（只提供最近 6 个交易日）。
    five_day = dict(five_day or {})
    five_day_tencent = (
        dict(five_day_tencent or {}) if five_day_tencent is not None else None
    )
    gap_codes = [code for code in symbols if code not in five_day]
    if five_day_tencent is None and gap_codes:
        latest_day = normalize_trade_date(resolve_trade_date(None))
        if latest_day and day != latest_day:
            warnings.append(
                f"腾讯日K只提供 {latest_day} 最近交易日，{day} 不回填"
            )
        else:
            five_day_tencent, warning = _load_source(
                "腾讯日K",
                lambda: fetch_five_day_returns_tencent(gap_codes, day),
            )
            warnings.append(warning)
            if not five_day_tencent:
                warnings.append("五日涨幅腾讯补源失败：腾讯日K未取到数")

    # 估值补源：现价表缺任意一列估值读数时，按交易日整表补齐。
    if valuation is None:
        if _spot_missing_valuation(spot):
            valuation, warning = _load_source(
                "估值快照", lambda: fetch_valuation_snapshot(day)
            )
            warnings.append(warning)
            if not valuation:
                warnings.append("估值补源失败：东财数据中心未取到数")
        else:
            valuation = {}
    valuation = dict(valuation or {})

    if industry_map is None:
        industry_map, industry_status, warning = _load_industry_source(engine)
        warnings.append(warning)
    else:
        industry_status = "ok" if industry_map else "empty"
        if not industry_map:
            warnings.append("行业成分股映射为空（注入），industry 整列为空")

    industries = _industry_text_by_symbol(industry_map or {})
    rows, source_counts = _build_rows(
        day,
        spot,
        performance or {},
        fund_flow or {},
        ratio or {},
        five_day,
        five_day_tencent or {},
        valuation,
        industries,
    )
    written = replace_day(day, rows, engine=engine)
    counts = column_counts(day, engine=engine)
    missing = [name for name in DATA_COLUMNS if not counts.get(name)]
    sources = {
        name: _source_label(source_counts.get(name) or {}) for name in DATA_COLUMNS
    }
    notes = [item for item in warnings if item]
    if missing:
        notes.append(f"整列为空：{','.join(missing)}")
    status = STATUS_PARTIAL if (missing or notes) else STATUS_SUCCESS
    if written != len(rows):
        status = STATUS_PARTIAL
        notes.append(f"写入行数 {written} 与拼出行数 {len(rows)} 不一致")

    source_notes: List[str] = []
    filled = [
        column
        for column in ("pe", "pb", "market_cap")
        if (source_counts.get(column) or {}).get("datacenter")
    ]
    if filled:
        source_notes.append(f"估值补源：东财数据中心（{','.join(filled)}）")
    if (source_counts.get("pct_chg_5d") or {}).get("tencent_kline"):
        source_notes.append("五日涨幅补源：腾讯日K")

    return _payload(
        status,
        day=day,
        snapshot_rows=len(rows),
        written_rows=written,
        counts=counts,
        missing=missing,
        sources=sources,
        industry_status=industry_status,
        message="；".join(notes + source_notes)[:500],
    )



def run_daily(
    trade_date: Any = None,
    engine: Any = None,
    *,
    spot_rows: Any = None,
    performance: Optional[Mapping[str, Mapping[str, Any]]] = None,
    fund_flow: Optional[Mapping[str, Any]] = None,
    ratio: Optional[Mapping[str, Mapping[str, Any]]] = None,
    five_day: Optional[Mapping[str, Any]] = None,
    five_day_tencent: Optional[Mapping[str, Any]] = None,
    valuation: Optional[Mapping[str, Mapping[str, Any]]] = None,
    industry_map: Optional[Mapping[str, Iterable[str]]] = None,
) -> Dict[str, Any]:
    """定时任务体：交易日同步整日快照，非交易日返回 ``skipped`` 并写明原因。"""
    if trade_date is None:
        day = _china_today()
        if not is_trade_day(day):
            return _payload(STATUS_SKIPPED, day=day, message=f"{day} 非交易日，跳过")
        day = normalize_trade_date(resolve_trade_date(None)) or day
    else:
        day = normalize_trade_date(trade_date)
        if not day:
            return _payload(STATUS_ERROR, message=f"交易日无法解析：{trade_date!r}")
        if not is_trade_day(day):
            return _payload(STATUS_SKIPPED, day=day, message=f"{day} 非交易日，跳过")
    try:
        return sync_day(
            day,
            engine=engine,
            spot_rows=spot_rows,
            performance=performance,
            fund_flow=fund_flow,
            ratio=ratio,
            five_day=five_day,
            five_day_tencent=five_day_tencent,
            valuation=valuation,
            industry_map=industry_map,
        )
    except Exception as exc:  # noqa: BLE001 - 任务体失败只写回执，不向调度器抛异常
        logger.exception("选股快照同步失败：%s", exc)
        return _payload(STATUS_ERROR, day=day, message=f"同步失败（{type(exc).__name__}）：{exc}")


def register(registry: Any = None) -> Any:
    """把 ``picker_snapshot_sync`` 登记进底座任务类型注册表（导入本模块时自动执行一次）。"""
    if registry is None:
        import scheduler as base_scheduler

        registry = base_scheduler
    registry.register_task_handler(TASK_TYPE, run_daily)
    return registry


register()
