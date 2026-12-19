"""融合层任务派发编排：按派发表挑出到期任务，交给底座任务类型注册表执行。

分工边界（与 :mod:`scheduler` 的注册表一致）：

- 本模块只做「到期判定 + 派发 + 状态落库」，不建循环、不建线程、不 sleep；
- 定时循环仍归 :mod:`scheduler.main`，同一时刻只跑一遍；
- 任务体由 ``fusion/*/scheduler.py`` 登记，本模块不导入任何业务模块，
  派发统一走 :func:`scheduler.run_task`（调用时延迟导入，避免循环依赖）。

派发口径：

- ``fusion_news_poll`` 与 ``fusion_macro_poll`` 全天跑，不受交易日与交易时段约束，
  间隔都是 30 分钟；
- 盯盘任务（``fusion_monitor_tick``）的间隔与允许时段都不在本表写死：间隔占位
  ``None``、时段占位 ``WINDOW_FROM_CONFIG``，派发前向业务侧登记的取数函数要当前值，
  配置页改完即按新值判定（模块级常量不能在 import 期读配置）；
- 允许时段是一组时段：命中任意一段即算在窗口内。盯盘的窗口由业务侧给出（分上午、
  下午两段，午休不派发，上午从集合竞价 09:15 起算）；
- 每日任务用「间隔 86400 秒」与「允许时段」双重约束：落在时段内且距上次执行
  超过 24 小时才跑，重启后不会把当天的每日任务重复跑一遍；
- 单个任务异常只记录到 ``fusion_task_state`` 并继续派发其它任务，不打断调度循环。
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from sqlalchemy import text

logger = logging.getLogger(__name__)

#: 状态表：任务类型 → 上次执行时间与结果。
TABLE = "fusion_task_state"

DDL: Tuple[str, ...] = (
    f"""
    CREATE TABLE IF NOT EXISTS {TABLE} (
        task_type     VARCHAR(191) NOT NULL,
        last_run_at   TEXT,
        last_status   TEXT,
        last_message  TEXT,
        updated_at    TEXT NOT NULL,
        PRIMARY KEY (task_type)
    )
    """,
)

#: 单段允许时段：((起始时, 起始分), (结束时, 结束分))。
TimeWindow = Tuple[Tuple[int, int], Tuple[int, int]]

#: 允许时段集合：命中任意一段即算在窗口内；``None`` 表示全天。
TimeWindows = Tuple[TimeWindow, ...]


class _WindowFromConfig:
    """派发表里的时段占位：真值由业务侧登记的取数函数在派发前给出。"""

    __slots__ = ()

    def __repr__(self) -> str:
        return "WINDOW_FROM_CONFIG"


#: 允许时段占位：写它表示「派发前向业务侧取当前生效的时段」。
WINDOW_FROM_CONFIG = _WindowFromConfig()

#: 派发表的一行：间隔秒（或 ``None`` 表示向业务侧取）、允许时段（或占位/``None``）。
DispatchEntry = Tuple[Optional[int], Any]

#: task_type -> (间隔秒 或 ``None``, 允许时段集合)
#:
#: 间隔写成 ``None``、时段写成 ``WINDOW_FROM_CONFIG`` 都表示「派发前向业务侧取真实值」：
#: 本模块是底座调度侧，不导入任何业务模块（依赖方向单一），所以这两项读哪个配置键
#: 由业务侧在登记处理函数时一并注入（见 :func:`register_interval_resolver`
#: 与 :func:`register_window_resolver`）。
DISPATCH_TABLE: Dict[str, DispatchEntry] = {
    "fusion_news_poll": (1800, None),                        # 30 分钟，全天
    # 间隔与交易时段都由业务侧给出：上午从集合竞价 09:15 起，午休不派发
    "fusion_monitor_tick": (None, WINDOW_FROM_CONFIG),
    "fusion_sector_daily": (86400, (((15, 30), (23, 59)),)),  # 每日
    "fusion_picker_daily": (86400, (((15, 30), (23, 59)),)),  # 每日
    "picker_snapshot_sync": (86400, (((15, 30), (23, 59)),)),  # 选股快照，收盘后一次
    "fusion_picker_pool_cleanup": (86400, (((3, 0), (3, 59)),)),  # 每日 03:00 窗口
    "fusion_longhubang_daily": (86400, (((17, 0), (23, 59)),)),  # 每日（龙虎榜 17 点后才全）
    # 资金活跃度：收盘后 16:30 起跑一轮，交易日由任务体按交易日历判（派发表只能表达时段）
    "fusion_activity_daily": (86400, (((16, 30), (23, 59)),)),
    # 日线/快照回补：间隔与窗口由业务侧写死注入（收盘后 16:30–23:59，一天一次）
    "fusion_market_daily_backfill": (None, WINDOW_FROM_CONFIG),
    "fusion_macro_poll": (1800, None),                       # 30 分钟，全天
    "fusion_review_daily": (86400, (((15, 30), (23, 59)),)),  # 每日
    "fusion_portfolio_daily": (86400, (((15, 30), (23, 59)),)),  # 每日
}

#: 间隔取数函数签名：无参，返回当前生效的间隔秒数。
IntervalResolver = Callable[[], int]

#: 时段取数函数签名：无参，返回当前生效的允许时段集合。
WindowResolver = Callable[[], TimeWindows]

#: task_type -> 派发前取真实间隔的函数（由业务模块登记，本模块不自己读配置）。
INTERVAL_RESOLVERS: Dict[str, IntervalResolver] = {}

#: task_type -> 派发前取真实允许时段的函数（同上，业务模块登记）。
WINDOW_RESOLVERS: Dict[str, WindowResolver] = {}

#: 业务侧还没登记取数函数时的兜底间隔（秒），与 ``FUSION_MONITOR_INTERVAL_SEC`` 默认值一致。
FALLBACK_INTERVAL_SEC = 60

_interval_lock = threading.Lock()
_window_lock = threading.Lock()

#: 已就「时段取数函数未登记」告警过的任务类型：每类只提醒一次，不随派发节奏刷屏。
_unregistered_warned: set = set()

#: 执行状态取值：``running`` / ``success`` / ``error`` / ``degraded`` / ``unregistered``。
STATUS_RUNNING = "running"
STATUS_SUCCESS = "success"
STATUS_ERROR = "error"
STATUS_DEGRADED = "degraded"
STATUS_UNREGISTERED = "unregistered"

#: 允许原样落库的执行状态。上层任务会回报 `failed` / `empty` / `partial` /
#: `skipped` / `disabled` / `closed`；只认 error/degraded 会把「没跑成」记成成功。
DISPATCH_STATUSES: Tuple[str, ...] = (
    STATUS_SUCCESS,
    STATUS_ERROR,
    STATUS_DEGRADED,
    "failed",
    "empty",
    "partial",
    "skipped",
    "disabled",
    "closed",
)

#: 上层回报的状态里「不叫这几个名字但语义明确」的取值 → 落库状态。
#:
#: 两张表分工：:data:`DISPATCH_STATUSES` 是「原样落库」的白名单，本表是**改名**用的。
#: 语义等于成功的挂到 :data:`STATUS_SUCCESS` 上，语义不是成功的挂到非成功状态上；
#: 两类都不许再靠白名单外的回落去记 —— 那条回落是隐式的，落成什么是靠猜的。
#:
#: 前两条是 C-22 ③ 补的；C-23 ② 又按实扫结果补了后四条，并把上一版那句「扫过全部 10 个任务体」
#: 改成与实测相符的表述（原句不成立：那一版只补了 ``ok`` / ``demo``）。
#:
#: 十个已登记任务体的**顶层**状态全集（实扫 ``grep -rn '"status":' fusion/ scheduler/ admin/``
#: 后逐个回读返回分支）：``ok`` / ``success`` / ``partial`` / ``degraded`` / ``empty`` /
#: ``failed`` / ``error`` / ``disabled`` / ``closed`` / ``skipped`` / ``demo``。
#: 这一组里只有 ``ok`` / ``demo`` 两个值不在 :data:`DISPATCH_STATUSES` 里（就是下面两条）：
#:
#: - ``ok``：新闻采集 ``fusion/news/collector.py`` 的 ``STATUS_OK`` 与盯盘
#:   ``fusion/monitor/tick.py`` 的默认回执都用它表示「这一轮跑成了」，与 success 同一件事；
#: - ``demo``：``fusion/news/collector.py`` 的 ``STATUS_DEMO``，这一轮取的是样例数据、
#:   一个外部请求都没发。「跑过一轮」不等于「跑成了」，记成 skipped，原始值仍在摘要里。
#:
#: 后四条今天不在顶层回执里（它们出现在任务体回执的**子结果**与别的层），仍显式映射：
#: 每一条都是「没跑成」的取值，而白名单外那条回落会把不认识的状态记成 success —— 正是本轮
#: 要修掉的形态，不许靠回落蒙。原始值一律留在摘要里（``_summary`` 拼 ``status=<原值>``）：
#:
#: - ``unavailable``：``fusion/news/score.py`` / ``fusion/news/sentiment.py`` 在取不到行情、
#:   没有可用快照时的取值（跑完了，但这份数据没有）→ degraded；
#: - ``insufficient``：``fusion/news/sentiment.py`` 的 ``_calculate_arbr`` 样本不足时的取值
#:   （结论出不来）→ degraded；
#: - ``missing``：``fusion/portfolio/job.py`` 的 ``run_job`` 找不到任务行时的取值
#:   （要处理的对象不存在，这一轮没跑成）→ failed；
#: - ``rejected``：``fusion/trading/order.py`` 拒单时的审计状态（被闸门拒掉，没跑成）→ failed。
DISPATCH_STATUS_ALIASES: Dict[str, str] = {
    "ok": STATUS_SUCCESS,
    "demo": "skipped",
    "unavailable": STATUS_DEGRADED,
    "insufficient": STATUS_DEGRADED,
    "missing": "failed",
    "rejected": "failed",
}

#: 摘要里要带上 ``message`` 的状态：说明「为什么这次不是成功」的状态都算。
#: 直接从 :data:`DISPATCH_STATUSES` 派生，两份取值不会各自漂移。
#: 别名表只**改名**、不往这里加值：``ok`` 是成功，成功路径的摘要不拼 message。
_VERBOSE_STATUSES: Tuple[str, ...] = tuple(
    status for status in DISPATCH_STATUSES if status != STATUS_SUCCESS
)

#: id(engine) -> engine：建表只做一次；持有引擎引用，避免 id 被回收后复用。
_schema_ready: Dict[int, Any] = {}
_schema_lock = threading.Lock()


def _engine() -> Any:
    """底座引擎（延迟导入：本模块在导入期不碰数据库）。"""
    from api.database import engine

    return engine


def _ensure_schema(engine: Any) -> None:
    """按需建状态表；同一引擎只执行一次。"""
    key = id(engine)
    with _schema_lock:
        if _schema_ready.get(key) is engine:
            return
        with engine.begin() as conn:
            for statement in DDL:
                conn.execute(text(statement))
        _schema_ready[key] = engine


def _upsert_statement() -> str:
    """拼「重复就覆盖」的状态写入语句。

    底座调度侧不许导入 ``fusion``，所以这里自带一份语句，与 ``fusion/db.py`` 的
    ``upsert_sql`` 同一口径、同一约定：MySQL 走 ``INSERT … ON DUPLICATE KEY UPDATE``，
    只覆盖冲突后的那几列。

    表上有主键 ``task_type``，冲突判定交给库自己，调用方不必先查一遍。列名一律加反引号，
    与 ``fusion/db.py`` 的 ``quote_columns`` 同一约定：这张表今天没有撞保留字的列，
    但统一加引号就不必等撞上了再回头补。
    """
    columns = "`task_type`, `last_run_at`, `last_status`, `last_message`, `updated_at`"
    placeholders = ":task_type, :last_run_at, :last_status, :last_message, :updated_at"
    return (
        f"INSERT INTO {TABLE} ({columns}) VALUES ({placeholders}) "
        "ON DUPLICATE KEY UPDATE `last_run_at` = VALUES(`last_run_at`), "
        "`last_status` = VALUES(`last_status`), `last_message` = VALUES(`last_message`), "
        "`updated_at` = VALUES(`updated_at`)"
    )


def _execute(engine: Any, sql: str, params: Mapping[str, Any]) -> None:
    with engine.begin() as conn:
        conn.execute(text(sql), dict(params))


def task_states(engine: Any = None) -> Dict[str, Dict[str, Any]]:
    """读取全部任务状态；没有记录时返回空字典。"""
    target = engine if engine is not None else _engine()
    _ensure_schema(target)
    with target.begin() as conn:
        rows = conn.execute(
            text(
                f"SELECT task_type, last_run_at, last_status, last_message, updated_at "
                f"FROM {TABLE}"
            )
        ).mappings().all()
    return {str(row["task_type"]): dict(row) for row in rows}


def record_task_state(
    task_type: str,
    now: datetime,
    status: str,
    message: str = "",
    engine: Any = None,
) -> None:
    """按任务类型 upsert 一行状态；重复写入保持幂等。"""
    target = engine if engine is not None else _engine()
    _ensure_schema(target)
    stamp = now.isoformat()
    _execute(
        target,
        _upsert_statement(),
        {
            "task_type": str(task_type),
            "last_run_at": stamp,
            "last_status": str(status),
            "last_message": str(message or "")[:500],
            "updated_at": stamp,
        },
    )


def _minutes(hour: int, minute: int) -> int:
    return int(hour) * 60 + int(minute)


def register_interval_resolver(
    task_type: str, resolver: IntervalResolver
) -> IntervalResolver:
    """登记某任务类型的「派发间隔」取数函数；幂等（模块重载后重新登记不算冲突）。

    只在表里间隔写成 ``None`` 的任务类型上生效；本模块据此在派发前拿到真实间隔，
    因此不需要（也不允许）在 import 期读配置。
    """
    name = str(task_type or "").strip()
    if not name:
        raise ValueError("task_type 不能为空")
    if not callable(resolver):
        raise ValueError("resolver 必须可调用")
    with _interval_lock:
        existing = INTERVAL_RESOLVERS.get(name)
        if existing is not None and not _same_resolver(existing, resolver):
            raise ValueError(f"任务类型 {name} 的间隔取数函数已登记，不可重复登记")
        INTERVAL_RESOLVERS[name] = resolver
    return resolver


def _same_resolver(left: IntervalResolver, right: IntervalResolver) -> bool:
    """两个取数函数是否同源（同一模块同一函数名，含模块重载后的新对象）。"""
    if left is right:
        return True
    signature = (
        getattr(left, "__module__", None),
        getattr(left, "__qualname__", None),
    )
    return signature == (getattr(right, "__module__", None), getattr(right, "__qualname__", None))


def resolve_interval(task_type: str, interval: Optional[int]) -> int:
    """任务的真实派发间隔（秒）：表里给了数值就用表，写 ``None`` 时向业务侧取。"""
    if interval is not None:
        return int(interval)
    resolver = INTERVAL_RESOLVERS.get(task_type)
    if resolver is None:
        return FALLBACK_INTERVAL_SEC
    try:
        value = int(resolver())
    except Exception as exc:  # 取数失败不阻断派发，按兜底间隔继续
        logger.warning(
            "[FusionDispatch] %s 间隔取数失败，按 %s 秒判定：%s",
            task_type,
            FALLBACK_INTERVAL_SEC,
            exc,
        )
        return FALLBACK_INTERVAL_SEC
    return value if value > 0 else FALLBACK_INTERVAL_SEC


def register_window_resolver(
    task_type: str, resolver: WindowResolver
) -> WindowResolver:
    """登记某任务类型的「允许时段」取数函数；幂等（模块重载后重新登记不算冲突）。

    只在表里时段写成占位 ``WINDOW_FROM_CONFIG`` 的任务类型上生效。
    """
    name = str(task_type or "").strip()
    if not name:
        raise ValueError("task_type 不能为空")
    if not callable(resolver):
        raise ValueError("resolver 必须可调用")
    with _window_lock:
        existing = WINDOW_RESOLVERS.get(name)
        if existing is not None and not _same_resolver(existing, resolver):
            raise ValueError(f"任务类型 {name} 的时段取数函数已登记，不可重复登记")
        WINDOW_RESOLVERS[name] = resolver
    return resolver


def resolve_windows(task_type: str, windows: Any) -> Optional[TimeWindows]:
    """任务的真实允许时段：表里写占位时向业务侧取，其余原样返回。

    业务侧还没登记取数函数时按全天放行、不阻断派发：任务体自己会判时段并原样
    返回 ``closed``，代价只是多跑一次空转，比把盯盘整段静默停掉更安全。
    """
    if windows is not WINDOW_FROM_CONFIG:
        return windows
    resolver = WINDOW_RESOLVERS.get(task_type)
    if resolver is None:
        with _window_lock:
            first = task_type not in _unregistered_warned
            _unregistered_warned.add(task_type)
        if first:
            logger.warning(
                "[FusionDispatch] %s 的时段取数函数未登记，本轮按全天放行", task_type
            )
        return None
    try:
        return tuple(resolver())
    except Exception as exc:
        logger.warning(
            "[FusionDispatch] %s 时段取数失败，本轮按全天放行：%s", task_type, exc
        )
        return None


def in_window(now: datetime, windows: Optional[TimeWindows]) -> bool:
    """当前时刻是否落在允许时段内（命中任意一段即可）；``None`` 表示全天放行。"""
    if windows is None:
        return True
    current = _minutes(now.hour, now.minute)
    for (start_h, start_m), (end_h, end_m) in windows:
        start = _minutes(start_h, start_m)
        end = _minutes(end_h, end_m)
        if start <= end:
            if start <= current <= end:
                return True
        elif current >= start or current <= end:
            return True
    return False


def _parse_timestamp(raw: Any, now: datetime) -> Optional[datetime]:
    """把状态表里的 ISO 时间还原成 ``now`` 同一时区的时间；解析失败返回 ``None``。"""
    value = str(raw or "").strip()
    if not value:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if now.tzinfo is None:
        return parsed.replace(tzinfo=None)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=now.tzinfo)
    return parsed


def is_due(task_type: str, now: datetime, state: Optional[Mapping[str, Any]] = None) -> bool:
    """任务是否到期：先过允许时段，再看距上次执行的间隔。

    间隔与时段都在**每次判定时**才解析：表里写 ``None`` / ``WINDOW_FROM_CONFIG``
    的任务类型取业务侧登记的当前配置值，所以配置页改完，下一轮派发就按新值判定。
    """
    raw_interval, raw_windows = DISPATCH_TABLE[task_type]
    if not in_window(now, resolve_windows(task_type, raw_windows)):
        return False
    interval = resolve_interval(task_type, raw_interval)
    last_run = _parse_timestamp((state or {}).get("last_run_at"), now)
    if last_run is None:
        return True
    try:
        elapsed = (now - last_run).total_seconds()
    except TypeError:
        return True
    return elapsed >= interval


def _summary(outcome: Any) -> str:
    """执行结果的单行摘要，只取需要上屏的几个字段。

    ``message`` 只在需要解释「为什么不是成功」时上屏：``error`` 与 ``degraded``
    都拼进摘要，降级原因才看得见；``success`` 不拼，避免成功路径啰嗦。
    """
    if isinstance(outcome, Mapping):
        parts = [
            f"{key}={outcome[key]}"
            for key in ("status", "stored", "count", "fetched", "deleted", "kept")
            if key in outcome
        ]
        if parts:
            summary = ",".join(parts)[:500]
            detail = str(outcome.get("message") or "").strip()
            if detail and str(outcome.get("status")) in _VERBOSE_STATUSES:
                summary = f"{summary} {detail}"[:500]
            return summary
    return type(outcome).__name__


def dispatch_status(reported: Any) -> str:
    """上层回执里的状态 → 这一轮落库的状态。

    三条口径，按顺序判：

    1. 白名单（:data:`DISPATCH_STATUSES`）内的原样落库；
    2. 别名表（:data:`DISPATCH_STATUS_ALIASES`）里的按语义改名，成功仍是成功、失败仍是失败；
    3. 两张表都没有的才回落 :data:`STATUS_SUCCESS`，并留一行 WARNING。

    第 3 条刻意留着：白名单外的取值落成什么是没有事实依据的，随手改成非成功等于把
    「不认识」说成「跑失败了」。但也不许静默 —— 回落本身是隐式的，隐式回落正是
    「没跑成被记成成功」这条缺陷的形态（C-22 ③），所以至少让它在日志里露一次面。
    """
    name = str(reported or "")
    if name in DISPATCH_STATUSES:
        return name
    alias = DISPATCH_STATUS_ALIASES.get(name)
    if alias is not None:
        return alias
    logger.warning(
        "[FusionDispatch] 回执状态 %r 既不在白名单也不在别名表，按成功落库；原始值仍留在摘要里",
        name,
    )
    return STATUS_SUCCESS


def _reported_status(outcome: Any) -> Optional[str]:
    """回执里上报的状态串；回执形状不对或没带状态时返回 ``None``。

    返回 ``None`` 是「这一轮没交出状态」，与「交出了一个不认识的状态串」是两件事：
    后者交给 :func:`dispatch_status` 按别名表判，前者在调用点按降级落库（C-23 ①）。
    C-22 那一版把两种情形都折成空串送进 ``dispatch_status``，正好落进「不认识就记成功」
    那条回落 —— 任务体返回 ``None`` / 列表 / 字符串时，每一轮都会记成 success 并刷一行 WARNING。
    """
    if not isinstance(outcome, Mapping):
        return None
    return str(outcome.get("status") or "").strip() or None


def _default_runner() -> Callable[[str], Any]:
    """底座任务类型分发入口（延迟导入，避免与 :mod:`scheduler.main` 循环依赖）。"""
    from scheduler import run_task

    return run_task


def dispatch_due_tasks(
    now: datetime,
    runner: Optional[Callable[[str], Any]] = None,
    engine: Any = None,
) -> List[Dict[str, Any]]:
    """按派发表挑出到期任务并逐个执行；单个任务异常只记录，不影响其它任务。

    ``runner`` 缺省为 :func:`scheduler.run_task`；``engine`` 缺省为底座引擎。
    返回本轮执行结果列表，供日志与断言使用。
    """
    target = engine if engine is not None else _engine()
    _ensure_schema(target)
    worker = runner if runner is not None else _default_runner()
    states = task_states(target)
    results: List[Dict[str, Any]] = []
    for task_type in DISPATCH_TABLE:
        if not is_due(task_type, now, states.get(task_type)):
            continue
        entry: Dict[str, Any] = {"task_type": task_type, "run_at": now.isoformat()}
        record_task_state(task_type, now, STATUS_RUNNING, "", engine=target)
        try:
            outcome = worker(task_type)
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            logger.warning("[FusionDispatch] %s 执行异常，已跳过：%s", task_type, message)
            entry.update(status=STATUS_ERROR, message=message)
            record_task_state(task_type, now, STATUS_ERROR, message, engine=target)
        else:
            if outcome is None:
                message = "未登记处理函数"
                logger.debug("[FusionDispatch] %s 未登记处理函数，跳过", task_type)
                entry.update(status=STATUS_UNREGISTERED, message=message)
                record_task_state(task_type, now, STATUS_UNREGISTERED, message, engine=target)
            else:
                message = _summary(outcome)
                reported = _reported_status(outcome)
                if reported is None:
                    # 「没交出状态」不是「交出了一个不认识的状态串」，不许汇进 dispatch_status 的回落
                    # （那条回落记 success）。落 degraded 不落 error：任务体没抛异常，说「跑失败」没依据；
                    # degraded 说的是这一轮的结果不可信 —— 回执形状不对或没带状态，本来就不足以说明跑成了。
                    # 原始回执仍留在 result 里，摘要照旧上屏（_summary 给非映射回的是类型名）。
                    reason = (
                        "回执未带状态，按降级落库"
                        if isinstance(outcome, Mapping)
                        else f"回执不是映射（{type(outcome).__name__}），未取到状态，按降级落库"
                    )
                    status = STATUS_DEGRADED
                    # 非映射时 _summary 给的就是类型名，与 reason 重复，直接用 reason。
                    message = (f"{message} {reason}" if isinstance(outcome, Mapping) else reason)[:500]
                    logger.warning(
                        "[FusionDispatch] %s %s；原始回执仍在结果里", task_type, reason
                    )
                else:
                    # 落库列不许把 degraded / failed / empty 说成 success（原因已进 message），
                    # 也不许让成功语义的取值靠「不认识就记成功」这条回落蒙对：映射见 dispatch_status。
                    status = dispatch_status(reported)
                entry.update(status=status, message=message, result=outcome)
                record_task_state(task_type, now, status, message, engine=target)
        results.append(entry)
    return results
