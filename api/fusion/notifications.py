"""通知入口：只读的站内通知中心，以及邮件通道的「发送测试消息」。

两个端点同属「通知」这条线，所以放在一个模块里，但它们互不依赖：

1. ``GET /v1/fusion/notifications/recent`` —— **只读**。把当前登录用户**已经落库**的盯盘事件
   按触发时间倒序取回来，给顶栏铃铛的站内通知中心展示。不接收写操作、不新增表、不改任何行：
   事件由 :mod:`fusion.monitor.alert` 在命中时落库（关掉通知通道也照落，见裁定第 10 行），
   这里只是把它读出来。因此本模块没有任何「标记已读」一类的写入面 —— 本期只读。
2. ``POST /v1/fusion/notify/test-email`` —— 给当前登录用户**自己的邮箱**发一条固定模板的
   测试邮件。收件人取登录用户这一行（``users.email``，即鉴权时读出来的那个用户对象），
   **不接受前端传地址**；发信复用 ``api/services/email_report_service.send_report_email`` ——
   也就是正式报告邮件那条 SMTP 通路，所以「测试发得出去」等价于「正式告警也发得出去」，
   不是另写一条只证明「配置填过」的假通路。
3. :func:`send_user_message` —— **代码内调用的统一发送入口**（不是 HTTP 端点）。
   定时分析报告等用户级消息统一走它：通道取 ``prefs.notify_targets``，一个通道都没有
   地址就回落到登录邮箱，邮件未启用（运营端关或用户自己关）则整条静默丢弃。

鉴权：两者都只认网页登录用户（``RequireUser(allow_api_token=False)``，与底座
``_require_web_user`` 同一个类、同一个开关）。未登录一律 401，既不落成匿名可读，
也不会因为缺登录变成 500。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Mapping, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from fusion.monitor import alert

logger = logging.getLogger(__name__)

router = APIRouter(tags=["fusion-notifications"])

#: 本站内通知端点自己的鉴权取值口：与 ``api.fusion.deps`` 同一个 ``HTTPBearer`` 口径（不自动报错）。
_auth_scheme = HTTPBearer(auto_error=False)

#: 抽屉一次取多少条：与盯盘时间线的默认条数同一量级，够一屏且不撑大响应体。
RECENT_LIMIT_DEFAULT = 20
RECENT_LIMIT_MAX = 50

#: 站内通知的三档语气，前端只认这三档（认不出的按 ``info`` 处理）。
LEVELS: tuple = ("info", "warning", "danger")

#: 测试邮件在正式报告模板里占的「标的名称」：标题因此能一眼看出是测试件。
TEST_MAIL_STOCK_NAME = "测试邮件"
#: 测试邮件的固定正文取值：只写「测试」，不编造任何投研结论。
TEST_MAIL_DECISION = "测试"
TEST_MAIL_DIRECTION = "中性"

#: 三种拒绝口径（都会原样上屏，故写明「为什么发不出去」而不带技术细节）。
USER_HAS_NO_EMAIL = "当前账号没有填写邮箱，收不到测试邮件"
EMAIL_NOT_CONFIGURED = "未配置发信地址，请先在运营端填写 SMTP 服务器"
EMAIL_SEND_FAILED = "测试邮件发送失败，请检查运营端的 SMTP 配置"
SMTP_PORT_INVALID = "SMTP 端口配置不正确，请先在运营端把它改成 1-65535 之间的整数"


def require_web_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_auth_scheme),
) -> Any:
    """网页登录用户专用：与底座 ``_require_web_user`` 同一个类、同一个开关。

    ``RequireUser`` 在 ``api.main`` 里：底座不能 import fusion，本层就在调用时才导入它，
    免得多一条模块级反向依赖。
    """
    from api.main import RequireUser

    return RequireUser(allow_api_token=False)(credentials)


def _user_id(current_user: Any) -> str:
    return str(getattr(current_user, "id", "") or "")


def _user_email(current_user: Any) -> str:
    """收件人只有这一个来源：登录用户自己那一行（``users.email``）。"""
    return str(getattr(current_user, "email", "") or "").strip()


def usable_smtp_port(raw: str) -> bool:
    """端口这一项能不能用：空值算能用（缺省 587），非整数或越界算不能用。

    发信实现里 ``int(smtp_value("port") or "587")`` 在它自己的 ``try`` 之外：填成非数字会以
    ``ValueError`` 冒到框架层，用户看到的是 500。这是运营端能改的配置错，所以在调用侧先判。
    """
    value = str(raw or "").strip()
    if not value:
        return True
    if not value.isascii() or not value.isdigit():
        return False
    return 1 <= int(value) <= 65535


def to_notification(event: Mapping[str, Any]) -> Dict[str, Any]:
    """一条已落库事件 → 一条站内通知：标题写清「命中了什么 + 哪个标的」，正文是研判文案。

    读不出来的字段一律留空，不拿别的字段凑：``ai_note`` 为空就是没有可读内容，
    标题里缺标的就只写命中类型 —— 编一句出来只会让人以为告警说了什么。
    """
    label = str(event.get("trigger_type_label") or event.get("trigger_type") or "").strip()
    symbol = str(event.get("symbol") or "").strip()
    level = str(event.get("level") or "").strip()
    return {
        "id": event.get("id"),
        "title": f"{label} · {symbol}" if label and symbol else (label or symbol),
        "body": str(event.get("ai_note") or "").strip(),
        "level": level if level in LEVELS else "info",
        "at": str(event.get("triggered_at") or "").strip(),
    }


def recent_notifications(user_id: str, limit: int = RECENT_LIMIT_DEFAULT) -> List[Dict[str, Any]]:
    """该用户最近若干条站内通知（已落库事件，按触发时间倒序）。

    直接复用盯盘事件的读法 ``alert.list_events``：同一个 ``user_id`` 过滤、同一份 ``limit``
    语义，事件表也只有那一处写入方。这里不另写 SQL，也不复制它的行到通知表里。
    """
    return [to_notification(event) for event in alert.list_events(user_id, limit=limit)]


def test_report() -> Any:
    """测试邮件的固定内容：字段按 ``ReportDB`` 的读法给足，其余留空。

    ``send_report_email`` 读的是 ``id`` / ``symbol`` / ``trade_date`` / ``decision`` /
    ``direction`` / ``confidence`` / ``target_price`` / ``stop_loss_price`` 这几项（其余走
    ``getattr`` 默认值），这里逐项给一个不编造结论的取值：决策写「测试」、方向写「中性」、
    价格与置信度留空 —— 测试件不该看起来像一份研报。
    """
    return SimpleNamespace(
        id="test-email",
        symbol="TEST",
        trade_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        decision=TEST_MAIL_DECISION,
        direction=TEST_MAIL_DIRECTION,
        confidence=None,
        target_price=None,
        stop_loss_price=None,
    )


# ── 用户级统一发送入口 ──────────────────────────────────────────────────────


async def _send_report_email(address: str, report: Any) -> bool:
    """报告邮件的正式通路：仍由 ``email_report_service`` 渲染现有模板并投递。

    统一入口只决定「发不发、发哪几个通道」；邮件正文与标题不在这里重写 —— 报告邮件有
    自己的 HTML 模板（含决策、方向、置信度、正文与页脚），换成纯文本是一步退步。
    """
    from api.services.email_report_service import send_report_email_with_retry

    user = SimpleNamespace(email=address)
    return bool(await send_report_email_with_retry(user, report))


def _deliver(sender: Any, channel: str, address: Optional[str], title: str, body: str) -> bool:
    """把一条消息投到单个通道：用户级机器人地址走 ``webhook``，其余走 ``recipient``。"""
    user_scoped = set(getattr(sender, "user_scoped_channels", ()) or ())
    if channel in user_scoped:
        result = sender.send(title, body, channels=[channel], webhook=address)
    else:
        result = sender.send(title, body, channels=[channel], recipient=address)
    return bool((result or {}).get(channel))


def _email_effective(user_id: str, engine: Any = None) -> bool:
    """邮件通道对该用户是否生效：运营端开放 AND 用户没关（与 ``prefs`` 同一份合并口径）。"""
    from . import prefs

    for entry in prefs.merged_prefs(user_id, engine=engine):
        if entry["key"] == "NOTIFY_EMAIL":
            return bool(entry["effective"])
    return False


def _usable_targets(
    sender: Any, targets: Mapping[str, Optional[str]], blocked: set
) -> Dict[str, Optional[str]]:
    """本轮真正能投的通道 → 收件地址；``blocked`` 是调用方附加的关闭项（旧布尔）。

    - 邮件 / 钉钉 / 飞书：地址来自用户自己（登录邮箱或自填 webhook），空值不算通道；
    - 企业微信：用户只能开关，地址在运营层，因此「有没有地址」看路由的通道状态。
    """
    states_reader = getattr(sender, "channel_states", None)
    states = states_reader() if callable(states_reader) else {}
    usable: Dict[str, Optional[str]] = {}
    for channel, address in targets.items():
        if channel in blocked:
            continue
        if channel == "wecom":
            if (states.get(channel) or {}).get("enabled"):
                usable[channel] = None
            continue
        if address:
            usable[channel] = address
    return usable


async def send_user_message(
    user_id: str,
    title: str,
    body: str,
    kind: str = "user_message",
    *,
    email_report: Any = None,
    blocked_channels: Iterable[str] = (),
    engine: Any = None,
    router: Any = None,
) -> Dict[str, Any]:
    """用户级消息的统一发送入口：通道、收件人与优先级只在这里判一次。

    规则（V5 条9，Boss 原话「用用户配置的通道参数发；一个都没配置 → 默认发邮件；
    邮件未启用（运营端关 或 用户自己关）→ 不发」）：

    1. 用 ``prefs.notify_targets(user_id)`` 取该用户已启用、且有地址的通道；
    2. 邮件还要求 ``effective`` 为真（运营端开放 AND 用户没关）——
       运营端关掉邮件后，用户层即使还开着也不发；
    3. ``blocked_channels`` 是调用方的附加关闭（定时报告行上的旧布尔只用于这件事：
       「用户历史上关过就不强推」），被它挡掉的通道本轮不发；
    4. 一个可用通道都不剩 → 回落到登录邮箱；邮件同样不可用（未生效 / 被挡 / 没填邮箱）
       → 整条静默丢弃，只记日志，不抛异常、不向调用方报错；
    5. ``email_report`` 非空时，邮件的正文与标题仍用报告模板（与改造前一致），
       其余通道用 ``title`` / ``body``。

    返回 ``{"sent", "channels", "dropped", "kind"}``：``channels`` 是逐通道结果，
    ``dropped=True`` 表示按规则没尝试任何通道（不是投递失败）。
    """
    from fusion.adapters.notify_router import NotificationRouter

    from . import prefs

    label = str(kind or "user_message")
    blocked = {str(name) for name in blocked_channels}
    try:
        sender = router if router is not None else NotificationRouter.from_env()
        email_effective = _email_effective(user_id, engine=engine)
        targets = prefs.notify_targets(user_id, engine=engine)
        if not email_effective:
            # 邮件未启用：运营端关或用户自己关，都按「这次不发」处理。
            targets.pop("email", None)
        usable = _usable_targets(sender, targets, blocked)
        if not usable:
            # 登录邮箱与 ``notify_targets`` 同一处读法，不在这里另写一份用户表 SQL。
            fallback = None if "email" in blocked else prefs._user_email(user_id, engine=engine)
            if not email_effective or not fallback:
                reason = "email_disabled" if not email_effective else "no_address"
                logger.info(
                    "[notify] 用户 %s 没有可用通道，%s 消息按规则丢弃（%s）", user_id, label, reason
                )
                return {
                    "sent": False,
                    "channels": {},
                    "dropped": True,
                    "reason": reason,
                    "kind": label,
                }
            usable = {"email": fallback}
        results: Dict[str, bool] = {}
        for channel, address in usable.items():
            if channel == "email" and email_report is not None:
                results[channel] = await _send_report_email(str(address), email_report)
                continue
            results[channel] = await asyncio.to_thread(
                _deliver, sender, channel, address, title, body
            )
        return {
            "sent": any(results.values()),
            "channels": results,
            "dropped": False,
            "kind": label,
        }
    except Exception as exc:  # noqa: BLE001 - 发送失败不影响业务动作，只留日志
        logger.warning("[notify] 用户 %s 的 %s 消息发送失败：%s", user_id, label, type(exc).__name__)
        return {
            "sent": False,
            "channels": {},
            "dropped": True,
            "reason": type(exc).__name__,
            "kind": label,
        }


@router.get("/notifications/recent")
def read_recent_notifications(
    limit: int = Query(default=RECENT_LIMIT_DEFAULT, ge=1, le=RECENT_LIMIT_MAX),
    current_user: Any = Depends(require_web_user),
) -> Dict[str, Any]:
    """当前用户的站内通知（只读）：只返回本人的事件，条数回显在 ``count``。

    不判模块开关：事件已经落库，运营端关掉盯盘只是不再产生新的，历史照样该看得见 ——
    与「关通知只停推送、事件照落库」同一口径，读侧不再加一道会让人以为数据丢了的门。
    """
    items = recent_notifications(_user_id(current_user), limit=limit)
    return {"events": items, "count": len(items)}


@router.post("/notify/test-email")
def send_test_email(current_user: Any = Depends(require_web_user)) -> Dict[str, Any]:
    """给当前登录用户自己的邮箱发一条测试邮件；收件地址不接受入参。

    四条拒绝口径分开说，因为用户要做的补救动作不同：没填邮箱去补邮箱、运营端没配 SMTP
    去找运营、端口填成非 1-65535 的整数去改这一项、配置齐了但投递失败查配置。
    四条都是 400（不是 500：用户能改，服务端没坏）。
    """
    from admin.sysconfig import smtp_value
    from api.services.email_report_service import send_report_email

    email = _user_email(current_user)
    if not email:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=USER_HAS_NO_EMAIL)
    if not smtp_value("host").strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=EMAIL_NOT_CONFIGURED)
    if not usable_smtp_port(smtp_value("port")):
        logger.info("[notify] SMTP 端口配置不可用，拒绝发送测试邮件")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=SMTP_PORT_INVALID)

    sent = send_report_email(SimpleNamespace(email=email), test_report(), TEST_MAIL_STOCK_NAME)
    if not sent:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=EMAIL_SEND_FAILED)

    logger.info("[notify] 测试邮件已发送给 %s", email)
    return {"sent": True, "message": "测试发送成功", "to": email}
