"""新闻流量端点：热榜话题、情绪结果、高置信告警。

三个端点都只读：话题榜与告警取自本地表，情绪优先读定时任务算好的快照；
本地没有快照（首次部署、任务还没跑过）才现场算一次。快照按接口硬上限
``STREAM_MAX`` 存新闻流，读端再按请求 ``limit`` 截断，所以有没有快照条数一致。
采集由调度任务驱动，不在读端点上触发。

``computed_live`` 是必填字段：读快照回 ``false``，现场计算回 ``true``，
调用方据此分辨这个数是预计算的还是临时算的。``demo=true`` 时改用内置样例
数据现算，不读库也不写库，更不发任何外部请求。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query

from fusion.news import alert as alert_mod
from fusion.news import collector as collector_mod
from fusion.news import platforms as platform_mod
from fusion.news import scheduler as news_scheduler
from fusion.news import score as score_mod
from fusion.news import topic as topic_mod

from .deps import require_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/news", tags=["fusion-news"])

#: 新闻流默认返回条数。
STREAM_LIMIT = news_scheduler.STREAM_LIMIT
#: 新闻流允许请求的条数硬上限：与快照存储上限同源，有无快照条数都一致。
STREAM_MAX = news_scheduler.STREAM_MAX
#: 话题榜固定取前 20 条。
TOPIC_LIMIT = topic_mod.TOP_N


def platform_counts(engine: Any) -> Dict[str, int]:
    """按指定库数逐平台条数：与 :meth:`NewsFlowService.rows` 用同一个库来源。

    ``fusion.news.collector.stats`` 是模块级只读入口、不带 ``engine`` 参数：注入引擎时它
    恒读默认库，而 rows 一侧按注入引擎读，同一张页面上半数的数字来自另一个库。这里对注入
    的那个库执行与它同一条 ``GROUP BY platform`` 统计；表名取自 ``collector.TABLE``，
    换表时两处一起变。
    """
    from fusion import db as fusion_db

    collector_mod.ensure_schema(engine)
    rows = fusion_db.fetch_all(
        f"SELECT platform, COUNT(*) AS total FROM {collector_mod.TABLE} GROUP BY platform",
        engine=engine,
    )
    return {str(row["platform"]): int(row["total"]) for row in rows}


class NewsFlowService:
    """把采集结果、话题榜、情绪与告警拼成三个端点的响应体。

    ``index_loader`` / ``bar_loader`` 两个取数函数都透传给内部的市场情绪服务：不传就走
    默认的 ``load_index_snapshot`` / ``load_bars``（生产口径不变），传了就用注入的那份，
    测试据此绕开行情源。两个必须一起透传——``snapshot()`` 先算 ARBR 再算指数情绪，
    只透传一半，另一半照样去问真实行情源，「绕开行情源」就成了一句空话。

    注入的生效范围是**现场计算**（:meth:`_live_sentiment`）：有快照时整份响应按存下来的
    原样回放，市场块也是快照里那一份，注入不参与。读端点不去问行情源是硬约束，
    两条路径的语义差别由用例逐条钉住，不靠「大概一致」。
    """

    def __init__(
        self,
        reader: Optional[Any] = None,
        engine: Optional[Any] = None,
        index_loader: Optional[Any] = None,
        bar_loader: Optional[Any] = None,
    ) -> None:
        self._reader = reader
        self._engine = engine
        self._index_loader = index_loader
        self._bar_loader = bar_loader

    @property
    def _injected_loader(self) -> bool:
        """是否有取数函数被注入：两个都注入才算彻底不碰行情源，但任一个都要生效。"""
        return self._index_loader is not None or self._bar_loader is not None

    @property
    def reader(self) -> Any:
        return self._reader if self._reader is not None else collector_mod

    def rows(self, demo: bool) -> List[Dict[str, Any]]:
        """参与计算的原文行；注入 ``engine`` 时只读该库，样例模式不读库。"""
        if demo:
            return collector_mod.demo_rows()
        if self._engine is None:
            return self.reader.load_rows(STREAM_LIMIT * 8)
        return self.reader.load_rows(STREAM_LIMIT * 8, engine=self._engine)

    def as_of(self, demo: bool) -> Optional[str]:
        if demo:
            return None
        if self._engine is None:
            return self.reader.latest_fetched_at()
        return self.reader.latest_fetched_at(engine=self._engine)

    def topics(self, rows: List[Dict[str, Any]], demo: bool) -> List[Dict[str, Any]]:
        """话题榜；注入 ``engine`` 时只读该库，与 :meth:`rows` / :meth:`as_of` 同一把尺。"""
        if demo:
            return topic_mod.build_topics(rows, limit=TOPIC_LIMIT)
        stored = topic_mod.load_topics(limit=TOPIC_LIMIT, engine=self._engine)
        return stored or topic_mod.build_topics(rows, limit=TOPIC_LIMIT)

    def hot(self, demo: bool = False, limit: int = TOPIC_LIMIT) -> Dict[str, Any]:
        """热榜话题：话题榜 + 平台权重表 + 采集概况。"""
        rows = self.rows(demo)
        stats = self._stats(demo, rows)
        topics = self.topics(rows, demo)[: max(1, int(limit))]
        online = {item["key"]: item["online"] for item in stats["platforms"]}
        return {
            "as_of": self.as_of(demo),
            "status": "ok" if rows else "empty",
            "demo": demo,
            "topic_count": len(topics),
            "topics": topics,
            "total_items": stats["items"],
            "platform_total": stats["total"],
            "platform_online": stats["online"],
            "platforms": platform_mod.weight_table(online),
            "platform_groups": platform_mod.grouped_platforms(online),
            "channel_label": platform_mod.CHANNEL_LABEL,
            "platform_heat": score_mod.platform_heat(rows)[:10],
            "category_heat": score_mod.category_heat(rows),
            "heat_formula": {
                "scale": topic_mod.HEAT_SCALE,
                "cap": topic_mod.HEAT_CAP,
                "bonus": [{"platforms": item[0], "bonus": item[1]} for item in topic_mod.CROSS_PLATFORM_BONUS],
            },
        }

    def sentiment(self, demo: bool = False, stream_limit: int = STREAM_LIMIT) -> Dict[str, Any]:
        """情绪结果：优先读定时任务算好的快照，没有快照才现场算。

        注入的取数函数**只作用于现场计算路径**（见 :meth:`_live_sentiment`）：有快照时这里
        逐字回放存下来的整份响应，市场块也是快照里那一份，不重算、不问行情源。读端点
        回头去打行情源，会把一个纯读接口变成会阻塞出网的接口，快照的意义也就没了。
        """
        if demo:
            return self._live_sentiment(demo=True, stream_limit=stream_limit)
        stored = news_scheduler.load_sentiment_snapshot(engine=self._engine)
        if stored is not None:
            body = dict(stored["payload"])
            body["items"] = list(body.get("items") or [])[: max(1, int(stream_limit))]
            body["computed_live"] = False
            body["computed_at"] = stored.get("computed_at")
            return body
        return self._live_sentiment(demo=False, stream_limit=stream_limit)

    def market_sentiment(self, demo: bool) -> Dict[str, Any]:
        """市场情绪三项指标：注入的取数函数作用到对应的那一半，没注入的那一半走默认口径。"""
        return self._market_service().snapshot(enabled=False if demo else None)

    def _market_service(self) -> Any:
        """内部市场情绪服务：注入的取数函数原样带进去，两个都不注入就是默认口径。"""
        from fusion.news import sentiment as sentiment_mod

        return sentiment_mod.MarketSentimentService(
            bar_loader=self._bar_loader, index_loader=self._index_loader
        )

    def _live_sentiment(self, demo: bool, stream_limit: int) -> Dict[str, Any]:
        """现场计算路径：从本地原文（样例模式用内置样例）重算一遍并标 ``computed_live``。

        注入了任一取数函数时，市场情绪块先按注入的那份算好再交给 ``sentiment_body``：
        先让这一层按默认口径算一遍、再把结果覆盖掉，注入的取数函数就只挡住一半出网。
        快照路径不回落到这里，所以注入只在这一条路上生效——两条路径各有一条用例钉住
        这个分界（``test_item_04_*``）。
        """
        body = news_scheduler.sentiment_body(
            self.rows(demo),
            as_of=self.as_of(demo),
            demo=demo,
            stream_limit=stream_limit,
            market=self.market_sentiment(demo) if self._injected_loader else None,
        )
        body["computed_live"] = True
        body["computed_at"] = self._stamp()
        return body

    def alerts(self, demo: bool = False, limit: int = 20) -> Dict[str, Any]:
        """高置信告警：过门控的告警列表与规则清单。"""
        rows = self.rows(demo)
        if demo:
            topics = topic_mod.build_topics(rows, limit=TOPIC_LIMIT)
            items = alert_mod.build_alerts(topics, [], created_at=self._stamp())
        else:
            stamp = self._stamp()
            # 与 rows / as_of / topics 同一把尺：注入引擎时这三处读的都只该是这个库。
            topics = topic_mod.load_topics(
                limit=TOPIC_LIMIT, engine=self._engine
            ) or topic_mod.build_topics(rows, limit=TOPIC_LIMIT)
            stored = alert_mod.load_alerts(limit=limit, engine=self._engine)
            items = stored or alert_mod.build_alerts(
                topics,
                topic_mod.previous_snapshot(engine=self._engine),
                created_at=stamp,
            )
        router_status = self._router_status()
        return {
            "as_of": self.as_of(demo),
            "status": "ok" if rows else "empty",
            "demo": demo,
            "total": len(items),
            "alerts": items[: max(1, int(limit))],
            "types": alert_mod.ALERT_TYPES,
            "levels": alert_mod.LEVEL_LABEL,
            "confidence_gate": alert_mod.CONFIDENCE_GATE,
            "channels": router_status,
        }

    def _stats(self, demo: bool, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        """采集概况：总数与在线数只算启用中的平台，停用平台不进表。"""
        counts: Dict[str, int] = {}
        if not demo:
            try:
                if self._engine is None:
                    stored = self.reader.stats()
                    counts = {str(row["key"]): int(row["count"]) for row in stored["platforms"]}
                else:
                    # 注入引擎时计数只认这个库：模块级 stats() 没有 engine 入口，恒读默认库，
                    # 会让「注入 engine 时只读该库」在统计这一半不成立。
                    counts = platform_counts(self._engine)
            except Exception as exc:  # 读库异常降级为逐行统计，不阻塞页面
                logger.warning("新闻采集概况读取失败：%s", type(exc).__name__)
        if not counts:
            for item in rows:
                key = str(item.get("platform") or "")
                counts[key] = counts.get(key, 0) + 1
        specs = platform_mod.enabled_platforms()
        table = [
            {
                "key": spec["key"],
                "name": spec["name"],
                "count": counts.get(spec["key"], 0),
                "latest": (rows[0].get("fetched_at") if rows else None),
                "online": bool(counts.get(spec["key"])),
            }
            for spec in specs
        ]
        return {
            "platforms": table,
            "total": len(table),
            "online": sum(1 for row in table if row["online"]),
            "items": sum(counts.get(spec["key"], 0) for spec in specs),
        }

    @staticmethod
    def _stamp() -> str:
        from fusion import db as fusion_db

        return fusion_db.now_iso()

    @staticmethod
    def _router_status() -> Dict[str, Any]:
        from fusion.adapters.notify_router import NotificationRouter

        try:
            return NotificationRouter.from_env().status()
        except Exception as exc:  # 通道配置异常不影响告警读取
            logger.warning("通知通道状态读取失败：%s", type(exc).__name__)
            return {"channels": {}, "enabled": []}


_service: Optional[NewsFlowService] = None


def get_news_service() -> NewsFlowService:
    global _service
    if _service is None:
        _service = NewsFlowService()
    return _service


@router.get("/hot")
def read_news_hot(
    limit: int = Query(default=TOPIC_LIMIT, ge=1, le=TOPIC_LIMIT, description="话题条数上限"),
    demo: bool = Query(default=False, description="用内置样例数据现算，不读库不发请求"),
    current_user: Any = Depends(require_user),
    service: NewsFlowService = Depends(get_news_service),
) -> Dict[str, Any]:
    """启用中的平台热榜话题与平台权重表；只读本地库。"""
    return service.hot(demo=demo, limit=limit)


@router.get("/sentiment")
def read_news_sentiment(
    limit: int = Query(default=STREAM_LIMIT, ge=1, le=STREAM_MAX, description="新闻流条数上限"),
    demo: bool = Query(default=False, description="用内置样例数据现算，不读库不发请求"),
    current_user: Any = Depends(require_user),
    service: NewsFlowService = Depends(get_news_service),
) -> Dict[str, Any]:
    """新闻情绪结果、市场情绪占位与新闻流；只读本地库。"""
    return service.sentiment(demo=demo, stream_limit=limit)


@router.get("/alerts")
def read_news_alerts(
    limit: int = Query(default=20, ge=1, le=100, description="告警条数上限"),
    demo: bool = Query(default=False, description="用内置样例数据现算，不读库不发请求"),
    current_user: Any = Depends(require_user),
    service: NewsFlowService = Depends(get_news_service),
) -> Dict[str, Any]:
    """高置信告警（7 类规则、置信度门控 0.6）；只读本地库。"""
    return service.alerts(demo=demo, limit=limit)
