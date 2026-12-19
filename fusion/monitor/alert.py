"""盯盘告警：事件落库、研判文案、冷却节流与四通道推送。

命中之后一律先落 ``fusion_monitor_event``，再决定推不推：

- **推送只走 W5 的四个通道**（邮件 / 企业微信 / 钉钉 / 飞书），四通道全关时不发任何请求，
  事件留在站内时间线；
- **冷却节流**：同一标的在 ``cooldown_minutes`` 内只推一次，冷却窗口内仍落事件但 ``notified=0``；
- **自动执行只做判定不落单**：本层只算出「该不该放行」并写进事件，委托由实盘通道那一层执行，
  两道开关（标的 ``auto_execute`` + 全局自动执行开关）同时为真才放行；
- **持仓联动**：命中的标的若在底座导入持仓里，事件带 ``position_ref`` 供持仓页跳转，
  底座持仓表只读不写。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from fusion.adapters.notify_router import NotificationRouter

from . import condition as condition_module
from .watch import auto_execute_switch, base_positions

logger = logging.getLogger(__name__)

TABLE = "fusion_monitor_event"

#: 事件类型展示名。
TRIGGER_LABEL: Dict[str, str] = {
    "entry": "进入进场区间",
    "take_profit": "触及止盈",
    "stop_loss": "触及止损",
    "change_pct": "涨跌幅越界",
    "cross_up": "价格上穿",
    "cross_down": "价格下穿",
    "volume_ratio": "量比放大",
    "turnover_rate": "换手放大",
    "custom_price_1": "自定义价格1 触及",
    "custom_price_2": "自定义价格2 触及",
    "custom_price_3": "自定义价格3 触及",
    "combo": "组合条件命中",
}

#: 事件等级：命中价格主链路的三类属提醒，量价补充属提示。
LEVEL_BY_TYPE: Dict[str, str] = {
    "entry": "info",
    "take_profit": "warning",
    "stop_loss": "danger",
    "change_pct": "info",
    "cross_up": "warning",
    "cross_down": "warning",
    "volume_ratio": "info",
    "turnover_rate": "info",
    "custom_price_1": "warning",
    "custom_price_2": "warning",
    "custom_price_3": "warning",
    "combo": "warning",
}

COLUMNS: Sequence[str] = (
    "user_id",
    "watch_id",
    "symbol",
    "trigger_type",
    "condition_code",
    "price",
    "ai_note",
    "notified",
    "channels",
    "position_ref",
    "auto_execute",
    "auto_note",
    "triggered_at",
)

DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_monitor_event (
        id             INTEGER NOT NULL AUTO_INCREMENT,
        user_id        VARCHAR(191) NOT NULL,
        watch_id       INTEGER,
        symbol         TEXT NOT NULL,
        trigger_type   TEXT NOT NULL,
        condition_code TEXT,
        price          REAL,
        ai_note        TEXT,
        notified       INTEGER DEFAULT 0,
        channels       TEXT,
        position_ref   TEXT,
        auto_execute   INTEGER DEFAULT 0,
        auto_note      TEXT,
        triggered_at   VARCHAR(191) NOT NULL,
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE INDEX idx_fusion_monitor_event_watch
        ON fusion_monitor_event(watch_id, triggered_at)
    """,
    """
    CREATE INDEX idx_fusion_monitor_event_user
        ON fusion_monitor_event(user_id, triggered_at)
    """,
)

#: 通知标题前缀（四通道统一）。
NOTIFY_TITLE = "盯盘告警"


def _db_module() -> Any:
    from fusion import db as fusion_db

    return fusion_db


def ensure_schema(engine: Any = None) -> Any:
    return _db_module().ensure_schema(DDL, engine)


def _as_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_time(raw: Any) -> Optional[datetime]:
    """解析库里存的时间戳（ISO 字符串或 datetime）；解析不了返回 ``None``。"""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def cooldown_remaining(watch: Mapping[str, Any], now: Optional[datetime] = None) -> float:
    """距冷却结束还剩多少秒；未在冷却中返回 0。"""
    settings = condition_module.merge_conditions(watch.get("conditions"))
    minutes = _as_float(settings.get("cooldown_minutes")) or 0
    if minutes <= 0:
        return 0.0
    last = parse_time(watch.get("last_notified_at"))
    if last is None:
        return 0.0
    current = now or datetime.now(timezone.utc)
    elapsed = (current - last).total_seconds()
    return max(0.0, minutes * 60 - elapsed)


