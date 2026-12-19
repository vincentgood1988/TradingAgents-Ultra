"""Standalone scheduler process.

Runs independently of the FastAPI API server. Checks every minute for
scheduled analysis tasks to trigger and executes them with concurrency
control via a simple ``asyncio.Semaphore``.

Start with::

    python -m scheduler.main
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

from dotenv import load_dotenv

load_dotenv()

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="[%(asctime)s] %(levelname)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


def _log(msg: str):
    logger.info(msg)


# ── Concurrency ──────────────────────────────────────────────────────────────
SCHEDULER_CONCURRENCY = int(os.getenv("SCHEDULER_CONCURRENCY", "3"))

_semaphore: Optional[asyncio.Semaphore] = None
_executor: Optional[ThreadPoolExecutor] = None

# Hold references to fire-and-forget tasks so they are not garbage collected
_background_tasks: set = set()


def _create_tracked_task(coro, *, label: str = "Background task") -> asyncio.Task:
    """Create an asyncio task and keep a reference to prevent GC."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)

    def _on_done(t: asyncio.Task):
        _background_tasks.discard(t)
        if not t.cancelled() and t.exception():
            logger.error("%s failed: %s", label, t.exception())

    task.add_done_callback(_on_done)
    return task


# ── Imports from api & tradingagents ─────────────────────────────────────────
from api.database import (
    ScheduledAnalysisDB,
    ReportDB,
    UserDB,
    init_db,
    get_db_ctx,
)
from api.job_store import get_job_store as _new_job_store
from api.services import (
    auth_service,
    report_service,
    scheduled_service,
)

# Thin wrappers & job runner from the API module
from api.main import (
    _resolve_scheduled_trade_date,
    _run_job,
    _set_job,
    _get_job,
    _emit_job_event,
    build_scheduled_request,
    get_job_store,
    require_configured_model_names,
)

from api.fusion import operator_alerts

from tradingagents.dataflows.providers.cn_akshare_provider import set_scheduled_task_context


# ── Semaphore-based concurrency slot ─────────────────────────────────────────

@asynccontextmanager
async def _concurrency_slot(job_id: str, symbol: str):
    """Acquire/release a concurrency slot for a scheduled job."""
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(SCHEDULER_CONCURRENCY)

    if SCHEDULER_CONCURRENCY <= 0:
        # 0 = unlimited concurrency
        yield
        return

    _log(
        f"[Scheduler] Waiting for slot job={job_id} symbol={symbol}"
    )
    await _semaphore.acquire()
    try:
        _log(
            f"[Scheduler] Acquired slot job={job_id} symbol={symbol}"
        )
        yield
    finally:
        _semaphore.release()
        _log(
            f"[Scheduler] Released slot job={job_id} symbol={symbol}"
        )


# ── Notification ─────────────────────────────────────────────────────────────

async def _send_scheduled_report_notifications(
    user_id: str, report_id: str, symbol: str
) -> None:
    """定时分析报告：统一走用户级通知路由（``api.fusion.notifications.send_user_message``）。

    邮件仍用原来的报告模板（把 ``ReportDB`` 交给统一入口，正文与标题与改造前一致）；
    企业微信与其它通道走同一份 ``prefs.notify_targets`` 判定，不再各写一套地址判据。

    行上的旧布尔 ``email_report_enabled`` / ``wecom_report_enabled`` 只作为「附加关闭」：
    用户历史上关过的通道本轮不推；发不发、发哪些，以新通道开关为准。
    """
    try:
        from api.fusion.notifications import send_user_message
        from api.services.wecom_notification_service import build_report_message

        def _load_report_and_legacy_switches():
            with get_db_ctx() as db:
                user = db.query(UserDB).filter(UserDB.id == user_id).first()
                report = db.query(ReportDB).filter(ReportDB.id == report_id).first()
                if report:
                    db.expunge(report)
                email_on = bool(getattr(user, "email_report_enabled", True)) if user else True
                wecom_on = bool(getattr(user, "wecom_report_enabled", True)) if user else True
            return report, email_on, wecom_on

        report, email_on, wecom_on = await asyncio.to_thread(
            _load_report_and_legacy_switches
        )
        if report is None:
            logger.warning(f"[Scheduler] Report {report_id} not found for {symbol}")
            return
        # 企业微信正文沿用 ``build_report_message``：首行当标题，其余当正文，拼起来与
        # 改造前 ``send_report_message_with_retry`` 发出的那条完全一致。
        message = build_report_message(report)
        title, _, body = message.partition("\n")
        blocked = {
            name
            for name, enabled in (("email", email_on), ("wecom", wecom_on))
            if not enabled
        }
        _log(
            f"[Scheduler] Routing report notification for {symbol} "
            f"(legacy blocked={sorted(blocked)})"
        )
        _create_tracked_task(
            send_user_message(
                str(user_id),
                title,
                body,
                "scheduled_report",
                email_report=report,
                blocked_channels=blocked,
            ),
            label=f"Scheduled report notification ({symbol})",
        )
    except Exception as e:
        logger.warning(f"[Scheduler] Notification send failed for {symbol}: {e}")


