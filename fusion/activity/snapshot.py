"""资金活跃度快照（``fusion_activity_snapshot``）：涨跌停 / 融资融券 / 换手率三项指标。

三组读数各由一个取数通道产出：某一组失败只丢那一组，已取到的读数照常落库，缺了哪几项在
结果体的 ``missing`` / ``errors`` 里点名；三组全部取不到才回落上一份快照。

**库里的快照是全市场一份，不按用户分。** 三项读数（涨跌停家数、融资融券余额、全市场换手率
均值）本来就与用户无关，所以表里没有 ``user_id`` 列：唯一键是 ``(scope, trade_date, symbol)``，
``scope`` 恒为 :data:`MARKET_SCOPE`，读路径一律按它取值，端点不再按用户过滤。老库里按用户各存
一份的行由 :func:`migrate` 折成一行（同 ``(trade_date, symbol)`` 只留最新那行）。

- 部分成功 → 落库已有读数并置 ``partial=true``，缺项逐条列进 ``missing``；
- 三组全部失败 → 返回**上一份快照**并置 ``stale=true``，不返回空值、不填 0、不伪造数字；
- 本地一份快照都没有 → ``status=empty``，各项留空（``None``）并明说原因；
- ``demo=true`` → 内置样例现算，不读库、不写库、不联网。

额度口径：

- 涨跌停取 ``stock_zt_pool_em`` 与 ``stock_zt_pool_dtgc_em`` 两个池的当日家数与连板分布；
- 融资融券先取整市场汇总（``macro_china_market_margin_sh`` 与 ``macro_china_market_margin_sz``），
  汇总不可用时退到沪深明细（``stock_margin_detail_sse`` / ``stock_margin_detail_szse``）按标的加总；
  两档都统一到**元**（明细金额的换算只在 :func:`_detail_amount_to_yuan` 一处）；
  融资余额按 T+1 披露，当日未披露时取不晚于当日最近一期并在 ``missing`` 里标出滞后自然日数
  （披露日读不出来时标「滞后未知」，不冒充当日披露），不把整组判死；
  环比用上一份快照的融资余额算，没有上一份则为空；
- 换手率取全市场个股换手率的算术均值（传 ``symbol`` 时改取单只标的），按
  同花顺 → 东方财富 → 腾讯 → 新浪 四级降级链逐级取数（见 :data:`TURNOVER_CHAIN`），
  任一级拿到同口径读数即停；前面几级失败而最终出数时写一条「换手率降级」说明，
  四级全失败才抛 ``DataUnavailable``。同花顺一级只出单只读数：全市场口径下它拿不到同口径
  数据（见 :func:`_turnover_ths`），按口径红线放弃，所以全市场同步实际由后三级之一出数；
  近 5 日均值由库内最近 5 个交易日的读数求得，不足 5 日按已有交易日求均值。
- 换手率的**身份键**是「六位代码补零 + 归一化中文名」：同一只票在多个源里自动合并，同号不同所
  靠中文名分开；名称缺失时退化成六位代码单键，并在返回值里留痕（见 :func:`_rate_key` /
  :func:`_distinct_rates`）。交易所标记只用来解析身份，不参与拼键。

底座 ``cn_akshare_provider.get_zt_pool()`` 原样保留（``data_collector`` 与
``social_media_analyst`` 仍在消费），本模块按同一 akshare 接口另取一份结构化结果。
"""

from __future__ import annotations

import json
import logging
import math
from datetime import date
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, NewType, Optional, Sequence, Tuple

import requests

from fusion import db
from fusion.picker.sources import exchange_marker_for, normalize_code
from fusion.trading_days import normalize_trade_date, resolve_trade_date

logger = logging.getLogger(__name__)

TABLE = "fusion_activity_snapshot"

#: 近 N 个交易日求换手率均值。
MA_WINDOW = 5

#: 三项指标落库字段（顺序即出参与测试口径）。
FIELDS: Sequence[str] = (
    "limit_up_count",
    "limit_down_count",
    "lianban_dist",
    "margin_balance",
    "short_balance",
    "margin_change_pct",
    "turnover_rate",
    "turnover_ma5",
)

COLUMNS: Sequence[str] = ("scope", "trade_date", "symbol", *FIELDS, "stale", "created_at")

SOURCE = "akshare"
SOURCE_DOWN = "资金数据源不可用"
#: 一份快照都没有时的说明：同步由每日定时任务负责，用户端没有也**不该**有手动同步入口，
#: 所以这里说清「数据什么时候会来」，不叫人去做一件做不到的事。
NO_SNAPSHOT = "暂无资金活跃度数据，每日 16:30 定时同步后生成"
SYMBOL_UNNORMALIZED = "标的代码归一化失败，这一份按全市场口径读写"
#: ``record`` 在归一化失败时把说明挂在返回行上；``build`` 把它提成一条缺项留痕。
SYMBOL_NOTE_KEY = "symbol_note"
#: 归一化失败时在缺项清单里点名的项名。
SYMBOL_NOTE_ITEM = "标的代码归一化失败"
SYMBOL_MISSING = "这只标的本次没取到读数；库里的快照是全市场口径，不能拿来顶替单只标的"
LIVE_OFF = "实采开关未开启，未发起外部请求"
PARTIAL = "部分指标取数失败，已取到的读数照常落库"
#: 只在不 partial 时用：那时除换手率软降级以外没有任何缺项，三项指标确实都有读数。
DEGRADED_NOTE = "读数已由备用数据源接管，三项指标齐全"

#: 取数通道返回体里的软缺失键：条目形如 ``{"item": ..., "error": ...}``，通道自己不带
#: ``step``；由 ``collect`` 提到结果体的 ``missing`` 时补上 ``step``。
MISSING_KEY = "_missing"

#: 每个读数字段的中文名：缺项要按字段点名，不能只说「partial」。
FIELD_LABELS: Mapping[str, str] = {
    "limit_up_count": "涨停家数",
    "limit_down_count": "跌停家数",
    "lianban_dist": "连板分布",
    "margin_balance": "融资余额",
    "short_balance": "融券余额",
    "margin_change_pct": "融资余额环比",
    "turnover_rate": "换手率",
    "turnover_ma5": "换手率 5 日均值",
}

#: 依赖上一份快照才有的派生读数：没有前值时为空属正常，不参与「缺项」点名。
DERIVED_FIELDS = frozenset({"margin_change_pct"})

#: 每项读数由哪些字段承载：整组为空即视为该项没有读数。
STEP_FIELDS: Mapping[str, Sequence[str]] = {
    "limit_up_down": ("limit_up_count", "limit_down_count", "lianban_dist"),
    "margin": ("margin_balance", "short_balance", "margin_change_pct"),
    "turnover": ("turnover_rate", "turnover_ma5"),
}


def judged_fields(names: Iterable[str]) -> List[str]:
    """本组真正参与缺项判定的字段：派生读数（``DERIVED_FIELDS``）拿不到属正常，不参与判定。

    「整组为空」的分母必须是过滤后的字段数，否则带派生字段的组（:data:`STEP_FIELDS` 的
    ``margin``）永远凑不满，整组为空的处理分支就成了死代码。新增组一律走这里取分母。
    """
    return [name for name in names if name not in DERIVED_FIELDS]


#: 融资融券两档通道：(akshare 方法, 市场)。汇总档是市场级口径，明细档按标的加总。
MARGIN_AGGREGATE: Sequence[Tuple[str, str]] = (
    ("macro_china_market_margin_sh", "沪市"),
    ("macro_china_market_margin_sz", "深市"),
)
MARGIN_DETAIL: Sequence[Tuple[str, str]] = (
    ("stock_margin_detail_sse", "沪市"),
    ("stock_margin_detail_szse", "深市"),
)

#: 明细金额列的单位系数：按端点**声明**，不靠数值猜。实测（akshare 1.19.1，2026-10-27）
#: 沪深两所的明细金额都是元，故默认 1.0；镜像源若按亿元出数，把对应市场改成 1e8（亿元 / 元）
#: 即可，换算点仍然只有 :func:`_detail_amount_to_yuan` 一处。猜口径的代价是余额差 8 个数量级，
#: 所以这里只认声明。
DETAIL_UNIT_FACTORS: Dict[str, float] = {"沪市": 1.0, "深市": 1.0}
#: 单个市场的明细金额合计不可能低于该值（10 亿元）。低于它说明单位或口径与声明不符
#: （亿元出数漏乘、数据被截断成小页），判该档不可用，绝不把可疑数字写进库。
DETAIL_MIN_MARKET_TOTAL = 1e9
#: 可选列（融券余额）的量级门槛：融券整体比融资小两个量级，用同一门槛会把「确实偏小」
#: 误判成「单位错了」；这里只拦明显不可能的量级。
DETAIL_MIN_OPTIONAL_TOTAL = 1e7

#: 正式表的列定义；迁移用的临时新表与它同列，只有表名不同。
_TABLE_BODY = """
        id                INTEGER NOT NULL AUTO_INCREMENT,
        scope             VARCHAR(191) NOT NULL DEFAULT 'market',
        trade_date        VARCHAR(191) NOT NULL,
        symbol            VARCHAR(191) NOT NULL DEFAULT '',
        limit_up_count    INTEGER,
        limit_down_count  INTEGER,
        lianban_dist      TEXT,
        margin_balance    REAL,
        short_balance     REAL,
        margin_change_pct REAL,
        turnover_rate     REAL,
        turnover_ma5      REAL,
        stale             INTEGER DEFAULT 0,
        created_at        TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6),
        PRIMARY KEY (id),
        UNIQUE(scope, trade_date, symbol)
    """

#: 快照口径：全市场一份共享。唯一键的第一列就是它，读路径一律按它过滤。
MARKET_SCOPE = "market"

#: 唯一键里的 symbol 取空串表示全市场口径：唯一约束对 NULL 不去重（多行 NULL 可以共存），
#: 只有空串才真正挡住「同一天两行全市场」。
MARKET_SYMBOL = ""

#: 迁移用的四步：备份表、临时新表（保留不删的是备份表，临时表只是过渡）。
BACKUP_TABLE = "_fusion_activity_snapshot_bak"
TEMP_TABLE = "_fusion_activity_snapshot_new"

DATE_INDEX = "idx_activity_date"

#: 迁移第一步：整表快照到备份表。备份表迁移后保留不删，留着人工回滚。
_BACKUP_DDL = f"CREATE TABLE IF NOT EXISTS {BACKUP_TABLE} AS SELECT * FROM fusion_activity_snapshot"


#: 迁移搬数据的列（含自增主键与创建时间，搬完 id 不变）。
COPY_COLUMNS: Sequence[str] = ("scope", "trade_date", "symbol", *FIELDS, "stale", "id", "created_at")


def _copy_source(legacy: Sequence[str] = ()) -> str:
    """旧表的取数表达式：``scope`` 恒为全市场口径，旧行没有 ``symbol`` 列时补空串。

    列名逐个走 :func:`db.quote_ident`：这张表的列名（``rank`` 之类）撞上 MySQL 8 保留字时，
    裸写就是 1064；``scope`` / ``symbol`` 那两项是字面量别名表达式，不套引号。

    ``legacy`` 是迁移前表上真有的列：没有 ``symbol`` 列的老库（两元唯一键那一版）按全市场
    口径补空串；``user_id`` 不在 :data:`COPY_COLUMNS` 里，按用户分的那一维随迁移一并消失。
    """
    present = {str(name) for name in legacy}
    parts: List[str] = []
    for name in COPY_COLUMNS:
        if name == "scope":
            parts.append(f"'{MARKET_SCOPE}' AS scope")
        elif name == "symbol" and name not in present:
            parts.append(f"'{MARKET_SYMBOL}' AS symbol")
        else:
            parts.append(db.quote_ident(name))
    return ", ".join(parts)


#: 正式表的建表语句。
_TABLE_DDL = f"""
    CREATE TABLE IF NOT EXISTS fusion_activity_snapshot ({_TABLE_BODY})
    """


def _temp_table_ddl() -> str:
    """迁移用的临时新表：同列同约束，只换表名（正式表还没删，不能同名）。"""
    return _TABLE_DDL.replace(TABLE, TEMP_TABLE, 1)


def _date_index(table: str = TABLE) -> str:
    """快照按（口径, 交易日）查：语句由建索引入口统一下发，不带 ``IF NOT EXISTS``。"""
    return db.create_index_sql(table, DATE_INDEX, ("scope", "trade_date"))


DDL: Sequence[str] = (_TABLE_DDL, _date_index())


class DataUnavailable(RuntimeError):
    """取数通道拿不到可信读数：交由上层回落到上一份快照。"""


class TurnoverLevelSkipped(DataUnavailable):
    """本级按口径红线主动跳过（不是取数失败）：不写降级说明，只留 INFO 日志。

    全市场口径下同花顺一级永远走这一条：它只有逐只报价与指数口径。把它记成「降级」会让每轮
    全市场同步都带一条降级说明，掩盖真正的取数失败。
    """


#: 允许由上一档降级的异常：数据不可用 + 预期内的网络 / 解析类异常。
#: ``OSError`` 覆盖 requests 的连接错误、超时与重置（``ConnectionError`` / ``Timeout`` 都是它的子类），
#: ``json.JSONDecodeError`` 覆盖「接口返回 HTML 错误页却被当 JSON 解析」。
#: ``requests.RequestException`` 一并点名：它本身就继承 ``IOError``（= ``OSError``）。
#: ``requests`` 侧的 ``JSONDecodeError`` 自 2.27 起同时继承 ``RequestException`` 与
#: ``json.JSONDecodeError``（实测 2.34.2 的 MRO 两者都在），无论它落在哪一支都被这一族覆盖；
#: 各条取数通道仍把 ``.json()`` 包成 ``DataUnavailable`` 并带上原因，不靠异常族去猜。
#: ``KeyError`` / ``AttributeError`` / ``TypeError`` 这类**列名或属性改名**造成的编程错误
#: 不在此列：它们必须冒泡成 ``collect`` 的 step failure，不能被压成软缺失。
DEGRADABLE_ERRORS: Tuple[type, ...] = (
    DataUnavailable,
    OSError,
    requests.RequestException,
    json.JSONDecodeError,
)


# ---------------------------------------------------------------------------
# 建表与读写
# ---------------------------------------------------------------------------

def ensure_schema(engine: Any = None) -> Any:
    """建表、补齐口径列与索引：老库在这里被迁到「全市场一份」的形态。

    顺序是「先建表（只建表）→ 迁移 → 再建索引」：老表上没有 ``scope`` 列，索引建在它上面
    就是 ``no such column``。三句话都幂等，重复调用不会重复建。
    """
    target = db.ensure_schema((_TABLE_DDL,), engine=engine)
    migrate(engine=target)
    return db.ensure_schema(DDL, engine=target)


def _table_columns(conn: Any, table: str) -> List[str]:
    return db.column_names(conn, table)


def _table_exists(conn: Any, table: str) -> bool:
    return db.table_exists(conn, table)


def _count_rows(conn: Any, table: str) -> int:
    row = conn.exec_driver_sql(f"SELECT COUNT(*) FROM {table}").fetchone()
    return int(row[0]) if row else 0


def _distinct_rows(conn: Any, table: str, key: str) -> int:
    """按 ``key`` 去重后的行数：``COUNT(DISTINCT a, b)`` 不是 MySQL 支持的写法，走派生表。"""
    row = conn.exec_driver_sql(
        f"SELECT COUNT(*) FROM (SELECT 1 FROM {table} GROUP BY {key}) AS kept"
    ).fetchone()
    return int(row[0]) if row else 0


