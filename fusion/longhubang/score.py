"""游资打分：五维纯计算 + 打分明细落库。

五维：资金质量、净流入、卖压（强势资金出逃强度）、机构参与、加分项。
权重固定、公式确定、输入相同则输出相同，便于回归锁定；明细随打分一起落库，
页面可解释每一分的来源。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from fusion import db

from . import seat as seat_mod

SCORE_TABLE = "fusion_longhubang_score"

#: 打分表写入列（顺序即插入列序）。
SCORE_COLUMNS: Sequence[str] = (
    "trade_date",
    "symbol",
    "score",
    "rank",
    "detail_json",
    "created_at",
)

#: ``rank`` 是 MySQL 8.0 的保留字：建表列定义、建索引的列清单、读写语句里的列名都算，
#: 裸写任何一处整条语句就是 1064，所以该列名一律经 :func:`db.quote_ident` 生成。
RANK = db.quote_ident("rank")

DDL: Sequence[str] = (
    f"""
    CREATE TABLE IF NOT EXISTS fusion_longhubang_score (
        id          INTEGER NOT NULL AUTO_INCREMENT,
        trade_date  VARCHAR(191) NOT NULL,
        symbol      VARCHAR(191) NOT NULL,
        score       REAL,
        {RANK}      INTEGER,
        detail_json TEXT,
        created_at  TIMESTAMP(6) DEFAULT CURRENT_TIMESTAMP(6),
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE UNIQUE INDEX uq_fusion_lhb_score_day_symbol
        ON fusion_longhubang_score(trade_date, symbol)
    """,
    f"""
    CREATE INDEX idx_fusion_lhb_score_rank
        ON fusion_longhubang_score(trade_date, {RANK})
    """,
)

#: 五维权重，合计 1.0。
WEIGHTS: Dict[str, float] = {
    "capital_quality": 0.25,
    "net_inflow": 0.30,
    "sell_pressure": 0.15,
    "institution": 0.20,
    "bonus": 0.10,
}

#: 加分项明细：上榜原因命中、知名游资现身、净买额占比达标。
BONUS_REASON_WEIGHT = 0.4
BONUS_YOUZI_WEIGHT = 0.3
BONUS_NET_RATIO_WEIGHT = 0.3
BONUS_NET_RATIO_THRESHOLD = 0.05

#: 席位明细缺失（仅标的级汇总行）时的中性取值。
CAPITAL_NEUTRAL = 0.4
SELL_PRESSURE_NEUTRAL = 0.6

#: 打分 → 结论档位（自高到低）。
VERDICTS = ((80.0, "强关注"), (65.0, "关注"), (45.0, "中性"), (0.0, "回避"))


def set_engine(engine: Any) -> None:
    db.set_engine(engine)


def get_engine() -> Any:
    return db.get_engine()


def ensure_schema(engine: Any = None) -> Any:
    return db.ensure_schema(DDL, engine)


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _amount(row: Mapping[str, Any], key: str) -> float:
    """取一格金额，读不出记 0：缺值与坏值都落成 ``0.0``，与上游真正给的 0 同形。"""
    number = db.finite_number(row.get(key))
    return 0.0 if number is None else number


def _amount_or_none(row: Mapping[str, Any], key: str) -> Optional[float]:
    """取一格金额，读不出来返回 ``None``：把「缺失」与「真是 0」分开。

    :func:`_amount` 把缺值（没这一格、空串）与坏值（``--``、``,``）都落成 ``0.0``，
    与上游明确给的 0 长得一模一样。判「这一格给没给」时只能用这个入口，不能拿
    ``_amount(...) == 0`` 反推。与 :func:`_amount` 只差这一个落点：解析共用
    :func:`fusion.db.finite_number` 这一份实现，所以 ``"1,000"`` 在这里读得出来（不是「没给」）。
    """
    return db.finite_number(row.get(key))


@dataclass
class StockScore:
    """单只标的的打分结果。"""

    trade_date: str
    symbol: str
    name: str = ""
    score: float = 0.0
    rank: int = 0
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "trade_date": self.trade_date,
            "symbol": self.symbol,
            "name": self.name,
            "score": round(self.score, 2),
            "rank": self.rank,
            "detail": self.detail,
        }

    def to_row(self) -> Dict[str, Any]:
        """落库行：打分明细序列化成文本列。"""
        return {
            "trade_date": self.trade_date,
            "symbol": self.symbol,
            "score": float(self.score),
            "rank": int(self.rank),
            "detail_json": db.dump_json(self.detail),
            "created_at": db.now_iso(),
        }


def _named_seats(seats: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """只保留真正拆到营业部的席位行；标的级汇总行（seat 为空）不参与席位类维度。"""
    return [row for row in seats if str(row.get("seat") or "").strip()]


def _capital_quality(seats: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    seats = _named_seats(seats)
    total = sum(max(0.0, _amount(row, "buy_amt")) for row in seats)
    if total <= 0:
        return {"value": CAPITAL_NEUTRAL, "weighted_buy": 0.0, "total_buy": 0.0}
    weighted = sum(
        max(0.0, _amount(row, "buy_amt")) * seat_mod.capital_weight(row.get("seat"))
        for row in seats
    )
    return {
        "value": _clamp(weighted / total),
        "weighted_buy": round(weighted, 2),
        "total_buy": round(total, 2),
    }


def _net_ratio(buy_amt: float, sell_amt: float, net_amt: float) -> float:
    """净额占成交额的比率，**不取整**：展示值由 :func:`_net_inflow` 取整，阈值判据读这一份。

    取整之后再比阈值，判据就被自己的取整改了口径：原始 0.04996 四舍五入成 0.05 就越过
    ``BONUS_NET_RATIO_THRESHOLD``，白送一分。
    """
    total = buy_amt + sell_amt
    if total <= 0:
        return 0.0
    return _clamp(net_amt / total, -1.0, 1.0)


def _net_inflow(
    buy_amt: float,
    sell_amt: float,
    net_amt: float,
    ratio: Optional[float] = None,
) -> Dict[str, Any]:
    """净额维度；``ratio`` 已由调用方按 :func:`_net_ratio` 算过就传进来，同一只票不重复算。"""
    total = buy_amt + sell_amt
    if ratio is None:
        ratio = _net_ratio(buy_amt, sell_amt, net_amt)
    if total <= 0:
        # 成交额为 0 时维度取中性值，比率仍用传进来/算出来的那一份（不另写死 0.0）：
        # 这个参数说的是「比率我给你算好了」，这一支不该把它丢掉。
        return {"value": 0.5, "net_ratio": round(ratio, 4), "net_amt": round(net_amt, 2)}
    return {
        "value": _clamp((ratio + 1.0) / 2.0),
        "net_ratio": round(ratio, 4),
        "net_amt": round(net_amt, 2),
    }


def _sell_pressure(seats: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    named = _named_seats(seats)
    if not named:
        return {"value": SELL_PRESSURE_NEUTRAL, "smart_sell": 0.0, "total_sell": 0.0}
    total = sum(max(0.0, _amount(row, "sell_amt")) for row in named)
    if total <= 0:
        return {"value": 1.0, "smart_sell": 0.0, "total_sell": 0.0}
    smart = sum(
        max(0.0, _amount(row, "sell_amt")) * seat_mod.capital_weight(row.get("seat"))
        for row in named
    )
    return {
        "value": _clamp(1.0 - smart / total),
        "smart_sell": round(smart, 2),
        "total_sell": round(total, 2),
    }


def _institution(seats: Sequence[Mapping[str, Any]], buy_amt: float, sell_amt: float) -> Dict[str, Any]:
    inst_buy = inst_sell = 0.0
    for row in seats:
        if seat_mod.seat_type_of(row.get("seat")) != seat_mod.INSTITUTION:
            continue
        inst_buy += max(0.0, _amount(row, "buy_amt"))
        inst_sell += max(0.0, _amount(row, "sell_amt"))
    total = buy_amt + sell_amt
    if total <= 0:
        return {"value": 0.5, "net_amt": round(inst_buy - inst_sell, 2), "share": 0.0}
    net = inst_buy - inst_sell
    return {
        "value": _clamp(0.5 + 2.0 * net / total),
        "net_amt": round(net, 2),
        "share": round(_clamp(net / total, -1.0, 1.0), 4),
    }


def _bonus(reason: str, seats: Sequence[Mapping[str, Any]], net_ratio: float) -> Dict[str, Any]:
    hits: List[str] = []
    value = 0.0
    if "连续三个交易日" in reason or "连续三日" in reason:
        value += BONUS_REASON_WEIGHT
        hits.append("连续上榜")
    # 席位清单与 _capital_quality、_sell_pressure 同一把尺：标的级汇总行（``seat`` 为空）
    # 不是营业部席位，不许在这里被当成一个席位送去分类——那样「知名游资现身」这笔加分会
    # 加在一个不存在的席位上，三个席位维度也就各读一套。
    aliases = sorted(
        {
            info.alias
            for info in (
                seat_mod.classify_seat(row.get("seat")) for row in _named_seats(seats)
            )
            if info.alias
        }
    )
    if aliases:
        value += BONUS_YOUZI_WEIGHT
        hits.append("知名游资现身")
    if net_ratio >= BONUS_NET_RATIO_THRESHOLD:
        value += BONUS_NET_RATIO_WEIGHT
        hits.append("净买额占比达标")
    return {"value": _clamp(value), "hits": hits, "youzi_aliases": aliases}


def score_stock(
    trade_date: str,
    symbol: str,
    seats: Sequence[Mapping[str, Any]],
    meta: Optional[Mapping[str, Any]] = None,
    history_count: int = 0,
) -> StockScore:
    """按五维公式给单只标的打分；缺数据的维度退回中性值，不猜。"""
    payload = dict(meta or {})
    buy_amt = _amount(payload, "buy_amt")
    sell_amt = _amount(payload, "sell_amt")
    net_amt = _amount(payload, "net_amt")
    if buy_amt <= 0 and sell_amt <= 0:
        buy_amt = sum(max(0.0, _amount(row, "buy_amt")) for row in seats)
        sell_amt = sum(max(0.0, _amount(row, "sell_amt")) for row in seats)
    # 只有「这一格真的没给」才用买卖差额兜底：上游明确报净额 0（买卖相抵、或源侧四舍五入）
    # 是一个读数，拿 ``buy - sell`` 顶掉它，读数既不等于上游给的数，这种覆盖也不留痕。
    if _amount_or_none(payload, "net_amt") is None and (buy_amt or sell_amt):
        net_amt = buy_amt - sell_amt

    # 净额比率只算一次，两个消费方共用：净额维度按它出展示值，加分项按它比阈值。
    # 原先给 bonus 单独再算一次（只为拿 net_ratio），两处各算一套；而那一份是取整后的值，
    # 阈值比的就是被取整改过的口径。
    net_ratio = _net_ratio(buy_amt, sell_amt, net_amt)
    dims = {
        "capital_quality": _capital_quality(seats),
        "net_inflow": _net_inflow(buy_amt, sell_amt, net_amt, net_ratio),
        "sell_pressure": _sell_pressure(seats),
        "institution": _institution(seats, buy_amt, sell_amt),
        "bonus": _bonus(str(payload.get("reason") or ""), seats, net_ratio),
    }
    total_score = 0.0
    explain: Dict[str, Any] = {}
    for key, weight in WEIGHTS.items():
        value = float(dims[key]["value"])
        points = round(100.0 * weight * value, 4)
        total_score += points
        explain[key] = dict(dims[key], weight=weight, points=points)

    detail = {
        "name": str(payload.get("name") or ""),
        "reason": str(payload.get("reason") or ""),
        "pct_chg": payload.get("pct_chg"),
        "turnover": payload.get("turnover"),
        "buy_amt": round(buy_amt, 2),
        "sell_amt": round(sell_amt, 2),
        "net_amt": round(net_amt, 2),
        "seat_count": len(seats),
        "youzi_seats": dims["bonus"]["youzi_aliases"],
        "history_count": int(history_count),
        "seat_types": seat_mod.breakdown(seats),
        "dims": explain,
    }
    return StockScore(
        trade_date=str(trade_date),
        symbol=str(symbol),
        name=detail["name"],
        score=round(total_score, 2),
        detail=detail,
    )


def verdict_of(score: float) -> str:
    for threshold, label in VERDICTS:
        if float(score) >= threshold:
            return label
    return VERDICTS[-1][1]


def explain(result: StockScore) -> List[str]:
    """把打分明细翻成人话，供页面直接展示。"""
    dims = result.detail.get("dims", {})
    reasons: List[str] = []
    capital = dims.get("capital_quality", {})
    if capital.get("value", 0) >= 0.6:
        reasons.append("买入席位以游资与机构为主，资金质量高")
    elif capital.get("value", 0) <= 0.35 and result.detail.get("seat_count"):
        reasons.append("买入席位以量化与普通营业部为主，资金质量偏弱")
    net = dims.get("net_inflow", {})
    if net.get("net_ratio", 0) >= BONUS_NET_RATIO_THRESHOLD:
        reasons.append(f"净买额占成交 {net.get('net_ratio', 0) * 100:.1f}%，买盘占优")
    elif net.get("net_ratio", 0) <= -BONUS_NET_RATIO_THRESHOLD:
        reasons.append(f"净卖额占成交 {abs(net.get('net_ratio', 0)) * 100:.1f}%，卖盘占优")
    pressure = dims.get("sell_pressure", {})
    if pressure.get("value", 1) <= 0.35:
        reasons.append("卖方出现强势资金集中出逃")
    inst = dims.get("institution", {})
    if inst.get("net_amt", 0) > 0:
        reasons.append("机构专用席位净买入")
    elif inst.get("net_amt", 0) < 0:
        reasons.append("机构专用席位净卖出")
    bonus = dims.get("bonus", {})
    if bonus.get("hits"):
        reasons.append("加分项：" + "、".join(bonus["hits"]))
    if int(result.detail.get("history_count") or 0) >= 3:
        reasons.append(f"近 20 日累计上榜 {result.detail['history_count']} 次，属高频标的")
    if not reasons:
        reasons.append("各项指标居中，观望为宜")
    return reasons


def score_day(
    trade_date: str,
    records: Iterable[Mapping[str, Any]],
    stocks: Sequence[Mapping[str, Any]] = (),
    history: Optional[Mapping[str, int]] = None,
) -> List[StockScore]:
    """整日打分并排名；席位缺失时用标的层面的买卖额兜底。"""
    seats_by_symbol = seat_mod.group_by_symbol(records)
    metas = {str(item.get("symbol") or ""): dict(item) for item in stocks if item.get("symbol")}
    symbols = list(dict.fromkeys(list(metas) + list(seats_by_symbol)))
    results = [
        score_stock(
            trade_date,
            symbol,
            seats_by_symbol.get(symbol, []),
            metas.get(symbol),
            int((history or {}).get(symbol, 0)),
        )
        for symbol in symbols
    ]
    results.sort(key=lambda item: (-item.score, item.symbol))
    for index, item in enumerate(results, 1):
        item.rank = index
    return results


def replace_scores(trade_date: str, results: Iterable[StockScore], engine: Any = None) -> int:
    """同日重算覆盖：先删当日旧分再写新分，避免重复运行堆积。"""
    target = ensure_schema(engine)
    rows = [item.to_row() for item in results]
    return db.replace_day_rows(SCORE_TABLE, trade_date, rows, SCORE_COLUMNS, engine=target)


def load_scores(
    trade_date: Optional[str] = None, limit: int = 20, engine: Any = None
) -> List[Dict[str, Any]]:
    """读取某日打分榜（按排名升序）；未给日期时取最近一个有数据的交易日。"""
    target = ensure_schema(engine)
    day = trade_date or latest_trade_date(engine=target)
    if not day:
        return []
    from sqlalchemy import text

    with target.connect() as conn:
        rows = conn.execute(
            text(
                f"SELECT trade_date, symbol, score, {RANK}, detail_json FROM fusion_longhubang_score "
                f"WHERE trade_date = :trade_date ORDER BY {RANK} ASC LIMIT :limit"
            ),
            {"trade_date": str(day), "limit": max(1, int(limit))},
        ).fetchall()
    items: List[Dict[str, Any]] = []
    for row in rows:
        record = dict(row._mapping)
        detail = db.load_json(record.pop("detail_json", None))
        items.append(
            {
                "trade_date": record["trade_date"],
                "symbol": record["symbol"],
                "name": detail.get("name", ""),
                "score": record["score"],
                "rank": record["rank"],
                "verdict": verdict_of(float(record["score"] or 0)),
                "detail": detail,
            }
        )
    return items


def latest_trade_date(engine: Any = None) -> Optional[str]:
    target = ensure_schema(engine)
    from sqlalchemy import text

    with target.connect() as conn:
        row = conn.execute(
            text("SELECT MAX(trade_date) AS day FROM fusion_longhubang_score")
        ).fetchone()
    value = dict(row._mapping).get("day") if row else None
    return str(value) if value else None


def history_counts(
    before_date: str, days: int = 20, engine: Any = None
) -> Dict[str, int]:
    """统计此前若干交易日内各标的上榜次数（用于上榜频率）。

    窗口那一层是派生表：它必须自带别名，投影列也要有确定的名字。两层都缺时 MySQL
    直接回「Every derived table must have its own alias」——同一条语句在别处能跑通、
    到 MySQL 上红，正是这条子查询原先的形态。
    """
    target = ensure_schema(engine)
    from sqlalchemy import text

    window = max(1, int(days))
    with target.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT symbol, COUNT(DISTINCT trade_date) AS times "
                "FROM fusion_longhubang_score WHERE trade_date < :before_date "
                "AND trade_date >= ("
                "  SELECT MIN(window_day) FROM ("
                "    SELECT DISTINCT trade_date AS window_day FROM fusion_longhubang_score "
                "    WHERE trade_date < :before_date ORDER BY window_day DESC LIMIT :window"
                "  ) AS window_days"
                ") GROUP BY symbol"
            ),
            {"before_date": str(before_date), "window": window},
        ).fetchall()
    return {str(dict(row._mapping)["symbol"]): int(dict(row._mapping)["times"]) for row in rows}