# ── Single scheduled analysis execution ──────────────────────────────────────

async def _run_scheduled_analysis_once(
    task: dict,
    requested_trade_date: str,
    job_id: str,
    *,
    mark_schedule_run: bool,
) -> None:
    """Execute one scheduled analysis, optionally recording it as the daily run."""
    task_id = task["id"]
    user_id = task["user_id"]
    symbol = task["symbol"]
    horizon = task.get("horizon") or "short"

    actual_trade_date = _resolve_scheduled_trade_date(requested_trade_date)
    _log(f"[Scheduler] {symbol} trade_date={actual_trade_date} (requested={requested_trade_date})")

    set_scheduled_task_context(True)

    def _build_request_sync():
        with get_db_ctx() as db:
            req = build_scheduled_request(
                db,
                task=task,
                user_id=user_id,
                symbol=symbol,
                horizon=horizon,
                trade_date=actual_trade_date,
            )
            # 定时派发的发起处：模型名空着这一轮直接记失败，不建作业、不进图
            require_configured_model_names(user_id=user_id, db=db)
            return req

    def _record_success_sync():
        with get_db_ctx() as db:
            if mark_schedule_run:
                scheduled_service.mark_run_success(db, task_id, requested_trade_date, job_id)
                scheduled_service.finish_due_run(
                    db,
                    user_id=user_id,
                    symbol=symbol,
                    claim_date=actual_trade_date,
                    status="success",
                    job_id=job_id,
                )
            else:
                scheduled_service.record_manual_test_result(db, task_id, "success", report_id=job_id)

    def _record_failure_sync():
        with get_db_ctx() as db:
            if mark_schedule_run:
                scheduled_service.mark_run_failed(db, task_id, requested_trade_date)
                scheduled_service.finish_due_run(
                    db,
                    user_id=user_id,
                    symbol=symbol,
                    claim_date=actual_trade_date,
                    status="failed",
                    job_id=job_id,
                )
            else:
                scheduled_service.record_manual_test_result(db, task_id, "failed")

    try:
        async with _concurrency_slot(job_id, symbol):
            req = await asyncio.to_thread(_build_request_sync)

            await _run_job(
                job_id,
                req,
                False,
                True,
                user_id,
                "scheduled" if mark_schedule_run else "scheduled_manual",
            )
        job_state = _get_job(job_id)
        if job_state.get("status") == "failed":
            raise RuntimeError(job_state.get("error") or f"scheduled analysis job {job_id} failed")
        await asyncio.to_thread(_record_success_sync)
        _log(f"[Scheduler] Completed {symbol}")

        await _send_scheduled_report_notifications(user_id, job_id, symbol)
    except Exception as e:
        logger.error(f"[Scheduler] Failed {symbol}: {e}\n{traceback.format_exc()}")
        try:
            await asyncio.to_thread(_record_failure_sync)
        except Exception as db_exc:
            logger.error(f"[Scheduler] Could not record failure: {db_exc}")


async def _run_scheduled_job(task: dict, trade_date: str):
    """Execute a single scheduled analysis job.

    Args:
        task: dict with keys id, user_id, symbol, horizon (plain values,
              not an ORM instance, to avoid DetachedInstanceError).
        trade_date: YYYY-MM-DD string.
    """
    user_id = task["user_id"]
    symbol = task["symbol"]

    _log(f"[Scheduler] Running {symbol} for user={user_id}")
    job_id = uuid4().hex
    try:
        await _run_scheduled_analysis_once(
            task,
            trade_date,
            job_id,
            mark_schedule_run=True,
        )
    finally:
        get_job_store().delete_job(job_id)