def migrate(engine: Any = None) -> Dict[str, Any]:
    """把老库迁到「全市场一份」的形态（旧库的约束改不了，只能建新表搬数据）。

    四步全在一个事务里：备份 → 建临时新表 → 拷数据 → 删旧表改临时表名。

    拷数据按 ``(trade_date, symbol)`` **折行**：老库两元键那一版没有 ``symbol`` 列，全部按全市场
    口径补空串；三元键那一版按用户各存一份，同一交易日同一个 symbol 会有多行。新唯一键
    ``(scope, trade_date, symbol)`` 装不下这些重复，折叠规则是**留 id 最大的那一行**（最新写入
    的那份读数）。这是唯一一处会丢行的迁移：折掉几行必须写进返回值与日志，不许静默。

    行数不变量变成「新表行数 = 老库里不同的 (trade_date, symbol) 个数」，不等就抛异常让事务
    回滚，绝不带着多丢或少丢的形态改完。幂等：``scope`` 列已在就直接返回，不改数据、不再备份。
    备份表保留不删，留着人工回滚；它保留迁移前的全部行（含将被折掉的）。
    """
    target = db.ensure_schema((_TABLE_DDL,), engine=engine)
    with target.begin() as conn:
        before = _count_rows(conn, TABLE)
        columns = _table_columns(conn, TABLE)
        if "scope" in columns:
            return {
                "applied": False,
                "before": before,
                "after": before,
                "merged": 0,
                "backup": BACKUP_TABLE if _table_exists(conn, BACKUP_TABLE) else "",
            }
        legacy = "symbol" in columns
        # 折叠前先算好「应该剩几行」：不按 (trade_date, symbol) 去重的老库永远过不了这一步。
        key = "trade_date, symbol" if legacy else "trade_date"
        kept = _distinct_rows(conn, TABLE, key)
        conn.exec_driver_sql(_BACKUP_DDL)
        conn.exec_driver_sql(f"DROP TABLE IF EXISTS {TEMP_TABLE}")
        conn.exec_driver_sql(_temp_table_ddl())
        conn.exec_driver_sql(
            f"INSERT INTO {TEMP_TABLE} ({db.quote_columns(COPY_COLUMNS)}) "
            f"SELECT {_copy_source(columns)} FROM {TABLE} "
            f"WHERE id IN (SELECT MAX(id) FROM {TABLE} GROUP BY {key})"
        )
        conn.exec_driver_sql(f"DROP TABLE {TABLE}")
        conn.exec_driver_sql(f"ALTER TABLE {TEMP_TABLE} RENAME TO {TABLE}")
        db.rebuild_index(conn, TABLE, DATE_INDEX, ("scope", "trade_date"))
        after = _count_rows(conn, TABLE)
        if after != kept:
            raise RuntimeError(
                f"换手率快照迁移行数不等：按 (trade_date, symbol) 去重后应剩 {kept} 行，"
                f"新表 {after} 行，已回滚"
            )
    report = {
        "applied": True,
        "before": before,
        "after": after,
        "merged": before - after,
        "backup": BACKUP_TABLE,
    }
    print(
        f"[{TABLE}] 迁移完成：旧表 {before} 行 → 新表 {after} 行"
        f"（折叠 {before - after} 行同口径重复），备份表 {BACKUP_TABLE}"
    )
    logger.info(
        "[%s] 迁移完成：旧表 %s 行 → 新表 %s 行，折叠 %s 行", TABLE, before, after, before - after
    )
    return report


def set_engine(engine: Any) -> None:
    """注入引擎（测试或独立进程使用）；传 None 回到底座引擎。"""
    db.set_engine(engine)


def _symbol_key(symbol: Any = None) -> Tuple[str, str]:
    """把标的代码归一成库里的 symbol 值：``(symbol, 留痕)``。

    归一化只认 :func:`fusion.picker.sources.normalize_code` 这一份（它整串六位才算数），
    本模块不再写第二份。归一不了返回空串 —— 空串就是全市场口径，第二个返回值带一句说明，
    免得把「用户填的代码认不出」悄悄当成「要看全市场」。
    """
    text = str("" if symbol is None else symbol).strip()
    if not text:
        return MARKET_SYMBOL, ""
    code = normalize_code(text)
    if code:
        return code, ""
    return MARKET_SYMBOL, f"{SYMBOL_UNNORMALIZED}（原值 {text}）"


def load(trade_date: str, engine: Any = None, symbol: Any = None) -> Optional[Dict[str, Any]]:
    """读某交易日某个口径的快照；无记录返回 ``None``。``symbol`` 缺省读全市场。"""
    ensure_schema(engine=engine)
    key, _ = _symbol_key(symbol)
    row = db.fetch_one(
        f"SELECT * FROM {TABLE} WHERE scope = :scope AND trade_date = :trade_date "
        "AND symbol = :symbol",
        {"scope": MARKET_SCOPE, "trade_date": str(trade_date), "symbol": key},
        engine=engine,
    )
    return _row_to_dict(row) if row else None


def load_latest(engine: Any = None, symbol: Any = None) -> Optional[Dict[str, Any]]:
    """取该口径最近一份快照；空库返回 ``None``。``symbol`` 缺省读全市场。

    口径恒为 :data:`MARKET_SCOPE`：库里只有全市场一份，读的人是谁都不改变结果。
    """
    ensure_schema(engine=engine)
    key, _ = _symbol_key(symbol)
    row = db.fetch_one(
        f"SELECT * FROM {TABLE} WHERE scope = :scope AND symbol = :symbol "
        "ORDER BY trade_date DESC LIMIT 1",
        {"scope": MARKET_SCOPE, "symbol": key},
        engine=engine,
    )
    return _row_to_dict(row) if row else None


def load_history(
    before: str,
    window: int = MA_WINDOW,
    engine: Any = None,
    symbol: Any = None,
) -> List[float]:
    """取 ``before`` 之前最近 ``window`` 个交易日、**同一口径**的换手率读数，新 → 旧。"""
    ensure_schema(engine=engine)
    key, _ = _symbol_key(symbol)
    rows = db.fetch_all(
        f"SELECT turnover_rate FROM {TABLE} WHERE scope = :scope AND symbol = :symbol "
        "AND turnover_rate IS NOT NULL AND trade_date < :before "
        "ORDER BY trade_date DESC LIMIT :limit",
        {
            "scope": MARKET_SCOPE,
            "symbol": key,
            "before": str(before),
            "limit": max(1, int(window)),
        },
        engine=engine,
    )
    values: List[float] = []
    for row in rows:
        number = _number(row.get("turnover_rate"))
        if number is not None:
            values.append(number)
    return values


def save(row: Mapping[str, Any], engine: Any = None) -> Dict[str, Any]:
    """按 ``(scope, trade_date, symbol)`` 唯一键写入一行并回读；``symbol`` 缺省为空串。

    ``scope`` 只认 :data:`MARKET_SCOPE`：库里只有全市场一份，传别的口径也不会被当成另一个维度
    存起来（多写一列只多一种读不到的行）。
    """
    day = str(row.get("trade_date") or "")
    if not day:
        raise ValueError("trade_date 不能为空")
    ensure_schema(engine=engine)
    key, _ = _symbol_key(row.get("symbol"))
    dist = row.get("lianban_dist")
    payload: Dict[str, Any] = {
        "scope": MARKET_SCOPE,
        "trade_date": day,
        "symbol": key,
        "limit_up_count": row.get("limit_up_count"),
        "limit_down_count": row.get("limit_down_count"),
        "lianban_dist": None if dist is None else db.dump_json(dist),
        "margin_balance": row.get("margin_balance"),
        "short_balance": row.get("short_balance"),
        "margin_change_pct": row.get("margin_change_pct"),
        "turnover_rate": row.get("turnover_rate"),
        "turnover_ma5": row.get("turnover_ma5"),
        "stale": 1 if row.get("stale") else 0,
        "created_at": row.get("created_at") or db.now_iso(),
    }
    db.execute(db.upsert_sql(TABLE, COLUMNS), payload, engine=engine)
    stored = load(day, engine=engine, symbol=key)
    return stored or payload


def record(
    *,
    trade_date: str,
    values: Dict[str, Any],
    engine: Any = None,
    symbol: Optional[str] = None,
) -> Dict[str, Any]:
    """把一轮成功读数落库：换手率均值按库内历史现算，成功写入的快照一律 ``stale=0``。

    ``symbol`` 是这个口径的标的代码：不传或传空即全市场，与单只各占一行、互不覆盖。

    现算出来的 ``turnover_ma5`` 直接回写进传进来的 ``values``（形参即被就地更新的字典），
    让落库行与响应体读的是同一组值，不会出现「库里有均值、响应里没值」；现算不出均值
    （既无当日换手率也无历史）时才用通道直接给的均值。
    传非 dict 的映射时在副本上算，不改调用方对象。
    """
    readings = values if isinstance(values, dict) else dict(values)
    key, note = _symbol_key(symbol)
    rate = _number(readings.get("turnover_rate"))
    computed = turnover_average(trade_date, rate, engine=engine, symbol=key)
    if computed is None:
        computed = _number(readings.get("turnover_ma5"))  # 现算不出均值时才用通道直接给的值
    readings["turnover_ma5"] = computed
    row = {name: readings.get(name) for name in FIELDS}
    row.update(
        {
            "trade_date": str(trade_date),
            "symbol": key,
            "stale": 0,
        }
    )
    stored = save(row, engine=engine)
    if note:
        # 归一化失败按全市场写，但必须让调用方看见：这个字段随返回值往上走，落到响应体的缺项里。
        logger.warning("%s：%s", SYMBOL_UNNORMALIZED, note)
        stored[SYMBOL_NOTE_KEY] = note
    return stored


def turnover_average(
    trade_date: str,
    current: Optional[float],
    window: int = MA_WINDOW,
    engine: Any = None,
    symbol: Any = None,
) -> Optional[float]:
    """当日读数 + 库内同口径最近若干个交易日的读数求均值；一日读数都没有则返回 ``None``。"""
    series: List[float] = []
    if current is not None:
        series.append(float(current))
    series.extend(
        load_history(trade_date, window=max(1, window - 1), engine=engine, symbol=symbol)
    )
    series = series[: max(1, window)]
    if not series:
        return None
    return round(sum(series) / len(series), 2)


# ---------------------------------------------------------------------------
# 取数通道
# ---------------------------------------------------------------------------

def _akshare_provider() -> Any:
    """底座 ``cn_akshare`` provider 实例：复用 ``interface`` 的进程级注册表。

    每次 ``build_default_registry()`` 都会重造整套 provider（tdx / wencai 各带一个
    ``requests.Session``）；用 ``interface._registry`` 里那一个实例，连续两次取数拿到的
    就是同一个 provider，不再每个请求新建一轮会话。
    """
    from tradingagents.dataflows.interface import _registry

    provider = _registry.get("cn_akshare")
    if provider is None:
        raise DataUnavailable("cn_akshare provider 未注册")
    return provider


def _akshare() -> Any:
    """底座的 akshare 访问器。"""
    return _akshare_provider()._ak()


def _akshare_available(method: str) -> bool:
    """运行环境的 akshare 是否真有这个方法；没有就直接记缺失，不发起请求。"""
    try:
        accessor = _akshare()
    except Exception:
        return False
    return callable(getattr(accessor, method, None))


def _akshare_call(method: str, **kwargs: Any) -> Any:
    """经底座 ``cn_akshare`` provider 的 akshare 入口取数，复用其进程级请求锁。

    接口在这里现取现判：:func:`_require_interface` 与真正调用之间 provider 可能被换掉或降级，
    默认值缺省不了的 ``getattr`` 会抛 ``AttributeError``（编程错误族，不在降级族里），
    于是「少个接口只降一级」的约定会被打破成整组硬失败。这里把「取不到可调用入口」
    统一翻译成 :class:`DataUnavailable`，与 :func:`_require_interface` 的报错同口径。
    """
    from tradingagents.dataflows.providers.cn_akshare_provider import AKSHARE_CALL_LOCK

    if not _akshare_available(method):
        raise DataUnavailable(f"当前 akshare 无 {method} 接口")
    accessor = _akshare()
    with AKSHARE_CALL_LOCK:
        # 取到锁之后再确认一次：检查与实际调用之间 provider 可能被换掉 / 降级
        loader = getattr(accessor, method, None)
        if not callable(loader):
            raise DataUnavailable(f"当前 akshare 无 {method} 接口")
        return loader(**kwargs)


def fetch_limit_up_down(trade_date: str, **_: Any) -> Dict[str, Any]:
    """涨跌停：两个池的当日家数 + 涨停池连板分布。"""
    compact = str(trade_date).replace("-", "")
    up = _akshare_call("stock_zt_pool_em", date=compact)
    down = _akshare_call("stock_zt_pool_dtgc_em", date=compact)
    if _is_empty(up) and _is_empty(down):
        raise DataUnavailable("涨跌停池当日无任何返回，按取数失败处理")
    return {
        "limit_up_count": _row_count(up),
        "limit_down_count": _row_count(down),
        "lianban_dist": _lianban_dist(up),
    }


def _require_interface(method: str) -> None:
    if not _akshare_available(method):
        raise DataUnavailable(f"当前 akshare 无 {method} 接口")


def _sum_two_markets(parts: Mapping[str, Any], tier: str) -> Tuple[float, Optional[float], List[str]]:
    """沪深合计：融资余额缺任一家就不拼半份，融券余额缺一家则整体留空并说明缺谁。"""
    missing_balance = [market for market, item in parts.items() if item[0] is None]
    if missing_balance:
        raise DataUnavailable(f"{tier}缺{'、'.join(missing_balance)}融资余额")
    balance = round(sum(float(item[0]) for item in parts.values()), 2)
    missing_short = [market for market, item in parts.items() if item[1] is None]
    short = None if missing_short else round(sum(float(item[1]) for item in parts.values()), 2)
    return balance, short, missing_short


def _margin_from_aggregate(trade_date: str) -> Tuple[float, Optional[float], List[str], Optional[int]]:
    """整市场汇总通道：沪深两市市场级融资 / 融券余额（元），并给出披露滞后交易日数。

    最新一期早于目标日属正常（T+1 披露 + 数据源滞后）：照用最近一期，把滞后天数带出去；
    只有「连一行可用披露行都没有」才判该档不可用，不因为滞后把整组打死。
    """
    parts: Dict[str, Any] = {}
    lag: Optional[int] = 0
    for method, market in MARGIN_AGGREGATE:
        _require_interface(method)
        record, disclosed = _margin_row(_akshare_call(method), trade_date)
        if record is None:
            raise DataUnavailable(f"{method} 没有不晚于 {trade_date} 的披露行")
        parts[market] = (
            _number(_pick(record, ("融资余额",))),
            _number(_pick(record, ("融券余额",))),
        )
        current = _lag_days(disclosed, trade_date)
        if current is None:
            lag = None  # 任一市场披露日读不出来：整体滞后保守判为未知，后面不会被覆盖
        elif lag is not None:
            lag = max(lag, current)
    balance, short, missing_short = _sum_two_markets(parts, "汇总通道")
    return balance, short, missing_short, lag


def _detail_amount_to_yuan(series: Any, market: str, *, required: bool = True) -> Optional[float]:
    """明细金额列加总并归一到元；列缺失或整列为空返回 ``None``。

    换算点只有这一处：明细表按标的出数，元 / 亿元两种形态都在这里对齐到元，
    再交给 :func:`_sum_two_markets` 与汇总档混算。

    单位按 :data:`DETAIL_UNIT_FACTORS` 里该市场的声明换算（默认 1.0 = 元），不做数值猜测；
    换算完之后再校验量级：低于 :data:`DETAIL_MIN_MARKET_TOTAL`（10 亿元）说明声明与实际出数
    不符（漏乘 1e8、或数据被截断成小页）。``required=True``（融资余额这一列）时判该档不可用；
    ``required=False``（融券余额这类可留空的列）只记 warning 并留空，不连累能用的主读数。
    """
    try:
        raw = list(series)
    except TypeError:
        return None
    usable = [value for value in (_number(item) for item in raw) if value is not None]
    if not usable:
        return None
    factor = float(DETAIL_UNIT_FACTORS.get(market, 1.0))
    raw_total = round(sum(usable), 2)
    total = round(raw_total * factor, 2)
    floor = DETAIL_MIN_MARKET_TOTAL if required else DETAIL_MIN_OPTIONAL_TOTAL
    if abs(total) < floor:
        logger.warning(
            "%s明细金额原始合计 %g × 系数 %g = %g 元，低于合理量级（%g）",
            market,
            raw_total,
            factor,
            total,
            floor,
        )
        if not required:
            return None
        raise DataUnavailable(
            f"{market}明细金额原始合计 {raw_total:g} × 系数 {factor:g} = {total:g} 元，"
            "低于合理量级，单位或口径与声明不符"
        )
    return total


