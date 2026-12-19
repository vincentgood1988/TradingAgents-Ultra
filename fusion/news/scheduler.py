"""调度归并：把新闻采集轮询登记进底座 ``scheduler/`` 的任务类型注册表。

采集、去重与落库都在 :class:`fusion.news.collector.NewsCollector`，
本文件只做编排：跑一轮采集，采到原文后把情绪结果算好、落一份快照，
供 ``GET /v1/fusion/news/sentiment`` 直接读。不建循环、不建线程。
采集开关未开启时由采集器直接返回 ``disabled``，不发任何外部请求。

情绪快照表 ``fusion_news_sentiment_snapshot`` 的列：

- ``trade_date``：这批原文的业务日期（**北京时间**）：取最新一条原文的采集时刻、
  换算到 ``Asia/Shanghai`` 后取日期段，取不到用北京时间当天；
- ``computed_at``：本次算完的时刻（ISO 8601，**UTC 带 ``+00:00``**，与
  ``fusion_news_raw.fetched_at`` 同口径；业务日期另按北京时间换算，不用 UTC 裸日期）；
- ``total_items``：参与计算的原文条数；
- ``payload_json``：算好的响应体全文，JSON 文本；其中的新闻流按接口硬上限
  ``STREAM_MAX`` 条存，读端再按请求 ``limit`` 截断，因此有没有快照条数一致。

写入只追加：每算一轮插一行，读端按 ``computed_at`` 取最新一行，
不覆盖、不改写历史行。原文为空时算出来的结果必为空，此时直接不写行，
空结果不进快照，读端因此不会把空壳当成可用缓存。

情绪结果的组帧放在本文件，接口的现场计算与定时任务共用同一份形状，
两处不会各自长出不同的字段集。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from fusion import db as fusion_db

from . import platforms as platform_mod
from . import score as score_mod
from . import sentiment as sentiment_mod
from .collector import NewsCollector

logger = logging.getLogger(__name__)

#: 任务类型名（底座任务类型注册表里的键）。
TASK_TYPE = "fusion_news_poll"

#: 新闻流默认返回条数。
STREAM_LIMIT = 60

#: 新闻流允许请求的条数硬上限：接口 ``limit`` 与快照存储共用这一条口径，
#: 快照按上限存、读端再按请求条数截断，两条路径不会因快照有无而给出不同条数。
STREAM_MAX = 200

#: 业务时区：A 股业务日期一律按北京时间算，不按 UTC 裸日期。
BUSINESS_TZ = ZoneInfo("Asia/Shanghai")

#: 情绪快照表名。
SENTIMENT_TABLE = "fusion_news_sentiment_snapshot"

#: 存响应体全文的列：正文会超过 MySQL 的 TEXT 上限，放宽到 LONGTEXT。
LARGE_TEXT_COLUMNS: Sequence[str] = ("payload_json",)

#: 情绪快照表列，顺序固定，供逐列写入与读取。
SENTIMENT_COLUMNS: Sequence[str] = ("trade_date", "computed_at", "total_items", "payload_json")

SENTIMENT_DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_news_sentiment_snapshot (
        id            INTEGER NOT NULL AUTO_INCREMENT,
        trade_date    TEXT NOT NULL,
        computed_at   VARCHAR(191) NOT NULL,
        total_items   INTEGER NOT NULL DEFAULT 0,
        -- 响应体全文会超过 64KB：TEXT 在 MySQL 上装不下，放宽到 LONGTEXT（4GB）。
        payload_json  LONGTEXT NOT NULL,
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE INDEX idx_fusion_news_sentiment_computed
        ON fusion_news_sentiment_snapshot(computed_at)
    """,
)


def ensure_sentiment_schema(engine: Any = None, widen: bool = True) -> Any:
    """幂等建情绪快照表；``widen`` 为真时顺带把大对象列放宽，只有写路径需要。

    放宽是 DDL：列类型一旦被人改成非文本档，它会以 ``LargeTextError`` 停手。
    读路径传 ``False``——``load_sentiment_snapshot`` 由 ``GET /v1/fusion/news/sentiment``
    直接调用，不该被一次类型漂移拖成 500；该报的错由写路径照旧报出来。
    """
    from admin import large_text

    target = fusion_db.ensure_schema(SENTIMENT_DDL, engine=engine)
    if widen:
        large_text.widen(target, SENTIMENT_TABLE, LARGE_TEXT_COLUMNS, logger=logger)
    return target