# ── Operator alerts ─────────────────────────────────────────────────────────

async def _run_operator_alert_checks() -> None:
    """每轮一次：四类运营告警的判定与发送。

    判定要读库，三档投递还可能走网络，都是阻塞调用，统一丢到线程里跑，不占事件循环。
    单轮失败只记日志：告警是旁路，不许打断调度主循环。
    """
    try:
        await asyncio.to_thread(operator_alerts.run_checks)
    except Exception as e:
        logger.error(f"[Scheduler] Operator alert checks error: {e}")


# ── Subscription expiry notices ──────────────────────────────────────────────

#: 到期前提醒天数（V5 条9：到期前 3 天一条 + 到期当天一条）。
EXPIRY_REMINDER_DAYS = 3

_expiry_lock = threading.Lock()
_expiry_sent: set = set()
_expiry_day: Optional[str] = None
_expiry_checked_day: Optional[str] = None
#: 今日检查是否正在进行：锁内占位，避免同一进程里两个协程同时读库/排发送任务。
_expiry_checking = False


def reset_expiry_notice_state() -> None:
    """清空当天已发记录与「今天已检查」标记；供测试在用例之间复位。"""
    global _expiry_day, _expiry_checked_day, _expiry_checking
    with _expiry_lock:
        _expiry_sent.clear()
        _expiry_day = None
        _expiry_checked_day = None
        _expiry_checking = False


