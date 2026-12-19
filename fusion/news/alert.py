"""高置信告警：7 类规则、置信度门控与站内落库。

七类规则逐个独立判定，命中即产出一条告警；置信度低于 0.6 的一律丢弃，
不写库也不推送。等级由置信度决定：≥0.85 危险、≥0.70 警告、其余提示。

新闻告警**只落站内**：不外发任何通道（裁定第 6 行）。新闻流量是系统级触发，没有
``user_id``，没有「发给谁」的答案，因此不私发；事件行照常落 ``fusion_news_alert``，
频道列留空，读出来按「站内通知」展示。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from sqlalchemy import text

from fusion.adapters.notify_router import NotificationRouter

from fusion import db

logger = logging.getLogger(__name__)

TABLE = "fusion_news_alert"

#: 七类规则（键名固定，不得增删或改名）与页面展示名。
ALERT_TYPES: Dict[str, str] = {
    "heat_surge": "热度飙升",
    "rank_change": "排名变化",
    "sentiment_extreme": "情绪极值",
    "flow_peak": "流量高潮",
    "flow_decline": "流量退潮",
    "viral_spread": "病毒传播",
    "news_stance": "Jev新闻立场",
}

#: 告警等级与展示名。
LEVEL_LABEL: Dict[str, str] = {"info": "提示", "warning": "警告", "danger": "危险"}

#: 通道展示名（站内通知为四通道全关时的兜底展示）。
CHANNEL_LABEL: Dict[str, str] = {
    "email": "邮件",
    "wecom": "企业微信",
    "dingtalk": "钉钉",
    "feishu": "飞书",
}
INAPP_LABEL = "站内通知"

#: 置信度门控：低于该值不推送、不落库。
CONFIDENCE_GATE = 0.6
CONFIDENCE_CEILING = 0.95

#: 各规则阈值。
HEAT_SURGE_DELTA = 20.0
HEAT_SURGE_HEAT = 60.0
RANK_JUMP = 5
SENTIMENT_EXTREME = 0.7
FLOW_PEAK_HEAT = 80.0
FLOW_PEAK_PLATFORMS = 5
FLOW_DECLINE_DROP = 25.0
VIRAL_PLATFORMS = 5
VIRAL_DELTA = 15.0
NEWS_STANCE_ABS = 0.6
NEWS_STANCE_PLATFORMS = 2

DANGER_LEVEL = 0.85
WARNING_LEVEL = 0.70

DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_news_alert (
        id          INTEGER NOT NULL AUTO_INCREMENT,
        topic_id    INTEGER,
        topic       VARCHAR(191),
        alert_type  VARCHAR(191) NOT NULL,
        level       TEXT,
        confidence  REAL,
        channels    TEXT,
        pushed_at   TEXT,
        created_at  VARCHAR(191) NOT NULL,
        UNIQUE(topic, alert_type, created_at),
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE INDEX idx_fusion_news_alert_created ON fusion_news_alert(created_at)
    """,
)

ALERT_COLUMNS: Sequence[str] = (
    "topic_id",
    "topic",
    "alert_type",
    "level",
    "confidence",
    "channels",
    "pushed_at",
    "created_at",
)


def set_engine(engine: Any) -> None:
    db.set_engine(engine)


def get_engine() -> Any:
    return db.get_engine()


def ensure_schema(engine: Any = None) -> Any:
    return db.ensure_schema(DDL, engine)


def level_of(confidence: float) -> str:
    """置信度 → 等级。"""
    if confidence >= DANGER_LEVEL:
        return "danger"
    if confidence >= WARNING_LEVEL:
        return "warning"
    return "info"


def _clamp(value: float) -> float:
    return round(max(0.0, min(CONFIDENCE_CEILING, value)), 4)


def _heat_map(topics: Sequence[Mapping[str, Any]]) -> Dict[str, float]:
    result: Dict[str, float] = {}
    for item in topics:
        try:
            result[str(item.get("topic") or "")] = float(item.get("heat") or 0.0)
        except (TypeError, ValueError):
            result[str(item.get("topic") or "")] = 0.0
    return result