def rule_note(hit: condition_module.TriggerHit, quote: Mapping[str, Any]) -> str:
    """按事实拼研判文案：价格、涨跌幅、量价与所处区间，不预测涨跌。"""
    price = _as_float(quote.get("price"))
    change = _as_float(quote.get("change_pct"))
    parts = [hit.message]
    if change is not None:
        parts.append(f"当日涨跌 {change:+.2f}%")
    volume_ratio = _as_float(quote.get("volume_ratio"))
    if volume_ratio is not None:
        parts.append(f"量比 {volume_ratio:.2f}")
    turnover = _as_float(quote.get("turnover_rate"))
    if turnover is not None:
        parts.append(f"换手 {turnover:.2f}%")
    high = _as_float(quote.get("high"))
    low = _as_float(quote.get("low"))
    if price is not None and high is not None and low is not None and high > low:
        position = (price - low) / (high - low) * 100
        parts.append(f"处于当日区间 {position:.0f}% 分位（{low:.2f}~{high:.2f}）")
    parts.append("仅供研究参考，不构成投资建议")
    return "；".join(parts)


def position_ref(user_id: str, symbol: str, engine: Any = None) -> Optional[Dict[str, Any]]:
    """命中标的属底座导入持仓时给出跳转引用；不属于持仓返回 ``None``。"""
    for row in base_positions(user_id, engine=engine):
        code = str(row.get("symbol") or "")
        if code.split(".")[0] != symbol:
            continue
        return {
            "source": "imported_portfolio_positions",
            "symbol": symbol,
            "name": row.get("security_name"),
            "quantity": row.get("current_position"),
            "available": row.get("available_position"),
            "cost_price": row.get("average_cost"),
            "page": "/portfolio",
        }
    return None


def gate_decision(watch: Mapping[str, Any], auto_execute_enabled: bool) -> Dict[str, Any]:
    """自动执行判定：只算放行与否，不改任何持仓、不发任何委托。"""
    decision = auto_execute_switch(watch, auto_execute_enabled)
    if decision["allowed"]:
        decision["reason"] = "双开关均已开启；委托由实盘通道执行"
    return decision


def notify_targets(user_id: str, engine: Any = None) -> Dict[str, Optional[str]]:
    """该用户本轮可推送的通道 → 收件人覆盖。

    用户层开关归 ``api/fusion/prefs.py`` 一处维护（同表同组，只有那一份读法），所以这里
    照 ``notify_router`` 既有的做法**在调用时**再导入：模块加载期不去拉 api 包，
    免得「api 导入 fusion」与「fusion 导入 api」在导入期撞成环；真发信时才付这一次导入。
    """
    from api.fusion.prefs import notify_targets as resolve

    return resolve(user_id, engine=engine)


def _send(
    router: Any,
    watch: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    user_id: str,
    recipients: Mapping[str, Optional[str]],
) -> Dict[str, bool]:
    """把本轮事件私发给触发者本人：逐通道投递，``recipients`` 决定发给谁。

    通道能不能用由路由器判（运营放开 + 凭据齐备），这里只取「这个人开着、且路由器也启用」
    的那几个；一个都不剩就返回空字典，事件照旧落库（裁定第 6 行：只关推送、事件照落库）。
    """
    sender = router if router is not None else NotificationRouter.from_env()
    try:
        open_channels = set(sender.enabled_channels)
        # 用户级通道（钉钉 / 飞书）不该被运营端那一列凭据挡住：只要这个人填了自己的地址，
        # 即便运营层没有配全局地址，本轮也要投到他的地址上。``user_scoped_channels`` 是
        # 路由器的公开标记；测试里的假路由没有它，按旧口径（只看 enabled_channels）处理。
        user_scoped = set(getattr(sender, "user_scoped_channels", ()) or ())
        targets = [
            name
            for name in recipients
            if name in open_channels or (name in user_scoped and recipients.get(name))
        ]
        if not targets:
            return {}
        title = f"{NOTIFY_TITLE} · {watch.get('symbol')}"
        content = "\n".join(f"{item['trigger_type_label']}：{item['ai_note']}" for item in events)
        results: Dict[str, bool] = {}
        for channel in targets:
            address = recipients.get(channel)
            if channel in user_scoped:
                results.update(
                    sender.send(title, content, channels=[channel], webhook=address)
                )
            else:
                results.update(
                    sender.send(title, content, channels=[channel], recipient=address)
                )
        return results
    except Exception as exc:  # 推送失败不影响事件落库
        logger.warning(
            "盯盘告警推送失败（用户 %s，不影响事件落库）：%s", user_id, type(exc).__name__
        )
        return {}


