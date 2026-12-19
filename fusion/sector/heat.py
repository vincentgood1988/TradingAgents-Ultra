"""板块热度：按字段取数、三因子热度计算与 ``fusion_sector_signal`` 落库。

取数一律走统一字段执行器（``fusion.adapters.field_executor.fetch_field``）：三个字段各自
声明支持的源，执行器按全局链顺序逐级降级，本模块没有私有链。

- ``sector.change_pct``：腾讯二级行业榜 → 腾讯单板块批量 → 新浪行业；
- ``sector.turnover``：腾讯二级行业榜 → 腾讯单板块批量 → 本地成分股 + 新浪个股行情合成；
- ``sector.net_inflow``：腾讯二级行业榜 → 同花顺行业汇总（90 大类）。

东财板块接口对线上出口在连接层被掐断，按 2026-11-30 定调从链上移除。腾讯二级行业
（``getRank?board_type=hy2``）实测 124 个板块，涨跌幅 / 换手率 / 主力净流入三列齐全，
是唯一稳定的双字段源；腾讯单板块批量（``qt.gtimg.cn/q=pt<code>``）没有净流入列，所以
净流入在腾讯不可用时换到同花顺，按精确同名挂接、对不上的记 ``name_unmatched``，出处与
粒度如实写在 ``net_inflow_source``。

本地层：三个字段共用一张 ``fusion_sector_signal`` 表（整张横截面一次写）。请求路径先读
本地，新鲜就直接返回、不发网络；落后或为空时只投递后台补数并立即返回本地已有行。

金额一律按「元」进出：同花顺按亿元、腾讯按万元给数，只在取数出口折一次。热度是
**横截面**口径（同一交易日全部板块一起比），横截面数据整链失败时返回空结果并标
``degraded``，由调用方降级展示，不阻塞其它任务、不伪造读数。不填 0、不填均值、不拿
成交额反算换手率、不拿别的板块顶替。
"""

from __future__ import annotations

import logging
import math
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from sqlalchemy import text

from fusion import db
from fusion.adapters import FusionAdapter, FusionAdapterRegistry, FusionError, FusionErrorCode
from fusion.adapters.field_executor import FieldOutcome, fetch_field, run_sync as _run_blocking
from fusion.adapters.field_spec import FieldSpec, get_field, register_field
from fusion.adapters.local_tier import LocalTier
from fusion.trading_days import normalize_trade_date, resolve_trade_date

logger = logging.getLogger(__name__)

TABLE = "fusion_sector_signal"
DEFAULT_CHAIN = "sector_board,sector_flow"
CHAIN_KEY = "FUSION_SECTOR_CHAIN"
TOP_N_KEY = "FUSION_SECTOR_TOP_N"
DEFAULT_TOP_N = 20
MAX_TOP_N = 60
#: 轮动趋势回看的交易日数。
HISTORY_DAYS = 5

#: 金额口径换算常数：同花顺资金流页按「亿元」、腾讯板块榜按「万元」给数，
#: 取数出口统一折成「元」，下游不再补换算。
YI = 1.0e8
WAN = 1.0e4
UNIT_YUAN = "yuan"
UNIT_YI = "yi"
UNIT_WAN = "wan"
#: 落库行没有记下单位时对外报「未知」，不把旧口径当元报出去。
UNIT_UNKNOWN = "unknown"

#: 成分股加权的合成源标识：与东财官方板块口径、同花顺 / 新浪板块表都分开，
#: 前端与运营据此知道「这一列是算出来的」。
COMPOSITE_SOURCE = "sector_board_composite"

#: 合成级净流入的实际出处：同花顺行业汇总表，与资金流槽的 ``sector_flow_ths`` 同一张表。
#: 合成行按字段标注出处，不靠 ``source`` / family 承载这个信息。
THS_FLOW_SOURCE = "sector_flow_ths"

#: 腾讯二级行业榜（hy2）：一次返回全表 124 个板块。
TENCENT_RANK_URL = "http://proxy.finance.qq.com/cgi/cgi-bin/rank/pt/getRank"
TENCENT_RANK_PARAMS: Mapping[str, Any] = {
    "board_type": "hy2",
    "sort_type": "price",
    "direct": "down",
    "offset": 0,
    "count": 200,
}
#: 腾讯单板块行情批量：``q=pt01801120,pt01801121``，GBK 正文，按 ``~`` 分段
#: （[1] 板块名 / [32] 涨跌幅 / [38] 换手率，共 63 段；没有净流入列）。
TENCENT_PT_URL = "http://qt.gtimg.cn/q="
TENCENT_HEADERS: Mapping[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://gu.qq.com/",
}

#: 字段链里的源名（``FieldSpec.sources`` 用这一组）：按源的真实身份命名，不复用槽位名。
SOURCE_TENCENT_RANK = "tencent_rank"
SOURCE_TENCENT_PT = "tencent_pt"
SOURCE_SINA_SECTOR = "sina_sector"
SOURCE_SINA_MEMBERS = "sina_members"
SOURCE_THS_FLOW = "ths_flow"

#: 落库 ``source`` 字段的写法：板块源与资金流源分开，前端据此看出这一行是哪一段。
BOARD_SOURCE_LABEL: Dict[str, str] = {
    SOURCE_TENCENT_RANK: "sector_board_tencent_rank",
    SOURCE_TENCENT_PT: "sector_board_tencent_pt",
    SOURCE_SINA_SECTOR: "sector_board_sina",
    SOURCE_SINA_MEMBERS: COMPOSITE_SOURCE,
}
FLOW_SOURCE_LABEL: Dict[str, str] = {
    SOURCE_TENCENT_RANK: "sector_flow_tencent_rank",
    SOURCE_THS_FLOW: THS_FLOW_SOURCE,
}

#: 三个可降级字段的名字（字段注册表里的键）。
FIELD_CHANGE_PCT = "sector.change_pct"
FIELD_TURNOVER = "sector.turnover"
FIELD_NET_INFLOW = "sector.net_inflow"
#: 三个字段共用一份本地层：``fusion_sector_signal`` 存的是整张横截面，拆成三份表只会把
#: 同一份快照写三遍。``LocalTier.field`` 在这里只做后台补数的去重键。
LOCAL_FIELD = "sector.cross_section"

#: 合成换手率的覆盖率下限：板块成分股里能同时取到换手率与流通市值的比例。
#: 低于该比例整块留空——残缺样本的加权均值不是板块换手率。
COMPOSITE_MIN_COVERAGE = 0.8

#: 一次合成至少要拿到这么多只个股行情；分页被截断时宁可整级失败，不拿抽样当全市场。
COMPOSITE_MIN_UNIVERSE = 3000

#: 一个板块至少要匹配到这么多只成分股才出换手率：单只股票决定整个板块的加权值
#: 不是板块口径，即使比例上「覆盖了 100%」也不行。
COMPOSITE_MIN_MATCHED = 2

#: 新浪全市场列表：``turnoverratio`` 是换手率、``nmc`` 是流通市值（万元），同一行返回。
#: 分页口径与 ``fusion/activity/snapshot.py`` 的换手率通道一致（同一端点、``num=100`` 上限、
#: 同样以空页判尾）；那边只服务「全市场均值」、读行后丢掉 ``nmc``，无法直接复用，
#: 这里按合成换手率的需要把原始行保留下来。
SINA_SPOT_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php"
    "/Market_Center.getHQNodeData"
)
SINA_SPOT_PAGE_SIZE = 100
#: 翻页上限：全 A 约 5576 只按 100 行一页只需 56 页；封顶同时是取数页数的最坏上界。
#: 短页之后的确认页不计入上限：它只回答「还有没有下一页」，与 activity 的换手率通道同口径。
SINA_SPOT_MAX_PAGES = 80
COMPOSITE_HTTP_TIMEOUT = 20.0
COMPOSITE_HEADERS: Mapping[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://finance.sina.com.cn",
}

#: 板块取数源的命名体系：同族的两段数据才按板块名做键对齐。
#: 腾讯一与腾讯二共用一套二级行业名；同花顺与新浪各是一套行业名。
SOURCE_FAMILY: Dict[str, str] = {
    "sector_board_tencent_rank": "tencent",
    "sector_board_tencent_pt": "tencent",
    "sector_flow_tencent_rank": "tencent",
    # 本地成分股合成：板块名来自本地行业映射表（东财口径），与腾讯的二级行业名不同源。
    "sector_board_composite": "eastmoney",
    # 历史行仍会带这几个旧源名：读旧库时按原体系判族，不重新解释。
    "sector_board": "eastmoney",
    "sector_flow": "eastmoney",
    "sector_board_ths": "ths",
    "sector_flow_ths": "ths",
    "sector_board_sina": "sina",
}
#: 允许跨命名体系按精确同名挂接的源：同花顺行业汇总只有净流入这一列可用，
#: 2026-11-30 实测与腾讯二级行业有 49 个同名板块，能对上的按名字挂、对不上的记
#: ``name_unmatched``；出处与粒度仍按同花顺标注，不让读者误以为是 124 细分口径。
NAME_ALIGNED_SOURCES = frozenset({SOURCE_THS_FLOW})

#: 缺因子的原因码：区分「源没有该字段」与「两段数据没配上」。
#: 按行写进 ``<因子>_gap``，出接口时汇总到 ``missing_factors.gaps``。
GAP_SOURCE_LACKS_FIELD = "source_lacks_field"
GAP_FLOW_SEGMENT_EMPTY = "flow_segment_empty"
GAP_CROSS_SOURCE = "cross_source_unpaired"
GAP_NAME_UNMATCHED = "name_unmatched"
#: 合成级的两条缺口原因：成分股映射表里没有成员 / 有成员但覆盖率不到阈值。
GAP_COMPOSITE_NO_MEMBERS = "composite_no_members"
GAP_COMPOSITE_COVERAGE = "composite_coverage_insufficient"

#: 热度因子权重（合计 1.0）：涨幅、资金、换手三档。
#: 原四因子里的「集中度」实际取的是领涨股涨跌幅，已改名 ``leader_pct`` 并退出权重，
#: 剩余三档按原比例 0.40:0.30:0.15 等比放大回 1.0。
WEIGHTS: Dict[str, float] = {
    "change_pct": 0.47,
    "net_inflow": 0.35,
    "turnover": 0.18,
}