def _margin_from_detail(trade_date: str) -> Tuple[float, Optional[float], List[str], Optional[int]]:
    """沪深明细通道：当日明细按标的加总并归一到元，沪市明细没有融券余额列故该项留空。

    滞后恒为 0：明细接口按日期查询，返回的就是 ``trade_date`` 那一期的明细；当日未披露时源给
    空表，本档直接判不可用（``_is_empty`` 分支），不存在「拿旧一期顶当期」的情况。
    """
    compact = str(trade_date).replace("-", "")
    parts: Dict[str, Any] = {}
    for method, market in MARGIN_DETAIL:
        _require_interface(method)
        frame = _akshare_call(method, date=compact)
        if _is_empty(frame):
            raise DataUnavailable(f"{method} 当日无明细返回")
        columns = list(getattr(frame, "columns", []))
        parts[market] = (
            _detail_amount_to_yuan(frame["融资余额"], market) if "融资余额" in columns else None,
            _detail_amount_to_yuan(frame["融券余额"], market, required=False)
            if "融券余额" in columns
            else None,
        )
    balance, short, missing_short = _sum_two_markets(parts, "明细通道")
    return balance, short, missing_short, 0


def fetch_margin(trade_date: str, previous: Optional[Mapping[str, Any]] = None, **_: Any) -> Dict[str, Any]:
    """融资融券：沪深合计的融资 / 融券余额（元）与融资余额环比。

    先走整市场汇总；汇总档不可用时退到沪深明细，并把降级这件事写进 ``_missing``。
    余额按 T+1 披露，最新一期早于目标日时照用最近一期并标出滞后交易日数（不判该组死）。
    两档都拿不到时**不判该步失败**，把缺项写进 ``_missing``，涨跌停与换手率读数不受影响。
    滞后与降级也都进 ``_missing``：结果体只有这一条点名通道，不新开字段、不改表结构。
    只有预期内的降级异常（``DEGRADABLE_ERRORS``）才降到下一档；列名 / 属性改名这类编程
    错误直接冒泡，由 ``collect`` 记成该步失败。
    """
    attempts: List[Dict[str, str]] = []
    totals: Optional[Tuple[float, Optional[float], List[str], Optional[int]]] = None
    used_tier = ""
    for tier, reader in (
        ("融资融券汇总通道", _margin_from_aggregate),
        ("融资融券明细通道", _margin_from_detail),
    ):
        try:
            totals = reader(trade_date)
            used_tier = tier
            break
        except DEGRADABLE_ERRORS as exc:
            logger.warning("%s不可用：%s: %s", tier, type(exc).__name__, exc)
            attempts.append({"item": tier, "error": f"{type(exc).__name__}: {exc}"})
    if totals is None:
        return {MISSING_KEY: attempts}
    balance, short, missing_short, lag = totals
    missing: List[Dict[str, str]] = []
    for attempt in attempts:
        missing.append({"item": attempt["item"], "error": f"{attempt['error']}，改用{used_tier}出数"})
    if lag is None:
        missing.append(
            {"item": "融资余额披露", "error": "披露日不可解析，无法确认该期早于目标日，滞后未知"}
        )
    elif lag:
        missing.append(
            {"item": "融资余额披露", "error": f"T+1 披露，最新一期落后目标日 {lag} 个自然日，取最近可用一期"}
        )
    if missing_short:
        missing.append(
            {"item": "融券余额", "error": f"{used_tier}缺{'、'.join(missing_short)}融券余额列，融券项留空"}
        )
    prev_balance = _number((previous or {}).get("margin_balance"))
    change = round((balance - prev_balance) / prev_balance * 100, 2) if prev_balance else None
    return {
        "margin_balance": balance,
        "short_balance": short,
        "margin_change_pct": change,
        MISSING_KEY: missing,
    }


# ---------------------------------------------------------------------------
# 换手率：四级降级链（同花顺 → 东方财富 → 腾讯 → 新浪）
#
# 目标口径只有一个：当日**全市场个股**「换手率」的算术平均。某一级只能给别的口径时
# （指数换手率、抽样均值），不许静默顶替全市场读数，宁可整级放弃交给下一级。
# 写法与 ``fusion/sector/heat.py::run_chain`` 同一套：逐级 try、预期内的降级异常 / 空数据 /
# 缺字段都降级到下一级、每级打 WARNING、全挂抛汇总异常，不另造框架。
#
# 2026-10-28 本机实测（同一交易日，全市场家数约 5576）：
#   同花顺    逐只报价桥 hs_<代码> 200，换手率在 items 的 1968584；列表页 q.10jqka.com.cn 401（缺 hexin-v）
#   东方财富  akshare 的 spot_em 走 82.push2.eastmoney.com/api/qt/clist/get，连接层被对端掐断
#   腾讯      proxy.finance.qq.com 排行榜 200，换手率字段 hsl，5576 只 → 均值 3.1577
#   新浪      Market_Center.getHQNodeData 200，换手率字段 turnoverratio，56 页 5575 只 → 均值 3.1573
# ---------------------------------------------------------------------------

#: 各级的来源代号（返回体 ``turnover_source`` 用）与中文名（日志与降级说明用）。
TURNOVER_LABELS: Mapping[str, str] = {
    "ths": "同花顺",
    "eastmoney": "东方财富",
    "tencent": "腾讯",
    "sina": "新浪",
}

#: 通道返回体里记「这次读数来自哪一级」的键；端点侧读同一份 ``values`` 透出给前端。
TURNOVER_SOURCE_KEY = "turnover_source"

#: 软降级说明的条目名：前几级失败、最终由后面某一级出数时写这一条进 ``_missing``。
TURNOVER_DEGRADED = "换手率降级"

#: 去重留痕的条目名：读数还在，但「这次均值是按什么口径认只的」必须让调用方看到。
#: 缺名称依据时同号不同所只能退回交易所标记兜底，这件事不能只留在 WARNING 日志里。
TURNOVER_NAME_BASIS = "换手率去重缺名称依据"

#: 只有「去重缺名称依据」时的提示语开头：读数还是原源给的，不是换源，别借用换源那句。
NAME_BASIS_NOTE = "换手率读数照常，认只依据让了一步"

#: 换手率的两类软降级条目：**都**留痕进 ``_missing``、都**不算**缺读数（读数在）。
#: 判定（:func:`_is_turnover_degraded`）、横幅（:func:`degraded_message`）与 partial 判定共用
#: 这一份，不各写一套 —— 少一处就会让其中一类退化成「只落日志」。
TURNOVER_SOFT_ITEMS = (TURNOVER_DEGRADED, TURNOVER_NAME_BASIS)

#: 全市场口径的家数下限（实测全 A 约 5576 只）。分页被截断时手里只有抽样，那样的均值不是
#: 「全市场均值」，按口径红线判该级失败，不拿抽样顶替全市场读数。
TURNOVER_MIN_UNIVERSE = 3000

#: 可用换手率至少要占取到行数的这个比例：行在但换手率缺一大片时，均值同样是抽样口径。
#: 实测三源都在 99% 以上（腾讯 5576/5576、新浪 5569/5575、东财约 99%）。
TURNOVER_MIN_USABLE_RATIO = 0.8

#: 降级说明里单条原因的长度上限：东财的异常自带整条 URL，原样塞进 message 会把读数盖住；
#: 完整原因仍写 WARNING 日志。
TURNOVER_REASON_MAX = 120
#: 整条降级说明的上限：四级全挂时要能按链序装下每条原因，又不能让 message 变成一整页。
TURNOVER_NOTE_MAX = 520

HTTP_HEADERS: Mapping[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}
HTTP_TIMEOUT = 20.0

#: 同花顺逐只报价桥：``hs_`` 前缀对沪深京一律通用，换手率在 ``items`` 的 ``1968584``。
THS_QUOTE_URL = "https://d.10jqka.com.cn/v6/realhead/hs_{code}/defer/last.js"
#: 同花顺逐只报价桥返回的代码字段（``"5"``）与换手率字段。
THS_CODE_FIELD = "5"
THS_TURNOVER_FIELD = "1968584"

#: 腾讯：全市场走排行榜（分页取全量），单只走报价串（``~`` 分隔的第 38 位是换手率）。
TENCENT_RANK_URL = "https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList"
TENCENT_RANK_APPVER = "11.17.0"
TENCENT_RANK_PAGE = 200
TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q="
TENCENT_TURNOVER_INDEX = 38
#: 翻页上限：全 A 约 5576 只按 200 行一页只需 28 页，取 40 页（8000 行）留余量。``total`` 由
#: 对端给，翻页数必须封顶，否则一个异常大的 ``total`` 会变成一轮请求风暴；封顶也是最坏耗时的
#: 上界（页数 × :data:`HTTP_TIMEOUT`）。``total`` 超出上限能装下的行数时直接按「取不满」拒绝。
TENCENT_MAX_PAGES = 40

#: 新浪全市场列表：``num`` 实测上限 100（再多也只回 100 行），换手率字段 ``turnoverratio``。
SINA_RANK_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php"
    "/Market_Center.getHQNodeData"
)
SINA_PAGE_SIZE = 100
#: 翻页上限：全 A 约 5576 只按 100 行一页只需 56 页，取 80 页留余量；封顶同时是最坏耗时的上界。
SINA_MAX_PAGES = 80
SINA_HEADERS: Mapping[str, str] = {**HTTP_HEADERS, "Referer": "https://finance.sina.com.cn"}


#: 带交易所标记的原始标的入参：``000001.SH`` / ``sh600000`` / ``600000SH`` / ``SH.600000``。
#: 与「规整后的六位代码」是两个不同的东西 —— 标记只在原始形态上可见，剥掉就再也分不出来，
#: 所以两者的类型分开写（:func:`_exchange_symbol` 只收这一种）。
#: 注意它是 ``NewType``：运行时就是 ``str``，不做任何校验，这里只用它把「必须传原始值」的
#: 契约写进签名与注释；真正的把关在 :func:`_exchange_symbol` 里按原始形态解析标记。
RawSymbol = NewType("RawSymbol", str)

#: 标的代码里可能带的交易所标记：前缀（``sh600000``）、后置字母（``600000SH``）、
#: 点分后缀（``600000.SH``）与点分前缀（``SH.600000``）。
EXCHANGE_MARKERS = ("sh", "sz", "bj")


def _split_marker(part: str) -> Tuple[str, str]:
    """把点分出来的一段拆成 ``(剥掉交易所标记的正文, 标记)``；没有标记时标记回空串。"""
    lowered = part.lower()
    for marker in EXCHANGE_MARKERS:
        if lowered == marker:
            return "", marker
        if lowered.startswith(marker) and part[len(marker) :].isdigit():
            return part[len(marker) :], marker
        if lowered.endswith(marker) and part[: -len(marker)].isdigit():
            return part[: -len(marker)], marker
    return part, ""


def _split_code(symbol: Any) -> Tuple[str, str]:
    """把**原始入参**拆成 ``(代码, 交易所标记)`` —— 代码与标记只在这一处解析。

    认这些形态：``600000`` / ``600000.SH`` / ``sh600000`` / ``600000SH`` / ``SH.600000``。
    点分时哪一段是代码要看段本身，不能无脑取前半段：``SH.600000`` 的六位数字在后半段，
    取前半段只会剩下 ``SH`` 而把代码丢掉。纯数字还会补零（akshare 的东财快照偶尔按数值型
    回 ``1`` 而不是 ``"000001"``）；一段数字都认不出来就回空串，由调用方的六位校验拒绝。
    """
    try:
        text = str(symbol or "").strip()
    except TypeError:  # pandas 的空单元格没有真假值（pd.NA 的 __bool__ 直接抛）：按「没有代码」处理
        text = ""
    if not text:
        return "", ""
    hint = ""
    codes: List[str] = []
    for chunk in text.split("."):
        body, marker = _split_marker(chunk.strip())
        hint = hint or marker
        if body.isdigit():
            codes.append(body)
    six = [code for code in codes if len(code) == 6]
    if six:
        return six[0], hint
    return (codes[0] if codes else ""), hint


def _plain_code(symbol: Any) -> str:
    """把 ``600000`` / ``600000.SH`` / ``sh600000`` / ``600000SH`` / ``SH.600000`` 统一成六位代码。

    只回代码，交易所标记一并丢掉 —— 要标记请用 :func:`_exchange_hint` 或 :func:`_split_code`。
    """
    return _split_code(symbol)[0]


def _pad_digits(code: str) -> str:
    """纯数字代码补成六位：东财快照偶尔按数值型回 ``1`` 而不是 ``"000001"``。

    去重键与「按代码找标的」都靠同一条补零规则，别让两处各写一份。
    """
    return code.zfill(6) if code.isdigit() and len(code) < 6 else code


def _code_key(symbol: Any) -> str:
    """同一只股票的**找标的**键：在 :func:`_plain_code` 之上补成六位。

    找标的是「按六位数字查一行」，交易所前缀要剥掉（``sh600000`` 与 ``600000`` 是同一行）。
    """
    return _pad_digits(_plain_code(symbol))


def _six_digits(symbol: Any) -> str:
    """归一成六位 A 股代码；归一不出来就报错，绝不把原始入参拼进请求 URL。"""
    code = _plain_code(symbol)
    if len(code) != 6 or not code.isdigit():
        raise DataUnavailable(f"{symbol} 不是六位 A 股代码，无法拼行情请求")
    return code


def _exchange_hint(symbol: Any) -> str:
    """从**原始入参**里读出交易所标记；读不出来回空串。

    ``000001.SH``（上证指数）与 ``000001.SZ``（平安银行）只差这个标记，丢了就只剩六位数字。
    标记只在原始形态上可见：拿 :func:`_plain_code` 的结果来调必然读不到，所以入参必须是原始值。
    """
    return _split_code(symbol)[1]