def record_events(
    user_id: str,
    watch: Mapping[str, Any],
    hits: Sequence[condition_module.TriggerHit],
    quote: Mapping[str, Any],
    router: Any = None,
    now: Optional[datetime] = None,
    auto_execute_enabled: bool = False,
    note_writer: Any = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """落库 + 私发一轮命中，返回 ``{events, channels, notified, throttled}``。

    事件行一律先落 ``fusion_monitor_event``；推送只发给 ``user_id`` 本人，
    关掉通知或没有可用通道时 ``notified=0``、``channels=''``，事件行仍然存在。
    """
    if not hits:
        return {"events": [], "channels": {}, "notified": False, "throttled": False}
    ensure_schema(engine)
    db = _db_module()
    moment = now or datetime.now(timezone.utc)
    stamp = moment.astimezone(timezone.utc).isoformat()
    decision = gate_decision(watch, auto_execute_enabled)
    ref = position_ref(user_id, str(watch.get("symbol")), engine=engine)
    prepared: List[Dict[str, Any]] = []
    for hit in hits:
        note = note_writer(hit, quote) if callable(note_writer) else rule_note(hit, quote)
        prepared.append(
            {
                "trigger_type": hit.trigger_type,
                "trigger_type_label": TRIGGER_LABEL.get(hit.trigger_type, hit.label),
                "condition_code": hit.code,
                "price": _as_float(quote.get("price")),
                "ai_note": note,
                "level": LEVEL_BY_TYPE.get(hit.trigger_type, "info"),
            }
        )
    throttled = cooldown_remaining(watch, moment) > 0
    channels: Dict[str, bool] = {}
    if not throttled:
        channels = _send(router, watch, prepared, str(user_id), notify_targets(user_id, engine=engine))
    notified = any(channels.values())
    event_ids: List[int] = []
    for item in prepared:
        row = {
            "user_id": str(user_id),
            "watch_id": watch.get("id"),
            "symbol": str(watch.get("symbol")),
            "trigger_type": item["trigger_type"],
            "condition_code": item["condition_code"],
            "price": item["price"],
            "ai_note": item["ai_note"],
            "notified": 1 if notified else 0,
            "channels": ",".join(sorted(name for name, ok in channels.items() if ok)),
            "position_ref": json.dumps(ref, ensure_ascii=False) if ref else None,
            "auto_execute": 1 if decision["allowed"] else 0,
            "auto_note": decision["reason"],
            "triggered_at": stamp,
        }
        event_id = db.insert_row(TABLE, row, COLUMNS, engine=engine)
        if event_id is not None:
            event_ids.append(int(event_id))
        item.update({"id": event_id, "symbol": watch.get("symbol"), "channels": row["channels"]})
    return {
        "events": prepared,
        "event_ids": event_ids,
        "channels": channels,
        "notified": notified,
        "throttled": throttled,
    }


def list_events(
    user_id: str,
    symbol: Optional[str] = None,
    limit: int = 50,
    engine: Any = None,
) -> List[Dict[str, Any]]:
    """按时间倒序列出事件；``symbol`` 留空取全部标的。"""
    ensure_schema(engine)
    db = _db_module()
    sql = f"SELECT * FROM {TABLE} WHERE user_id = :user_id"
    params: Dict[str, Any] = {"user_id": str(user_id), "limit": int(limit)}
    if symbol:
        sql += " AND symbol = :symbol"
        params["symbol"] = str(symbol)
    sql += " ORDER BY triggered_at DESC, id DESC LIMIT :limit"
    rows = db.fetch_all(sql, params, engine=engine)
    events: List[Dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["notified"] = bool(item.get("notified"))
        item["auto_execute"] = bool(item.get("auto_execute"))
        item["trigger_type_label"] = TRIGGER_LABEL.get(str(item.get("trigger_type")), item.get("trigger_type"))
        item["level"] = LEVEL_BY_TYPE.get(str(item.get("trigger_type")), "info")
        raw_ref = item.get("position_ref")
        if raw_ref:
            try:
                item["position_ref"] = json.loads(raw_ref)
            except (TypeError, ValueError):
                item["position_ref"] = None
        item["channels"] = [name for name in str(item.get("channels") or "").split(",") if name]
        events.append(item)
    return events


def purge_old(days: int = 90, engine: Any = None, now: Optional[datetime] = None) -> int:
    """清理到期事件（沿用补强源的冷数据清理口径）。"""
    moment = now or datetime.now(timezone.utc)
    cutoff = (moment - timedelta(days=max(1, int(days)))).isoformat()
    ensure_schema(engine)
    return _db_module().execute(
        f"DELETE FROM {TABLE} WHERE triggered_at < :cutoff",
        {"cutoff": cutoff},
        engine=engine,
    )