#: 因子打分区间：涨幅按百分点、换手按百分比；资金走横截面对数压缩，不用固定区间。
FACTOR_RANGES: Dict[str, Sequence[float]] = {
    "change_pct": (-6.0, 6.0),
    "turnover": (0.0, 8.0),
}

#: 三个因子全缺时的中性热度：没有可用证据，只保一个中性分，不参与横截面区分。
NEUTRAL_HEAT = 50.0

#: 热度分档（从高到低），用于前端色阶与文案。
HEAT_LEVELS: Sequence[Any] = (
    (75.0, "过热"),
    (60.0, "温热"),
    (45.0, "温和"),
    (30.0, "偏冷"),
    (0.0, "寒冷"),
)

#: ``rank`` 是 MySQL 8.0 的保留字：建表语句、选择列表、``ORDER BY`` 三处的列名位置都算，
#: 裸写任何一处整条语句就是 1064，所以该列名一律经 :func:`db.quote_ident` 生成。
RANK = db.quote_ident("rank")

DDL: Sequence[str] = (
    f"""
    CREATE TABLE IF NOT EXISTS fusion_sector_signal (
        id             INTEGER NOT NULL AUTO_INCREMENT,
        trade_date     VARCHAR(191) NOT NULL,
        sector_code    VARCHAR(191) NOT NULL,
        sector_name    TEXT,
        direction      TEXT,
        heat           REAL,
        rotation_score REAL,
        change_pct     REAL,
        net_inflow     REAL,
        net_inflow_5d  REAL,
        turnover       REAL,
        breadth        REAL,
        concentration  REAL,
        {RANK}         INTEGER,
        prev_rank      INTEGER,
        rotation_state TEXT,
        detail_json    TEXT,
        source         TEXT,
        created_at     TEXT,
        UNIQUE(trade_date, sector_code),
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE INDEX idx_fusion_sector_signal_day
        ON fusion_sector_signal(trade_date)
    """,
)

#: 写入列（顺序固定）。``concentration`` 是旧列：该口径已改名 ``leader_pct``，新行不再写值。
COLUMNS: Sequence[str] = (
    "trade_date",
    "sector_code",
    "sector_name",
    "direction",
    "heat",
    "rotation_score",
    "change_pct",
    "net_inflow",
    "net_inflow_5d",
    "turnover",
    "breadth",
    "concentration",
    "rank",
    "prev_rank",
    "rotation_state",
    "detail_json",
    "source",
    "created_at",
)

STATUS_SUCCESS = "success"
STATUS_EMPTY = "empty"
STATUS_DEGRADED = "degraded"
STATUS_DISABLED = "disabled"
STATUS_CLOSED = "closed"


def set_engine(engine: Any) -> None:
    """注入引擎（测试或独立进程使用）；传 None 回到底座引擎。"""
    db.set_engine(engine)


def ensure_schema(engine: Any = None) -> Any:
    return db.ensure_schema(DDL, engine=engine)


# ---------------------------------------------------------------------------
# 口径工具
# ---------------------------------------------------------------------------