def _exchange_symbol(raw_symbol: RawSymbol, *, hint: Optional[str] = None) -> str:
    """六位代码拼上交易所前缀（腾讯报价串用）。

    顺序固定：① ``hint=`` 显式给的标记 → ② 原始入参里的标记 → ③ 段位表兜底。
    前两级读得到标记就到此为止，**段位表只在「既没有标记、也没有名称依据」而这里又必须拼出
    交易所前缀时才用**，它就是兜底位，不参与身份判定：``000001`` 是上证指数还是平安银行，
    由 :func:`_rate_key` 按「六位代码 + 中文名」判（见 :func:`_identity`），不靠首位数字猜。

    契约：``raw_symbol`` **必须是原始入参**（``000001.SH`` / ``sh600000`` / ``600000SH`` /
    ``SH.600000`` 这类还带着交易所标记的形态），交易所标记在这个函数内部从原始形态上读。
    标记剥掉之后就不可恢复：``000001.SH`` 是上证指数、``000001.SZ`` 是平安银行，一旦上游把
    标记规整没了，按首位数字猜出来的交易所会把指数认成个股，拿回的是**另一只标的**的换手率，
    而且既不报错也不降级。已经把标记单独剥出来的调用方，必须把剥出来的标记经 ``hint=``
    传进来（只接受 :data:`EXCHANGE_MARKERS` 之一），不要指望本函数再从规整值里猜回来。

    兜底分段（``hint`` 为空、原始入参里也读不到标记时）**不在这里定义**：口径只有一份，就是
    :data:`fusion.picker.sources.TENCENT_EXCHANGE_SEGMENTS`，选股现价表那条通道
    （``fusion.picker.sources._tencent_symbol``）与这里引用同一个常量、同一个
    :func:`fusion.picker.sources.exchange_marker_for`，两边不各写一套。那张表按实测的真实
    段位列全（920 北交所现段、43/83/87 等 8/4 段、沪市 5/6/9、深市 0/3、深 B 200 与沪市回购
    204、沪深转债 11/12、深市基金 15/16/18、深市回购 13），所以既不会漏段误杀有效标的，
    也不会因为枚举不全把有效标的推到 ``raise``。

    表外判不出来的一律报错交给降级链，**不猜一个交易所**：猜错会把另一只标的的读数当成这一只的，
    而且既不报错也不降级。裸六位 ``000xxx`` 在沪市指数与深市个股之间是同一个数字，分段只能按
    个股口径判成深市；指数必须由调用方带上标记，或者在批量口径里靠中文名分开（:func:`_rate_key`）。
    这张表只在这一处兜底：身份键不从它取任何依据，段位也不再扩（表里 16 条已覆盖实测段位）。
    """
    mark = str(hint).strip().lower() if hint is not None else ""
    if mark and mark not in EXCHANGE_MARKERS:
        raise DataUnavailable(f"交易所标记 {hint!r} 不在 {EXCHANGE_MARKERS} 里，无法拼腾讯报价串")
    digits = _six_digits(raw_symbol)
    mark = mark or _exchange_hint(raw_symbol)
    if mark:
        return f"{mark}{digits}"
    mark = exchange_marker_for(digits)
    if mark:
        return f"{mark}{digits}"
    raise DataUnavailable(f"代码 {raw_symbol} 不属于沪深京任一段，无法拼腾讯报价串")


def _ths_items(text: str) -> Dict[str, Any]:
    """解析同花顺报价桥的 JSONP（``quotebridge_xxx({...})``），返回 ``items`` 字典。"""
    start, end = str(text or "").find("("), str(text or "").rfind(")")
    if start < 0 or end <= start:
        raise DataUnavailable("同花顺报价桥返回的不是 JSONP")
    try:
        payload = json.loads(str(text)[start + 1 : end])
    except json.JSONDecodeError as exc:
        raise DataUnavailable(f"同花顺报价桥 JSON 解析失败：{exc}") from exc
    items = (payload if isinstance(payload, dict) else {}).get("items")
    return items if isinstance(items, dict) else {}


