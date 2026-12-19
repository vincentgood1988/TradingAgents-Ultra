"""平台任务的清单、显示名与时间表口径。

清单不写死：以 `scheduler.fusion_dispatch.DISPATCH_TABLE` 为准，
只剔除用户级任务（它们按用户各自触发，不进运营端的平台任务页）。
时段文本、间隔与「下次执行」的估算都在本模块内收敛。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from admin.billing_store import InvalidPayload

#: 用户级任务：按用户各自触发，与平台无关。
USER_LEVEL_TASK_TYPES: Tuple[str, ...] = (
    "fusion_portfolio_daily",
    "fusion_review_daily",
    "scheduled_analyses",
)

#: 任务类型的显示名；键集合必须与 `platform_task_types()` 完全一致。
TASK_LABELS: Dict[str, str] = {
    "fusion_picker_daily": "选股每日",
    "picker_snapshot_sync": "选股快照同步",
    "fusion_longhubang_daily": "龙虎榜每日",
    "fusion_activity_daily": "资金活跃度每日",
    "fusion_market_daily_backfill": "收盘回补",
    "fusion_sector_daily": "板块每日",
    "fusion_macro_poll": "宏观每日",
    "fusion_news_poll": "新闻轮询",
    "fusion_monitor_tick": "盯盘 tick",
    "fusion_picker_pool_cleanup": "候选池清理",
}

#: 交易时段按交易所所在地的时钟理解，落库仍统一用 UTC ISO。
CST = ZoneInfo("Asia/Shanghai")

TimeWindow = Tuple[Tuple[int, int], Tuple[int, int]]


def dispatch_table() -> Dict[str, Any]:
    """派发表（调用时读取，改表即生效）。"""
    from scheduler import fusion_dispatch

    return fusion_dispatch.DISPATCH_TABLE


def platform_task_types() -> List[str]:
    """平台任务清单：派发表里的键，剔除用户级任务。"""
    return [name for name in dispatch_table() if name not in USER_LEVEL_TASK_TYPES]


def label_of(task_type: str) -> str:
    return TASK_LABELS.get(str(task_type), str(task_type))


def _dispatch_entry(task_type: str) -> Tuple[Optional[int], Optional[Sequence[TimeWindow]]]:
    table = dispatch_table()
    if task_type not in table:
        raise InvalidPayload(f"未知的任务类型：{task_type}")
    interval, windows = table[task_type]
    return interval, windows


def default_interval(task_type: str) -> int:
    """表里写死数值就用它；写 `None` 的任务向业务侧取当前生效值。"""
    interval, _windows = _dispatch_entry(task_type)
    if interval is not None:
        return int(interval)
    from scheduler import fusion_dispatch

    return int(fusion_dispatch.resolve_interval(task_type, None))


def format_windows(windows: Optional[Sequence[TimeWindow]]) -> Optional[str]:
    """时段集合 → `0915-1130,1300-1500`；全天放行返回 `None`。"""
    if not windows:
        return None
    parts = [f"{start[0]:02d}{start[1]:02d}-{end[0]:02d}{end[1]:02d}" for start, end in windows]
    return ",".join(parts)


def parse_windows(text: Any) -> Optional[Tuple[TimeWindow, ...]]:
    """`0915-1130,1300-1500` → 时段集合；空文本表示全天放行。"""
    body = str(text or "").strip()
    if not body:
        return None
    windows: List[TimeWindow] = []
    for chunk in body.split(","):
        piece = chunk.strip()
        if not piece:
            raise InvalidPayload("时段文本里有空段，请用逗号分隔每一段")
        if "-" not in piece:
            raise InvalidPayload(f"时段写法应为 0915-1130：{piece}")
        start_text, end_text = (part.strip() for part in piece.split("-", 1))
        windows.append((_minutes_of(start_text, piece), _minutes_of(end_text, piece)))
    for (start_h, start_m), (end_h, end_m) in windows:
        if (start_h, start_m) >= (end_h, end_m):
            raise InvalidPayload(f"时段的结束时间必须晚于起始时间：{start_h:02d}{start_m:02d}")
    return tuple(windows)


def _minutes_of(text: str, piece: str) -> Tuple[int, int]:
    if len(text) != 4 or not text.isdigit():
        raise InvalidPayload(f"时段写法应为四位 0915-1130：{piece}")
    hour, minute = int(text[:2]), int(text[2:])
    if hour > 23 or minute > 59:
        raise InvalidPayload(f"时段超出一天的取值范围：{piece}")
    return hour, minute


def describe_windows(text: Any) -> List[Dict[str, str]]:
    """时段文本 → 供界面渲染的起止时刻（时钟口径直读，不做时区换算）。"""
    windows = parse_windows(text)
    if not windows:
        return []
    return [
        {"start": f"{start[0]:02d}:{start[1]:02d}", "end": f"{end[0]:02d}:{end[1]:02d}"}
        for start, end in windows
    ]


def default_schedule(task_type: str) -> Dict[str, Any]:
    """派发表里该任务的出厂时间表；库里没有自定义行时用它作答。"""
    from scheduler import fusion_dispatch

    interval, raw_windows = _dispatch_entry(task_type)
    windows = fusion_dispatch.resolve_windows(task_type, raw_windows)
    return {
        "task_type": task_type,
        "enabled": True,
        "time_window": format_windows(windows),
        "interval_sec": default_interval(task_type),
        "trading_day_only": True,
        "updated_at": None,
        "updated_by": None,
        "source": "dispatch_table",
    }


def schedule_windows(schedule: Mapping[str, Any]) -> Optional[Tuple[TimeWindow, ...]]:
    return parse_windows(schedule.get("time_window"))


def human_schedule(schedule: Mapping[str, Any]) -> str:
    """时间表的一行说明：时段在前、间隔在后。"""
    windows = describe_windows(schedule.get("time_window"))
    interval = schedule.get("interval_sec")
    if windows:
        spans = "、".join(f"{item['start']}-{item['end']}" for item in windows)
        base = f"每日 {spans}" if interval and int(interval) >= 86400 else f"{spans}"
    else:
        base = "全天"
    if interval is None:
        return base
    seconds = int(interval)
    if seconds >= 86400:
        return f"{base}（间隔 {seconds // 3600} 小时）"
    if seconds >= 60:
        return f"{base} · 间隔 {seconds // 60} 分钟"
    return f"{base} · 间隔 {seconds} 秒"


def cst_now() -> datetime:
    return datetime.now(CST)


def to_cst(value: Any) -> Optional[str]:
    """把库里的时间串折算成交易所时钟的 ISO 串；解析不了返回原样。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return str(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ZoneInfo("UTC"))
    return moment.astimezone(CST).isoformat()