def _number(value: Any) -> Optional[float]:
    """宽松转数：非法值与 ``NaN`` 一律回 ``None``，不把脏值带进计算。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def source_family(source: Any) -> str:
    """取数源所属的命名体系；未登记的源按源名自成一家（只有同名才算同族）。"""
    name = str(source or "").strip()
    return SOURCE_FAMILY.get(name, name)


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _linear(value: Optional[float], low: float, high: float) -> Optional[float]:
    """区间线性映射到 0-100；缺值不给分（``None``），由调用方按可用因子重归一权重。"""
    if value is None:
        return None
    if high <= low:
        return _clamp(float(value))
    return _clamp((float(value) - low) / (high - low) * 100.0)


def inflow_score(value: Optional[float], scale: float) -> float:
    """资金净流入映射到 0-100：按横截面最大绝对值做对数压缩，避免个别板块压倒性偏置。"""
    if value is None:
        return 50.0
    span = max(abs(float(scale)), 1.0)
    ratio = min(1.0, abs(float(value)) / span)
    magnitude = 50.0 * math.copysign(1.0, float(value)) * math.log1p(9.0 * ratio) / math.log(10.0)
    return _clamp(50.0 + magnitude)


def heat_level(heat: Optional[float]) -> str:
    """热度分档文案：过热 / 温热 / 温和 / 偏冷 / 寒冷。"""
    score = float(heat or 0.0)
    for threshold, label in HEAT_LEVELS:
        if score >= threshold:
            return label
    return HEAT_LEVELS[-1][1]


def effective_weights(missing: Iterable[str] = ()) -> Dict[str, float]:
    """按可用因子把权重等比放大到 1.0；缺的因子不占权重，也不再用 50 分顶替。"""
    skipped = set(missing)
    kept = {name: weight for name, weight in WEIGHTS.items() if name not in skipped}
    total = sum(kept.values())
    if total <= 0.0:
        return {}
    return {name: round(weight / total, 6) for name, weight in kept.items()}


def _factor_score(name: str, value: float, inflow_scale: float) -> Optional[float]:
    if name == "net_inflow":
        return inflow_score(value, inflow_scale)
    low, high = FACTOR_RANGES[name]
    return _linear(value, low, high)


def score_sector(row: Mapping[str, Any], inflow_scale: float) -> Dict[str, Any]:
    """单个板块的热度：只用可用因子算分，缺哪些因子在 ``missing_factors`` 里列明。"""
    values = {name: _number(row.get(name)) for name in WEIGHTS}
    missing = [name for name in WEIGHTS if values[name] is None]
    weights = effective_weights(missing)
    factors = {
        name: (
            None
            if values[name] is None
            else round(_factor_score(name, values[name], inflow_scale), 1)
        )
        for name in WEIGHTS
    }
    if not weights:
        total = NEUTRAL_HEAT
    else:
        total = sum(
            weight * _factor_score(name, values[name], inflow_scale)
            for name, weight in weights.items()
        )
    return {
        "heat": round(_clamp(total), 1),
        "heat_level": heat_level(total),
        "factors": factors,
        "missing_factors": missing,
        "weights_used": weights,
    }


def compute_heat(rows: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """横截面热度：同一交易日的全部板块一起算分并按热度降序排名。"""
    items = [dict(row) for row in rows]
    if not items:
        return []
    scale = max((abs(_number(item.get("net_inflow")) or 0.0) for item in items), default=0.0)
    scored: List[Dict[str, Any]] = []
    for item in items:
        result = score_sector(item, scale)
        item["heat"] = result["heat"]
        item["heat_level"] = result["heat_level"]
        item["factors"] = result["factors"]
        item["missing_factors"] = result["missing_factors"]
        item["weights_used"] = result["weights_used"]
        scored.append(item)
    scored.sort(key=lambda entry: (-float(entry["heat"]), str(entry.get("sector_name") or "")))
    for index, entry in enumerate(scored, 1):
        entry["rank"] = index
    return scored


def breadth_ratio(up_count: Any, down_count: Any) -> Optional[float]:
    """上涨家数占比（百分比）；两端都缺时回 ``None``。"""
    up = _number(up_count)
    down = _number(down_count)
    if up is None or down is None:
        return None
    total = up + down
    if total <= 0:
        return None
    return round(up / total * 100.0, 2)


def _key_number(value: Optional[float]) -> Optional[float]:
    """判等键里的浮点先按落库口径取两位小数，消掉不同计算路径带来的精度噪声。

    只用于拼判等键，不改写参与落库的原值；``None`` 仍回 ``None``，不归一成 0。
    """
    if value is None:
        return None
    return round(float(value), 2)


#: 判重前缀要剥离的尾部罗马数字后缀；带「级」的写法排在前面，先剥长后缀。
DEDUP_SUFFIXES: Sequence[str] = (
    "Ⅱ级", "Ⅲ级", "Ⅳ级", "Ⅴ级", "Ⅰ级", "Ⅱ", "Ⅲ", "Ⅳ", "Ⅴ", "Ⅰ",
)


def dedup_prefix(name: Any) -> str:
    """判重前缀：剥掉尾部罗马数字后缀后，≥4 字取前 4 字、<4 字取前 2 字。

    只用于生成判等键；输出里的 ``sector_name`` 仍用原始名称。
    """
    text = str(name or "").replace("\u3000", " ").replace("\xa0", " ").strip()
    for suffix in DEDUP_SUFFIXES:
        if text.endswith(suffix):
            text = text[: -len(suffix)].strip()
            break
    if not text:
        return ""
    return text[:4] if len(text) >= 4 else text[:2]


def dedup_key(name: Any, change_pct: Any) -> Optional[Tuple[str, float]]:
    """判等键：（前缀, 涨跌幅两位小数）。净流入不参与；涨跌幅或前缀缺值时不判重。

    涨跌幅刻意先取两位小数：两位小数内视为同一涨跌幅，用来消掉不同取数路径的精度噪声。
    """
    prefix = dedup_prefix(name)
    change = _key_number(_number(change_pct))
    if not prefix or change is None:
        return None
    return (prefix, change)


def _rank_number(value: Any) -> float:
    """折叠时的名次比较：缺名次视为最差（``inf``），有名次的行优先保留。"""
    rank = _number(value)
    return math.inf if rank is None else rank


def collapse_duplicates(rows: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """读路径折叠：同前缀同涨跌幅的行只留名次最靠前的一条（缺 rank 按出现先后），幂等。

    用于出接口前折叠历史脏行，不回写数据库；涨跌幅缺失或板块名为空的行原样保留。
    择优口径与写路径一致：名次小者胜，名次都缺时先出现者胜。
    """
    collapsed: List[Dict[str, Any]] = []
    positions: Dict[Tuple[str, float], int] = {}
    for row in rows:
        entry = dict(row)
        key = dedup_key(entry.get("sector_name"), entry.get("change_pct"))
        if key is None:
            collapsed.append(entry)
            continue
        position = positions.get(key)
        if position is None:
            positions[key] = len(collapsed)
            collapsed.append(entry)
            continue
        if _rank_number(entry.get("rank")) < _rank_number(collapsed[position].get("rank")):
            collapsed[position] = entry
    return collapsed


def merge_cross_section(
    board_rows: Iterable[Mapping[str, Any]],
    flow_rows: Iterable[Mapping[str, Any]],
    trace: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """按板块名对齐「行情」与「资金流」两段数据；缺一段时该字段留空，不臆造。

    只有同一命名体系（见 :data:`SOURCE_FAMILY`）的两段数据才做键对齐：东财、同花顺、
    新浪各是一套行业名，跨体系按名字硬配只会零匹配、且把「配不上」伪装成「源没有」。
    跨体系时资金流不落到行情行上，行情行保留自己那份（同花顺行情行与合成行都可能自带
    净流入，合成行的那份来自同花顺行业汇总）；行情行已经写明的缺口原因优先于本层的
    通用推断。每行用 ``net_inflow_gap`` 记下原因码；两段的源、是否对齐、匹配/未匹配
    行数写进 ``trace``，由 ``missing_factors.gaps`` 透出，不静默。

    同一板块可能以两种口径各占一行（如「照明设备Ⅱ」与「照明设备Ⅲ」）：
    剥掉罗马后缀后的名称前缀、涨跌幅两项同时相等才算重复（涨跌幅先归一到两位小数），
    净流入不参与判等，缺资金流也能合并。同组只留 rank 较小者，缺 rank 时按入参先后。
    """
    merged: Dict[str, Dict[str, Any]] = {}
    # 判重排序依据：名次 + 入参序号；不往结果里加字段。
    order: Dict[str, Tuple[float, int]] = {}
    seq = 0
    board_families: Set[str] = set()
    board_sources: List[str] = []
    board_count = 0
    for row in board_rows:
        name = str(row.get("sector_name") or "").strip()
        if not name:
            continue
        source = str(row.get("source") or "sector_board")
        inflow = _number(row.get("net_inflow"))
        turnover = _number(row.get("turnover"))
        board_families.add(source_family(source))
        board_sources.append(source)
        board_count += 1
        merged[name] = {
            "sector_code": str(row.get("sector_code") or name),
            "sector_name": name,
            "change_pct": _number(row.get("change_pct")),
            "turnover": turnover,
            "up_count": _number(row.get("up_count")),
            "down_count": _number(row.get("down_count")),
            "leader": str(row.get("leader") or ""),
            "leader_pct": _number(row.get("leader_pct")),
            "net_inflow": inflow,
            "net_inflow_unit": str(row.get("net_inflow_unit") or UNIT_YUAN),
            "net_inflow_5d": None,
            # 净流入的出处按行记录：合成级自带的是同花顺汇总（THS_FLOW_SOURCE），
            # 不能因为这一行的 ``source`` 是合成源就把出处也写成合成源。
            "net_inflow_source": str(
                row.get("net_inflow_source") or (source if inflow is not None else "")
            ),
            # 行情行自带的缺口原因（合成级按字段配同花顺汇总时写下）要随行带进合并，
            # 否则下面的通用归因会把它覆盖成更含糊的「两段没对齐」。
            "net_inflow_gap": str(row.get("net_inflow_gap") or ""),
            "flow_source": "",
            "turnover_gap": str(row.get("turnover_gap") or ""),
            # 换手率的实际出处：源直供时就是板块源；合成级会自带 COMPOSITE_SOURCE。
            # 这一列要随行落库，前端才能一眼分出「直供」与「成分股加权」。
            "turnover_source": str(
                row.get("turnover_source") or (source if turnover is not None else "")
            ),
            "turnover_coverage": row.get("turnover_coverage"),
            "turnover_members": row.get("turnover_members"),
            "turnover_matched": row.get("turnover_matched"),
            "source": source,
        }
        seq += 1
        rank = _number(row.get("rank"))
        order[name] = (rank if rank is not None else math.inf, seq)
    flow_families: Set[str] = set()
    flow_sources: List[str] = []
    flow_names: Set[str] = set()
    flow_count = 0
    matched = 0
    added_from_flow = 0
    unmatched_flow = 0
    #: 跨命名体系但按精确同名挂上的行数（如同花顺净流入挂到腾讯二级行业上）。
    name_aligned = 0
    name_alignable = False
    for row in flow_rows:
        name = str(row.get("sector_name") or "").strip()
        if not name:
            continue
        source = str(row.get("source") or "sector_flow")
        family = source_family(source)
        inflow = _number(row.get("net_inflow"))
        flow_families.add(family)
        flow_sources.append(source)
        flow_names.add(name)
        flow_count += 1
        entry = merged.get(name)
        aligns_by_name = bool(row.get("align_by_name"))
        if aligns_by_name:
            name_alignable = True
        if (
            entry is not None
            and not aligns_by_name
            and source_family(str(entry.get("source") or "")) != family
        ):
            # 同名但跨命名体系且这段资金流没声明可按名挂接：不做键对齐，行情行保留自己的
            # 值，只记下比对过哪一段资金流。板块名已存在，entry 不是 None，因此不会产生
            # 重复 sector；net_inflow 留空并记 cross_source_unpaired。
            unmatched_flow += 1
            entry["flow_source"] = entry.get("flow_source") or source
            continue
        if entry is None and board_families and family not in board_families:
            # 行情段有自己的命名体系，资金流里体系外的板块不单独立行。
            unmatched_flow += 1
            continue
        if entry is None:
            entry = merged[name] = {
                "sector_code": str(row.get("sector_code") or name),
                "sector_name": name,
                "change_pct": _number(row.get("change_pct")),
                "turnover": None,
                "up_count": None,
                "down_count": None,
                "leader": "",
                "leader_pct": None,
                "net_inflow": None,
                "net_inflow_unit": UNIT_YUAN,
                "net_inflow_5d": None,
                "net_inflow_source": "",
                "net_inflow_gap": "",
                "flow_source": source,
                "turnover_gap": "",
                "turnover_source": "",
                "turnover_coverage": None,
                "turnover_members": None,
                "turnover_matched": None,
                "source": source,
            }
            added_from_flow += 1
        else:
            matched += 1
            if aligns_by_name and source_family(str(entry.get("source") or "")) != family:
                name_aligned += 1
        seq += 1
        order.setdefault(name, (math.inf, seq))
        entry["flow_source"] = source
        if inflow is not None:
            entry["net_inflow"] = inflow
            entry["net_inflow_unit"] = str(row.get("net_inflow_unit") or UNIT_YUAN)
            entry["net_inflow_source"] = source
        entry["net_inflow_5d"] = _number(row.get("net_inflow_5d"))
        if entry.get("change_pct") is None:
            entry["change_pct"] = _number(row.get("change_pct"))
    # 净流入仍为空的行按「源没有该字段」与「两段数据没配上」分流归因。
    for name, entry in merged.items():
        if entry.get("net_inflow") is not None:
            continue
        if entry.get("net_inflow_gap"):
            # 行情行自己已经交代缺口（合成级按字段配同花顺汇总时写下的原因）。
            # 资金流槽只知道「两段命名体系没对齐」，用它覆盖只会丢掉更具体的原因。
            continue
        if not flow_names:
            entry["net_inflow_gap"] = GAP_FLOW_SEGMENT_EMPTY
        elif name in flow_names:
            # 名字在这一段资金流里，但源本身没给值：是源缺这一格，不是没配上。
            entry["net_inflow_gap"] = GAP_SOURCE_LACKS_FIELD
        elif name_alignable:
            # 这段资金流允许按精确同名挂接：没挂上就是名字对不上，不是体系不同。
            entry["net_inflow_gap"] = GAP_NAME_UNMATCHED
        elif source_family(str(entry.get("source") or "")) not in flow_families:
            entry["net_inflow_gap"] = GAP_CROSS_SOURCE
        else:
            entry["net_inflow_gap"] = GAP_NAME_UNMATCHED
    # 资金流段只有一个源时，给没配上名字的行回填段级源：归因要能写出「比对的是哪一段」。
    segment_sources = sorted(set(flow_sources))
    if len(segment_sources) == 1:
        for entry in merged.values():
            if entry.get("net_inflow") is None and not entry.get("flow_source"):
                entry["flow_source"] = segment_sources[0]
    aligned = not (board_families and flow_families) or bool(board_families & flow_families)
    if not aligned:
        logger.warning(
            "板块行情与资金流不是同一命名体系，不做键对齐：board=%s flow=%s（行情 %d 行 / 资金流 %d 行）",
            ",".join(sorted(board_families)),
            ",".join(sorted(flow_families)),
            board_count,
            flow_count,
        )
    if trace is not None:
        trace.clear()
        trace.update(
            {
                "board_source": ",".join(sorted(set(board_sources))),
                "flow_source": ",".join(sorted(set(flow_sources))),
                "board_family": ",".join(sorted(board_families)),
                "flow_family": ",".join(sorted(flow_families)),
                "aligned": aligned,
                "board_rows": board_count,
                "flow_rows": flow_count,
                "matched": matched,
                "name_aligned": name_aligned,
                "added_from_flow": added_from_flow,
                "unmatched_flow": unmatched_flow,
                "missing_net_inflow": sum(
                    1 for entry in merged.values() if entry.get("net_inflow") is None
                ),
            }
        )
    # 判等键 -> 该组已入选的板块名。涨跌幅缺失的行不参与判重、原样保留：
    # 那是「这段没取到」，不是「两个板块一样」。
    # 两段数据的浮点来自不同计算路径，同一板块也可能差在小数末位，所以入键前先归一
    # 到落库的小数位（两位），不按位级相等判等。
    picked: Dict[Tuple[str, float], str] = {}
    dropped: Set[str] = set()
    for name, entry in merged.items():
        key = dedup_key(name, entry.get("change_pct"))
        if key is None:
            continue
        kept = picked.get(key)
        if kept is None:
            picked[key] = name
        elif order.get(name, (math.inf, seq)) < order.get(kept, (math.inf, seq)):
            dropped.add(kept)
            picked[key] = name
        else:
            dropped.add(name)
    result: List[Dict[str, Any]] = []
    for name, entry in merged.items():
        if name in dropped:
            continue
        entry["breadth"] = breadth_ratio(entry.get("up_count"), entry.get("down_count"))
        result.append(entry)
    return result


# ---------------------------------------------------------------------------
# 取数适配器
# ---------------------------------------------------------------------------

def _pick(record: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        if name in record and record[name] is not None:
            return record[name]
    return None


def _pick_prefixed(record: Mapping[str, Any], prefix: str, suffix: str) -> Any:
    """资金流表的列名带口径前缀（今日 / 5日），按「前缀 + 指标」精确匹配。"""
    return _pick(record, f"{prefix}{suffix}", suffix)


def _records(frame: Any) -> List[Dict[str, Any]]:
    if frame is None or getattr(frame, "empty", True):
        return []
    return list(frame.to_dict(orient="records"))


def _ak_call(loader: Any, method: str, **kwargs: Any) -> Any:
    """在 akshare 全局锁内调用一个接口；接口不存在时抛 ``AttributeError`` 交给降级链。"""
    from tradingagents.dataflows.providers.cn_akshare_provider import AKSHARE_CALL_LOCK

    call = getattr(loader, method)
    with AKSHARE_CALL_LOCK:
        return call(**kwargs)


# ---------------------------------------------------------------------------
# 各源 loader：只把源返回整理成统一行字典，降级顺序由字段注册表声明
#
# 每个 loader 只认自己这一源；取不到就抛异常或回空表，由字段执行器决定换源。
# 腾讯一（行业榜）一次拿全表，涨跌幅 / 换手率 / 净流入都在同一行里；腾讯二只有涨跌幅与
# 换手率，没有净流入列，所以净流入在腾讯不可用时必须换到同花顺。
# ---------------------------------------------------------------------------

def _tencent_rank_items() -> List[Dict[str, Any]]:
    """腾讯二级行业榜的原始行（实测 124 行）：结构不对或空表都按本层失败抛出。"""
    import requests

    from fusion.adapters.http import get_json

    payload = get_json(
        requests,
        TENCENT_RANK_URL,
        dict(TENCENT_RANK_PARAMS),
        headers=dict(TENCENT_HEADERS),
        timeout=COMPOSITE_HTTP_TIMEOUT,
        provider=SOURCE_TENCENT_RANK,
    )
    data = payload.get("data") if isinstance(payload, Mapping) else None
    items = data.get("rank_list") if isinstance(data, Mapping) else None
    if not isinstance(items, list) or not items:
        raise RuntimeError("腾讯板块榜没有 rank_list，按本层取数失败处理")
    return [dict(item) for item in items if isinstance(item, Mapping)]


def _load_board_tencent() -> List[Dict[str, Any]]:
    """腾讯二级行业榜：涨跌幅 / 换手率 / 主力净流入（万元折元）一次取全。

    ``hsl`` 是换手率、``turnover`` 是成交额，两者语义不同，这里只取 ``hsl``；
    涨跌家数腾讯不提供，一律留空，不拿 ``zgb`` 一类别名猜成家数。
    """
    rows: List[Dict[str, Any]] = []
    for item in _tencent_rank_items():
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        leader = item.get("lzg") if isinstance(item.get("lzg"), Mapping) else {}
        rows.append(
            {
                "sector_code": str(item.get("code") or name).strip() or name,
                "sector_name": name,
                "change_pct": _number(item.get("zdf")),
                "turnover": _number(item.get("hsl")),
                "turnover_source": BOARD_SOURCE_LABEL[SOURCE_TENCENT_RANK],
                "up_count": None,
                "down_count": None,
                "leader": str(leader.get("name") or ""),
                "leader_pct": _number(leader.get("zdf")),
                "net_inflow": _to_yuan(item.get("zljlr"), UNIT_WAN),
                "net_inflow_unit": UNIT_YUAN,
                "net_inflow_source_unit": UNIT_WAN,
                "source": BOARD_SOURCE_LABEL[SOURCE_TENCENT_RANK],
            }
        )
    return rows


def _load_flow_tencent() -> List[Dict[str, Any]]:
    """腾讯二级行业榜的净流入（万元折元）；同一接口，只取板块名与资金列。

    与行情行同源同口径：五个交易日的主力净流入直接取源的 ``zljlr_d5``，不拿今日数字
    顶替 5 日口径。腾讯不提供 5 日列时该字段为空。
    """
    rows: List[Dict[str, Any]] = []
    for item in _tencent_rank_items():
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        rows.append(
            {
                "sector_code": str(item.get("code") or name).strip() or name,
                "sector_name": name,
                "net_inflow": _to_yuan(item.get("zljlr"), UNIT_WAN),
                "net_inflow_5d": _to_yuan(item.get("zljlr_d5"), UNIT_WAN),
                "net_inflow_unit": UNIT_YUAN,
                "net_inflow_source_unit": UNIT_WAN,
                "net_inflow_5d_unit": UNIT_YUAN,
                "net_inflow_5d_source_unit": UNIT_WAN,
                "source": FLOW_SOURCE_LABEL[SOURCE_TENCENT_RANK],
            }
        )
    return rows


def _local_tencent_codes(engine: Any = None) -> List[str]:
    """本地最近一日快照里的腾讯板块代码：腾讯二按代码批量取数，没有代码就不猜。"""
    target = engine if engine is not None else db.get_engine()
    try:
        day = latest_trade_date(engine=target)
    except Exception as exc:  # noqa: BLE001 - 读不到本地代码只让腾讯二这一层失败
        logger.warning("读本地板块交易日失败，腾讯二本层跳过：%s: %s", type(exc).__name__, exc)
        return []
    if not day:
        return []
    with target.connect() as conn:
        rows = conn.execute(
            text(f"SELECT DISTINCT sector_code FROM {TABLE} WHERE trade_date = :day"),
            {"day": day},
        ).fetchall()
    return [str(row[0]).strip() for row in rows if str(row[0] or "").strip().startswith("pt")]


def _tencent_pt_text(codes: Sequence[str]) -> str:
    """腾讯单板块批量接口的原始正文（GBK）。

    ``codes`` 里带 ``pt`` 前缀（与行业榜的 ``code`` 同一写法）。一次批量取全表，
    URL 长度由 124 个 10 字符代码决定，不按条数切分。
    """
    import requests

    from fusion.adapters.http import request, response_text

    response = request(
        requests,
        TENCENT_PT_URL + ",".join(codes),
        headers=dict(TENCENT_HEADERS),
        timeout=COMPOSITE_HTTP_TIMEOUT,
        provider=SOURCE_TENCENT_PT,
    )
    return response_text(response)


def _load_board_tencent_pt(engine: Any = None) -> List[Dict[str, Any]]:
    """腾讯单板块批量：按 ``~`` 分段取 [1] 名 / [32] 涨跌幅 / [38] 换手率。

    代码表只来自本地最近一日快照（腾讯一写过的那份）：腾讯二只回答「这些代码现在多少钱」，
    没有代码就没有板块清单，宁可本层失败也不造一份代码表。
    """
    codes = _local_tencent_codes(engine)
    if not codes:
        raise RuntimeError("本地没有腾讯板块代码（需先由腾讯一写过一份快照），腾讯二本层跳过")
    rows: List[Dict[str, Any]] = []
    for line in _tencent_pt_text(codes).splitlines():
        text_line = line.strip()
        if not text_line or '="' not in text_line:
            continue
        body = text_line.split('="', 1)[1].rsplit('";', 1)[0]
        parts = body.split("~")
        if len(parts) < 39:
            logger.warning("腾讯二返回段数不足（%d 段），这一行跳过", len(parts))
            continue
        name = str(parts[1]).strip()
        if not name:
            continue
        code = str(parts[2]).strip()
        rows.append(
            {
                "sector_code": code if code.startswith("pt") else f"pt{code}",
                "sector_name": name,
                "change_pct": _number(parts[32]),
                "turnover": _number(parts[38]),
                "turnover_source": BOARD_SOURCE_LABEL[SOURCE_TENCENT_PT],
                "up_count": None,
                "down_count": None,
                "leader": "",
                "leader_pct": None,
                "source": BOARD_SOURCE_LABEL[SOURCE_TENCENT_PT],
            }
        )
    return rows


def _load_board_sina(loader: Any) -> List[Dict[str, Any]]:
    """新浪行业板块（49 行，只有涨跌幅）：没有换手率、没有涨跌家数、也没有净流入列。

    缺的字段一律留空，缺口原因由装配层按「源没有该字段」与「名字没配上」分别写，
    不在这里猜。
    """
    rows: List[Dict[str, Any]] = []
    for record in _records(_ak_call(loader, "stock_sector_spot", indicator="新浪行业")):
        name = str(_pick(record, "板块", "name") or "").strip()
        if not name:
            continue
        rows.append(
            {
                "sector_code": str(_pick(record, "label") or name),
                "sector_name": name,
                "change_pct": _pick(record, "涨跌幅"),
                "turnover": None,
                "up_count": None,
                "down_count": None,
                "leader": str(_pick(record, "股票名称") or ""),
                "leader_pct": _pick(record, "个股-涨跌幅"),
                "source": BOARD_SOURCE_LABEL[SOURCE_SINA_SECTOR],
            }
        )
    return rows


def _sina_spot_page(page: int) -> List[Dict[str, Any]]:
    """新浪全市场列表的一页；结构异常按整级失败抛出，不返回半页。"""
    import requests

    response = requests.get(
        SINA_SPOT_URL,
        params={
            "page": page,
            "num": SINA_SPOT_PAGE_SIZE,
            "sort": "symbol",
            "asc": 1,
            "node": "hs_a",
            "symbol": "",
            "_s_r_a": "page",
        },
        headers=COMPOSITE_HEADERS,
        timeout=COMPOSITE_HTTP_TIMEOUT,
    )
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:  # 限流页 / 网关错误页是 HTML，不是行情数组
        raise RuntimeError(f"新浪全市场列表返回非 JSON：{exc}") from exc
    if payload is None:
        # 新浪的列表尾部可能回字面量 ``null``：那是「没有下一页」，不是结构异常。
        return []
    if not isinstance(payload, list):
        raise RuntimeError(f"新浪全市场列表返回的不是数组（{type(payload).__name__}）")
    return [dict(item) for item in payload if isinstance(item, dict)]


def _sina_spot_page_or_log(page: int, collected: int) -> List[Dict[str, Any]]:
    """取一页；失败时补上页号与已收行数再原样抛出，便于定位限流 / 5xx 的页。"""
    try:
        return _sina_spot_page(page)
    except Exception as exc:
        logger.warning(
            "新浪全市场列表第 %d 页取数失败（已收 %d 行）：%s: %s",
            page,
            collected,
            type(exc).__name__,
            exc,
        )
        raise


def _fetch_stock_quotes() -> Dict[str, Dict[str, Any]]:
    """拉全市场个股行情：``{六位代码: {turnover, nmc, change, name}}``。

    本函数属于链内 loader 实现层，按卡面实测端点直连新浪；测试通过替换本函数注入固定样本。

    「到底了」只认空页；短页之后再问一页确认，避免把限流截断当成市场尾部。
    确认页本身失败也按整级失败处理：手里可能是缺一块的全市场，宁可降级到同花顺 / 新浪，
    也不交抽样。下一 页还有数据同样整级失败。
    """
    from fusion.picker.base import normalize_symbol

    quotes: Dict[str, Dict[str, Any]] = {}
    seen: Set[str] = set()
    reached_tail = False
    for page in range(1, SINA_SPOT_MAX_PAGES + 1):
        batch = _sina_spot_page_or_log(page, len(quotes))
        if not batch:
            reached_tail = True
            break
        readable: List[Tuple[str, Dict[str, Any]]] = []
        for item in batch:
            # 与映射表用同一个归一化函数，避免两边对「六位代码」的口径分叉。
            code = normalize_symbol(item.get("symbol") or item.get("code"))
            if not code:
                continue
            turnover = _number(item.get("turnoverratio"))
            cap = _number(item.get("nmc"))
            change = _number(item.get("changepercent"))
            if turnover is None and cap is None and change is None:
                continue
            readable.append(
                (
                    code,
                    {
                        "turnover": turnover,
                        "nmc": cap,
                        "change": change,
                        "name": str(item.get("name") or ""),
                    },
                )
            )
        if not readable:
            raise RuntimeError(
                f"新浪全市场列表第 {page} 页没有可读的六位代码，按结构异常拒绝"
            )
        fresh = [(code, quote) for code, quote in readable if code not in seen]
        if not fresh:
            raise RuntimeError(f"新浪全市场列表第 {page} 页与前面重复，分页没有前进")
        for code, quote in fresh:
            seen.add(code)
            quotes[code] = quote
        if len(batch) < SINA_SPOT_PAGE_SIZE:
            if _sina_spot_page_or_log(page + 1, len(quotes)):
                raise RuntimeError(
                    f"新浪全市场列表第 {page} 页不足 {SINA_SPOT_PAGE_SIZE} 行，下一页却还有数据："
                    "分页不连续，按抽样口径拒绝"
                )
            reached_tail = True
            break
    if not reached_tail:
        # 上限页刚好装满全市场：再问一页确认「有没有下一页」，取到的行一律不要。
        if not _sina_spot_page_or_log(SINA_SPOT_MAX_PAGES + 1, len(quotes)):
            reached_tail = True
    if not reached_tail:
        raise RuntimeError(
            f"新浪全市场列表翻到上限 {SINA_SPOT_MAX_PAGES} 页仍未见到空页，个股行情没取全"
        )
    if len(quotes) < COMPOSITE_MIN_UNIVERSE:
        raise RuntimeError(
            f"新浪全市场列表只取到 {len(quotes)} 只个股行情，低于 {COMPOSITE_MIN_UNIVERSE} 只，"
            "按抽样口径拒绝"
        )
    return quotes


def _load_industry_universe(engine: Any = None) -> Dict[str, Dict[str, Any]]:
    """读本地行业映射表：``{板块名: {"code": 板块代码, "members": {六位代码}}}``。

    没有映射表或表为空都抛错，让行情链降级到同花顺 / 新浪——合成级拿不到成分股就不出数。
    """
    from fusion.picker import industry_map_store

    # 引擎只解析一次，成员表与板块表读同一台库。
    target = engine if engine is not None else db.get_engine()
    members = industry_map_store.load_industry_map(target)
    codes: Dict[str, str] = {}
    boards: List[str] = []
    with target.begin() as conn:
        if db.table_exists(conn, industry_map_store.BOARD_TABLE):
            rows = conn.execute(
                text(
                    f"SELECT {industry_map_store.BOARD_NAME_COLUMN}, "
                    f"{industry_map_store.BOARD_CODE_COLUMN} "
                    f"FROM {industry_map_store.BOARD_TABLE} "
                    f"ORDER BY {industry_map_store.BOARD_NAME_COLUMN}"
                )
            ).fetchall()
            for name, code in rows:
                label = str(name or "").strip()
                if label:
                    boards.append(label)
                    codes[label] = str(code or "").strip()
    if not boards and not members:
        raise RuntimeError("行业成分股映射表为空（先跑 scripts/sync_industry_map.py）")
    if members and not boards:
        logger.warning(
            "行业板块表为空，合成级改用板块名兜底 sector_code（%d 个板块）", len(members)
        )
    universe: Dict[str, Dict[str, Any]] = {}
    for name in boards or sorted(members):
        universe[name] = {"code": codes.get(name) or name, "members": set(members.get(name) or ())}
    for name, symbols in members.items():
        if name not in universe:
            universe[name] = {"code": name, "members": set(symbols)}
    return universe


def composite_board_row(
    name: str,
    board_code: str,
    members: Iterable[str],
    quotes: Mapping[str, Mapping[str, Any]],
) -> Dict[str, Any]:
    """单个板块的合成行：换手率按流通市值加权，涨跌幅 / 广度 / 领涨股同源算出。

    覆盖率按「映射表成分股总数」算：取不到换手率或流通市值的成员不进分子、仍占分母，
    所以覆盖率能反映样本缺口；不足 :data:`COMPOSITE_MIN_COVERAGE` 或匹配票数少于
    :data:`COMPOSITE_MIN_MATCHED` 时 ``turnover`` 留空并写明缺口原因。
    个股换手率只用源给的 ``turnoverratio``，不拿成交额与流通股本反算。
    """
    symbols = sorted({str(code) for code in members})
    total = len(symbols)
    turnover_sum = 0.0
    turnover_cap = 0.0
    turnover_matched = 0
    change_sum = 0.0
    change_cap = 0.0
    up = 0
    down = 0
    leader = ""
    leader_pct: Optional[float] = None
    for code in symbols:
        quote = quotes.get(code) or {}
        cap = _number(quote.get("nmc"))
        turnover = _number(quote.get("turnover"))
        change = _number(quote.get("change"))
        if turnover is not None and cap is not None and cap > 0:
            turnover_sum += turnover * cap
            turnover_cap += cap
            turnover_matched += 1
        if change is not None:
            if change > 0:
                up += 1
            elif change < 0:
                down += 1
            if leader_pct is None or change > leader_pct:
                leader = str(quote.get("name") or "")
                leader_pct = change
            if cap is not None and cap > 0:
                change_sum += change * cap
                change_cap += cap
    # 没有成分股时覆盖率不是「0%」，而是「没有分母」：给 None，别让 0.0 冒充量出来的值。
    coverage = (turnover_matched / total) if total else None
    gap = ""
    turnover_value: Optional[float] = None
    if not total:
        gap = GAP_COMPOSITE_NO_MEMBERS
    elif (
        turnover_cap <= 0
        or turnover_matched < COMPOSITE_MIN_MATCHED
        or coverage < COMPOSITE_MIN_COVERAGE
    ):
        gap = GAP_COMPOSITE_COVERAGE
    else:
        turnover_value = round(turnover_sum / turnover_cap, 2)
    return {
        "sector_code": board_code or name,
        "sector_name": name,
        "change_pct": round(change_sum / change_cap, 2) if change_cap > 0 else None,
        "turnover": turnover_value,
        "turnover_gap": gap,
        # 出处与数值分开记：覆盖率不足时 turnover 留空，但这一行仍然是合成口径，
        # 前端要靠它区分「合成但样本不足」与「同花顺/新浪根本没有这一列」。
        "turnover_source": COMPOSITE_SOURCE,
        "turnover_coverage": round(coverage, 4) if coverage is not None else None,
        "turnover_members": total,
        "turnover_matched": turnover_matched,
        # 涨跌幅、上涨/下跌家数用同一个「有效流通市值」分母：没有可加权市值时
        # 三者一起留空，不交「涨跌幅缺、广度却有」的半套读数。leader/leader_pct
        # 只是个股涨跌幅的最大值，不参与加权，不受这个分母影响。
        "up_count": up if change_cap > 0 else None,
        "down_count": down if change_cap > 0 else None,
        "leader": leader,
        "leader_pct": round(leader_pct, 2) if leader_pct is not None else None,
        "source": COMPOSITE_SOURCE,
    }


def _load_turnover_composite(engine: Any = None) -> List[Dict[str, Any]]:
    """换手率兜底：本地成分股映射 + 新浪全市场个股行情 → 按流通市值加权的板块换手率。

    这是 ``sector.turnover`` 的最后一级：腾讯一、腾讯二都没取到时才走这里。板块名与
    板块代码来自本地行业映射表（东财口径），换手率只用源给的 ``turnoverratio`` 加权，
    不拿成交额与流通股本反算。覆盖率不足 / 没有成分股的板块保留并带 ``turnover_gap``，
    在这里丢掉的话「真的没有」这第三种状态就从读数里消失了。
    """
    universe = _load_industry_universe(engine)
    quotes = _fetch_stock_quotes()
    rows = [
        composite_board_row(name, str(info.get("code") or ""), info.get("members") or (), quotes)
        for name, info in universe.items()
    ]
    if not any(row.get("turnover") is not None for row in rows):
        raise RuntimeError("成分股合成没有任何板块达到覆盖率阈值，本层交给下一级")
    return rows


def _to_yuan(value: Any, unit: str) -> Optional[float]:
    """把按 ``unit`` 计数的金额折成元；只在各源 loader 的出口调用，下游不再补换算。"""
    number = _number(value)
    if number is None:
        return None
    if unit == UNIT_YI:
        return round(number * YI, 2)
    if unit == UNIT_WAN:
        return round(number * WAN, 2)
    return number


def _flow_5d_ths(loader: Any) -> Dict[str, Optional[float]]:
    """同花顺行业资金流「5日排行」的净额（源按亿元给数），折成元后按板块名索引。

    5 日口径与今日口径来自同花顺两张不同的页，取不到时返回空表并把 5 日留空，
    不拿今日数字顶替；单这一层失败不影响今日口径那一层。
    """
    try:
        frame = _ak_call(loader, "stock_fund_flow_industry", symbol="5日排行")
    except Exception as exc:  # 接口缺失或上游异常都只降级 5 日口径
        logger.warning("同花顺 5 日资金流取数失败，5 日口径留空：%s: %s", type(exc).__name__, exc)
        return {}
    found: Dict[str, Optional[float]] = {}
    for record in _records(frame):
        name = str(_pick(record, "行业", "sector_name") or "").strip()
        if name:
            found[name] = _to_yuan(_pick(record, "净额"), UNIT_YI)
    return found


def _load_flow_ths(loader: Any) -> List[Dict[str, Any]]:
    """同花顺行业汇总的「净流入」（亿元）+ 同花顺 5 日排行净额，出口统一折成元。

    每个板块名都返回一行，``净流入`` 为空也返回：合并阶段要靠这一行区分「同名但源没给值」
    与「名字没配上」，不能因为净流入空就把整行丢掉。行上带 ``align_by_name``：同花顺与
    腾讯二级行业不是同一套命名体系，但实测有 49 个精确同名板块，允许只按同名挂接，
    出处仍写同花顺、粒度仍按同花顺如实标注。
    """
    flow_5d = _flow_5d_ths(loader)
    rows: List[Dict[str, Any]] = []
    for record in _records(_ak_call(loader, "stock_board_industry_summary_ths")):
        name = str(_pick(record, "板块", "name") or "").strip()
        if not name:
            continue
        rows.append(
            {
                "sector_name": name,
                "net_inflow": _to_yuan(_pick(record, "净流入"), UNIT_YI),
                "net_inflow_unit": UNIT_YUAN,
                "net_inflow_source_unit": UNIT_YI,
                "net_inflow_5d": flow_5d.get(name),
                "net_inflow_5d_unit": UNIT_YUAN,
                "net_inflow_5d_source": "ths_fund_flow_industry_5d" if name in flow_5d else "",
                "align_by_name": True,
                "source": THS_FLOW_SOURCE,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# 字段注册与三个字段的源
#
# 每个字段一份 FieldSpec：支持哪些源、按什么顺序降级、本地层在哪，全在注册表里。
# 这里不再有 BOARD_LOADERS / FLOW_LOADERS 一类的模块私有链。
# ---------------------------------------------------------------------------

class _FieldSourceAdapter:
    """字段执行器认的最小适配器：``fetch(ctx)`` 返回该字段的行字典列表。"""

    def __init__(self, source: str, loader: Any) -> None:
        self.name = source
        self._loader = loader

    def fetch(self, ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
        return list(self._loader(ctx) or [])


def _project_board(row: Mapping[str, Any], keys: Sequence[str]) -> Dict[str, Any]:
    """从板块行里只留下这个字段需要的列，字段之间不互相带数。"""
    return {key: row.get(key) for key in keys}


def _change_from_tencent_rank(ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
    keys = ("sector_code", "sector_name", "change_pct", "up_count", "down_count")
    return [_project_board(row, keys + ("leader", "leader_pct", "source"))
            for row in _load_board_tencent()]


def _turnover_from_tencent_rank(ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
    keys = ("sector_code", "sector_name", "turnover", "turnover_source", "source")
    return [_project_board(row, keys) for row in _load_board_tencent()]


def _change_from_tencent_pt(ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
    keys = ("sector_code", "sector_name", "change_pct", "up_count", "down_count",
            "leader", "leader_pct", "source")
    return [_project_board(row, keys)
            for row in _load_board_tencent_pt(ctx.get("engine"))]


def _turnover_from_tencent_pt(ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
    keys = ("sector_code", "sector_name", "turnover", "turnover_source", "source")
    return [_project_board(row, keys)
            for row in _load_board_tencent_pt(ctx.get("engine"))]


def _change_from_sina(ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
    keys = ("sector_code", "sector_name", "change_pct", "up_count", "down_count",
            "leader", "leader_pct", "source")
    return [_project_board(row, keys) for row in _load_board_sina(ctx.get("loader"))]


def _turnover_from_composite(ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """换手率第三级：成分股加权合成（板块名与代码来自本地行业映射表）。"""
    custom = ctx.get("composite_loader")
    if custom is None:
        raise RuntimeError("成分股合成级未装配（loader-only 取数），本层跳过")
    rows = custom(ctx.get("loader"), ctx.get("engine")) or []
    keys = ("sector_code", "sector_name", "turnover", "turnover_gap", "turnover_source",
            "turnover_coverage", "turnover_members", "turnover_matched")
    projected = []
    for row in rows:
        item = _project_board(row, keys)
        item["source"] = COMPOSITE_SOURCE
        projected.append(item)
    return projected


def _flow_from_tencent_rank(ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return _load_flow_tencent()


def _flow_from_ths(ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return _load_flow_ths(ctx.get("loader"))


#: 字段 × 源 → 取数函数。不在表里的组合没有适配器，执行器会记 ``unsupported`` 并换下一级。
_FIELD_LOADERS: Dict[Tuple[str, str], Any] = {
    (FIELD_CHANGE_PCT, SOURCE_TENCENT_RANK): _change_from_tencent_rank,
    (FIELD_CHANGE_PCT, SOURCE_TENCENT_PT): _change_from_tencent_pt,
    (FIELD_CHANGE_PCT, SOURCE_SINA_SECTOR): _change_from_sina,
    (FIELD_TURNOVER, SOURCE_TENCENT_RANK): _turnover_from_tencent_rank,
    (FIELD_TURNOVER, SOURCE_TENCENT_PT): _turnover_from_tencent_pt,
    (FIELD_TURNOVER, SOURCE_SINA_MEMBERS): _turnover_from_composite,
    (FIELD_NET_INFLOW, SOURCE_TENCENT_RANK): _flow_from_tencent_rank,
    (FIELD_NET_INFLOW, SOURCE_THS_FLOW): _flow_from_ths,
}


def _make_adapter(field_name: str, source: str) -> Optional[_FieldSourceAdapter]:
    """字段 × 源 → 适配器；不支持这一源时返回 ``None``，由执行器记 unsupported。"""
    loader = _FIELD_LOADERS.get((field_name, source))
    if loader is None:
        return None
    return _FieldSourceAdapter(source, loader)


def local_tier(engine: Any = None) -> LocalTier:
    """板块横截面的本地层：一张表承载三个字段，补数按整张横截面做。

    ``LocalTier.field`` 用 :data:`LOCAL_FIELD` 而不是三个字段名：补数体写的是同一份快照，
    同一个字段名才能让调度器把三次投递合并成一次。
    """
    return LocalTier(
        field=LOCAL_FIELD,
        table=TABLE,
        expected_key=resolve_trade_date,
        latest_key=lambda: latest_trade_date(engine=engine),
        backfill=lambda start, end: _backfill_cross_section(end, engine),
    )


def _backfill_cross_section(day: str, engine: Any = None) -> int:
    """后台补数任务体：按字段链实取某交易日的整张横截面并落库，返回写入行数。"""
    from .rotation import SectorService

    result = SectorService(engine=engine).refresh(day)
    return int(result.get("stored") or 0)


def _read_local_rows(field_name: str, ctx: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """第 0 级读本地：按字段投影本地当日快照；这一字段全空时返回空表（由执行器继续降级）。"""
    day = str(ctx.get("trade_date") or "") or resolve_trade_date()
    stored = load_day(day, engine=ctx.get("engine"))
    if field_name == FIELD_CHANGE_PCT:
        keys = ("sector_code", "sector_name", "change_pct", "up_count", "down_count",
                "leader", "leader_pct")
        rows = []
        for row in stored:
            if row.get("change_pct") is None:
                continue
            item = {key: row.get(key) for key in keys}
            detail = row.get("detail") or {}
            item["leader"] = detail.get("leader") or ""
            item["leader_pct"] = detail.get("leader_pct")
            item["source"] = str(row.get("source") or "")
            rows.append(item)
        return rows
    if field_name == FIELD_TURNOVER:
        rows = []
        for row in stored:
            if row.get("turnover") is None:
                continue
            detail = row.get("detail") or {}
            rows.append(
                {
                    "sector_code": row.get("sector_code"),
                    "sector_name": row.get("sector_name"),
                    "turnover": row.get("turnover"),
                    "turnover_source": str(detail.get("turnover_source") or ""),
                    "source": str(row.get("source") or ""),
                }
            )
        return rows
    rows = []
    for row in stored:
        if row.get("net_inflow") is None:
            continue
        detail = row.get("detail") or {}
        rows.append(
            {
                "sector_code": row.get("sector_code"),
                "sector_name": row.get("sector_name"),
                "net_inflow": row.get("net_inflow"),
                "net_inflow_5d": row.get("net_inflow_5d"),
                "net_inflow_unit": str(detail.get("amount_unit") or UNIT_YUAN),
                "source": str(detail.get("net_inflow_source") or row.get("source") or ""),
            }
        )
    return rows


def _build_field_specs() -> Tuple[FieldSpec, ...]:
    """三个字段的声明：源顺序即降级顺序，本地层共用一张表。

    行键统一用 ``sector_name``：腾讯一/二与新浪的 ``sector_code`` 是三套编号体系
    （数值代码 / ``pt`` 前缀 / 板块名），按代码对齐会把同名板块拆成三行；板块名是
    三源唯一共用的标识列，跨源补列按它对齐。列集只声明该字段自己的数值列，
    同源的附属列（涨跌家数、龙头、单位）随首源整行保留，不参与补列。
    """
    return (
        FieldSpec(
            name=FIELD_CHANGE_PCT,
            module="sector",
            sources=(SOURCE_TENCENT_RANK, SOURCE_TENCENT_PT, SOURCE_SINA_SECTOR),
            make_adapter=lambda source: _make_adapter(FIELD_CHANGE_PCT, source),
            local_tier=local_tier(),
            read_local=lambda ctx: _read_local_rows(FIELD_CHANGE_PCT, ctx),
            key=("sector_name",),
            columns=("change_pct",),
        ),
        FieldSpec(
            name=FIELD_TURNOVER,
            module="sector",
            sources=(SOURCE_TENCENT_RANK, SOURCE_TENCENT_PT, SOURCE_SINA_MEMBERS),
            make_adapter=lambda source: _make_adapter(FIELD_TURNOVER, source),
            local_tier=local_tier(),
            read_local=lambda ctx: _read_local_rows(FIELD_TURNOVER, ctx),
            key=("sector_name",),
            columns=("turnover",),
        ),
        FieldSpec(
            name=FIELD_NET_INFLOW,
            module="sector",
            sources=(SOURCE_TENCENT_RANK, SOURCE_THS_FLOW),
            make_adapter=lambda source: _make_adapter(FIELD_NET_INFLOW, source),
            local_tier=local_tier(),
            read_local=lambda ctx: _read_local_rows(FIELD_NET_INFLOW, ctx),
            key=("sector_name",),
            # 5 日净额与今日净额同属这一个字段：只补今日会把 5 日口径丢掉。
            # 出处 / 单位 / 同名对齐标记不在这里补，由编排层按实际供数源重写。
            columns=("net_inflow", "net_inflow_5d"),
        ),
    )


_FIELD_SPECS: Tuple[FieldSpec, ...] = _build_field_specs()


def register_fields() -> None:
    """登记三个字段；注册表被清空后（测试）也能按同一份定义重新登记，幂等。"""
    for spec in _FIELD_SPECS:
        register_field(spec)


register_fields()


def _field_attempts(slot: str, field_name: str, outcome: FieldOutcome) -> List[Dict[str, Any]]:
    """字段执行器的 attempts → 编排层沿用的 ``{provider, code, message}``。

    本地层未命中不算失败（请求路径另有说明），只把真正取不到的源写进 attempts。
    """
    found: List[Dict[str, Any]] = []
    for item in outcome.attempts:
        if item.get("ok") or str(item.get("provider") or "") == "local":
            continue
        reason = str(item.get("reason") or "")
        code = (
            FusionErrorCode.PROVIDER_UNAVAILABLE.code
            if reason == "breaker"
            else FusionErrorCode.UPSTREAM_ERROR.code
        )
        message = f"字段 {field_name} 的源 {item.get('provider')} 未取到（{reason}"
        if item.get("error"):
            message += f"：{item['error']}"
        message += "）"
        found.append({"provider": slot, "code": code, "message": message})
    return found


async def _fetch_change_pct(ctx: Mapping[str, Any]) -> FieldOutcome:
    """涨跌幅字段：本地层优先 + 全局链降级，由统一执行器完成。"""
    return await fetch_field(get_field(FIELD_CHANGE_PCT), ctx)


async def _fetch_turnover(ctx: Mapping[str, Any]) -> FieldOutcome:
    """换手率字段：本地层优先 + 全局链降级，由统一执行器完成。"""
    return await fetch_field(get_field(FIELD_TURNOVER), ctx)


async def _fetch_net_inflow(ctx: Mapping[str, Any]) -> FieldOutcome:
    """净流入字段：本地层优先 + 全局链降级，由统一执行器完成。"""
    return await fetch_field(get_field(FIELD_NET_INFLOW), ctx)


async def _fetch_board_fields(ctx: Mapping[str, Any]) -> Tuple[FieldOutcome, FieldOutcome]:
    """两个板块字段依次过执行器；不并发，避免同一次刷新对同一源连打两路。"""
    return (await _fetch_change_pct(ctx), await _fetch_turnover(ctx))


async def _fetch_cross_section_fields(
    ctx: Mapping[str, Any],
) -> Tuple[FieldOutcome, FieldOutcome, FieldOutcome]:
    """刷新路径一次取齐三个字段：涨跌幅、换手率、净流入各自过统一执行器。

    顺序执行（不是并发）：同一次刷新对同一个源只连打一路，熔断与限流读数才不会被
    自己并发出来的第二路污染。三个字段互不牵连，任一字段整段失败只影响它自己那一列。
    """
    return (
        await _fetch_change_pct(ctx),
        await _fetch_turnover(ctx),
        await _fetch_net_inflow(ctx),
    )


def _assemble_board_rows(
    outcomes: Mapping[str, FieldOutcome], attempts: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """把涨跌幅 / 换手率两个字段按板块名合成一整行；缺的一列留空并写原因码。

    板块清单以涨跌幅字段为准；换手率字段里有、行情字段里没有的板块也保留（只带换手率）。
    换手率整段失败时不写 ``turnover_gap``：没有证据说「源没有这个字段」，只有 attempts
    与 degraded 说明这一段没取到，不编造原因。
    """
    change = outcomes[FIELD_CHANGE_PCT]
    turnover = outcomes[FIELD_TURNOVER]
    attempts.extend(_field_attempts("sector_board", FIELD_CHANGE_PCT, change))
    attempts.extend(_field_attempts("sector_board", FIELD_TURNOVER, turnover))
    rows: List[Dict[str, Any]] = []
    index: Dict[str, Dict[str, Any]] = {}
    for row in change.rows:
        name = str(row.get("sector_name") or "").strip()
        if not name:
            continue
        item = {
            "sector_code": str(row.get("sector_code") or name),
            "sector_name": name,
            "change_pct": row.get("change_pct"),
            "up_count": row.get("up_count"),
            "down_count": row.get("down_count"),
            "leader": str(row.get("leader") or ""),
            "leader_pct": row.get("leader_pct"),
            "turnover": None,
            "turnover_source": "",
            "turnover_gap": "",
            "turnover_coverage": None,
            "turnover_members": None,
            "turnover_matched": None,
            "source": str(row.get("source") or ""),
        }
        rows.append(item)
        index.setdefault(name, item)
    turnover_names: Set[str] = set()
    for row in turnover.rows:
        name = str(row.get("sector_name") or "").strip()
        if not name:
            continue
        turnover_names.add(name)
        item = index.get(name)
        if item is None:
            item = {
                "sector_code": str(row.get("sector_code") or name),
                "sector_name": name,
                "change_pct": None,
                "up_count": None,
                "down_count": None,
                "leader": "",
                "leader_pct": None,
                "turnover": None,
                "turnover_source": "",
                "turnover_gap": "",
                "turnover_coverage": None,
                "turnover_members": None,
                "turnover_matched": None,
                "source": str(row.get("source") or ""),
            }
            rows.append(item)
            index[name] = item
        item["turnover"] = row.get("turnover")
        item["turnover_source"] = str(row.get("turnover_source") or row.get("source") or "")
        item["turnover_gap"] = str(row.get("turnover_gap") or "")
        item["turnover_coverage"] = row.get("turnover_coverage")
        item["turnover_members"] = row.get("turnover_members")
        item["turnover_matched"] = row.get("turnover_matched")
    if turnover.rows:
        for item in rows:
            if (
                item["turnover"] is None
                and not item["turnover_gap"]
                and item["sector_name"] not in turnover_names
            ):
                item["turnover_gap"] = GAP_NAME_UNMATCHED
    return rows


class SectorBoardAdapter(FusionAdapter):
    """行业板块行情：涨跌幅与换手率两个字段各自降级，再按板块名合成一行。"""

    name = "sector_board"
    module = "sector"

    def __init__(
        self,
        *args: Any,
        loader: Any = None,
        engine: Any = None,
        composite_loader: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._loader = loader
        self._engine = engine
        #: 成分股合成级：只有编排层显式装配时启用，loader-only 的单元测试不读库不联网。
        self._composite_loader = composite_loader
        #: 本次取数逐级失败的原因，供编排层写进 ``attempts``。
        self.last_attempts: List[Dict[str, Any]] = []

    @property
    def loader(self) -> Any:
        if self._loader is None:
            import akshare as ak

            self._loader = ak
        return self._loader

    def health(self) -> Dict[str, Any]:
        payload = super().health()
        payload["source"] = "field_executor:sector.change_pct,sector.turnover"
        return payload

    def _context(self, trade_date: Any) -> Dict[str, Any]:
        return {
            "trade_date": normalize_trade_date(trade_date) or resolve_trade_date(),
            "loader": self.loader,
            "engine": self._engine,
            "composite_loader": self._composite_loader,
            # 显式刷新按链实取：本地层在这里不顶替网络源，否则「刷新」刷不动已有快照。
            "skip_local": True,
        }

    def _fetch(self, trade_date: Any = None) -> List[Dict[str, Any]]:
        self.last_attempts = []
        ctx = self._context(trade_date)
        change, turnover = _run_blocking(
            _fetch_board_fields(ctx), thread_name="sector-field-fetch"
        )
        attempts: List[Dict[str, Any]] = []
        rows = _assemble_board_rows(
            {FIELD_CHANGE_PCT: change, FIELD_TURNOVER: turnover}, attempts
        )
        self.last_attempts = attempts
        if rows:
            return rows
        message = "板块行情两个字段都没有取到：" + (
            "；".join(item["message"] for item in attempts) or "无可用源"
        )
        raise FusionError(
            FusionErrorCode.PROVIDER_UNAVAILABLE,
            message,
            provider=self.name,
            details={"attempts": attempts},
        )


class SectorFlowAdapter(FusionAdapter):
    """行业资金流排名：``sector.net_inflow`` 字段按链降级（腾讯一 → 同花顺行业汇总）。"""

    name = "sector_flow"
    module = "sector"

    def __init__(self, *args: Any, loader: Any = None, engine: Any = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._loader = loader
        self._engine = engine
        #: 本次取数逐级失败的原因，供编排层写进 ``attempts``。
        self.last_attempts: List[Dict[str, Any]] = []

    @property
    def loader(self) -> Any:
        if self._loader is None:
            import akshare as ak

            self._loader = ak
        return self._loader

    def health(self) -> Dict[str, Any]:
        payload = super().health()
        payload["source"] = "field_executor:sector.net_inflow"
        return payload

    def _fetch(self, trade_date: Any = None) -> List[Dict[str, Any]]:
        self.last_attempts = []
        ctx = {
            "trade_date": normalize_trade_date(trade_date) or resolve_trade_date(),
            "loader": self.loader,
            "engine": self._engine,
            "skip_local": True,
        }
        outcome = _run_blocking(
            _fetch_net_inflow(ctx), thread_name="sector-field-fetch"
        )
        self.last_attempts = _field_attempts(self.name, FIELD_NET_INFLOW, outcome)
        if outcome.ok:
            return list(outcome.rows)
        message = "板块净流入全部源都失败：" + (
            "；".join(item["message"] for item in self.last_attempts) or "无可用源"
        )
        raise FusionError(
            FusionErrorCode.PROVIDER_UNAVAILABLE,
            message,
            provider=self.name,
            details={"attempts": self.last_attempts},
        )


def build_registry(
    loader: Any = None,
    engine: Any = None,
    *,
    composite: bool = False,
) -> FusionAdapterRegistry:
    """本模块专用注册表（不污染进程级默认注册表）。

    ``composite=True`` 才给行情适配器装配成分股合成级：生产编排层显式打开；
    loader-only 的单元测试保持关闭，避免换手率第三级被拉去读库 / 联网。
    """
    register_fields()
    registry = FusionAdapterRegistry()
    registry.register(
        SectorBoardAdapter(
            loader=loader,
            engine=engine,
            composite_loader=(
                (lambda loader, engine: _load_turnover_composite(engine)) if composite else None
            ),
        )
    )
    registry.register(SectorFlowAdapter(loader=loader, engine=engine))
    return registry


def load_chain() -> str:
    """vendor 链：融合配置优先，其次内置默认链 ``sector_board,sector_flow``。"""
    from fusion.config import get_config

    raw = get_config().get_str(CHAIN_KEY, "")
    return raw or DEFAULT_CHAIN


def load_top_n(default: int = DEFAULT_TOP_N) -> int:
    from fusion.config import get_config

    value = get_config().get_int(TOP_N_KEY, default) or default
    return max(1, min(MAX_TOP_N, int(value)))


# ---------------------------------------------------------------------------
# 交易日与落库
# ---------------------------------------------------------------------------

def _missing_factors_of(item: Mapping[str, Any]) -> List[str]:
    """按落库列的实际值算缺因子清单：与 :func:`score_sector` 同一口径（值为空即缺）。

    出接口的 ``missing_factor_report`` 优先读这份清单，所以它必须与落库列严格一致；
    统一在写库口按列值重算，调用方另传一份不一致的清单也改不动事实。
    """
    return [name for name in WEIGHTS if _number(item.get(name)) is None]


def replace_day(day: str, rows: Iterable[Mapping[str, Any]], engine: Any = None) -> int:
    """同日重算覆盖：先删当日旧行再写，重跑不堆积。"""
    target = ensure_schema(engine)
    payload: List[Dict[str, Any]] = []
    for row in rows:
        item = {name: row.get(name) for name in COLUMNS}
        item["trade_date"] = str(row.get("trade_date") or day)
        item["sector_code"] = str(item.get("sector_code") or item.get("sector_name") or "")
        item["created_at"] = item.get("created_at") or db.now_iso()
        detail = row.get("detail")
        if detail is None:
            detail = {
                "factors": row.get("factors") or {},
                "heat_level": row.get("heat_level") or "",
                "theme": row.get("theme") or "",
                "leader": row.get("leader") or "",
                "leader_pct": row.get("leader_pct"),
                "weights_used": dict(row.get("weights_used") or {}),
                "amount_unit": UNIT_YUAN,
                # 缺因子归因随行落库：缺的是源没有的字段，还是两段数据没配上，
                # 读接口的 missing_factors 只读库、不能重跑合并，只能靠这里带出来。
                "net_inflow_source": str(row.get("net_inflow_source") or ""),
                "net_inflow_gap": str(row.get("net_inflow_gap") or ""),
                "flow_source": str(row.get("flow_source") or ""),
                "turnover_gap": str(row.get("turnover_gap") or ""),
                # 换手率出处与覆盖率随行落库：读接口只读库，合成口径不能只留在内存里。
                "turnover_source": str(row.get("turnover_source") or ""),
                "turnover_coverage": row.get("turnover_coverage"),
                "turnover_members": row.get("turnover_members"),
                "turnover_matched": row.get("turnover_matched"),
            }
        else:
            detail = dict(detail)
        detail["missing_factors"] = _missing_factors_of(item)
        item["detail_json"] = db.dump_json(detail)
        payload.append(item)
    return db.replace_day_rows(TABLE, str(day), payload, COLUMNS, engine=target)


def load_day(day: str, engine: Any = None) -> List[Dict[str, Any]]:
    """读某一交易日的全部板块信号；无数据返回空列表。

    列清单一律走 :func:`db.quote_columns`：``COLUMNS`` 里有 ``rank`` 这种 MySQL 8 保留字，
    用 ``', '.join(COLUMNS)`` 拼出来就是 1064（线上 ``GET /v1/fusion/sector/rotation`` 的 500）。
    """
    target = ensure_schema(engine)
    with target.connect() as conn:
        rows = conn.execute(
            text(
                f"SELECT {db.quote_columns(COLUMNS)} FROM {TABLE} "
                f"WHERE trade_date = :day ORDER BY {RANK} ASC"
            ),
            {"day": str(day)},
        ).fetchall()
    return [_row_out(row._mapping) for row in rows]


def load_recent(days: int = HISTORY_DAYS, engine: Any = None) -> Dict[str, List[Dict[str, Any]]]:
    """读最近 ``days`` 个交易日的信号，按日期分组（旧 → 新），供轮动趋势使用。"""
    target = ensure_schema(engine)
    with target.connect() as conn:
        found = conn.execute(
            text(f"SELECT DISTINCT trade_date FROM {TABLE} ORDER BY trade_date DESC LIMIT :limit"),
            {"limit": max(1, int(days))},
        ).fetchall()
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in sorted(str(item[0]) for item in found):
        grouped[row] = load_day(row, engine=target)
    return grouped


def latest_trade_date(engine: Any = None) -> Optional[str]:
    target = ensure_schema(engine)
    with target.connect() as conn:
        row = conn.execute(text(f"SELECT MAX(trade_date) AS day FROM {TABLE}")).fetchone()
    value = row[0] if row else None
    return str(value) if value else None


def _row_out(mapping: Mapping[str, Any]) -> Dict[str, Any]:
    item = dict(mapping)
    item["detail"] = db.load_json(item.pop("detail_json", ""))
    return item


# ---------------------------------------------------------------------------
# 内置样例（``demo=true`` 用，不读库、不写库、不联网）
# ---------------------------------------------------------------------------

def _demo(name: str, change: float, turnover: float, up: int, down: int, leader: str,
          leader_pct: float, inflow: float, inflow_5d: float, theme: str) -> Dict[str, Any]:
    return {
        "sector_code": name,
        "sector_name": name,
        "change_pct": change,
        "turnover": turnover,
        "up_count": up,
        "down_count": down,
        "leader": leader,
        "leader_pct": leader_pct,
        "net_inflow": inflow,
        "net_inflow_5d": inflow_5d,
        "theme": theme,
        "source": "demo",
    }


#: 样例横截面：与视觉稿「板块热力矩阵」的 18 个板块同名同序，数值为收盘样例。
DEMO_ROWS: Sequence[Dict[str, Any]] = (
    _demo("半导体", 3.82, 4.6, 82, 9, "中芯国际", 8.1, 1.52e9, 1.52e9, "科技成长"),
    _demo("消费电子", 2.14, 3.8, 64, 18, "立讯精密", 6.2, 6.4e8, 3.2e8, "科技成长"),
    _demo("白酒", 1.68, 2.1, 21, 5, "贵州茅台", 3.1, 3.1e8, 9.0e7, "医药消费"),
    _demo("光伏", -1.24, 3.2, 24, 58, "隆基绿能", 1.8, -2.6e8, -1.6e8, "周期制造"),
    _demo("银行", 0.36, 0.9, 26, 14, "招商银行", 1.2, 5.4e8, 2.4e8, "金融地产"),
    _demo("医药生物", -2.06, 2.8, 96, 214, "恒瑞医药", 1.1, -6.2e8, -8.2e8, "医药消费"),
    _demo("煤炭", 1.42, 1.7, 26, 8, "中国神华", 2.6, 4.2e8, 4.2e8, "周期制造"),
    _demo("有色金属", 2.88, 3.1, 58, 12, "紫金矿业", 5.4, 9.6e8, 9.6e8, "周期制造"),
    _demo("军工", -0.62, 2.4, 42, 56, "中航沈飞", 1.4, -9.0e7, -8.0e7, "周期制造"),
    _demo("汽车整车", 0.94, 2.6, 18, 9, "比亚迪", 3.4, 2.1e8, 1.2e8, "医药消费"),
    _demo("房地产", -3.42, 2.2, 12, 96, "保利发展", 0.6, -1.26e9, -1.26e9, "金融地产"),
    _demo("传媒", 1.86, 4.1, 62, 24, "分众传媒", 4.2, 3.0e8, 2.8e8, "科技成长"),
    _demo("计算机", 4.26, 5.4, 168, 26, "金山办公", 9.4, 1.84e9, 1.84e9, "科技成长"),
    _demo("通信设备", 2.42, 3.6, 74, 21, "中兴通讯", 5.8, 4.6e8, 2.1e8, "科技成长"),
    _demo("电力设备", -1.86, 3.4, 88, 142, "宁德时代", 1.6, -8.4e8, -5.4e8, "周期制造"),
    _demo("食品饮料", 0.58, 1.6, 34, 22, "伊利股份", 2.2, 1.8e8, 1.8e8, "医药消费"),
    _demo("建材", -2.64, 2.0, 18, 64, "海螺水泥", 0.8, -3.6e8, -2.9e8, "周期制造"),
    _demo("非银金融", 1.12, 1.8, 46, 20, "中信证券", 2.8, 4.4e8, 3.4e8, "金融地产"),
)


def demo_rows() -> List[Dict[str, Any]]:
    """样例横截面的浅拷贝，避免调用方改到模块常量。"""
    return [dict(row) for row in DEMO_ROWS]