def _turnover_ths(symbol: Optional[RawSymbol] = None) -> float:
    """一级：同花顺逐只报价桥的换手率；全市场口径本级主动放弃（原因见下）。

    同花顺没有可用的全市场批量接口：列表页 ``q.10jqka.com.cn`` 缺 hexin-v 时实测 401，
    逐只报价桥要覆盖全市场得发 5 千余次请求（代码表还得另找源）；能一次拿到的只有指数
    换手率（实测上证 0.906、深证成指 2.180），与全市场个股均值（同日腾讯 3.1577）不是同一
    口径。按「不许静默替换口径」的红线，全市场口径下本级只报放弃理由，由下一级出数；
    单只查询的口径与另几级一致（实测浦发 0.194、平安 0.869、茅台 0.310），照常出数。
    """
    if not str(symbol or "").strip():
        raise TurnoverLevelSkipped(
            "同花顺只有逐只报价与指数换手率，无全市场个股换手率批量接口"
            "（列表页缺 hexin-v 时 401），与全市场均值不同口径"
        )
    code = _six_digits(symbol)
    # 期望的交易所：先取原始入参的标记，没有标记就按与 _exchange_symbol 同一套分段推。
    # 推不出来就**不吞** —— 这层校验的目的正是拦「同六位数字、不同交易所」，吞掉等于校验失效，
    # 而且会与腾讯一级不一致（同一标的在这一级读成 OK、到那一级却抛错）。判不出来就带上下文
    # 抛出去交给降级链，位置也在发请求之前，与腾讯一级完全一致。
    wanted_mark = _exchange_hint(symbol)
    if not wanted_mark:
        try:
            wanted_mark = _exchange_symbol(symbol)[:2]
        except DataUnavailable as exc:
            raise DataUnavailable(
                f"同花顺报价桥判不出 {symbol} 属于哪个交易所，同号不同所的校验做不了，按取数失败处理：{exc}"
            ) from exc
    response = requests.get(THS_QUOTE_URL.format(code=code), headers=HTTP_HEADERS, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    items = _ths_items(response.text)
    # 报价串自带代码（``"5"``）：对不上就是别的标的，宁可这一级失败也不把它的读数当成这一只的
    quoted = str(items.get(THS_CODE_FIELD) or "").strip()
    if quoted:
        # 六位数字相同还不够：指数与个股会共用六位数字。报价串带标记时必须与期望的交易所一致。
        quoted_mark = _exchange_hint(quoted)
        if _plain_code(quoted) != code or (quoted_mark and quoted_mark != wanted_mark):
            raise DataUnavailable(
                f"同花顺报价回来的标的 {quoted} 与请求的 {symbol} 不一致，按取数失败处理"
            )
    rate = _finite(items.get(THS_TURNOVER_FIELD))
    if rate is None:
        raise DataUnavailable(f"同花顺报价缺换手率字段 {THS_TURNOVER_FIELD}（标的 {code}）")
    return rate


def _turnover_eastmoney(symbol: Optional[RawSymbol] = None) -> float:
    """二级：东财全市场快照（akshare ``stock_zh_a_spot_em``）的换手率。

    这一级的换手率就是全市场个股口径；接口被对端掐断、或快照被截断成几百行时抛异常交给
    腾讯那一级 —— 截断的快照只是抽样，不能冒充全市场均值。接口方法本身不存在时同样只降一级，
    不让 ``AttributeError`` 把整组判死。

    家数下限 :data:`TURNOVER_MIN_UNIVERSE` 是**每一级共用的口径判据**，不只管翻页的两个
    HTTP 源：这一级拿到的若是被截断 / 过滤过的快照，家数就不够，均值是抽样均值 —— 判这一级
    失败、退下一级，比交一份「看起来正常、其实只覆盖一部分标的」的全市场均值更安全。
    因此这里和别级一样过 :func:`_distinct_rates`，不因为它是一次性批量快照就跳过家数判据。
    """
    frame = _akshare_call("stock_zh_a_spot_em")  # 接口缺失由它自己翻译成 DataUnavailable
    if _is_empty(frame):
        raise DataUnavailable("东财全市场快照无可用返回")
    records = frame.to_dict(orient="records")
    if symbol:
        wanted = _code_key(symbol)
        asked = _exchange_hint(symbol)
        # 快照行没有交易所列：这一行属于哪个所，只能按六位数字的首位推（与腾讯报价串同一套分段）。
        # 这里比的是「行属于哪个所」与「用户点名要哪个所」：000001.SH 是上证指数，而快照里的
        # 000001 是平安银行（深市），同号不同所 —— 剥了标记再查就会把指数认成个股。
        try:
            # 故意传剥掉标记的六位数字：要的就是「按首位数字分段」那一支，用来判**这一行**属于哪个
            # 所，再与用户点名的所比。用原始入参只会把用户点名的标记原样读回来，比不出任何东西
            # （000001.SH 是上证指数，而快照里的 000001 是深市平安银行 —— 这一比就是为了拦它）。
            row_market = _exchange_symbol(RawSymbol(wanted))[:2]
        except DataUnavailable as exc:
            # 连「这一行属于哪个所」都推不出来时，别把腾讯报价串的报错原文透出来
            raise DataUnavailable(f"东财全市场快照无法判定 {symbol} 属于哪个交易所：{exc}") from exc
        if asked and row_market != asked:
            raise DataUnavailable(f"东财全市场快照是 A 股个股口径，没有 {symbol} 这只标的的换手率")
        for record in records:
            if _code_key(record.get("代码")) == wanted:
                rate = _finite(record.get("换手率"))
                if rate is None:
                    raise DataUnavailable(f"东财全市场快照中标的 {symbol} 缺换手率")
                return rate
        raise DataUnavailable(f"东财全市场快照中未找到标的 {symbol} 的换手率")
    # 名称字段是这一档的判只依据：东财只给裸六位代码，同号不同所只能靠名称分开。
    # 出口是 _mean_reading：去重留痕随读数一起带给调用方，不在这一层丢掉
    rates = _distinct_rates(records, "代码", "换手率", "东财全市场快照", name_key="名称")
    return _mean_reading(rates)


def _tencent_page(offset: int) -> Any:
    params = {
        "_appver": TENCENT_RANK_APPVER,
        "board_code": "aStock",
        "sort_type": "price",
        "direct": "down",
        "offset": str(offset),
        "count": str(TENCENT_RANK_PAGE),
    }
    response = requests.get(TENCENT_RANK_URL, params=params, headers=HTTP_HEADERS, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:  # 非 JSON 的限流页 / 网关错误页：交给降级链，不冒泡成硬失败
        raise DataUnavailable(f"腾讯排行榜返回非 JSON：{exc}") from exc
    # 只剥一层 data：非对象 payload 原样交给调用方判定，不在这里 .get 出 AttributeError
    return (payload.get("data") or {}) if isinstance(payload, dict) else payload


def _rank_total(value: Any) -> int:
    """排行榜首屏的 ``total``：非数字、非正、或大到不可能的值一律回 0，由调用方按「缺 total」拒绝。

    ``_number`` 会把 ``inf`` 放过去，``int(inf)`` 抛 ``OverflowError``——那不属于降级异常，
    所以在这里就把量级卡住。
    """
    number = _number(value)
    if number is None or not math.isfinite(number) or not 0 < number < 1e7:
        return 0
    return int(number)


def _finite(value: Any) -> Optional[float]:
    """转数并挡掉非有限值：``inf`` 混进均值会让整份读数变成 ``Infinity``，比缺数更糟。"""
    number = _number(value)
    if number is None or not math.isfinite(number):
        return None
    return number


#: 身份键里代码与名称之间的分隔符：``六位代码|归一化名称``。
IDENTITY_SEP = "|"

#: 名称依据缺失时的留痕文案：键退化成六位代码，不再有区分「同号不同所」的依据。
NAME_BASIS_MISSING = "本次去重缺名称依据"

#: 归一化之后仍按「没有名称」处理的空值形态（pandas / 各源的缺值写法）。
MISSING_NAME_TOKENS = frozenset({"nan", "<na>", "nat", "none", "null"})

#: 分页判重的第二种「读不出来」：代码字段在、但归一不出六位（空单元格变成的残值、七位数字、
#: 表头错位）。**不许**与「没有代码」的空串共用同一个哨兵 —— 空串说的是「这行不是行情对象 /
#: 没有代码字段」，混用会让 ``seen`` 把第一行之后的不可读行全当重复丢掉，整页不可读时还会被
#: 误报成「分页没有前进」，把原因归到分页上；而同一批行在 :func:`_distinct_rates` 里是跳过
#: 处理，两处结论正好相反。值带 ``\x00`` 前缀，不可能与任何真实身份键相撞。
UNREADABLE_KEY = "\x00不可读"


def _halfwidth(text: str) -> str:
    """全角字符转半角：全角空格 ``\u3000`` 转普通空格，``\uff01``~``\uff5e`` 整段平移。"""
    out: List[str] = []
    for char in text:
        code = ord(char)
        if code == 0x3000:
            out.append(" ")
        elif 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        else:
            out.append(char)
    return "".join(out)


def _name_key(value: Any) -> str:
    """中文名归一化：全角转半角 → 去掉所有空白（首尾与内部一并去）→ 取前四个字符。

    中文没有大小写，英文简称（``ST`` / ``XD`` / ``PT``）保持原样：折叠会把两个本不相同的
    简称并成一只，那是「用名称猜身份」，比不折叠更糟。全角空格 ``\u3000`` 与首尾空白都由
    「全角转半角 + 按空白切分重拼」这一步一并处理，**截取放在归一化之后**：先截后归一会让
    全角空格占掉一个字符位，四字上限被空白吃掉。

    取前四个字符是为了对齐源内的截断：新浪列表把长名截到四五个字（``华润新能源`` 只给
    ``华润新能``），腾讯给全名，同一只票在两边算出两把键、均值把它数成两只。名称只当去重
    依据用，不落库、不进响应体、不出现在前端与报告，截短不损失任何展示。不足四字的名字
    原样返回，不补位。ST / XD / PT **前缀**会让首四字错位（``*ST华润`` 是 ``*ST华``，
    ``华润新能源`` 是 ``华润新能``），前缀不在这里剥：剥不剥是另一套口径。

    空值按**名称缺失**处理，不把它的字符串形态当成名称：pandas 的空单元格到这里是 ``nan``
    （``str(nan) == "nan"``），当成名称就等于给所有空名称的行发了同一个「名称」，同号的
    两行会被并成一只 —— 这正是要拦的情形。
    """
    if value is None:
        return ""
    if isinstance(value, float) and not math.isfinite(value):
        return ""  # nan / inf 不是名称：当作缺失，也别让 ``value or ""`` 去判它的真假
    label = "".join(_halfwidth(str(value)).split())
    if label.lower() in MISSING_NAME_TOKENS:
        return ""
    return label[:4]


class _Identity(NamedTuple):
    """一行的身份：``key`` 是对外的统一身份键，其余三项供退化判定与冲突点名用。"""

    key: str
    digits: str
    marker: str
    named: bool


def _identity(value: Any, name: Any = None) -> _Identity:
    """把「原始代码 + 中文名」解析成身份 —— **身份只在这一处定义**。

    顺序按裁定来，不是先剥标记再猜：

    ① **有交易所编码就用编码**：:func:`_split_code` 在原始形态上读出标记（``000001.SH`` 的
       ``.SH``、``sh600000`` 的 ``sh``、``600000SH`` 的后置字母、``SH.600000`` 的点分前缀），
       标记与六位数字一起构成这一行的身份依据；标记读不出来才退回六位数字本身。
    ② **同号不同所靠中文名分开**：``000001.SH``（上证指数）与 ``000001.SZ``（平安银行）在
       三个源里都带名称字段，名称才是能把两只分开的那一维，所以键里落的是名称。
    ③ **名称缺失就退化，但要留痕**：源没有名称字段或名称为空串时，键退化成六位代码单键，
       由 :func:`_distinct_rates` 在返回值的 ``note`` 里标注，不静默。

    解析出来的 ``marker`` 不参与拼键：拼进去就等于按「源给了哪种写法」分组，东财的裸六位与
    腾讯的带前缀永远是两把键、去重直接失效。标记仍然被读出来，用于 :func:`_distinct_rates`
    判「同六位、不同所、又都没有名称」这种真正分不开的冲突。
    """
    digits, marker = _split_code(value)
    digits = _pad_digits(digits)
    if not (len(digits) == 6 and digits.isdigit()):
        # 认不出六位代码的行没有身份：空单元格变成的 ``nan``、表头错位、非数字列都走这里。
        # 放过去就等于凭空造一只标的，均值与家数都会被它拉偏。
        digits = ""
        marker = ""
    label = _name_key(name)
    key = f"{digits}{IDENTITY_SEP}{label}" if label else digits
    return _Identity(key=key, digits=digits, marker=marker.lower(), named=bool(label))


def _rate_key(value: Any, name: Any = None) -> str:
    """均值的**去重身份键**：``六位代码|归一化名称``；名称缺失时退化成六位代码。

    与 :func:`_code_key`（找标的用）不是一个东西，别互相替代：找标的是「按六位查一行」，
    标记该剥；身份要能把「同六位、不同所」的两只分开，名称该进键。三条口径由用例锁死：

    - ``("000001", "平安银行")`` ≠ ``("000001", "上证指数")``：同号不同所，靠名称分开；
    - ``("000001", "平安银行")`` == ``("sz000001", "平安银行")``：东财裸六位与腾讯带前缀是
      同一只，跨源自动合并；
    - ``("sh000001", "上证指数")`` ≠ ``("sz000001", "平安银行")``：带标记的更不能混。

    写法差异（前缀 / 后置字母 / 点分）与标记有无都不进键：这些是**同一个编码的四种写法**，
    同一只票不该因为源用哪种写法就被均值算成两只。
    """
    return _identity(value, name).key


class DistinctRates(list):
    """去重后的换手率；额外带上「本次去重有没有名称依据」的留痕。

    用法与普通列表一致（``sum()/len()`` 照旧），三个属性把降级事实带出返回值：
    ``name_basis`` 为假表示至少有一行没有名称字段、键只剩六位代码；``unnamed_codes``
    是这些六位代码；``note`` 是整句留痕（有名称依据时为空串）。

    ``note`` **必须一路带到调用方**，不是只给日志用：三个调用点用 :func:`_mean_reading` 把它
    并进读数，:func:`fetch_turnover` 再把它写成一条 ``_missing`` 条目（:data:`TURNOVER_NAME_BASIS`）。
    只落 WARNING 日志就是静默降级 —— 调用方拿到的只有一个 float，看不出这次均值缺名称依据。
    """

    name_basis: bool
    unnamed_codes: Tuple[str, ...]
    note: str

    def __init__(
        self,
        values: Iterable[float] = (),
        *,
        name_basis: bool = True,
        unnamed_codes: Sequence[str] = (),
        note: str = "",
    ) -> None:
        super().__init__(values)
        self.name_basis = name_basis
        self.unnamed_codes = tuple(unnamed_codes)
        self.note = note


class TurnoverReading(float):
    """一级换手率的均值读数：``float`` 的数值 + 本次去重的留痕。

    继承 ``float`` 而不是另造容器，是因为读数在链上、在端点、在用例里一直被当数值用
    （``== 3.0`` / ``round`` / ``_finite`` / 写库都照旧）：换成别的容器，这些地方全要改，
    换来一点类型洁癖不值。留痕走三个属性，:func:`_turnover_reading` 读 ``note`` 往上带，
    最终由 :func:`fetch_turnover` 写成 ``_missing`` 条目。
    """

    note: str
    name_basis: bool
    unnamed_codes: Tuple[str, ...]

    def __new__(
        cls,
        value: float,
        *,
        note: str = "",
        name_basis: bool = True,
        unnamed_codes: Sequence[str] = (),
    ) -> "TurnoverReading":
        reading = super().__new__(cls, value)
        reading.note = note
        reading.name_basis = name_basis
        reading.unnamed_codes = tuple(unnamed_codes)
        return reading


def _resolve_group(entries: Sequence[Tuple[_Identity, float]], digits: str, label: str) -> Tuple[Dict[str, float], int, bool]:
    """把同一六位代码上的行解成身份：带名称的各自成键，缺名称的按交易所标记并入。

    返回 ``(身份键 → 读数, 并入的行数, 这一号是否整号退化成六位单键)``。三种情形：

    ① 这一号**一行名称都没有**：所有行都只有六位代码可依据时，键退化成六位代码单键、末行
       读数覆盖（与分页重复的旧口径一致）。但「退化成单键」的前提是这些行看起来就是同一只：
       无名行之间的交易所标记必须**一致**（全都没有标记，或全都是同一个）。只要出现两种以上
       标记、或「带标记的行 + 不带标记的行」这种不统一的组合，``000001`` 到底是沪市指数还是
       深市个股就无从判断 —— 判该级失败并点名代码，不把两行合并成一个读数。
    ② 有带名称的行、也有缺名称的行：缺名称那行按自己的交易所标记去找候选（标记为空、或候选
       那侧没有标记、或标记相同才算候选）。**只有一个候选**才并入那只，并入以带名称那行的
       读数为准；候选为 0（标记对不上）或 2 只以上（同号真有两只）都判失败并点名代码。
    ③ 全部带名称：各自成键，多行同键的取末行（分页重复）。
    """
    resolved: Dict[str, float] = {}
    named_markers: Dict[str, List[str]] = {}
    orphans: List[Tuple[_Identity, float]] = []
    for identity, rate in entries:
        if identity.named:
            resolved[identity.key] = rate
            named_markers.setdefault(identity.key, []).append(identity.marker)
        else:
            orphans.append((identity, rate))
    if not orphans:
        return resolved, 0, False
    if not named_markers:
        # 无名行之间的标记必须一致才算同一只：两种以上标记是两只不同的标的；「带标记 + 不带标记」
        # 也判不了 —— 不带标记那行既可能是带标记那只，也可能是同号的另一只（指数与个股同号）。
        markers = {identity.marker for identity, _ in orphans}
        found = sorted(marker for marker in markers if marker)
        if len(found) > 1 or (found and "" in markers):
            shown = "/".join(found) or "无"
            tail = "，另有不带标记的行" if "" in markers else ""
            raise DataUnavailable(
                f"{label}中 {digits} 的无名称行交易所标记不统一（{shown}{tail}），"
                f"{NAME_BASIS_MISSING}，无法区分是不是同一只，按取数失败处理"
            )
        for identity, rate in orphans:
            resolved[identity.key] = rate
        return resolved, 0, True
    merged = 0
    for identity, rate in orphans:
        # 候选条件：这一行没标记（无从否决），或候选那只没标记（同上），或标记相同。
        # 「候选没标记」这一支只在带名称的行本身是裸六位时出现（例如东财风格 + 名称列），
        # 那时它成为所有无标记行的唯一候选，并入与否都在返回值 note 里留痕。
        candidates = [
            key
            for key, markers in named_markers.items()
            if not identity.marker or not markers or identity.marker in markers or "" in markers
        ]
        if len(candidates) != 1:
            raise DataUnavailable(
                f"{label}中 {digits} 有不带名称的行，与带名称的行对不上"
                f"（这行标记 {identity.marker or '无'}、候选 {len(candidates)} 只），"
                f"{NAME_BASIS_MISSING}，无法判定是否同一只，按取数失败处理"
            )
        merged += 1
        resolved.setdefault(candidates[0], rate)
    return resolved, merged, False


def _distinct_rates(
    rows: Iterable[Mapping[str, Any]],
    code_key: str,
    rate_key: str,
    label: str,
    name_key: Optional[str] = None,
) -> DistinctRates:
    """按身份键去重后的换手率：同一只股票只算一次，分页重叠不会把均值带偏。

    身份键 = ``六位代码|归一化名称``（见 :func:`_rate_key`）：**六位代码判号、中文名判只**。
    ``name_key`` 是本源放名称的字段名，三处调用各传自己的：东财快照 ``名称``、腾讯排行榜
    ``name``、新浪列表 ``name``。传 ``None`` 表示这个源没有名称字段，键一律退化成六位代码。

    名称缺失不静默：返回值里带 ``name_basis=False`` / ``unnamed_codes`` / ``note``，
    ``note`` 形如「本次去重缺名称依据：…」；整号缺名称的、以及缺名称行并进带名称行的，
    都在 ``note`` 里写明，同时落一条 WARNING。这一层只负责**把留痕带出返回值**，往上传是
    调用点与 :func:`fetch_turnover` 的事（见 :class:`DistinctRates`）：留痕到这里就停，
    调用方就只剩一个 float 可看。两边分不清的行（见 :func:`_resolve_group`）
    判该级失败并点名冲突的代码，**不许**把两行合并成一个读数。

    代码认不出六位的行（空单元格变成的 ``nan``、表头错位、非数字列）不是标的：整行跳过、
    不进均值，也落一条 WARNING —— 否则一个假代码会当成一只票把均值拉偏。

    可用读数不足 :data:`TURNOVER_MIN_UNIVERSE` 只时判该级失败 —— 手里只有抽样就没有全市场均值。
    这条家数判据是**各级共用**的（含一次性批量快照的东财档），也是「不是抽样」的唯一判据：
    边界按「≥ 下限即接受」处理，取值属于口径约定，不为某一级好过而调低。
    """
    items = list(rows)
    if not items:
        # 空表先判：它和「有行但一行都没这个字段」是两种原因，位置排在后面就会被后者盖掉
        raise DataUnavailable(f"{label}一行行情都没有，拿不到任何换手率")
    # 占比按**原始行**算：这一条判的是「对端给的行里带不带这个字段」，去重是均值的分母问题
    rated = sum(1 for row in items if _finite(row.get(rate_key)) is not None)
    if not rated:
        # 一行带换手率的都没有：更像是列名改名 / 接口换了字段，不是抽样截断，别报错报偏方向
        raise DataUnavailable(f"{label}没有任何一行带 {rate_key} 字段，按缺字段处理")
    if rated < len(items) * TURNOVER_MIN_USABLE_RATIO:
        raise DataUnavailable(
            f"{label}带换手率的行只占 {rated}/{len(items)}，缺字段过多，按抽样口径拒绝"
        )
    groups: Dict[str, List[Tuple[_Identity, float]]] = {}
    unreadable = 0
    for row in items:
        rate = _finite(row.get(rate_key))
        if rate is None:
            continue
        identity = _identity(row.get(code_key), row.get(name_key) if name_key else None)
        if not identity.digits:
            unreadable += 1
            continue
        groups.setdefault(identity.digits, []).append((identity, rate))
    if unreadable:
        logger.warning("%s 有 %d 行代码认不出六位（空单元格 / 非数字），没有身份，未计入去重", label, unreadable)
    rates: Dict[str, float] = {}
    degraded: List[str] = []
    merged = 0
    for digits in sorted(groups):
        group_rates, group_merged, group_degraded = _resolve_group(groups[digits], digits, label)
        rates.update(group_rates)
        merged += group_merged
        if group_degraded:
            degraded.append(digits)
    notes: List[str] = []
    if degraded:
        preview = "、".join(degraded[:5]) + ("…" if len(degraded) > 5 else "")
        notes.append(f"{NAME_BASIS_MISSING}：{len(degraded)} 只标的只有六位代码，没有可用中文名（{preview}）")
    if merged:
        notes.append(f"{NAME_BASIS_MISSING}：另有 {merged} 行缺名称，已并入同号且交易所标记不冲突的带名称行")
    note = "；".join(notes)
    if note:
        logger.warning("%s %s", label, note)
    usable = DistinctRates(
        rates.values(),
        name_basis=not note,
        unnamed_codes=tuple(degraded),
        note=note,
    )
    if len(usable) < TURNOVER_MIN_UNIVERSE:
        raise DataUnavailable(
            f"{label}可用换手率只有 {len(usable)} 只，不足全市场家数下限 {TURNOVER_MIN_UNIVERSE}"
        )
    return usable


def _mean_reading(rates: DistinctRates) -> TurnoverReading:
    """把去重结果并成均值，**并把去重留下的降级说明带在读数上**（不许只落日志）。

    全市场那三级都从这里出数：读数是一个 :class:`TurnoverReading`，``note`` 随它穿过降级链
    到 :func:`fetch_turnover`，再写进 ``_missing``。三个调用点各写一遍 ``sum()/len()`` 就会
    把 ``note`` 丢在返回值里，调用方什么都看不到。
    """
    return TurnoverReading(
        sum(rates) / len(rates),
        note=rates.note,
        name_basis=rates.name_basis,
        unnamed_codes=rates.unnamed_codes,
    )


def _blank_code(value: Any) -> bool:
    """代码字段是不是「**没有代码**」（不是「读不出来」）。

    空值、`None`、`nan` / `inf`、pandas 的 `pd.NA`、以及它们的字符串形态（`"nan"` / `"<NA>"` /
    `"None"` / `"null"`，与 :func:`_name_key` 用的 :data:`MISSING_NAME_TOKENS` 同一份）都算没有代码。
    两种「读不出来」必须分清：空单元格是「这行没给代码」，七位残值 / 表头错位才是「给的代码认不出」，
    混在一起就会把空单元格报成数据形态变了。
    """
    if value is None:
        return True
    if isinstance(value, float) and not math.isfinite(value):
        return True
    text = str(value).strip()
    return not text or text.lower() in MISSING_NAME_TOKENS


def _page_key(value: Any, name: Any = None, *, with_name: bool = True) -> str:
    """一行的**分页**身份键，三态，缺一不可：

    ① ``""``：这行没有代码（不是行情对象，或代码字段为空 / 是 pandas 的空单元格）；
    ② :data:`UNREADABLE_KEY`：代码字段在，但归一不出六位 —— 不是标的，既不进 ``seen`` 也不进
       均值，理由见该常量。与①分开是这一层唯一的哨兵纪律；
    ③ 其余：与 :func:`_rate_key` 同一把身份键 ``六位代码|归一化名称``。``with_name=False``
       时只用六位代码：新浪分页就是这一支（``node=hs_a`` 只覆盖 A 股，六位代码在源内已唯一，
       名称不增加判别力，只增加「同一只票一页有名称、一页没名称就被算成两只」的失败模式）。
    """
    if _blank_code(value):
        return ""
    identity = _identity(value, name if with_name else None)
    if not identity.digits:
        return UNREADABLE_KEY
    return identity.key


def _dropped_counts(keys: Sequence[str]) -> Tuple[int, int]:
    """一页里两种「读不出来」各几行：``(空代码, 代码认不出六位)``。

    判定只在这一处数：告警、整页失败原因、收尾的「无法确认取满」都取这一份计数，
    免得三处各数一遍、各写一种说法。
    """
    blank = sum(1 for key in keys if key == "")
    unreadable = sum(1 for key in keys if key == UNREADABLE_KEY)
    return blank, unreadable


def _log_dropped(where: str, keys: Sequence[str]) -> None:
    """把一页里被丢下的两种「读不出来」分别计数写进 WARNING：空代码与代码认不出六位。

    两种原因分开报，是因为它们的处置不同：空单元格是数据没给，代码认不出是数据形态变了。
    合写成一句「认不出六位」会让排查的人去找格式变化，而真正的原因是空单元格。
    """
    blank, unreadable = _dropped_counts(keys)
    if not blank and not unreadable:
        return
    logger.warning(
        "%s 有 %d 行没有代码、%d 行代码认不出六位，都没有身份，未计入去重与家数",
        where,
        blank,
        unreadable,
    )


def _dropped_reason(keys: Sequence[str]) -> str:
    """整页没有一行能当标的时的原因：空代码与「认不出六位」分开说，两种都有就都点上。

    两种原因都是「结构变了，不是分页问题」，所以由同一处报（调用点都在分页循环的同一分支），
    靠这一句把形态说清：整页空代码、整页认不出六位、两种混着。
    """
    blank, unreadable = _dropped_counts(keys)
    if unreadable and not blank:
        return f"{len(keys)} 行的代码都认不出六位"
    if blank and not unreadable:
        return f"{len(keys)} 行都没有代码"
    return f"{len(keys)} 行里 {blank} 行没有代码、{unreadable} 行代码认不出六位"


def _is_identity_key(key: str) -> bool:
    """分页键是不是一只真标的：两种「读不出来」（空串与 :data:`UNREADABLE_KEY`）都不算。

    判定只在这里写一次：三处 ``seen`` 比较若各自内联 ``key not in ("", UNREADABLE_KEY)``，
    将来 :func:`_page_key` 换一种不可读形态就会漏掉其中一处，分页判重与均值去重的结论又分叉。
    """
    return key not in ("", UNREADABLE_KEY)


def _rank_codes(rows: Iterable[Any]) -> List[str]:
    """排行榜每行的分页身份键，三态见 :func:`_page_key`：没有代码的行与非行情对象回空串，
    代码字段在但读不出六位的行回 :data:`UNREADABLE_KEY`，其余是「代码 + 名称」。

    键与 :func:`_distinct_rates` 用的是同一把（代码 + 名称）：分页前进判据与均值去重对
    「同一只是哪一只」只有一种看法，不会出现「这一页看着是新的、均值里又算成同一只」。
    两种「读不出来」必须分开写，怎么报由调用方决定：空串按「没有代码」报，哨兵按「不可读」报。
    """
    return [_page_key(row.get("code"), row.get("name")) if isinstance(row, dict) else "" for row in rows]


def _tencent_rank_rates() -> DistinctRates:
    """腾讯排行榜逐页取全市场换手率；页数按首屏 ``total`` 算并受 :data:`TENCENT_MAX_PAGES` 封顶。

    只拿到一部分股票时求出的均值是抽样口径，不能冒充全市场均值，所以一页不齐就交给下一级。

    完整性契约是两层，都按「这一页本该有多少」核；少一层都会把半份全市场说成取满了：

    ① **每页原始行数**：offset 处应得 ``min(TENCENT_RANK_PAGE, total - offset)`` 行，含末页。
       少一行就是被限流成短页，后面再翻也补不回来；末页也一样（``total=5576``、页长 200 时
       末页 offset=5400 该给 176 行，只回 100 行就是不齐，不是「到底了」）。
    ② **每页新增的去重代码数**：原始行数够只证明对端给了这么多行，不证明这些行是新标的。整页
       都是前面出现过的代码时，分页没有前进 —— 这是硬信号，当场判该页无效。选这一层，而不是
       「只核原始行数、把去重全交给最后」的理由：整页重复留到最后只会报「可用家数不足」，看
       日志的人分不清是「对端没前进」还是「市场真的小」。

    跨页零星重复仍按正常处理（价格排序翻页期间会变）：去重只负责均值不被重复行带偏，「是不是
    抽样」由 :func:`_distinct_rates` 的家数下限兜，与上面两层各管一件事。

    ②的代价写在这里：行情按价格排序，价格在两次请求之间会变，所以「这一页有几行与前页重叠」是
    常态；但**整页**都与前页重叠只能说明窗口没前进 —— 那时后面的页取到什么无从知道。宁可这一级
    失败换下一级，也不交一份可能缺块的均值；这条判据不看阈值，只看「新增去重数是不是 0」。
    """
    first = _tencent_page(0)
    if not isinstance(first, dict):
        raise DataUnavailable(f"腾讯排行榜的 data 是 {type(first).__name__}，不是行情对象")
    rank_list = first.get("rank_list")
    if not isinstance(rank_list, list):
        raise DataUnavailable("腾讯排行榜没有 rank_list 列表，按结构异常处理")
    total = _rank_total(first.get("total"))
    if total <= 0:
        raise DataUnavailable("腾讯排行榜缺 total，无法确认是否取满全市场，按抽样口径拒绝")
    if total > TENCENT_MAX_PAGES * TENCENT_RANK_PAGE:
        raise DataUnavailable(
            f"腾讯排行榜 total={total} 超出 {TENCENT_MAX_PAGES} 页上限，按取不满处理"
        )
    expected = min(TENCENT_RANK_PAGE, total)
    if len(rank_list) < expected:
        # 首屏就短了（限流 / 抖动）：后面的页只是白跑，最坏要等十几分钟才降级，先判这一级失败
        raise DataUnavailable(
            f"腾讯排行榜首屏只回了 {len(rank_list)}/{expected} 行，按取数失败处理，不白翻后续页"
        )
    raw_rows: List[Any] = list(rank_list)
    first_codes = _rank_codes(raw_rows)
    blank_first, unreadable_first = _dropped_counts(first_codes)
    _log_dropped("腾讯排行榜首屏", first_codes)
    # 首屏也过一遍三态判定：一行能当标的的都没有时当场按结构异常报，原因按实际形态说
    # （空代码与「认不出六位」分开）。留到末尾就是家数下限兜住，报出来是「可用换手率只有 0 只」，
    # 与真实原因方向相反。整屏全是空代码仍归收尾的 blind 判据，两者不抢同一句话。
    if unreadable_first and not any(_is_identity_key(key) for key in first_codes):
        raise DataUnavailable(f"腾讯排行榜首屏 {_dropped_reason(first_codes)}，按结构异常处理")
    # 首屏的代码先落进 seen：逐页核「本页新增了几只」要有前文，才分得清「重复页」与「新页」。
    # 非行情对象不在这里报（它的位置在后面的结构检查里），先跳过，免得报错方向被带偏。
    # 不可读行的哨兵也不进 seen：它不代表任何标的，进了就会把后面每一行不可读都当成「已出现过」。
    seen = {key for key in first_codes if _is_identity_key(key)}
    # 去重输入只收有身份的行：空代码与不可读行都不进均值、不进家数（两类都另有计数，
    # 空代码行还要在收尾按「无法确认取满」整级失败，见下面的 blind 判据）。
    blank_total = blank_first
    rows: List[Dict[str, Any]] = [
        row for row, key in zip(raw_rows, first_codes) if _is_identity_key(key)
    ]
    pages = min(-(-total // TENCENT_RANK_PAGE), TENCENT_MAX_PAGES)
    for page in range(1, pages):
        offset = page * TENCENT_RANK_PAGE
        batch = _tencent_page(offset)
        if not isinstance(batch, dict) or not isinstance(batch.get("rank_list"), list):
            # 中途某一页结构不对（限流页 / 错误信封）：后面的页就未知了，不能当空表跳过
            raise DataUnavailable(f"腾讯排行榜第 {page + 1} 页结构异常，按取数失败处理")
        got = batch.get("rank_list") or []
        # 第一层：每页都要按「这个 offset 本该有几行」核。顺序分页下对端总该给满一页，
        # 少一行就是被限流成短页，后面再翻也补不回来。
        want = min(TENCENT_RANK_PAGE, total - offset)
        if len(got) < want:
            raise DataUnavailable(
                f"腾讯排行榜 offset={offset} 一页只回了 {len(got)}/{want} 行，按限流处理，不交半份全市场"
            )
        # 第二层：原始行数够不代表分页前进了。整页都是前面出现过的代码时，后面的页取到的
        # 是未知内容 —— 这是硬信号，当场判这一页无效，别留到最后只说「可用家数不足」。
        # 一行带代码的都没有时不在这里报：那是结构问题，交给后面的「没有代码」判据点名。
        codes = _rank_codes(got)
        raw_rows.extend(got)
        pairs = list(zip(got, codes))
        readable = [(row, key) for row, key in pairs if _is_identity_key(key)]
        if not readable:
            # 一行能当标的的都没有：这是结构异常，**不归因到分页** ——「不可读」与「没有代码」共用
            # 一个空串时，这一页会被当成「全是前页出现过的代码」判死。原因按实际形态说。
            raise DataUnavailable(
                f"腾讯排行榜 offset={offset} 一页 {_dropped_reason(codes)}，按结构异常处理"
            )
        fresh = [(row, key) for row, key in readable if key not in seen]
        if not fresh:
            raise DataUnavailable(
                f"腾讯排行榜 offset={offset} 一页 {len(got)} 行全是前面出现过的代码，分页没有前进，按取数失败处理"
            )
        seen.update(key for _, key in fresh)
        # 空代码行与不可读行都不是标的：页长已经按 len(got) 核过（它们证明对端确实给了这么多行），
        # 这一层把两类都从去重输入里拿走并分别计数告警。两类在**失败处置**上仍不同：不可读行只落
        # 告警（它带着一个代码，页长按 offset 核过），空代码行还要在收尾按「无法确认取满」整级失败。
        _log_dropped(f"腾讯排行榜 offset={offset}", codes)
        blank_total += _dropped_counts(codes)[0]
        rows.extend(row for row, key in readable)
    if not all(isinstance(row, dict) for row in raw_rows):
        raise DataUnavailable("腾讯排行榜的 rank_list 元素不是行情对象，按结构异常处理")
    # 没有代码的行对不上 total（也进不了均值），一律按「无法确认取满」拒绝，不拿它们凑数。
    if blank_total:
        raise DataUnavailable(f"腾讯排行榜有 {blank_total} 行没有代码，无法确认是否取满全市场，按抽样口径拒绝")
    # 完整性已经按上面两层逐页核过：行数按 offset 核（含末页），页内新增去重数为 0 判重复页。
    # 收尾这里不按「去重后的代码数 == total」判：行情按价格排序，翻页期间价格变动会让同一只票
    # 跨页重复，去重数天然少于 total，那是正常现象；「是不是抽样」由 _distinct_rates 的家数下限判。
    # 排行榜每行都带 ``name``：同号不同所（000001 上证指数 / 000001 平安银行）靠它分开
    return _distinct_rates(rows, "code", "hsl", "腾讯排行榜", name_key="name")


def _tencent_text(content: bytes) -> str:
    """腾讯报价串按 GBK 给数；对端改成 UTF-8 时按 UTF-8 解，别把数字解成替换字符。"""
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return content.decode("gbk", errors="replace")


def _tencent_quote_rate(text: str, expect: Optional[str] = None) -> Optional[float]:
    """腾讯单只报价串（``v_sh600000="1~浦发银行~...";``）里的换手率。

    字段位置按真实报文算，不是按「第一个字段是名称」算：``=`` 之后的第一段是 ``1`` 这个标志位
    （``fields[0]``），名称在 ``fields[1]``、代码在 ``fields[2]``，换手率在
    :data:`TENCENT_TURNOVER_INDEX`（38，即第 39 段）。拿真实报文核过：``fields[37]`` 是成交额
    63722 万元，``fields[44]`` 是流通市值 3280.63 亿元，两者相除正是 ``fields[38]`` 的 0.19。

    ``expect`` 给定时只认 ``v_<expect>`` 那一段：批量或错配的响应里混进别的标的时，取第一个
    能解析的字段就会把**另一只票**的换手率当成这一只的（例如把上证指数的读数当成平安银行）。
    """
    wanted = str(expect or "").strip().lower()
    for chunk in str(text or "").split(";"):
        if '="' not in chunk:
            continue
        name = chunk.split('="', 1)[0].strip().lower()
        if wanted and name not in (f"v_{wanted}", wanted):
            continue
        fields = chunk.split('="', 1)[1].rstrip('"').split("~")
        if len(fields) <= TENCENT_TURNOVER_INDEX:
            continue
        rate = _finite(fields[TENCENT_TURNOVER_INDEX])
        if rate is not None:
            return rate
    return None


def _turnover_tencent(symbol: Optional[RawSymbol] = None) -> float:
    """三级：腾讯行情 —— 单只走 ``qt.gtimg.cn`` 报价串，全市场走排行榜全量。

    ``symbol`` 是**原始标的入参**：交易所标记要靠 :func:`_exchange_symbol` 从原始形态上读，
    这里不能先 :func:`_plain_code` 再传进去（``000001.SH`` 剥成 ``000001`` 就变成另一只票）。
    """
    if symbol:
        code = _exchange_symbol(symbol)
        quote = requests.get(TENCENT_QUOTE_URL + code, headers=HTTP_HEADERS, timeout=HTTP_TIMEOUT)
        quote.raise_for_status()
        rate = _tencent_quote_rate(_tencent_text(quote.content), expect=code)
        if rate is None:
            raise DataUnavailable(f"腾讯报价串里没有标的 {symbol} 的换手率")
        return rate
    # 出口是 _mean_reading：排行榜去重的留痕随读数一起带给调用方
    return _mean_reading(_tencent_rank_rates())


def _sina_page(page: int) -> List[Dict[str, Any]]:
    params = {
        "page": page,
        "num": SINA_PAGE_SIZE,
        "sort": "symbol",
        "asc": 1,
        "node": "hs_a",
        "symbol": "",
        "_s_r_a": "page",
    }
    response = requests.get(SINA_RANK_URL, params=params, headers=SINA_HEADERS, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:  # 限流页 / 网关错误页是 HTML，不是行情数组
        raise DataUnavailable(f"新浪列表接口返回非 JSON：{exc}") from exc
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        raise DataUnavailable(f"新浪列表接口返回的不是行情数组（{type(payload).__name__}），按限流处理")
    return [dict(item) for item in payload]


def _sina_page_or_fail(page: int, *, kept_pages: int, kept_rows: int) -> List[Dict[str, Any]]:
    """取一页；失败时把「已经白取了几页几行」写进日志后再原样抛出（整级失败）。

    结构异常 / 非 JSON 已经由 :func:`_sina_page` 说清原因，不再套「取数失败」的日志把排查带偏。
    """
    try:
        return _sina_page(page)
    except DEGRADABLE_ERRORS as exc:
        if isinstance(exc, DataUnavailable):
            # 自己判出来的结构性失败：原因是清楚的，只补一句「已经白取了多少」，别混成网络报错
            logger.info("新浪列表第 %d 页不可用（%s），丢弃已取到的 %d 页共 %d 行", page, exc, kept_pages, kept_rows)
        else:
            logger.warning(
                "新浪列表第 %d 页取数失败（%s: %s），丢弃已取到的 %d 页共 %d 行",
                page,
                type(exc).__name__,
                exc,
                kept_pages,
                kept_rows,
            )
        raise


def _turnover_sina(symbol: Optional[RawSymbol] = None) -> float:
    """四级：新浪全市场列表（``Market_Center.getHQNodeData``）的 ``turnoverratio``。

    列表页一次给一页全市场，没有单只查询口径；单只查询由前几级负责，本级如实报不支持。

    「到底了」只有一种证据：**空页**。短页不算（可能被限流）；页数用满之后也一样要看到空页
    才算 —— 最后那个确认页是空的，说明市场正好装在上限页里；还有数据就是真取不完，整级失败。
    上限调大解决不了这个判定，只是把「取不完」的日子往后推。

    正常的尾部（家数不是页长的整数倍）也是「一页短的 + 下一页空」：短页之后照常问下一页，
    空页就确认到底，所以这不是把正常尾部判死；真正拦的是「短页之后还有数据」，那时中间漏了
    多少只无从知道。代价是每次同步最多多一次请求 —— 比交一份缺一块的均值划算。

    上限 :data:`SINA_MAX_PAGES` 页 × :data:`SINA_PAGE_SIZE` 行 = 8000 行，比当前全 A 的
    ~5576 只留了余量；真出现「正确但超过上限」的市场时，本级按抽样口径拒绝，不靠调大上限
    把「取不完」说成「取满了」—— 恰好 8000 行整的市场靠上限页之后那次空页确认认出来，不会
    被误判成取不完。最坏请求数因此是「上限页 + 一次确认」：
    ``SINA_MAX_PAGES + 1`` 个请求 × :data:`HTTP_TIMEOUT`。

    确认页**不计入取数页数**：它只回答「还有没有下一页」，取到的行一律不要。所以失败日志里的
    ``kept_pages`` 数的是真正收下的数据页（第 p 页做确认时传 p），不是它已经请求过的页数。
    """
    if symbol:
        raise DataUnavailable("新浪列表接口只能按页取全市场，没有单只换手率口径")
    rows: List[Dict[str, Any]] = []
    seen: set[str] = set()
    reached_tail = False  # 只有空页能把它置 True
    for page in range(1, SINA_MAX_PAGES + 1):
        # 半份全市场不能出数：取数失败整级失败，但要把「已经白取了多少页」和原因写进日志
        batch = _sina_page_or_fail(page, kept_pages=page - 1, kept_rows=len(rows))
        if not batch:
            reached_tail = True  # 空页才是列表尾部（实测第 57 页起为空），也顺带确认了上一页的短页
            break  # 限流那一类已在 _sina_page 报错
        raw_count = len(batch)  # 页长要按对端给的行数算，不能按过滤后的行数算
        # **分页判重只看六位代码**（``with_name=False``）：``node=hs_a`` 只覆盖 A 股，六位代码在
        # 源内已经唯一，名称不增加判别力，只增加失败模式 —— 同一只票一页带名称、一页不带，键就
        # 分成两把，分页说「这是新的」而均值那边说「这是同一只」，两层对同一只的结论不一致。
        # 名称留给 :func:`_distinct_rates` 那一层：同号不同所（指数 / 个股）才需要它分开。
        pairs = [(row, _page_key(row.get("symbol"), with_name=False)) for row in batch]
        readable = [pair for pair in pairs if _is_identity_key(pair[1])]
        _log_dropped(f"新浪列表第 {page} 页", [key for _, key in pairs])
        if not readable:
            # 一行都不是标的：空代码与读不出六位是两种原因，别把它们说成同一句话
            raise DataUnavailable(
                f"新浪列表第 {page} 页 {_dropped_reason([key for _, key in pairs])}，按结构异常处理"
            )
        fresh = [pair for pair in readable if pair[1] not in seen]
        if not fresh:
            # 同一页被重复返回：分页没前进，后面的页是未知的，宁可整级失败也不交半份全市场
            raise DataUnavailable(f"新浪列表第 {page} 页与前面重复，分页没有前进")
        seen.update(key for _, key in fresh)
        rows.extend(row for row, _ in fresh)
        if raw_count < SINA_PAGE_SIZE:
            # 短页不能单独当作尾部：对端限流 / 抖动也会给回一页短数据，把它当尾部就会让
            # SINA_MAX_PAGES 守着也没用（早退），交出的还是缺了一块的全市场均值。
            # 当场再问一页：空页才算到底；还有数据就说明这一页被截断 / 限流了。
            logger.debug("新浪列表第 %d 页只有 %d 行，不足 %d：再问一页确认是否到底", page, raw_count, SINA_PAGE_SIZE)
            # 这一页无论结果如何都会在下面 break，不会被循环再翻一次：确认页只请求一次。
            # 上限页也照样确认：上限管的是「取数页数」，确认页只是问一句有没有下一页，
            # 不确认就会把「刚好在上限页收尾的全市场」判成取不完。
            # 确认页本身取数失败时整级失败 —— 手里是「可能缺一块」的全市场，不能完整的交出去。
            if _sina_page_or_fail(page + 1, kept_pages=page, kept_rows=len(rows)):
                raise DataUnavailable(
                    f"新浪列表第 {page} 页不满 {SINA_PAGE_SIZE} 行，第 {page + 1} 页却还有数据："
                    "分页不连续，按抽样口径拒绝"
                )
            reached_tail = True
            break
    if not reached_tail:
        # 页数用满、最后一页还是满页：再问一页确认。上限管的是**取数页数**，这一页只回答
        # 「有没有下一页」、取到的行一律不要，所以这不算放宽上限。空页说明市场正好装在上限
        # 页里（例如 80 页 × 100 行 = 8000 行整），那是完整的全市场；还有数据才是真取不完。
        if not _sina_page_or_fail(SINA_MAX_PAGES + 1, kept_pages=SINA_MAX_PAGES, kept_rows=len(rows)):
            reached_tail = True
    if not reached_tail:
        raise DataUnavailable(
            f"新浪翻页到上限 {SINA_MAX_PAGES} 页仍未见到空页，全市场没取完，按抽样口径拒绝"
        )
    # 出口是 _mean_reading：列表去重的留痕随读数一起带给调用方
    rates = _distinct_rates(rows, "symbol", "turnoverratio", "新浪全市场列表", name_key="name")
    return _mean_reading(rates)


#: 换手率降级链：同花顺 → 东方财富 → 腾讯 → 新浪，任一级拿到同口径读数即返回。
#: 同花顺一级只服务单只查询；全市场口径下它按口径红线主动放弃（见 :func:`_turnover_ths`），
#: 因此全市场同步由东方财富 / 腾讯 / 新浪三级之一出数。
TURNOVER_CHAIN: Sequence[Tuple[str, Any]] = (
    ("ths", _turnover_ths),
    ("eastmoney", _turnover_eastmoney),
    ("tencent", _turnover_tencent),
    ("sina", _turnover_sina),
)


def _short_reason(text: str, limit: int = TURNOVER_REASON_MAX) -> str:
    """把一条失败原因压到 ``limit`` 以内，供降级说明引用。"""
    reason = " ".join(str(text or "").split())
    if len(reason) <= limit:
        return reason
    return reason[: limit - 1] + "…"


def _turnover_reading(
    symbol: Optional[RawSymbol] = None,
    levels: Optional[Sequence[Tuple[str, Any]]] = None,
) -> Tuple[float, str, List[Dict[str, str]], str]:
    """按 :data:`TURNOVER_CHAIN` 逐级取换手率，返回
    ``(读数, 来源代号, 降级前失败原因, 本次去重的留痕)``。

    预期内的降级异常（:data:`DEGRADABLE_ERRORS`）/ 空数据 / 缺字段都只降一级、不中断整轮：
    某一级挂了不影响下一级出数，全挂才抛 ``DataUnavailable``，异常信息逐级列出试过的每一级
    与失败原因。口径红线主动跳过的级（:class:`TurnoverLevelSkipped`）只记 INFO 日志、不进降级
    说明 —— 那是「换源」，不是「失败」。列名 / 结构改名这类编程错误直接冒泡，由 ``collect``
    记成该步失败。``levels`` 只给测试换链用。

    第四个返回值是出数那一级留下的去重说明（:class:`TurnoverReading` 的 ``note``，没有留痕
    时为空串）：它必须跟着读数一起交出去，由 :func:`fetch_turnover` 写成 ``_missing`` 条目。
    """
    attempts: List[Dict[str, str]] = []
    skipped = 0
    for source, load in TURNOVER_CHAIN if levels is None else levels:
        label = TURNOVER_LABELS.get(source, source)
        try:
            reading = load(symbol)
            rate = _finite(reading)
        except TurnoverLevelSkipped as exc:  # 口径红线主动跳过：不算失败，也不写降级说明
            logger.info("换手率通道跳过 %s —— %s", label, exc)
            skipped += 1
            continue
        except DEGRADABLE_ERRORS as exc:  # 只有预期内的降级异常才退到下一级
            # 分类口径：IO / 解析类由 DEGRADABLE_ERRORS 兜；结构性意外由各级自己抛 DataUnavailable
            # 并带上原因。列名 / 属性 / 类型这类编程错误不在这里：它们必须冒泡成 step failure。
            reason = f"{type(exc).__name__}: {exc}"
        else:
            if rate is not None:
                # 全市场那几级把去重留痕挂在读数上（:class:`TurnoverReading`）：它随读数一起
                # 出去，调用方才能在响应里看到「这一次去重缺名称依据」。普通 float 没有这个属性。
                return rate, source, attempts, str(getattr(reading, "note", "") or "")
            reason = "空数据"
        attempts.append({"source": source, "error": f"{label} {_short_reason(reason)}"})
        logger.warning("换手率通道降级 %s —— %s", label, reason)
    if not attempts:
        # 全部按口径跳过时没有一条失败原因可列：说「0 级取数全部失败」只会误导排查
        raise DataUnavailable(f"换手率没有可用通道：{skipped} 级全部按口径跳过（本级主动放弃，不是取数失败）")
    skipped_text = f"，另有 {skipped} 级按口径跳过" if skipped else ""
    raise DataUnavailable(
        f"换手率 {len(attempts)} 级取数全部失败{skipped_text}："
        + "；".join(item["error"] for item in attempts)
    )


def _turnover_degraded(attempts: Sequence[Mapping[str, str]], used: str) -> List[Dict[str, str]]:
    """把降级前几级的失败原因收成一条「换手率降级」说明；第一级就成功时不给说明。"""
    if not attempts:
        return []
    # 「已用哪一级」是这条说明的结论，先把后缀与分隔符的额度留出来，再按剩余额度平分给每条原因：
    # 整条不超过 TURNOVER_NOTE_MAX，否则「四级全挂时按链序装下每条原因」的上限就不成立了。
    suffix = f"，已用{TURNOVER_LABELS.get(used, used)}"
    count = max(1, len(attempts))
    room = max(1, TURNOVER_NOTE_MAX - len(suffix) - (count - 1))
    budget = max(1, min(TURNOVER_REASON_MAX, room // count))
    reasons = "；".join(_short_reason(str(item.get("error") or ""), budget) for item in attempts)
    return [
        {
            "step": "turnover",  # 显式带上组名：_short_of_reading 只对换手率这一组免 partial
            "item": TURNOVER_DEGRADED,
            "error": f"{_short_reason(reasons, max(1, TURNOVER_NOTE_MAX - len(suffix)))}{suffix}",
        }
    ]


def _turnover_name_basis(note: str) -> List[Dict[str, str]]:
    """去重缺名称依据的留痕条目；没有留痕时不给说明。

    与「换手率降级」分开写，因为说的是两件事：那条说**换过源**，这条说**这次均值按什么认只**
    （缺名称依据时同号不同所只能退回交易所标记兜底）。两条都进 ``missing``、都不算缺读数。
    """
    text = " ".join(str(note or "").split())
    if not text:
        return []
    return [
        {
            "step": "turnover",  # 显式带上组名：软降级判定与 _short_of_reading 都按它认
            "item": TURNOVER_NAME_BASIS,
            "error": _short_reason(text, TURNOVER_NOTE_MAX),
        }
    ]


def fetch_turnover(
    trade_date: str,
    symbol: Optional[str] = None,
    *,
    levels: Optional[Sequence[Tuple[str, Any]]] = None,
    **_: Any,
) -> Dict[str, Any]:
    """换手率：全市场个股换手率的算术均值（传 ``symbol`` 时改取单只标的）。

    四级降级链见 :data:`TURNOVER_CHAIN`，任一级出数即停。返回体保留 ``turnover_rate``，
    并新增 ``turnover_source`` 记这次读数实际出自哪一级；前几级失败而最终出数时，失败原因
    按顺序收成一条「换手率降级」说明进 ``_missing``，四级全失败才抛 ``DataUnavailable``。

    出数那一级要是留下了去重说明（缺名称依据），另写一条「换手率去重缺名称依据」进
    ``_missing``：读数在、只留痕，但**必须对调用方可见**，只落 WARNING 日志就是静默降级。
    ``symbol`` 传空串按「没传」处理（与端点 ``?symbol=`` 留空的语义一致），不退化成报错。
    """
    wanted = str(symbol).strip() if symbol is not None else ""
    raw = RawSymbol(wanted) if wanted else None  # 交易所标记只在这层之后还完整
    rate, source, attempts, note = _turnover_reading(raw, levels=levels)
    payload: Dict[str, Any] = {"turnover_rate": round(rate, 2), TURNOVER_SOURCE_KEY: source}
    degraded = [*_turnover_degraded(attempts, source), *_turnover_name_basis(note)]
    if degraded:
        payload[MISSING_KEY] = degraded
    return payload


FETCHERS: Dict[str, Any] = {
    "limit_up_down": fetch_limit_up_down,
    "margin": fetch_margin,
    "turnover": fetch_turnover,
}


def collect(
    *,
    trade_date: str,
    previous: Optional[Mapping[str, Any]] = None,
    symbol: Optional[str] = None,
    force_fail: bool = False,
    fetchers: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """跑三组取数通道：硬失败记 ``errors``，通道内软缺项记 ``missing``，互不中断。"""
    table = dict(fetchers or FETCHERS)
    values: Dict[str, Any] = {}
    errors: List[Dict[str, Any]] = []
    missing: List[Dict[str, Any]] = []
    for step, fetcher in table.items():
        if force_fail:
            errors.append({"step": step, "error": "ForcedFailure"})
            continue
        try:
            result = dict(fetcher(trade_date, previous=previous, symbol=symbol) or {})
        except Exception as exc:  # 单组失败不中断其余两组，便于一次看清缺哪项
            logger.warning("资金活跃度取数失败：%s / %s", step, type(exc).__name__)
            errors.append({"step": step, "error": type(exc).__name__})
            continue
        for item in result.pop(MISSING_KEY, None) or ():
            missing.append({"step": step, **dict(item)})
        values.update(result)
    return {"values": values, "errors": errors, "missing": missing, "steps": tuple(table)}


# ---------------------------------------------------------------------------
# 组帧：三指标快照
# ---------------------------------------------------------------------------

def build(
    *,
    demo: bool = False,
    force_fail: bool = False,
    trade_date: Optional[str] = None,
    symbol: Optional[str] = None,
    engine: Any = None,
    fetchers: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """产出一份当日快照：取到多少落多少，一项都没取到才回落上一份并置 ``stale=true``。"""
    day = resolve_trade_date(trade_date)
    if demo:
        return _demo_build(day=day, force_fail=force_fail)
    previous = load_latest(engine=engine)
    outcome = collect(
        trade_date=day,
        previous=previous,
        symbol=symbol,
        force_fail=force_fail,
        fetchers=fetchers,
    )
    errors = list(outcome["errors"])
    missing = list(outcome["missing"])
    gaps = [
        *missing,
        *({"step": item.get("step"), "item": "取数失败", "error": item.get("error")} for item in errors),
    ]
    values = outcome["values"]
    if not values:
        # 一项都没取到：整份快照回落，不是「部分成功」—— 置 stale 由 fallback 负责，partial 为 False。
        # 换手率软降级不会走到这里：能写降级说明就说明换手率那一级出数了，values 不会是空的。
        if symbol:
            # 单只标的不一样：库里的上一份是当日**全市场**快照（或另一只票的读数），
            # 口径与这只票无关，拿它顶替就是把全市场均值当成这只票的读数报出去。
            # missing 显式传进去，view_for 不会走 _missing_steps 那条「按 STEP_FIELDS 补缺项」的路，
            # 所以这份空读数视图的缺项只来自真实 gap，不会凭空给每一项补一条「读数缺失」。
            # 一项都没取到就一条原因都不许丢：这里传原始的 gaps，不按「软降级」过滤。
            # 正常路径下软降级说明只在换手率出数时才产生（那时 values 非空，走不到这一支），
            # 但过滤是拿「调用方假设」当保证：真出现这种条目时它会连失败原因一起消失。
            # partial 由下面显式置 False，与 message 不冲突，所以不需要靠过滤来避重。
            view = view_for({"trade_date": day}, missing=gaps)
            view["errors"] = errors
            view["stale"] = True
            view["partial"] = False
            view["message"] = SYMBOL_MISSING
            return view
        view = fallback(errors=errors, engine=engine)
        view["missing"] = gaps
        view["partial"] = False
        return view
    turnover_source = str(values.get(TURNOVER_SOURCE_KEY) or "")
    row = record(trade_date=day, values=values, engine=engine, symbol=symbol)
    note = str(row.pop(SYMBOL_NOTE_KEY, "") or "")
    gaps.extend(_value_gaps(row, gaps, outcome.get("steps")))
    view = view_for(row, missing=gaps, turnover_source=turnover_source)
    view["errors"] = errors
    view["partial"] = bool(_short_of_reading(gaps))
    degraded = [gap for gap in gaps if _is_turnover_degraded(gap)]
    if view["partial"]:
        view["message"] = partial_message(gaps)
    elif degraded:
        # 只有换手率软降级这一类说明时才提示「换源」；其它读路径的缺项走 partial 那一支
        view["message"] = degraded_message(degraded)
    if note:
        # 归一化失败落的是全市场行：读数照常出，但要明说「你要的标的没认出来」，
        # 且不并进 partial —— 这不是缺读数，是口径退了一步。
        view["missing"].append({"step": "turnover", "item": SYMBOL_NOTE_ITEM, "error": note})
        view["message"] = f"{view['message']}；{note}" if view["message"] else note
    return view


def _value_gaps(
    row: Mapping[str, Any],
    gaps: Sequence[Mapping[str, Any]],
    steps: Optional[Iterable[str]] = None,
) -> List[Dict[str, str]]:
    """补点没读到的读数：整组为空给一条「读数缺失」，只缺部分字段就逐字段点名。

    ``gaps`` 只收通道自报的缺项与硬失败；某一组通道悄悄返回空读数或只回来一部分字段时
    不会自报，这里按 ``STEP_FIELDS`` 反查补上，避免响应显示 partial 却不点名缺什么。

    去重口径：整组为空时，只有这一组**从没被点名**才补一条「读数缺失」；只缺部分字段时，
    逐字段点名，但通道已经自报过的同名字段（例如明细档没有融券列时报的「融券余额」）
    不再重复。``collect`` 已给每条补了 ``step``。

    ``steps`` 是本次真正跑过的取数组：不在其中的组不点名（没被要求取数不等于缺数）。
    依赖上一份快照的派生读数（``DERIVED_FIELDS``，如首次同步时的融资余额环比）也不算缺口，
    且不进「整组为空」的分母（见 :func:`judged_fields`）。
    """
    known_steps = {str(item.get("step") or "") for item in gaps}
    known_items = {str(item.get("item") or "") for item in gaps}
    extra: List[Dict[str, str]] = []
    for step, names in STEP_FIELDS.items():
        if steps is not None and step not in steps:
            continue  # 这一组本次根本没被要求取数，不算缺口
        fields = judged_fields(names)
        blank = [name for name in fields if _blank(row.get(name))]
        if not blank:
            continue
        if len(blank) == len(fields):
            # 整组没有读数：这一组已经被点名（通道失败 / 整组为空）就不再重复
            if step not in known_steps:
                extra.append({"step": step, "item": "读数缺失", "error": "empty"})
            continue
        for name in blank:
            label = FIELD_LABELS.get(name, name)  # 新增字段忘了配中文名时退回字段名，不炸
            # 通道自己已经点过这个字段（例如明细档没有融券列时报的「融券余额」）就不重复
            if label in known_items or f"{label}缺失" in known_items:
                continue
            extra.append({"step": step, "item": f"{label}缺失", "error": "empty"})
    return extra


def _gap_label(gap: Mapping[str, Any], *defaults: str) -> str:
    """一条缺项 / 降级条目的标签：``组名（项名：原因）``。

    项名只是这一类的默认文案（例如换手率软降级恒为「换手率降级」）时不再重复一遍：
    重复的标签会把真正的失败原因挤到后面，读的人还得在括号里再找一次。``defaults`` 按优先级
    给出「不用再点名」的项名，第一个兼作项名缺失时的兜底文案。
    """
    step = str(gap.get("step") or "").strip()
    item = str(gap.get("item") or "").strip()
    error = str(gap.get("error") or "").strip()
    body = error if item in defaults else f"{item or defaults[0]}：{error}"
    return f"{step}（{body}）" if step else body


def degraded_message(gaps: Sequence[Mapping[str, Any]]) -> str:
    """只有软降级、没有缺读数时的提示语：换源与「去重缺名称依据」各说各的。

    两类软降级的含义不同，不能共用同一句话：换源是「读数由备用源出」，缺名称依据是「读数还是
    原源给的，只是认只依据让了一步」。借用换源那句会把后者说成换过数据源 —— 读的人会去找降级链，
    而真正要看的是名称字段。同一类有多条时按链序排。
    """
    swapped = [item for item in gaps if str(item.get("item") or "") == TURNOVER_DEGRADED]
    unnamed = [item for item in gaps if str(item.get("item") or "") == TURNOVER_NAME_BASIS]
    parts: List[str] = []
    if swapped:
        labels = "；".join(_gap_label(item, *TURNOVER_SOFT_ITEMS) for item in swapped)
        parts.append(f"{DEGRADED_NOTE}：{labels}")
    if unnamed:
        detail = "；".join(str(item.get("error") or "").strip() for item in unnamed)
        parts.append(f"{NAME_BASIS_NOTE}：{detail}")
    return "；".join(parts) if parts else DEGRADED_NOTE


def _is_turnover_degraded(gap: Mapping[str, Any]) -> bool:
    """是不是换手率的软降级条目（换源 / 去重缺名称依据）：项名 + 组名一起判。

    读数在、只是口径上让了一步，所以**不进**缺读数清单：部分失败横幅与 partial 判定共用
    :data:`TURNOVER_SOFT_ITEMS` 这一份口径，不各写一套。
    """
    return (
        str(gap.get("item") or "") in TURNOVER_SOFT_ITEMS
        and str(gap.get("step") or "turnover") == "turnover"
    )


def _short_of_reading(gaps: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """真正让快照「缺读数」的条目：换手率软降级只留痕，不参与 partial 判定。

    三项指标都有读数时，前面几级失败而最终出数不该把整份快照标成 partial —— 那是「换过源」，
    不是「缺数」。软降级仍原样留在 ``missing`` 里，排障照样看得到。
    """
    return [gap for gap in gaps if not _is_turnover_degraded(gap)]


def partial_message(gaps: Sequence[Mapping[str, Any]]) -> str:
    """部分失败提示语：点名缺了哪几项，并说明已取到的读数照常落库。

    换手率软降级不并进缺项清单：它是「换过源、读数还在」，挂在「部分指标取数失败」下会让
    排障以为换手率没取到。但它也不丢：附在末尾说清换了哪一级（条目同时留在 ``missing``）。
    """
    missing = [item for item in gaps if not _is_turnover_degraded(item)]
    degraded = [item for item in gaps if _is_turnover_degraded(item)]
    labels = [_gap_label(item, "取数失败") for item in missing]
    body = f"{PARTIAL}：{'；'.join(labels)}" if labels else PARTIAL
    if not degraded:
        return body
    # 软降级有两类（换源 / 去重缺名称依据），按各自项名说清：统称「换源」会把
    # 「本次去重缺名称依据」说成换过数据源，读的人会去找降级链而不是名称字段。
    swapped = "；".join(_gap_label(item, *TURNOVER_SOFT_ITEMS) for item in degraded)
    # 措辞避开「换手率降级」这四个字：那是缺项清单里的项名，混进横幅会被读成「换手率缺数」。
    return f"{body}（换手率软降级，不算缺项：{swapped}）"


def fallback(*, errors: Optional[Sequence[Mapping[str, Any]]] = None, engine: Any = None) -> Dict[str, Any]:
    """三组全部取不到：回放上一份快照并置 ``stale=true``；一份都没有就明说无数字。

    回落读的也是全市场那一份：库里没有第二个口径可回落。
    """
    row = load_latest(engine=engine)
    if row is None:
        view = empty_view(SOURCE_DOWN, stale=True)
    else:
        view = view_for(row)
        view["stale"] = True
        view["message"] = message_for(stale=True, trade_date=row.get("trade_date"))
    view["errors"] = [dict(item) for item in errors or []]
    return view


def view_for(
    row: Mapping[str, Any],
    *,
    demo: bool = False,
    message: str = "",
    missing: Optional[Sequence[Mapping[str, Any]]] = None,
    turnover_source: str = "",
) -> Dict[str, Any]:
    """把一行库记录转成端点响应体（三组读数 + 交易日 + 降级与缺项标记）。

    ``turnover_source`` 是本次取数命中的换手率等级（``ths`` / ``eastmoney`` / ``tencent`` /
    ``sina``），由 ``build`` 从通道返回值透传：库表没有这一列，读路径与回落上一份快照时为
    空串，前端据此区分「本次读数来自哪一级」与「读的是历史行」。
    """
    dist = row.get("lianban_dist")
    if not isinstance(dist, dict):
        dist = db.load_json(dist)
    gaps = [dict(item) for item in missing] if missing is not None else _missing_steps(row)
    view = {
        "status": "ok" if _has_readings(row) else "empty",
        "demo": bool(demo or row.get("demo")),
        "stale": bool(row.get("stale")),
        "partial": bool(_short_of_reading(gaps)),
        "trade_date": row.get("trade_date"),
        "updated_at": row.get("created_at"),
        "source": row.get("source") or ("demo" if demo else SOURCE),
        "message": message,
        "limit_up": {
            "count": _number(row.get("limit_up_count")),
            "lianban_dist": {str(key): int(value) for key, value in dist.items()},
        },
        "limit_down": {"count": _number(row.get("limit_down_count"))},
        "margin": {
            "balance": _number(row.get("margin_balance")),
            "short_balance": _number(row.get("short_balance")),
            "change_pct": _number(row.get("margin_change_pct")),
        },
        "turnover": {
            "current": _number(row.get("turnover_rate")),
            "ma5": _number(row.get("turnover_ma5")),
            "source": str(turnover_source or ""),
        },
        "missing": gaps,
    }
    return view


def empty_view(message: str, *, stale: bool = False) -> Dict[str, Any]:
    """无任何快照时的响应：字段留空，不给 0，也不编造读数。"""
    return {
        "status": "empty",
        "demo": False,
        "stale": bool(stale),
        "partial": False,
        "trade_date": None,
        "updated_at": None,
        "source": "",
        "message": message,
        "limit_up": {"count": None, "lianban_dist": {}},
        "limit_down": {"count": None},
        "margin": {"balance": None, "short_balance": None, "change_pct": None},
        "turnover": {"current": None, "ma5": None, "source": ""},
        "errors": [],
        "missing": [],
    }


def message_for(*, stale: bool, trade_date: Optional[str] = None) -> str:
    """降级提示语：过期或回落时明说数据源不可用与回落的交易日。"""
    if not stale:
        return ""
    return f"{SOURCE_DOWN}"


def is_stale(row: Mapping[str, Any], expected: Optional[str] = None) -> bool:
    """快照是否过期：显式 ``stale`` 标记，或交易日早于最近一个已收盘交易日。"""
    if row.get("stale"):
        return True
    day = str(row.get("trade_date") or "")
    if not day:
        return True
    target = normalize_trade_date(expected) or resolve_trade_date(None)
    return day < target


# ---------------------------------------------------------------------------
# 演示样例（不读库、不写库、不联网）
# ---------------------------------------------------------------------------

DEMO_DAY = "2026-10-16"
DEMO_PREVIOUS_DAY = "2026-10-15"

DEMO_READINGS: Dict[str, Any] = {
    "limit_up_count": 42,
    "limit_down_count": 6,
    "lianban_dist": {"1": 32, "2": 7, "3": 3, "4": 0, "5": 1},
    "margin_balance": 1.82e12,
    "short_balance": 9.64e10,
    "margin_change_pct": 0.43,
    "turnover_rate": 2.14,
    "turnover_ma5": 1.97,
}

DEMO_PREVIOUS: Dict[str, Any] = {
    **DEMO_READINGS,
    "limit_up_count": 37,
    "limit_down_count": 9,
    "margin_balance": 1.79e12,
    "margin_change_pct": 0.21,
    "turnover_rate": 2.02,
    "turnover_ma5": 1.93,
}


def _demo_build(*, day: str, force_fail: bool) -> Dict[str, Any]:
    """演示样例：``force_fail`` 时回放上一交易日样例并置 ``stale=true``。"""
    if force_fail:
        row = {"trade_date": DEMO_PREVIOUS_DAY, **DEMO_PREVIOUS}
        view = view_for(row, demo=True)
        view["stale"] = True
        view["message"] = message_for(stale=True, trade_date=DEMO_PREVIOUS_DAY)
        view["errors"] = [{"step": step, "error": "ForcedFailure"} for step in FETCHERS]
        return view
    row = {"trade_date": DEMO_DAY, **DEMO_READINGS}
    view = view_for(row, demo=True)
    view["errors"] = []
    return view


# ---------------------------------------------------------------------------
# 交易日与工具
# ---------------------------------------------------------------------------

def _row_to_dict(row: Mapping[str, Any]) -> Dict[str, Any]:
    data = dict(row)
    data["lianban_dist"] = db.load_json(data.get("lianban_dist"))
    data["stale"] = bool(data.get("stale"))
    return data


def _has_readings(row: Mapping[str, Any]) -> bool:
    return any(row.get(name) is not None for name in FIELDS)


def _missing_steps(row: Mapping[str, Any]) -> List[Dict[str, str]]:
    """从落库行反推哪几项整组没有读数，让读路径也能看到缺项。"""
    gaps: List[Dict[str, str]] = []
    for step, names in STEP_FIELDS.items():
        fields = judged_fields(names)
        if fields and all(_blank(row.get(name)) for name in fields):
            gaps.append({"step": step, "item": "读数缺失", "error": "empty"})
    return gaps


def _blank(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, (str, dict, list)):
        return not value
    return False


def _number(value: Any) -> Optional[float]:
    """宽松转数：非法值与 ``NaN`` 一律回 ``None``，不把脏值带进结果。"""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def _pick(record: Mapping[str, Any], names: Iterable[str]) -> Any:
    for name in names:
        if name in record:
            return record.get(name)
    return None


def _is_empty(frame: Any) -> bool:
    return frame is None or bool(getattr(frame, "empty", True))


def _row_count(frame: Any) -> int:
    if _is_empty(frame):
        return 0
    return int(len(frame))


def _lianban_dist(frame: Any) -> Dict[str, int]:
    """涨停池的连板数分布（缺列时返回空字典，不臆造档位）。"""
    if _is_empty(frame) or "连板数" not in getattr(frame, "columns", []):
        return {}
    counts = frame["连板数"].value_counts().sort_index()
    return {str(int(level)): int(count) for level, count in counts.items()}


def _margin_row(frame: Any, trade_date: str) -> Tuple[Optional[Mapping[str, Any]], str]:
    """取不晚于当日的最近一行，连同该行的披露日一并返回（融资融券按 T+1 披露）。

    当日尚未披露属常态：返回最近一期并让调用方按披露日算滞后，不因为没赶上当日就整组判死。
    行内没有交易日期列时（例如按日查询的明细表）整表即当次查询的那一天，披露日记为空。
    只有「一行都不晚于目标日」才回 ``(None, "")`` —— 那时确实没有可用数据，绝不借用未来数据。
    """
    if _is_empty(frame):
        return None, ""
    records = [dict(item) for item in frame.to_dict(orient="records")]
    if not records:
        return None, ""
    wanted = normalize_trade_date(trade_date)
    dated = [
        (normalize_trade_date(_pick(record, ("信用交易日期", "交易日期", "日期", "date"))), record)
        for record in records
    ]
    if not any(day for day, _ in dated):
        return records[-1], ""
    if not wanted:
        known = [(day, record) for day, record in dated if day]
        # 目标日归一化不出来时，取「最后一个能解析出日期的行」，行与披露日必须同源
        return (known[-1][1], known[-1][0]) if known else (records[-1], "")
    for day, record in reversed(dated):
        if day and day <= wanted:
            return record, day
    return None, ""


def _lag_days(disclosed: str, trade_date: str) -> Optional[int]:
    """披露日落后目标日几个**自然日**；0 表示当期即目标日，任一侧无法归一化时返回 ``None``。

    口径选自然日而不是交易日：交易日历在降级环境里会退回「周末规则」，法定假日一律算交易日，
    给出的交易日数反而更不可信；自然日由两个日期直接相减，口径单一、可复核、无外部依赖。
    ``None`` 表示「滞后未知」，调用方必须如实标注，不得当成 0（当日披露）。
    """
    data_day = normalize_trade_date(disclosed)
    target = normalize_trade_date(trade_date)
    if not data_day or not target:
        return None
    try:
        return max((date.fromisoformat(target) - date.fromisoformat(data_day)).days, 0)
    except ValueError:  # 归一化只保证 8 位数字，非法月日按「未知」处理
        logger.warning("披露日与目标日无法相减，滞后按未知处理：%s / %s", data_day, target)
        return None