def stream_items(rows: Sequence[Mapping[str, Any]], limit: int = STREAM_LIMIT) -> List[Dict[str, Any]]:
    """新闻流：按加权热度取前 N 条，补平台名、类目名与倾向标签。"""
    items: List[Dict[str, Any]] = []
    for item in score_mod.scored_rows(rows)[: max(1, int(limit))]:
        info = platform_mod.platform(item.get("platform")) or {}
        items.append(
            {
                "platform": item.get("platform"),
                "platform_name": info.get("name", item.get("platform")),
                "category": item.get("category"),
                "category_label": platform_mod.CATEGORY_LABEL.get(str(item.get("category") or ""), ""),
                "title": item.get("title"),
                "url": item.get("url"),
                "hot_value": item.get("hot_value"),
                "weight": item.get("weight"),
                "stance": item.get("stance"),
                "stance_label": score_mod.stance_label(item.get("stance")),
                "fetched_at": item.get("fetched_at"),
            }
        )
    return items


def sentiment_body(
    rows: Optional[Sequence[Mapping[str, Any]]],
    *,
    as_of: Optional[str] = None,
    demo: bool = False,
    stream_limit: int = STREAM_LIMIT,
    market: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """把原文行拼成情绪结果响应体；接口现场计算与任务落快照共用。

    ``market`` 是调用方已经算好的市场情绪块：注入了取数函数的调用方按注入的那份算好
    再传进来，这一层就不必再按默认口径算一遍——两份都算的话，注入的声明等于只生效一半。
    ``demo`` 为真时 ``market`` 一律不用：演示响应里只放占位块。
    """
    items = list(rows or [])
    if demo:
        # demo 的语义是「演示数据，不带任何真实读数」：同时传进来的市场块照样忽略，
        # 只回占位。否则调用方传 demo=True 加一份实时块，实时读数就随 demo 响应出了门。
        market_block = sentiment_mod.market_sentiment(enabled=False)
    elif market is not None:
        market_block = dict(market)
    else:
        market_block = sentiment_mod.market_sentiment(enabled=None)
    return {
        "as_of": as_of,
        "status": "ok" if items else "empty",
        "demo": bool(demo),
        "news": score_mod.sentiment(items),
        "sentiment_index": sentiment_mod.news_sentiment(items),
        "analyst_input": sentiment_mod.as_analyst_input(items),
        "market_sentiment": market_block,
        "categories": score_mod.category_heat(items),
        "items": stream_items(items, stream_limit),
        "total_items": len(items),
    }


def business_date(stamp: Any = None) -> str:
    """业务日期：时刻换算到北京时间后取日期段，取不出来用北京时间当天。

    库里的采集时刻是 UTC（``+00:00``），直接截前 10 位会在北京时间 00:00–08:00
    之间把业务日期算成前一个自然日，对 A 股交易日就是整日错一天。
    没给时刻用当天是对的，不打日志；给了时刻却解析不出来是格式漂移，同样降级到
    当天但必须留 WARNING，否则快照的业务日会被悄悄记成今天，事后查不出数据是哪天的。
    """
    moment = _beijing_moment(stamp)
    if moment is None:
        text = str(stamp or "").strip()
        if text:
            logger.warning(
                "业务日解析失败，已降级为北京时间当天：原值 %r，类型 %s，"
                "期望 ISO 8601 时刻（如 2026-10-29T16:30:00+08:00、2026-10-28T16:30:00Z）"
                "或日期（如 2026-10-29）",
                text,
                type(stamp).__name__,
            )
        return datetime.now(BUSINESS_TZ).date().isoformat()
    return moment.date().isoformat()


def _beijing_moment(stamp: Any) -> Optional[datetime]:
    """把采集时刻解析成北京时间；解析不出来返回 ``None``。

    带偏移的按偏移换算；不带偏移的按 UTC 解读（与库内存储口径一致）；
    只给 ``YYYY-MM-DD`` 的按当天零点读。尾部 ``Z`` 先归一成 ``+00:00``，
    因为 3.10 的 ``fromisoformat`` 不认 ``Z``，会让北京时间 00:00–08:00 又错一天。
    只认尾部那一个 ``Z``：串中夹带的杂散 ``Z`` 原样留着，不整串替换。
    """
    text = str(stamp or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(BUSINESS_TZ)


def record_sentiment_snapshot(
    body: Mapping[str, Any],
    *,
    trade_date: Optional[str] = None,
    engine: Any = None,
) -> Optional[Dict[str, Any]]:
    """把算好的情绪结果追加一行；结果为空时不写，返回 ``None``。"""
    items = int(body.get("total_items") or 0)
    if items <= 0:
        return None
    ensure_sentiment_schema(engine=engine)
    row = {
        "trade_date": str(trade_date or business_date(body.get("as_of"))),
        "computed_at": fusion_db.now_iso(),
        "total_items": items,
        "payload_json": fusion_db.dump_json(dict(body)),
    }
    fusion_db.insert_row(SENTIMENT_TABLE, row, SENTIMENT_COLUMNS, engine=engine)
    return row


def load_sentiment_snapshot(engine: Any = None) -> Optional[Dict[str, Any]]:
    """读最新一条情绪快照；没有行返回 ``None``，正文坏了也返回 ``None`` 但留 WARNING。

    两种情况都回 ``None``（都降级成接口现场计算），但日志里必须分得清：
    「没有快照」是正常的首次状态，不打日志；「快照坏了」是故障，必须留痕，
    否则损坏的快照会让接口每请求都重算全量情绪而无人知晓。

    读路径不下发放宽 DDL：``widen=False``。
    """
    ensure_sentiment_schema(engine=engine, widen=False)
    row = fusion_db.fetch_one(
        f"SELECT trade_date, computed_at, total_items, payload_json FROM {SENTIMENT_TABLE}"
        " ORDER BY computed_at DESC, id DESC LIMIT 1",
        engine=engine,
    )
    if not row:
        return None
    payload = fusion_db.load_json_row(row, label="新闻情绪快照", logger=logger)
    if not payload:
        return None
    return {
        "trade_date": row.get("trade_date"),
        "computed_at": row.get("computed_at"),
        "total_items": int(row.get("total_items") or 0),
        "payload": payload,
    }


def _snapshot_after_collect(*, demo: bool, engine: Any = None) -> Dict[str, Any]:
    """采集成功后补一份情绪快照；样例数据与空原文都不写。"""
    if demo:
        return {"written": False, "reason": "demo"}
    try:
        rows = platform_rows(engine=engine)
        if not rows:
            return {"written": False, "reason": "empty"}
        as_of = latest_stamp(engine=engine)
        body = sentiment_body(rows, as_of=as_of, demo=False, stream_limit=STREAM_MAX)
        stored = record_sentiment_snapshot(body, trade_date=business_date(as_of), engine=engine)
        if stored is None:
            return {"written": False, "reason": "empty"}
        return {
            "written": True,
            "computed_at": stored["computed_at"],
            "trade_date": stored["trade_date"],
            "total_items": stored["total_items"],
        }
    except Exception as exc:  # 快照写失败不影响采集结果的回传
        logger.warning("新闻情绪快照写入失败（已降级）：%s", type(exc).__name__)
        return {"written": False, "reason": type(exc).__name__}


def platform_rows(engine: Any = None) -> List[Dict[str, Any]]:
    """读参与计算的原文行（条数与接口一致）。"""
    from . import collector as collector_mod

    return collector_mod.load_rows(STREAM_LIMIT * 8, engine=engine)


def latest_stamp(engine: Any = None) -> Optional[str]:
    """最新一条原文的采集时刻；空库返回 ``None``。"""
    from . import collector as collector_mod

    return collector_mod.latest_fetched_at(engine=engine)


def run_daily(
    demo: bool = False,
    keys: Optional[Sequence[str]] = None,
    collector: Any = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """任务体：跑一轮热榜采集，采到原文后补一份情绪快照。

    异常一律降级成结果字典，不抛给调度循环；采集失败时不写快照。
    """
    worker = collector if collector is not None else NewsCollector()
    try:
        result = dict(worker.collect(demo=demo, keys=keys))
    except Exception as exc:
        logger.warning("新闻采集失败（已降级）：%s", type(exc).__name__)
        return {
            "task_type": TASK_TYPE,
            "status": "failed",
            "requested": 0,
            "fetched": 0,
            "stored": 0,
            "duplicates": 0,
            "platforms": [],
            "message": f"采集异常：{type(exc).__name__}",
            "sentiment_snapshot": {"written": False, "reason": "collect_failed"},
        }
    result["task_type"] = TASK_TYPE
    result["sentiment_snapshot"] = _snapshot_after_collect(demo=demo, engine=engine)
    return result


def register(registry: Any = None) -> Any:
    """把 :data:`TASK_TYPE` 登记进底座任务类型注册表（导入本模块时自动执行一次）。"""
    if registry is None:
        import scheduler as base_scheduler

        registry = base_scheduler
    registry.register_task_handler(TASK_TYPE, run_daily)
    return registry


register()