def _rank_map(topics: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    result: Dict[str, int] = {}
    for index, item in enumerate(topics, start=1):
        result[str(item.get("topic") or "")] = int(item.get("rank") or index)
    return result


def _candidate(topic: Mapping[str, Any], alert_type: str, confidence: float) -> Dict[str, Any]:
    capped = _clamp(confidence)
    level = level_of(capped)
    return {
        "topic_id": topic.get("id"),
        "topic": topic.get("topic"),
        "alert_type": alert_type,
        "label": ALERT_TYPES[alert_type],
        "level": level,
        "level_label": LEVEL_LABEL[level],
        "confidence": capped,
        "sentiment": topic.get("sentiment"),
        "heat": topic.get("heat"),
        "freq": topic.get("freq"),
        "platform_count": topic.get("platform_count"),
        "channels": [INAPP_LABEL],
        "pushed_at": None,
        "message": f"{ALERT_TYPES[alert_type]}　{topic.get('topic')}",
    }


def evaluate(
    topics: Sequence[Mapping[str, Any]],
    prev_topics: Optional[Sequence[Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """逐条跑 7 类规则，返回全部命中（未过置信度门控）。"""
    heats = _heat_map(topics)
    ranks = _rank_map(topics)
    prev_heats = _heat_map(prev_topics or [])
    prev_ranks = _rank_map(prev_topics or [])
    hits: List[Dict[str, Any]] = []
    for topic in topics:
        name = str(topic.get("topic") or "")
        if not name:
            continue
        heat = heats.get(name, 0.0)
        prev_heat = prev_heats.get(name)
        platforms = int(topic.get("platform_count") or 0)
        try:
            sentiment = abs(float(topic.get("sentiment") or 0.0))
        except (TypeError, ValueError):
            sentiment = 0.0
        # 1 热度飙升
        if prev_heat is not None and heat - prev_heat >= HEAT_SURGE_DELTA and heat >= HEAT_SURGE_HEAT:
            hits.append(_candidate(topic, "heat_surge", 0.6 + (heat - prev_heat) / 100.0))
        # 2 排名变化：名次前进 5 位及以上
        prev_rank = prev_ranks.get(name)
        if prev_rank is not None and prev_rank - ranks.get(name, prev_rank) >= RANK_JUMP:
            jump = prev_rank - ranks[name]
            hits.append(_candidate(topic, "rank_change", 0.6 + jump / 50.0))
        # 3 情绪极值
        if sentiment >= SENTIMENT_EXTREME:
            hits.append(_candidate(topic, "sentiment_extreme", 0.6 + (sentiment - SENTIMENT_EXTREME) * 0.75))
        # 4 流量高潮
        if heat >= FLOW_PEAK_HEAT and platforms >= FLOW_PEAK_PLATFORMS:
            hits.append(_candidate(topic, "flow_peak", 0.6 + heat / 100.0 * 0.35))
        # 5 流量退潮
        if prev_heat is not None and prev_heat - heat >= FLOW_DECLINE_DROP:
            hits.append(_candidate(topic, "flow_decline", 0.6 + (prev_heat - heat) / 100.0))
        # 6 病毒传播：跨平台持续扩张
        if platforms >= VIRAL_PLATFORMS and prev_heat is not None and heat - prev_heat >= VIRAL_DELTA:
            hits.append(_candidate(topic, "viral_spread", 0.6 + platforms / 22.0 * 0.3))
        # 7 新闻立场极值
        if sentiment >= NEWS_STANCE_ABS and platforms >= NEWS_STANCE_PLATFORMS:
            hits.append(_candidate(topic, "news_stance", 0.6 + sentiment * 0.3))
    return hits


def build_alerts(
    topics: Sequence[Mapping[str, Any]],
    prev_topics: Optional[Sequence[Mapping[str, Any]]] = None,
    created_at: Optional[str] = None,
    gate: float = CONFIDENCE_GATE,
) -> List[Dict[str, Any]]:
    """跑规则 → 过置信度门控 → 按置信度降序，补时间戳。"""
    stamp = created_at or db.now_iso()
    kept: List[Dict[str, Any]] = []
    seen = set()
    for hit in evaluate(topics, prev_topics):
        if hit["confidence"] < gate:
            continue
        key = (hit["topic"], hit["alert_type"])
        if key in seen:
            continue
        seen.add(key)
        entry = dict(hit)
        entry["created_at"] = stamp
        kept.append(entry)
    kept.sort(key=lambda item: (-item["confidence"], item["alert_type"], str(item["topic"])))
    return kept


def store_alerts(alerts: Iterable[Mapping[str, Any]], engine: Any = None) -> int:
    """落一批告警；同时间戳同话题同规则覆盖写。"""
    ensure_schema(engine)
    items = list(alerts)
    if not items:
        return 0
    target = engine if engine is not None else get_engine()
    statement = db.upsert_sql("fusion_news_alert", ALERT_COLUMNS)
    with target.begin() as conn:
        for item in items:
            conn.execute(
                text(statement),
                {
                    "topic_id": item.get("topic_id"),
                    "topic": item.get("topic"),
                    "alert_type": item.get("alert_type"),
                    "level": item.get("level"),
                    "confidence": item.get("confidence"),
                    "channels": db.dump_json(item.get("channels") or []),
                    "pushed_at": item.get("pushed_at"),
                    "created_at": item.get("created_at"),
                },
            )
    return len(items)


def load_alerts(
    created_at: Optional[str] = None,
    limit: int = 20,
    engine: Any = None,
) -> List[Dict[str, Any]]:
    """读最近一批告警；只查本地库。"""
    ensure_schema(engine)
    target = engine if engine is not None else get_engine()
    statement = (
        "SELECT topic_id, topic, alert_type, level, confidence, channels, pushed_at, created_at"
        " FROM fusion_news_alert {where} ORDER BY confidence DESC, id ASC LIMIT :limit"
    )
    params: Dict[str, Any] = {"limit": int(limit)}
    where = ""
    if created_at:
        where = "WHERE created_at = :created_at"
        params["created_at"] = created_at
    with target.begin() as conn:
        rows = conn.execute(text(statement.format(where=where)), params).fetchall()
    return [_alert_row(row) for row in rows]


def _alert_row(row: Any) -> Dict[str, Any]:
    alert_type = str(row[2] or "")
    level = str(row[3] or "")
    channels = _channels(row[5])
    return {
        "topic_id": row[0],
        "topic": row[1],
        "alert_type": alert_type,
        "label": ALERT_TYPES.get(alert_type, alert_type),
        "level": level,
        "level_label": LEVEL_LABEL.get(level, level),
        "confidence": row[4],
        "channels": channels,
        "pushed_at": row[6],
        "created_at": row[7],
    }


def _channels(raw: Any) -> List[str]:
    """通道列是 JSON 数组，解析失败按站内通知处理。"""
    if not raw:
        return [INAPP_LABEL]
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return [INAPP_LABEL]
    if isinstance(parsed, list) and parsed:
        return [str(item) for item in parsed]
    return [INAPP_LABEL]


def channel_labels(names: Iterable[str]) -> List[str]:
    """通道名 → 展示名；空表回落到站内通知。"""
    labels = [CHANNEL_LABEL.get(name, name) for name in names if name in CHANNEL_LABEL]
    return labels or [INAPP_LABEL]


def push_alerts(
    alerts: Sequence[Mapping[str, Any]],
    router: Optional[NotificationRouter] = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """新闻告警只落站内：不向任何通道发信，``channels`` 留空、已通知计数恒为 0。

    裁定第 6 行：新闻流量是**系统级触发**，没有 ``user_id``，也就没有「发给谁」这件事，
    因此不再外发（也不给它补 ``user_id`` 形参——那等于把系统级触发硬改成个人触发）。
    事件行一律落库，告警在站内时间线照常可见，``pushed_at`` 恒为 ``None``。

    ``router`` 只为不改动既有调用点的签名而保留，本函数不读它、也不发任何请求。
    """
    results: List[Dict[str, Any]] = []
    for alert in alerts:
        entry = dict(alert)
        entry["channels"] = []
        entry["pushed_at"] = None
        results.append(entry)
    if results:
        store_alerts(results, engine)
    return {
        "alerts": results,
        "channels": channel_labels([]),
        "pushed": 0,
        "attempted": len(results),
    }


__all__ = [
    "ALERT_TYPES",
    "CHANNEL_LABEL",
    "CONFIDENCE_GATE",
    "DDL",
    "INAPP_LABEL",
    "LEVEL_LABEL",
    "TABLE",
    "build_alerts",
    "channel_labels",
    "ensure_schema",
    "evaluate",
    "level_of",
    "load_alerts",
    "push_alerts",
    "set_engine",
    "store_alerts",
]