def _parse_expiry(value: Any) -> Optional[datetime]:
    """订阅的到期时间：ISO 串按 UTC 理解（与 ``admin.subscription_store.parse_stamp`` 同口径）。"""
    text_value = str(value or "").strip()
    if not text_value:
        return None
    try:
        parsed = datetime.fromisoformat(text_value.replace("Z", "+00:00"))
    except (ValueError, TypeError, OverflowError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _local_day(moment: datetime) -> Any:
    """自然日按 Asia/Shanghai 算：通知文案里的「今天」要与用户看到的日期一致。"""
    from zoneinfo import ZoneInfo

    return moment.astimezone(ZoneInfo("Asia/Shanghai")).date()


def _tier_for_days(days: int) -> Optional[str]:
    """距今天数 → 档位：当天、1..3 天、其余不发。"""
    if days == 0:
        return "expiry_today"
    if 1 <= days <= EXPIRY_REMINDER_DAYS:
        return "expiry_3d"
    return None


def _tier_for_deadline(deadline: datetime, *, now: Optional[datetime] = None) -> Optional[str]:
    """已解析的到期时间 → 档位；检查循环与公开判据共用这一份天数规则。"""
    return _tier_for_days((_local_day(deadline) - _local_day(now or datetime.now(timezone.utc))).days)


def subscription_expiry_tier(expires_at: Any, *, now: Optional[datetime] = None) -> Optional[str]:
    """到期档位：``expiry_today``（到期当天）/ ``expiry_3d``（到期前 3 天内）/ ``None``。

    两个边界都按自然日比：到期当天 00:00 与 23:59 都算当天；距今天第 3 天（含）仍发，
    第 4 天起不发；更早自然日已过期的也不发。
    """
    deadline = _parse_expiry(expires_at)
    if deadline is None:
        return None
    return _tier_for_deadline(deadline, now=now)


def _claim_expiry_notice(subscription_id: str, tier: str, day: str) -> bool:
    """同一订阅同一档位当天只返回一次 True；换自然日自动清空。"""
    global _expiry_day
    key = f"{subscription_id}:{tier}"
    with _expiry_lock:
        if _expiry_day != day:
            _expiry_sent.clear()
            _expiry_day = day
        if key in _expiry_sent:
            return False
        _expiry_sent.add(key)
        return True


def _due_subscriptions(now: Optional[datetime] = None, engine: Any = None) -> List[Dict[str, Any]]:
    """``status='active'`` 且到期日落在「今天 ~ 今天+3 天」的订阅；已过期当天也算今天。

    到期时间在 Python 里按自然日比较，不拿 ISO 串做字典序比较：库里时间串的时区后缀
    与微秒写法不参与判定。查询只按 status 过滤，走 ``idx_sub_status`` 的前缀。
    """
    from admin import billing_store

    moment = now or datetime.now(timezone.utc)
    today = _local_day(moment)
    # 只取 status='active'：自然到期不会把行改成 expired，行会一直是 active；
    # 被 _activate 置为 expired 的是「用户已续费 / 换套餐」的旧行，不需要再提醒。
    # 「到期当天」包含当天已过期时段，是条9 Q1=A 的明确口径，不是漏发「到期前」。
    rows = billing_store.fetch_all(
        f"SELECT id, user_id, expires_at FROM {billing_store.TABLE_SUBSCRIPTIONS} "
        "WHERE status = 'active' ORDER BY expires_at, id",
        {},
        engine=engine,
    )
    due: List[Dict[str, Any]] = []
    for row in rows:
        deadline = _parse_expiry(row.get("expires_at"))
        if deadline is None:
            continue
        days = (_local_day(deadline) - today).days
        if 0 <= days <= EXPIRY_REMINDER_DAYS:
            due.append(row)
    return due


async def _run_subscription_expiry_checks(
    now: Optional[datetime] = None, engine: Any = None
) -> None:
    """套餐到期提醒：到期前 3 天内一条、到期当天一条；同一订阅同一档位当天只发一次。

    读库丢线程；发完通知的任务用 ``_create_tracked_task`` 丢到后台逐条发，
    不把一轮 SMTP/机器人投递压在调度主循环上。检查本身是每日一次：
    当天已经查过就直接返回，不每分钟重复读库。
    """
    global _expiry_checked_day, _expiry_checking
    from api.fusion.notifications import send_user_message

    moment = now or datetime.now(timezone.utc)
    today = _local_day(moment)
    day = today.isoformat()
    with _expiry_lock:
        if _expiry_checked_day == day or _expiry_checking:
            return
        _expiry_checking = True
    try:
        rows = await asyncio.to_thread(_due_subscriptions, moment, engine)
    except Exception as e:
        with _expiry_lock:
            _expiry_checking = False
        logger.error(f"[Scheduler] Subscription expiry query error: {e}")
        return
    notices = []
    for row in rows:
        try:
            deadline = _parse_expiry(row.get("expires_at"))
            if deadline is None:
                continue
            due_day = _local_day(deadline)
            remaining = (due_day - today).days
            tier = _tier_for_days(remaining)
            subscription_id = str(row.get("id") or "")
            user_id = str(row.get("user_id") or "")
            if tier is None or not subscription_id or not user_id:
                continue
            if tier == "expiry_today":
                title = "套餐今天到期"
                body = f"你的套餐今天（{due_day.isoformat()}）到期，到期后融合功能将停用，请及时续费。"
                kind = "subscription_expiry_today"
            else:
                title = "套餐即将到期"
                body = f"你的套餐将于 {due_day.isoformat()} 到期（还有 {remaining} 天），请提前续费。"
                kind = "subscription_expiry_3d"
            notices.append((subscription_id, user_id, tier, title, body, kind))
        except Exception as e:  # noqa: BLE001 - 单行坏数据不拖停整轮到期提醒
            logger.warning(f"[Scheduler] Subscription expiry row skipped: {e}")
            continue
    if not notices:
        with _expiry_lock:
            _expiry_checking = False
            _expiry_checked_day = day
        return

    async def _send_all() -> None:
        global _expiry_checking, _expiry_checked_day
        try:
            for subscription_id, user_id, tier, title, body, kind in notices:
                # 占位与发送在同一个任务里：任务没跑起来就不会留下「今日已发」，
                # 任务跑起来后逐条先占位再发，重复检查同一档位不会发第二条。
                if not _claim_expiry_notice(subscription_id, tier, day):
                    continue
                try:
                    await send_user_message(user_id, title, body, kind)
                except Exception as e:  # noqa: BLE001 - 单条通知失败不拖停其它订阅
                    logger.warning(f"[Scheduler] Subscription expiry notice failed user={user_id}: {e}")
        finally:
            with _expiry_lock:
                _expiry_checking = False
                _expiry_checked_day = day

    try:
        _create_tracked_task(_send_all(), label="Subscription expiry notices")
    except Exception as e:  # noqa: BLE001 - 任务排不上就释放占位，下一分钟重试
        # 正常运行时 create_task 只会成功；这里兜的是「没有运行中的事件循环」。
        with _expiry_lock:
            _expiry_checking = False
        logger.error(f"[Scheduler] Subscription expiry send task not scheduled: {e}")


# ── Pending order expiry ────────────────────────────────────────────────────

async def _run_order_expiry_close() -> None:
    """把 ``expires_at`` 已过的待支付订单置为过期：每轮一次，不通知用户。

    关单本身是条件更新（见 ``order_store.close_expired``）：扫描后用户刚好支付成功
    的那一条 ``rowcount = 0``，按「已被支付走掉」跳过，不打断本轮其余订单。
    失败只记日志：关单是旁路，不许打断调度主循环。
    """
    from admin import order_store

    try:
        result = await asyncio.to_thread(order_store.close_expired)
    except Exception as e:
        logger.error(f"[Scheduler] Pending order expiry close error: {e}")
        return
    if result["closed"]:
        _log(
            f"[Scheduler] Closed {result['closed']} expired pending orders "
            f"(scanned={result['scanned']}, skipped={result['skipped']})"
        )


# ── Commission accrual & settlement ─────────────────────────────────────────

_commission_accrued_day: Optional[str] = None
_commission_settled_day: Optional[str] = None


def reset_commission_settlement_state() -> None:
    """清掉「今天已补记 / 已结算」两个标记；供测试在用例之间复位。"""
    global _commission_accrued_day, _commission_settled_day
    _commission_accrued_day = None
    _commission_settled_day = None


async def _run_commission_settlement(now: Optional[datetime] = None) -> None:
    """每天各一次：补齐漏记的佣金，结算到期佣金；成功的那一半当天不再重跑。

    直接复用 ``settle_due``：结算与既有「佣金已解冻入账」用户通知都走它，本卡不新增
    通知逻辑；只把触发从运营端点提前到调度。放在交易日与交易时段闸门之前：佣金到期
    与开不开市无关，周末到期也要结。两步各用自己的当天标记：补记失败只重试补记，
    结算失败只重试结算，不会每分钟把已经成功的那一半再扫一遍。
    幂等由两处兜住 —— 记入靠 ``uk_comm_order`` 唯一约束，结算靠 ``_settle_one`` 的
    条件更新（``rowcount`` 不为 1 视为已被结算过）。
    """
    global _commission_accrued_day, _commission_settled_day
    from admin import commission_store

    moment = now or datetime.now(timezone.utc)
    day = _local_day(moment).isoformat()
    accrued: List[Dict[str, Any]] = []
    if _commission_accrued_day != day:
        try:
            accrued = await asyncio.to_thread(commission_store.accrue_pending)
            _commission_accrued_day = day
        except Exception as e:  # noqa: BLE001 - 补记失败不该挡住同一轮的到期结算
            logger.error(f"[Scheduler] Commission accrual error: {e}")
    settled_count = 0
    settled_cents = 0
    if _commission_settled_day != day:
        try:
            outcome = await asyncio.to_thread(commission_store.settle_due)
            settled_count = int(outcome["count"])
            settled_cents = int(outcome["total_cents"])
            _commission_settled_day = day
        except Exception as e:  # noqa: BLE001 - 佣金结算是旁路，不许打断调度主循环
            logger.error(f"[Scheduler] Commission settlement error: {e}")
    if accrued or settled_count:
        _log(
            f"[Scheduler] Commission: accrued {len(accrued)} record(s), "
            f"settled {settled_count} record(s) ({settled_cents} cents)"
        )


# ── Scheduler loop ───────────────────────────────────────────────────────────

#: 底座定时分析的交易时段闸门（含两端）：09:15–15:00 不发新任务，其余时刻放行。
#: 边界写死成常量、不做配置项 —— 改它等于改调度语义，应该走代码评审。
TRADING_GATE_START_HHMM = (9, 15)
TRADING_GATE_END_HHMM = (15, 0)


def in_trading_gate(moment: datetime) -> bool:
    """``moment`` 是否落在 09:15–15:00（含两端）这段「不发底座定时任务」的窗口内。"""
    current = moment.hour * 60 + moment.minute
    start = TRADING_GATE_START_HHMM[0] * 60 + TRADING_GATE_START_HHMM[1]
    end = TRADING_GATE_END_HHMM[0] * 60 + TRADING_GATE_END_HHMM[1]
    return start <= current <= end


async def _scheduler_loop():
    """Background loop: check every minute for scheduled tasks to trigger.

    Each task has its own trigger_time (HH:MM). The scheduler runs on trading
    days only, outside of the intraday window 09:15–15:00 (both ends included).
    Tasks are triggered when current time >= task.trigger_time and the task
    hasn't run today yet.
    """
    from tradingagents.dataflows.trade_calendar import is_cn_trading_day
    from zoneinfo import ZoneInfo

    _log("[Scheduler] Loop started.")
    while True:
        await asyncio.sleep(60)
        try:
            await _run_operator_alert_checks()
            await _run_order_expiry_close()
            await _run_commission_settlement()
            await _run_subscription_expiry_checks()
            # 心跳记在检查之后、本轮业务之前：下一轮开头读到的就是「上一轮开始工作」的时间，
            # 单轮业务卡住越久，下一轮读到的年龄越大。记在 finally 里会把卡住后的收尾时间
            # 当成新心跳，长轮次反而永远检测不到。
            operator_alerts.record_heartbeat()
            now = datetime.now(tz=ZoneInfo("Asia/Shanghai"))
            today = now.strftime("%Y-%m-%d")
            current_hhmm = now.strftime("%H:%M")

            # ── 融合层任务派发（独立于交易日/交易时段闸门）──
            try:
                from scheduler.fusion_dispatch import dispatch_due_tasks

                await asyncio.to_thread(dispatch_due_tasks, now)
            except Exception as e:
                logger.error(f"[Scheduler] Fusion dispatch error: {e}")

            if not is_cn_trading_day(today):
                continue
            if in_trading_gate(now):
                continue

            def _claim_pending_tasks():
                with get_db_ctx() as db:
                    tasks = scheduled_service.get_pending_tasks(db, today, current_hhmm)
                    if not tasks:
                        return []
                    # 去重键用「真正分析的交易日」而不是列表展示用的今天：非交易日 fusion
                    # 路径会回退到上一个交易日，两边必须落到同一格才认得出是同一份分析。
                    claim_date = _resolve_scheduled_trade_date(today)
                    claimed = []
                    for task in tasks:
                        result = scheduled_service.claim_due_run(
                            db, task, run_date=today, claim_date=claim_date
                        )
                        if not result["claimed"]:
                            _log(
                                f"[Scheduler] {task.symbol} 今天已由 "
                                f"{result['source']} 覆盖，跳过（报告 {result.get('job_id') or '—'}）"
                            )
                            continue
                        claimed.append(
                            {
                                "id": task.id,
                                "user_id": task.user_id,
                                "symbol": task.symbol,
                                "horizon": task.horizon,
                            }
                        )
                    db.commit()
                    return claimed

            task_snapshots = await asyncio.to_thread(_claim_pending_tasks)
            if not task_snapshots:
                continue

            _log(f"[Scheduler] Launching {len(task_snapshots)} tasks (staggered)")
            for i, snap in enumerate(task_snapshots):
                if i > 0:
                    await asyncio.sleep(1)
                _create_tracked_task(_run_scheduled_job(snap, today))

        except Exception as e:
            logger.error(f"[Scheduler] Error: {e}")


# ── Stale task recovery ──────────────────────────────────────────────────────

def _recover_stale_tasks():
    """Reset tasks stuck in 'running' state (from previous crash/restart)."""
    with get_db_ctx() as db:
        stale = (
            db.query(ScheduledAnalysisDB)
            .filter(ScheduledAnalysisDB.last_run_status == "running")
            .all()
        )
        if stale:
            recovered_count = 0
            reset_count = 0
            for item in stale:
                has_report = (
                    item.last_report_id
                    and item.last_run_date
                    and db.query(ReportDB)
                    .filter(
                        ReportDB.id == item.last_report_id,
                        ReportDB.status == "completed",
                        ReportDB.created_at >= item.last_run_date,
                    )
                    .first()
                )
                claim_date = (
                    _resolve_scheduled_trade_date(item.last_run_date) if item.last_run_date else ""
                )
                if has_report:
                    item.last_run_status = "success"
                    if claim_date:
                        scheduled_service.finish_due_run(
                            db,
                            user_id=str(item.user_id),
                            symbol=str(item.symbol),
                            claim_date=claim_date,
                            status="success",
                            job_id=str(item.last_report_id),
                        )
                    recovered_count += 1
                else:
                    item.last_run_status = "stale"
                    if claim_date:
                        scheduled_service.finish_due_run(
                            db,
                            user_id=str(item.user_id),
                            symbol=str(item.symbol),
                            claim_date=claim_date,
                            status="failed",
                        )
                    item.last_run_date = None
                    reset_count += 1
            db.commit()
            _log(
                f"[Scheduler] Reset {len(stale)} stale 'running' tasks on startup "
                f"(recovered={recovered_count}, reset_to_stale={reset_count})."
            )
        report_reset = report_service.recover_stale_active_reports(db)
        if report_reset["total"]:
            _log(
                "[Reports] Recovered %s stale active reports on startup (marked failed)."
                % report_reset["total"]
            )


# ── Startup / main ───────────────────────────────────────────────────────────

async def _startup():
    """Initialize DB, pre-load caches, recover stale tasks, then run the loop."""
    global _semaphore, _executor

    # Each scheduled `_run_job` fans out many `asyncio.to_thread` calls (DB
    # writes, akshare data collection, LLM extraction). The CPython default
    # of `min(32, cpu_count + 4)` is too small to absorb concurrent jobs +
    # the per-tick DB transaction the scheduler loop now runs in to_thread.
    try:
        loop = asyncio.get_running_loop()
        executor_workers = int(
            os.getenv("ASYNCIO_DEFAULT_EXECUTOR_WORKERS", str(max(64, SCHEDULER_CONCURRENCY * 16)))
        )
        loop.set_default_executor(
            ThreadPoolExecutor(
                max_workers=executor_workers,
                thread_name_prefix="ta-sched-asyncio",
            )
        )
        _log(f"[Scheduler] Default asyncio executor set to {executor_workers} workers.")
    except Exception as exc:
        _log(f"[Scheduler] Could not configure default asyncio executor: {exc}")

    init_db()
    _log("Database initialized.")

    _semaphore = asyncio.Semaphore(SCHEDULER_CONCURRENCY)
    _log(f"[Scheduler] Concurrency limit set to {SCHEDULER_CONCURRENCY}")

    _executor = ThreadPoolExecutor(max_workers=SCHEDULER_CONCURRENCY + 2)

    # Recover stale tasks from previous run
    _recover_stale_tasks()

    # Pre-load trade calendar (uses mini_racer/V8 which is not thread-safe)
    from tradingagents.dataflows.trade_calendar import _load_cn_trade_dates

    _load_cn_trade_dates()
    _log("Trade calendar pre-loaded.")

    # Pre-load stock + ETF name map
    from api.main import _load_cn_stock_map

    await asyncio.to_thread(_load_cn_stock_map)
    _log("Stock map pre-loaded on startup.")

    # Run the scheduler loop (blocks until cancelled)
    await _scheduler_loop()


def _require_production_secret() -> None:
    """生产语义下主密钥缺失或仍是默认值：调度器与 API 走同一道门，拒绝启动。

    调度器也要解密用户凭据、验签，用默认密钥启动会与 API 密钥不一致；这道检查放在
    ``init_db`` 之前，坏配置在连库之前就退出。
    """
    problem = auth_service.production_secret_key_problem()
    if problem:
        raise RuntimeError(problem)
    if auth_service.secret_key_is_default():
        _log(
            "WARNING: TA_APP_SECRET_KEY is not set or still the built-in default; "
            "all encryption and JWT signing is insecure."
        )


def main():
    """Entry point for ``python -m scheduler.main``."""
    _log("[Scheduler] Starting standalone scheduler process ...")
    _require_production_secret()
    try:
        asyncio.run(_startup())
    except KeyboardInterrupt:
        _log("[Scheduler] Stopped by user.")


# Alias for pyproject.toml script entry (must be sync)
sync_main = main


if __name__ == "__main__":
    main()