def next_run_at(schedule: Mapping[str, Any], last_run_at: Any, now: Optional[datetime] = None) -> Optional[str]:
    """按间隔与时段估算下次执行时刻（交易所时钟）；算不出来就返回 `None`。"""
    moment = now.astimezone(CST) if now is not None else cst_now()
    interval = schedule.get("interval_sec")
    base = _parse_stamp(last_run_at) or moment
    candidate = base if interval is None else base + timedelta(seconds=int(interval))
    if candidate < moment:
        candidate = moment
    windows = schedule_windows(schedule)
    if not windows:
        return candidate.isoformat()
    aligned = _align_to_window(candidate, windows)
    return aligned.isoformat() if aligned else None


def _align_to_window(candidate: datetime, windows: Sequence[TimeWindow]) -> Optional[datetime]:
    """把候选时刻推到最近一段时段的起点；今天已过就顺延到明天。"""
    best: Optional[datetime] = None
    for (start_h, start_m), (end_h, end_m) in windows:
        start = candidate.replace(hour=start_h, minute=start_m, second=0, microsecond=0)
        end = candidate.replace(hour=end_h, minute=end_m, second=0, microsecond=0)
        if start <= candidate <= end:
            return candidate
        slot = start if start > candidate else start + timedelta(days=1)
        if best is None or slot < best:
            best = slot
    return best


def _parse_stamp(raw: Any) -> Optional[datetime]:
    """状态表里的时间串按交易所时钟理解；裸时间按 UTC 处理，避免差半天。"""
    value = str(raw or "").strip()
    if not value:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo("UTC"))
    return parsed.astimezone(CST)


__all__ = [
    "TASK_LABELS",
    "USER_LEVEL_TASK_TYPES",
    "default_interval",
    "default_schedule",
    "describe_windows",
    "dispatch_table",
    "format_windows",
    "human_schedule",
    "label_of",
    "CST",
    "cst_now",
    "next_run_at",
    "parse_windows",
    "platform_task_types",
    "schedule_windows",
    "to_cst",
]
