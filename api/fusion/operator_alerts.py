"""运营告警的判定与发送（V5 条12）。

只做三件事：读当前读数、判断是否越线、越线才调用卡12 定稿的运营告警入口。
投递能力仍在 ``fusion/adapters/notify_router.py``，本模块只调用
``NotificationRouter.send_operator_alert()``，不改它的任何口径。

四类运维告警由调度每轮判定一次；三类业务告警挂业务动作即时触发：

- 实名审核：申请提交或驳回后重交，进入「待审核」时调一次；读数取当前待审核
  总数与最早申请时间（一次提交一条，不在审核状态刷新时重复调）；
- 提现审批：提现单落库后调一次；读数带本次单号、金额与申请人。去重键带单号，
  同一张单只报一次，不同单不互相压制；
- 大模型 token 失效：用户自配 LLM Key 校验失败（401/402）时调一次；去重键是
  「用户 + Key 指纹」，24 小时内只告警一次。指纹是不可逆 HMAC，明文不落库、
  不进日志。去重窗口与其它告警一样只放进程内存，进程重启即清零。

默认阈值（应答 Q2=A，先写死、集中在下面四个常量里，后续再做可配）：

- 资源紧张：内存使用率 > 85%；
- 连接池暴满：``pool.checked_out >= pool.size``（size 为空或 <= 0 时按无法判定处理，不触发）；
- 攻击告警：24 小时内 ``admin_login_log`` 失败数 > 20（24 小时窗口复用
  ``admin.ops_store.STATUS_WINDOW_HOURS``，不在本模块再写一份）；
- 系统告警：调度主循环最近一次心跳距今超过 10 分钟。心跳由调度循环在每轮检查后、
  开始本轮业务前写入；60 秒的轮询间隔也计入心跳年龄，所以单轮业务工作超过约
  9 分钟（600 - 60）就会触发。

去重：同一类告警在 30 分钟冷却窗口内不重复发送；冷却状态只放进程内存，不新建表。
冷却按「尝试」计：每次尝试（无论送达与否）只往 ``system_log`` 追加一行 WARNING，
detail 里的 ``delivered`` 说明是否送达。失败不单独重试，避免通道全挂时每 60 秒重打
一次三档网络；失败同时会由通知路由自己的 warning 记录。

心跳的边界要说在前面：心跳是进程内状态，由调度循环在每轮检查后、开始本轮业务前写入。
整个调度进程死掉时没有代码会再调用本模块，``run_checks`` 也就不会跑——那一层要靠
进程外的存活探测。本模块能发现的是「循环还在，但某一轮业务卡住超过超时」，
下一轮开头会读到旧心跳。
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional

from admin import ops_store

logger = logging.getLogger(__name__)

#: 告警的稳定类型名：去重键与 ``system_log.source`` 后缀共用这一份取值。
KIND_RESOURCE = "resource_pressure"
KIND_POOL = "pool_exhausted"
KIND_ATTACK = "attack"
KIND_SYSTEM = "system"
KIND_REALNAME = "realname_pending"
KIND_WITHDRAW = "withdraw_pending"
KIND_LLM_KEY = "llm_key_invalid"

LABELS: Dict[str, str] = {
    KIND_RESOURCE: "资源紧张",
    KIND_POOL: "连接池暴满",
    KIND_ATTACK: "攻击告警",
    KIND_SYSTEM: "系统告警",
    KIND_REALNAME: "实名审核",
    KIND_WITHDRAW: "提现审批",
    KIND_LLM_KEY: "大模型 token 失效",
}

#: 写死的默认值（V5 条12 应答 Q2=A）。
#: 文档未给系统告警的数值：主循环 60 秒一轮，这里取 10 分钟，容忍连续 10 轮不心跳。
DEFAULT_MEMORY_USAGE_PERCENT = 85.0
DEFAULT_LOGIN_FAILURE_LIMIT = 20
DEFAULT_HEARTBEAT_TIMEOUT_SEC = 600.0
DEFAULT_ALERT_COOLDOWN_SEC = 1800.0
#: 同一用户同一 Key 的失效告警窗口（条12 修复方案第 5 条：24 小时内只告警一次）。
DEFAULT_LLM_KEY_DEDUPE_SEC = 86400.0

#: 内存读数来源：Linux 的 ``/proc/meminfo``，不引入 psutil 之类的依赖。
MEMINFO_PATH = "/proc/meminfo"

#: 心跳与冷却时间都只存进程内存；调度器是单进程，一把锁足够。
_state_lock = threading.Lock()
_last_sent: Dict[str, datetime] = {}
_heartbeat_at: Optional[datetime] = None


def _result(kind: str, *, triggered: bool, reason: str, reading: Any) -> Dict[str, Any]:
    """一条判定结果的统一形状：是否触发、为什么、当前读数。"""
    return {
        "kind": kind,
        "label": LABELS[kind],
        "triggered": bool(triggered),
        "reason": reason,
        "reading": reading,
    }


def read_memory_usage_percent(path: str = MEMINFO_PATH) -> Optional[float]:
    """从 ``/proc/meminfo`` 读内存使用率；读不到返回 ``None``（按无法判定处理）。

    使用率 = ``(MemTotal - MemAvailable) / MemTotal``。``MemAvailable`` 是内核给出的
    「还能给新进程用多少」估值，比 ``MemFree`` 更贴近真实压力；缺任一项就是读不到。
    """
    values: Dict[str, int] = {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                parts = rest.split()
                if parts:
                    values[key.strip()] = int(parts[0])
    except (OSError, ValueError):
        return None
    total = values.get("MemTotal")
    available = values.get("MemAvailable")
    if not total or available is None:
        return None
    used = max(0, total - available)
    return round(used * 100.0 / total, 2)


def check_resource_pressure(usage_percent: Optional[float] = None) -> Dict[str, Any]:
    """资源紧张：内存使用率严格大于 85% 才触发（85% 本身不触发）。"""
    value = read_memory_usage_percent() if usage_percent is None else float(usage_percent)
    if value is None:
        return _result(KIND_RESOURCE, triggered=False, reason="读不到内存读数，无法判定", reading=None)
    triggered = value > DEFAULT_MEMORY_USAGE_PERCENT
    return _result(
        KIND_RESOURCE,
        triggered=triggered,
        reason=(
            f"内存使用率 {value:.2f}% 超过 {DEFAULT_MEMORY_USAGE_PERCENT:.0f}%"
            if triggered
            else f"内存使用率 {value:.2f}% 未超过 {DEFAULT_MEMORY_USAGE_PERCENT:.0f}%"
        ),
        reading={"usage_percent": value, "threshold_percent": DEFAULT_MEMORY_USAGE_PERCENT},
    )


def check_pool_exhausted(
    pool: Optional[Mapping[str, Any]] = None, *, engine: Any = None
) -> Dict[str, Any]:
    """连接池暴满：``checked_out >= size`` 触发；size 为空或 <= 0 时按无法判定处理。

    ``pool`` 缺省时复用 ``admin.ops_store._database_block`` 的既有读数（卡片要求只读它，
    不改口径）。该函数是运维模块内部的读数实现，本模块不复制 SQL/SQLAlchemy 反射逻辑。
    """
    reading = (
        dict(pool)
        if pool is not None
        else dict(ops_store._database_block(engine=engine).get("pool") or {})
    )
    size = reading.get("size")
    checked_out = reading.get("checked_out")
    # size == 0 与 ops_store._database_block 自己的判定保持一致：falsy size 表示读数不可用，
    # 不能当成「上限为 0、占用 0 也算暴满」，否则退化读数会凭空触发告警。
    if size is None or checked_out is None or size <= 0:
        return _result(
            KIND_POOL,
            triggered=False,
            reason="连接池读数不可用（size / checked_out 为空或 size <= 0），无法判定",
            reading=reading,
        )
    triggered = checked_out >= size
    return _result(
        KIND_POOL,
        triggered=triggered,
        reason=(
            f"连接池已占用 {checked_out} 个，达到上限 {size} 个"
            if triggered
            else f"连接池已占用 {checked_out} 个，未达到上限 {size} 个"
        ),
        reading=reading,
    )


def check_login_attack(failures: Optional[int] = None, *, engine: Any = None) -> Dict[str, Any]:
    """攻击告警：24 小时内登录失败数严格大于 20 才触发（20 次不触发）。

    ``failures`` 缺省时复用 ``admin.ops_store._security_block`` 的既有统计口径；窗口
    24 小时同样取 ``ops_store.STATUS_WINDOW_HOURS``，不在本模块另写一个数。
    """
    count = (
        int(ops_store._security_block(engine=engine)["login_failures"])
        if failures is None
        else int(failures)
    )
    triggered = count > DEFAULT_LOGIN_FAILURE_LIMIT
    return _result(
        KIND_ATTACK,
        triggered=triggered,
        reason=(
            f"24 小时内登录失败 {count} 次，超过 {DEFAULT_LOGIN_FAILURE_LIMIT} 次"
            if triggered
            else f"24 小时内登录失败 {count} 次，未超过 {DEFAULT_LOGIN_FAILURE_LIMIT} 次"
        ),
        reading={
            "failures": count,
            "threshold": DEFAULT_LOGIN_FAILURE_LIMIT,
            "window_hours": ops_store.STATUS_WINDOW_HOURS,
        },
    )


def record_heartbeat(moment: Optional[datetime] = None) -> None:
    """记一次调度主循环心跳；时间只放进程内存，不落库。"""
    global _heartbeat_at
    stamp = moment or datetime.now(timezone.utc)
    with _state_lock:
        _heartbeat_at = stamp


def check_system_alive(now: Optional[datetime] = None) -> Dict[str, Any]:
    """系统告警：最近一次心跳距今超过 600 秒触发；还没有心跳时按无法判定处理。"""
    moment = now or datetime.now(timezone.utc)
    with _state_lock:
        beat = _heartbeat_at
    if beat is None:
        return _result(
            KIND_SYSTEM,
            triggered=False,
            reason="还没有主循环心跳，无法判定",
            reading={"seconds_since_heartbeat": None, "timeout_sec": DEFAULT_HEARTBEAT_TIMEOUT_SEC},
        )
    age = (moment - beat).total_seconds()
    triggered = age > DEFAULT_HEARTBEAT_TIMEOUT_SEC
    reading = {
        "seconds_since_heartbeat": round(age, 1),
        "timeout_sec": DEFAULT_HEARTBEAT_TIMEOUT_SEC,
    }
    return _result(
        KIND_SYSTEM,
        triggered=triggered,
        reason=(
            f"主循环已 {age:.0f} 秒没有心跳，超过 {DEFAULT_HEARTBEAT_TIMEOUT_SEC:.0f} 秒"
            if triggered
            else f"主循环 {age:.0f} 秒前还有心跳，未超过 {DEFAULT_HEARTBEAT_TIMEOUT_SEC:.0f} 秒"
        ),
        reading=reading,
    )


# ── 业务三类：实名审核 / 提现审批 / 大模型 token 失效 ──────

def check_realname_pending(
    snapshot: Optional[Mapping[str, Any]] = None, *, engine: Any = None
) -> Dict[str, Any]:
    """实名审核：有待审核申请（pending 数 > 0）触发；读数含人数与最早申请时间。

    ``snapshot`` 缺省时向 ``admin.realname_store`` 要读数：表归它管，本模块不复制
    SQL；注入读数只给测试用。
    """
    if snapshot is None:
        from admin import realname_store

        data = dict(realname_store.pending_snapshot(engine=engine))
    else:
        data = dict(snapshot)
    count = int(data.get("pending_count") or 0)
    earliest = data.get("earliest_created_at")
    triggered = count > 0
    where = f"，最早 {earliest}" if earliest else ""
    return _result(
        KIND_REALNAME,
        triggered=triggered,
        reason=(f"待审核实名申请 {count} 条{where}" if triggered else "没有待审核的实名申请"),
        reading={"pending_count": count, "earliest_created_at": earliest},
    )


def check_withdraw_pending(snapshot: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """提现审批：一张新的待审批提现单触发；读数含单号、金额与申请人。"""
    data = dict(snapshot or {})
    request_id = str(data.get("request_id") or "")
    amount = int(data.get("amount_cents") or 0)
    applicant = str(data.get("applicant") or "")
    triggered = bool(request_id)
    return _result(
        KIND_WITHDRAW,
        triggered=triggered,
        reason=(
            f"提现单 {request_id} 金额 {amount / 100:.2f} 元，申请人 {applicant or '未知'}，等待审批"
            if triggered
            else "没有新的待审批提现单"
        ),
        reading={
            "request_id": request_id,
            "amount_cents": amount,
            "amount_yuan": f"{amount / 100:.2f}",
            "applicant": applicant,
        },
    )


def _llm_key_failure_label(detail: str) -> str:
    """把上游错误收成一句给运营看的分类；不回传原文——原文可能带 Key 片段。"""
    lowered = str(detail or "").lower()
    if "402" in lowered or "insufficient balance" in lowered:
        return "余额不足（402）"
    return "Key 无效（401）"


def check_llm_key_invalid(user_id: str, api_key: str, *, detail: str = "") -> Dict[str, Any]:
    """大模型 token 失效：Key 被上游以 401/402 拒绝时触发。

    读数只带 Key 指纹（不可逆 HMAC 前 16 位），不带明文、也不带上游原文；同一用户
    同一 Key 的 24 小时去重在 :func:`trigger_llm_key_invalid` 里按指纹做。
    """
    from api.services import auth_service

    fingerprint = auth_service.llm_key_fingerprint(api_key)
    owner = str(user_id or "").strip()
    triggered = bool(owner and fingerprint)
    return _result(
        KIND_LLM_KEY,
        triggered=triggered,
        reason=(
            f"用户 {owner} 自配 LLM Key 校验失败：{_llm_key_failure_label(detail)}"
            f"（指纹 {fingerprint}）"
            if triggered
            else "没有可判定的 Key 失效事件（缺用户或 Key）"
        ),
        reading={"user_id": owner, "key_fingerprint": fingerprint},
    )


def reset_state() -> None:
    """清空进程内状态（去重时间与心跳）；供测试在用例之间复位。"""
    global _heartbeat_at
    with _state_lock:
        _last_sent.clear()
        _heartbeat_at = None


def _claim_cooldown(
    kind: str, moment: datetime, window: float = DEFAULT_ALERT_COOLDOWN_SEC
) -> bool:
    """窗口内返回 False；可以发时在同一把锁里记下本次时间并返回 True。"""
    with _state_lock:
        previous = _last_sent.get(kind)
        if previous is not None and (moment - previous).total_seconds() < window:
            return False
        _last_sent[kind] = moment
        return True


def _send_operator_alert(title: str, content: str) -> Any:
    """卡12 定稿的运营告警入口；惰性导入，避免本模块加载期拉起整条通知链。"""
    from fusion.adapters.notify_router import NotificationRouter

    return NotificationRouter.from_env().send_operator_alert(title, content)


def _title(item: Mapping[str, Any]) -> str:
    return f"【运营告警】{item['label']}"


def _content(item: Mapping[str, Any]) -> str:
    return (
        f"类型：{item['label']}（{item['kind']}）\n"
        f"原因：{item['reason']}\n"
        f"读数：{json.dumps(item['reading'], ensure_ascii=False, sort_keys=True)}"
    )


def _trace(item: Mapping[str, Any], *, engine: Any) -> None:
    """送达后留痕：system_log 追加一行（detail 带 delivered=true）；写日志失败不回溯投递。"""
    try:
        ops_store.append_system_log(
            "WARNING",
            f"operator_alert.{item['kind']}",
            _title(item),
            detail=json.dumps(
                {
                    "reason": item["reason"],
                    "reading": item["reading"],
                    "delivered": bool(item.get("sent")),
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            engine=engine,
        )
    except Exception as exc:  # noqa: BLE001 - 留痕失败不阻断投递
        logger.warning("运营告警留痕写 system_log 失败：%s: %s", type(exc).__name__, exc)


def _dispatch(
    item: Dict[str, Any],
    *,
    sender: Optional[Callable[[str, str], Any]] = None,
    now: Optional[datetime] = None,
    engine: Any = None,
    dedupe_key: Optional[str] = None,
    dedupe_window: float = DEFAULT_ALERT_COOLDOWN_SEC,
) -> Dict[str, Any]:
    """一条已判定的告警走完「冷却 → 发送 → 留痕」，返回带 attempted/sent 的结果。"""
    item.setdefault("attempted", False)
    item.setdefault("sent", False)
    item.setdefault("suppressed", None)
    if not item["triggered"]:
        return item
    moment = now or datetime.now(timezone.utc)
    if not _claim_cooldown(dedupe_key or str(item["kind"]), moment, dedupe_window):
        item["suppressed"] = "cooldown"
        return item
    item["attempted"] = True
    deliver = sender or _send_operator_alert
    try:
        item["delivery"] = deliver(_title(item), _content(item))
    except Exception as exc:  # noqa: BLE001 - 投递失败不拖停后面的告警
        logger.warning("运营告警投递异常 kind=%s：%s", item["kind"], exc)
        item["delivery"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    delivery = item["delivery"]
    delivered = bool(delivery.get("ok")) if isinstance(delivery, Mapping) else bool(delivery)
    item["sent"] = delivered
    # 一次尝试只留一条痕（detail 带 delivered），冷却按「尝试」计：通道全挂时不会
    # 每 60 秒重打三档网络，也不会把 system_log 刷成每分钟一行；失败在此处可见。
    _trace(item, engine=engine)
    return item


def _dispatch_business(item: Dict[str, Any], *, wait: bool, **kwargs: Any) -> Dict[str, Any]:
    """业务动作处的触发：默认把发送丢到守护线程，不让提交请求等三档网络。

    ``wait=True`` 在本线程完成发送并返回带 ``attempted`` / ``sent`` 的结果，供测试与
    需要即时结果的调用方使用；后台模式下返回的是判定结果，投递字段由线程稍后写入。
    """
    if not item["triggered"] or wait:
        return _dispatch(item, **kwargs)
    item["attempted"] = False
    item["sent"] = False
    item["suppressed"] = None
    threading.Thread(
        target=_dispatch,
        args=(item,),
        kwargs=kwargs,
        daemon=True,
        name=f"operator-alert-{item['kind']}",
    ).start()
    return item


def trigger_realname_pending(
    *,
    submission_id: str = "",
    snapshot: Optional[Mapping[str, Any]] = None,
    engine: Any = None,
    sender: Optional[Callable[[str, str], Any]] = None,
    now: Optional[datetime] = None,
    wait: bool = False,
) -> Dict[str, Any]:
    """实名申请进入「待审核」时调一次（首次提交、驳回后重交）；审核刷新不再调。

    ``submission_id`` 是这一轮提交的稳定标识（申请行 id + created_at，重交会刷新
    created_at）。去重键带它：一次提交一条告警，同一提交被重复调用只报一次。
    """
    item = check_realname_pending(snapshot, engine=engine)
    return _dispatch_business(
        item,
        wait=wait,
        sender=sender,
        now=now,
        engine=engine,
        dedupe_key=f"{KIND_REALNAME}:{submission_id}" if submission_id else None,
    )


def trigger_withdraw_pending(
    *,
    request_id: str,
    user_id: str,
    amount_cents: Any,
    applicant: str = "",
    engine: Any = None,
    sender: Optional[Callable[[str, str], Any]] = None,
    now: Optional[datetime] = None,
    wait: bool = False,
) -> Dict[str, Any]:
    """提现单落库（pending）后调一次；去重键带单号，同一张单不会重复告警。"""
    item = check_withdraw_pending(
        {
            "request_id": request_id,
            "amount_cents": amount_cents,
            "applicant": applicant or user_id,
        }
    )
    return _dispatch_business(
        item,
        wait=wait,
        sender=sender,
        now=now,
        engine=engine,
        dedupe_key=f"{KIND_WITHDRAW}:{item['reading']['request_id']}",
    )


def trigger_llm_key_invalid(
    user_id: str,
    api_key: str,
    *,
    detail: str = "",
    engine: Any = None,
    sender: Optional[Callable[[str, str], Any]] = None,
    now: Optional[datetime] = None,
    wait: bool = False,
) -> Dict[str, Any]:
    """用户自配 LLM Key 校验失败（401/402）时调一次；同一用户同一 Key 24 小时一次。"""
    item = check_llm_key_invalid(user_id, api_key, detail=detail)
    reading = item["reading"]
    return _dispatch_business(
        item,
        wait=wait,
        sender=sender,
        now=now,
        engine=engine,
        dedupe_key=f"{KIND_LLM_KEY}:{reading['user_id']}:{reading['key_fingerprint']}",
        dedupe_window=DEFAULT_LLM_KEY_DEDUPE_SEC,
    )


def run_checks(
    engine: Any = None,
    *,
    sender: Optional[Callable[[str, str], Any]] = None,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """依次判定四类告警，只有触发且不在冷却期的才调用发送入口。

    ``sender`` 缺省走 ``NotificationRouter.send_operator_alert``；测试注入记录器即可，
    不碰网络。``now`` 只作为心跳年龄与冷却窗口的时间基准。返回四条判定结果，并在
    触发项上补 ``attempted``（本轮是否调用过发送入口）/ ``sent``（是否送达成功）/
    ``suppressed`` / ``delivery``，便于运维页展示与测试断言。

    单类判定异常只记一条 warning，不影响另外三类——库挂了的时候，资源与系统两类
    告警更该发得出去。
    """
    moment = now or datetime.now(timezone.utc)
    probes: List[tuple] = [
        (KIND_RESOURCE, lambda: check_resource_pressure()),
        (KIND_POOL, lambda: check_pool_exhausted(engine=engine)),
        (KIND_ATTACK, lambda: check_login_attack(engine=engine)),
        (KIND_SYSTEM, lambda: check_system_alive(now=moment)),
    ]
    results: List[Dict[str, Any]] = []
    for kind, probe in probes:
        try:
            item = probe()
        except Exception as exc:  # noqa: BLE001 - 一类读数失败不拖停另外三类
            logger.warning("运营告警判定失败 kind=%s：%s", kind, exc)
            item = _result(kind, triggered=False, reason=f"判定异常：{type(exc).__name__}", reading=None)
        results.append(_dispatch(item, sender=sender, now=moment, engine=engine))
    return results


__all__ = [
    "DEFAULT_ALERT_COOLDOWN_SEC",
    "DEFAULT_HEARTBEAT_TIMEOUT_SEC",
    "DEFAULT_LLM_KEY_DEDUPE_SEC",
    "DEFAULT_LOGIN_FAILURE_LIMIT",
    "DEFAULT_MEMORY_USAGE_PERCENT",
    "check_llm_key_invalid",
    "check_login_attack",
    "check_pool_exhausted",
    "check_realname_pending",
    "check_resource_pressure",
    "check_system_alive",
    "check_withdraw_pending",
    "read_memory_usage_percent",
    "record_heartbeat",
    "reset_state",
    "run_checks",
    "trigger_llm_key_invalid",
    "trigger_realname_pending",
    "trigger_withdraw_pending",
]
