"""通知路由：把一条通知按配置分发到已启用的通道。

职责：
- **五通道收敛在这一个文件**：``email`` / ``wecom`` / ``dingtalk`` / ``feishu`` /
  ``sms``，不拆模块、不建目录；
- **底座既有服务只包一层**：``api.services.email_report_service`` 与
  ``api.services.wecom_notification_service`` 的函数签名与调用点保持不变，
  本文件只在其外面加 Adapter；
- **默认全关**：任一通道未显式开启或缺少凭据时，``send()`` 直接返回 ``False``，
  **不发出任何网络请求**；
- **凭据来源**：SMTP 六项取自运营端配置中心落库的值，取不到再回落环境变量
  （统一入口是配置中心的 ``admin.sysconfig.smtp_value``，别名表只有那一份；底层
  取值仍是 ``fusion.config.runtime.runtime_value``）；短信六项只读运营端配置中心
  的落库值（``admin.sysconfig``），不新增环境变量；日志与 ``status()`` 只输出
  「是否已配置」，不输出取值；
- **收件人分层**：用户级链路（盯盘 / 定时报告）的邮件收件人 = 订阅有效期内的
  全部用户，运行期现取（见 :meth:`EmailAdapter.recipients`）；运营告警的收件人 =
  运营账号表里启用状态的运营人员 + 超管，运行期现取（见
  :func:`operator_recipients`）。两条链路只共用「怎么发」，不共用收件人来源。

通道开关（逐通道开关为准，统一列表只是历史兼容入口；见 ``fusion/config/loader.py``
的 ``DEFAULT_ENV``）::

    FUSION_NOTIFY_CHANNELS=

    FUSION_NOTIFY_EMAIL_ENABLED=false
    FUSION_NOTIFY_WECOM_ENABLED=false
    FUSION_NOTIFY_DINGTALK_ENABLED=false
    FUSION_NOTIFY_FEISHU_ENABLED=false

通道命中 ``FUSION_NOTIFY_CHANNELS`` 列表，或该通道的逐通道开关为 ``true``，即视为
已上线；但逐通道开关被运营端**显式**写成 ``false`` 时，它是权威的关闭信号：即使名单里
还有这个名字，也按未上线处理（``FUSION_NOTIFY_CHANNELS`` 的出厂值为空，不再「出厂全开」）。

钉钉 / 飞书是**用户级**通道：地址按次投递由 ``send(webhook=...)`` 覆盖，缺省才回落运营层
``FUSION_*_WEBHOOK``；企业微信与邮件的既有取址方式不变。短信是**运营专用**通道：
``send()`` 的默认收件口径是 ``user``，用户级链路永远不会选到它；运营告警显式走
``send_operator_alert()``（或 ``send(audience="operator")``）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import smtplib
import time
import uuid
from abc import ABC, abstractmethod
from email.message import EmailMessage
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Type
from urllib.parse import quote

import requests

from fusion.config import FusionConfig

logger = logging.getLogger(__name__)

#: 通道名（恰好五个：四路通知 + 运营专用短信）。
CHANNELS: tuple[str, ...] = ("email", "wecom", "dingtalk", "feishu", "sms")

#: 统一通道开关：逗号分隔的通道名列表，命中即视为该通道已开启。
CHANNELS_SWITCH_KEY = "FUSION_NOTIFY_CHANNELS"

#: Webhook 请求超时（秒），与补强源 ``notification_service.py`` 保持一致。
DEFAULT_TIMEOUT_SEC = 10.0

#: 收件人口径：``user`` 是既有用户级链路（默认），``operator`` 是运营告警。
AUDIENCES: tuple[str, ...] = ("user", "operator")

#: 运营账号角色：启用状态的这两类人才是运营告警的收件人。
OPERATOR_ROLES: tuple[str, ...] = ("operator", "super_admin")

#: 短信服务商：配置中心里存中文名；``不启用`` 不在表里，即视为未配置。
SMS_PROVIDERS: Dict[str, str] = {"阿里云": "aliyun", "腾讯云": "tencent", "华为云": "huawei"}

#: 三家服务商的固定端点。腾讯云的主机名同时用于签名头 ``host``。
SMS_ALIYUN_ENDPOINT = "https://dysmsapi.aliyuncs.com/"
SMS_TENCENT_HOST = "sms.tencentcloudapi.com"
SMS_TENCENT_ENDPOINT = f"https://{SMS_TENCENT_HOST}/"
SMS_TENCENT_REGION = "ap-guangzhou"
SMS_TENCENT_VERSION = "2021-01-11"
SMS_HUAWEI_ENDPOINT = "https://smsapi.cn-north-4.myhuaweicloud.com/sms/batchSendSms/v1"

def _as_bool(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if not text:
        return default
    return text in ("1", "true", "yes", "on")


def channel_switched_on(name: str, enable_key: str, config: FusionConfig) -> bool:
    """通道开关：统一通道列表命中，或逐通道开关显式打开（兼容既有部署）。

    ``FUSION_NOTIFY_CHANNELS`` 是权威开关，值为逗号分隔的通道名；两侧都去掉空白并转小写后
    比对。该键缺省或为空时只认逐通道开关。

    判「运营端是否开放该通道」只有这一处实现：适配器与用户层通知配置都读它，
    免得同一个语义在两边各写一份、各判各的。
    """
    # 显式写下的逐通道 false 是权威关闭信号：名单是历史兼容入口，不能把它再顶回开启。
    explicit = config.override(enable_key)
    if explicit is not None and not _as_bool(explicit, False):
        return False
    # 运营层显式保存的名单优先于宿主环境变量：非凭据键本就不该走环境变量，
    # 否则一条遗留的 FUSION_NOTIFY_CHANNELS 能盖掉运营端「清空名单」这个动作。
    explicit_list = config.override(CHANNELS_SWITCH_KEY)
    if explicit_list is not None:
        raw = explicit_list
    else:
        raw = os.getenv(CHANNELS_SWITCH_KEY)
        if raw is None:
            raw = config.get_str(CHANNELS_SWITCH_KEY, "")
    names = {part.strip().lower() for part in str(raw or "").split(",") if part.strip()}
    if name.strip().lower() in names:
        return True
    return config.get_bool(enable_key, False)


def _is_email_address(value: str) -> bool:
    """最小形态校验：恰好一个 ``@``、两侧都非空、不含空白与控制字符。"""
    if not value or "@" not in value:
        return False
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        return False
    local, _, domain = value.partition("@")
    return bool(local) and bool(domain) and "@" not in domain


def _smtp(name: str, default: str = "") -> str:
    """读一项 SMTP 取值：别名组归配置中心（``admin.sysconfig``），空串算未配置。

    取值实现仍是 ``fusion.config.runtime.runtime_value``（运营端密文行 → 覆盖层 →
    环境变量 → 默认值）；这里换成按资源名取，是为了让三个发信点共用配置中心那一张
    别名表。惰性导入：本模块属融合层，只在真要发信时才碰运营端包。
    """
    from admin.sysconfig import smtp_value

    return smtp_value(name, default)


def _sms_setting(name: str, *, secret: bool = False, default: str = "") -> str:
    """读一项短信配置：只认运营端配置中心的落库值，不读环境变量。

    非密项走 ``admin.sysconfig.nonsecret_value``（覆盖层 + 声明默认值），密文项走
    ``admin.sysconfig.reveal``（``admin_config`` 的 ``sysconfig.<键>`` 行，解密后返回）。
    读取失败一律按未配置处理并留 warning：凭据读不到时应当「发不出去」，而不是把
    调用方打断。返回值不落日志。
    """
    try:
        from admin import sysconfig

        if secret:
            return str(sysconfig.reveal(name).get("value") or default).strip()
        value = sysconfig.nonsecret_value(name)
        return str(value if value is not None else default).strip()
    except Exception as exc:  # noqa: BLE001 - 读配置失败不升级为发送链异常
        logger.warning("读取短信配置 %s 失败，按未配置处理：%s", name, type(exc).__name__)
        return default


def _normalize_phone(raw: Any) -> str:
    """手机号最小归一口径：只留数字与开头的 ``+``，长度 6-20 位；不合格返回空串。

    运营账号表的 ``phone`` 允许带空格 / 连字符，服务商只接受纯数字或 E.164；这里不做
    运营商级校验，只保证「不把明显不是号码的串当收件人发出去」。
    """
    text = "".join(ch for ch in str(raw or "") if ch.isdigit() or ch == "+")
    if text.count("+") > 1 or ("+" in text and not text.startswith("+")):
        return ""
    digits = text.lstrip("+")
    if not digits.isdigit() or not 6 <= len(digits) <= 20:
        return ""
    return text


def operator_recipients(engine: Any = None) -> Dict[str, List[str]]:
    """运营级收件人：运营账号表里启用状态的运营人员 + 超管，邮箱与手机号现取。

    取数只来自运营账号表（``users`` 按角色过滤、``is_active=1 AND is_deleted=0``），
    **不读配置项、不读订阅用户**：订阅用户收件人只属于用户级链路，本函数一旦引用它，
    就等于把运营告警发给用户。邮箱过最小形态校验，手机号过 :func:`_normalize_phone`；
    缺失或不合格的按「无该收件人」处理。读库失败返回两张空表并留 warning，不抛给调用方。
    """
    try:
        from fusion import db as fusion_db

        rows = fusion_db.fetch_all(
            "SELECT email, phone FROM users "
            "WHERE role IN (:role_operator, :role_super) AND is_active = 1 AND is_deleted = 0",
            {"role_operator": OPERATOR_ROLES[0], "role_super": OPERATOR_ROLES[1]},
            engine=engine,
        )
    except Exception as exc:  # noqa: BLE001 - 取数失败按无收件人处理
        logger.warning("读取运营账号收件人失败，本次按无收件人处理：%s", type(exc).__name__)
        return {"emails": [], "phones": []}
    emails: List[str] = []
    phones: List[str] = []
    for row in rows or ():
        email = str(row.get("email") or "").strip()
        if email and _is_email_address(email) and email not in emails:
            emails.append(email)
        phone = _normalize_phone(row.get("phone"))
        if phone and phone not in phones:
            phones.append(phone)
    return {"emails": emails, "phones": phones}


class ChannelAdapter(ABC):
    """单个通知通道的适配器基类。

    子类只需实现 :meth:`_deliver`（真正投递）。开关判定、凭据校验、异常隔离、
    「未开启就不发请求」的统一约束都在基类完成。
    """

    name: str = ""
    #: 该通道的开关环境变量名。
    enable_key: str = ""
    #: 地址是否按用户走：为真时 ``send(webhook=...)`` 的覆盖值优先于运营层地址。
    user_scoped: bool = False

    def __init__(self, config: Optional[FusionConfig] = None) -> None:
        self._config = config if config is not None else FusionConfig()

    # ── 开关与凭据 ──

    @property
    def config(self) -> FusionConfig:
        return self._config

    @property
    def switched_on(self) -> bool:
        """运营端是否开放该通道（与 :func:`channel_switched_on` 同一份判定）。"""
        return channel_switched_on(self.name, self.enable_key, self.config)

    def configured(self) -> bool:
        """凭据是否齐备；子类按各自凭据项覆写。"""
        return True

    @property
    def enabled(self) -> bool:
        """对外的「启用」判定：开关打开且凭据齐备。"""
        return self.switched_on and self.configured()

    def status(self) -> Dict[str, Any]:
        return {
            "channel": self.name,
            "enabled": self.enabled,
            "switched_on": self.switched_on,
            "configured": self.configured(),
        }

    # ── 投递 ──

    def address_ready(self, webhook: Optional[str] = None) -> bool:
        """本次投递有没有可用地址/凭据；用户级通道按 ``webhook`` 覆盖值覆写。

        ``configured()`` 仍是通道级的「运营层凭据配没配」，不带本次覆盖值；
        按次地址的判定单独放在这里，两个契约不互相借签名。
        """
        return self.configured()

    def send(
        self,
        title: str,
        content: str,
        recipient: Optional[str] = None,
        webhook: Optional[str] = None,
    ) -> bool:
        """投递一条通知；未上线或缺本次地址直接返回 ``False``，不发任何请求。

        ``recipient`` 是本次投递的收件人覆盖：邮件通道用它顶掉配置里的默认收件人列表。
        ``webhook`` 是本次投递的地址覆盖，只对用户级通道（钉钉 / 飞书）生效；其它通道
        完全不看它，既有行为不变。地址有没有在 :meth:`_ready` 里按「本次」判，而不再由
        运营层那一列代替：用户填了自己的地址，就与运营端配没配无关。
        """
        if not self.switched_on:
            logger.debug("通知通道 %s 未上线，跳过投递", self.name)
            return False
        if not self.address_ready(webhook):
            logger.debug("通知通道 %s 本次没有可用凭据，跳过投递", self.name)
            return False
        try:
            if webhook is not None and self.user_scoped:
                return bool(
                    self._deliver(str(title), str(content), recipient, webhook=str(webhook))
                )
            return bool(self._deliver(str(title), str(content), recipient))
        except Exception as exc:  # 单通道失败不影响其它通道
            logger.warning("通知通道 %s 投递失败：%s", self.name, type(exc).__name__)
            return False

    @abstractmethod
    def _deliver(
        self,
        title: str,
        content: str,
        recipient: Optional[str] = None,
        webhook: Optional[str] = None,
    ) -> bool:
        """真正投递；失败抛异常由 :meth:`send` 归一化为 ``False``。"""
        raise NotImplementedError


class EmailAdapter(ChannelAdapter):
    """邮件通道：报告邮件走底座 ``email_report_service``，通用通知走同口径 SMTP。"""

    name = "email"
    enable_key = "FUSION_NOTIFY_EMAIL_ENABLED"

    def configured(self) -> bool:
        return bool(_smtp("host") and self.recipients())

    def recipients(self) -> List[str]:
        """收件人 = 订阅有效期内的全部用户邮箱，现取，不读配置项。

        ``FUSION_NOTIFY_EMAIL_TO`` 在运营端已改成只读展示：手填一张邮箱串既没有账号可
        追溯，也不会随订阅到期自动收敛。取数只有 ``admin.billing_store`` 一处实现（惰性导入，
        与 :func:`_smtp` 同一种做法：本模块属融合层，不在加载期去拉运营端包）。

        读库失败按「本次没有收件人」处理并留一条 warning：收件人为空时 :meth:`_deliver`
        本来就会跳过并写日志，把异常抛出去只会让 ``status()`` / 健康检查跟着一起报错。
        """
        try:
            from admin.billing_store import active_subscriber_emails

            return active_subscriber_emails()
        except Exception as exc:  # noqa: BLE001 - 取数失败不升级为调用链异常
            logger.warning("读取订阅用户邮箱失败，本次邮件按无收件人处理：%s", type(exc).__name__)
            return []

    def _recipients_for(self, recipient: Optional[str]) -> List[str]:
        """本次投递的收件人：``recipient`` 非空时以它为准，否则用订阅用户列表。

        覆盖是「这一次」的，不改配置、不写任何状态：监控告警私发给触发者本人靠的就是这一处。
        覆盖值来自用户自己的配置，可信度按不可信输入处理：先剥掉回车与换行（含独立的 ``\r``、
        ``\n`` 与 ``\r\n``），否则裸换行会在 ``To`` 头里夹出额外的收件头；再逐地址做形态校验，
        不合格的丢弃。覆盖里一个合法地址都不剩时返回空列表、**不回落到默认列表** —— 这种
        情况就是「这一次没有可发的地址」，回落等于把私发告警发到全量订阅用户邮箱。
        """
        if recipient:
            text = str(recipient).replace("\r", "").replace("\n", "")
            parts = (item.strip() for item in text.replace(";", ",").split(","))
            return [part for part in parts if _is_email_address(part)]
        return self.recipients()

    def send_report(self, user: Any, report: Any, stock_name: str = "") -> bool:
        """包装底座 ``send_report_email(user, report, stock_name)``，签名与调用点不变。"""
        if not self.enabled:
            return False
        try:
            from api.services.email_report_service import send_report_email

            return bool(send_report_email(user, report, stock_name))
        except Exception as exc:
            logger.warning("邮件报告通道投递失败：%s", type(exc).__name__)
            return False

    def send_operator_alert(
        self, title: str, content: str, addresses: Sequence[str]
    ) -> bool:
        """运营告警邮件：收件人只认传入的运营账号邮箱，不看订阅用户。

        ``ChannelAdapter.send`` 的 ``enabled`` 判定带着用户级收件人（订阅用户为 0 时
        整路算「未启用」），那条口径不能拿来判运营告警：运营告警跟「谁在订阅」无关。
        这里只判开关与 SMTP 主机，收件人来源由调用方从运营账号表取；真正投递仍复用
        同一个 ``_deliver``（含地址清洗与 HTML 正文），两条链路只共用「怎么发」。
        """
        if not self.switched_on:
            return False
        if not _smtp("host"):
            return False
        cleaned = [str(item).strip() for item in addresses if str(item).strip()]
        if not cleaned:
            return False
        try:
            return bool(self._deliver(str(title), str(content), ", ".join(cleaned)))
        except Exception as exc:
            logger.warning("运营告警邮件投递失败：%s", type(exc).__name__)
            return False

    def _smtp_settings(self) -> Dict[str, Any]:
        try:
            port = int(_smtp("port", "587") or "587")
        except ValueError:
            port = 587
        use_ssl = _as_bool(_smtp("ssl", "0"), False) or port == 465
        starttls = _as_bool(_smtp("starttls", "1"), True) and not use_ssl
        return {
            "host": _smtp("host"),
            "port": port,
            "user": _smtp("user"),
            "password": _smtp("password"),
            "sender": _smtp("sender", _smtp("user")),
            "use_ssl": use_ssl,
            "starttls": starttls,
            "timeout": self.config.get_float("FUSION_NOTIFY_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC),
        }

    def _deliver(
        self,
        title: str,
        content: str,
        recipient: Optional[str] = None,
        webhook: Optional[str] = None,
    ) -> bool:
        settings = self._smtp_settings()
        if not settings["host"]:
            logger.info("邮件通道未配置 SMTP，跳过投递")
            return False
        targets = self._recipients_for(recipient)
        if not targets:
            # fail-visible：只有「这一条通知没发出去」这一句日志，把原因分开说清楚，
            # 免得「订阅用户为 0」和「指定收件人全不合法」在日志里长成同一句话。
            logger.info(
                "邮件通道本次没有可用的收件人，跳过投递（%s）",
                "指定收件人无合法地址" if recipient else "订阅有效期内的用户为 0",
            )
            return False
        message = EmailMessage()
        message["Subject"] = title
        message["From"] = settings["sender"] or "noreply@example.com"
        message["To"] = ", ".join(targets)
        message.set_content(content)
        message.add_alternative(
            "<div style=\"font-family:system-ui,sans-serif;font-size:14px;line-height:1.7;"
            "white-space:pre-wrap\">" + _html_escape(content) + "</div>",
            subtype="html",
        )
        smtp_cls = smtplib.SMTP_SSL if settings["use_ssl"] else smtplib.SMTP
        with smtp_cls(settings["host"], settings["port"], timeout=settings["timeout"]) as server:
            if settings["starttls"]:
                server.starttls()
            if settings["user"]:
                server.login(settings["user"], settings["password"])
            server.send_message(message)
        return True


class WecomAdapter(ChannelAdapter):
    """企业微信通道：包装底座 ``wecom_notification_service.send_message``。"""

    name = "wecom"
    enable_key = "FUSION_NOTIFY_WECOM_ENABLED"
    webhook_key = "FUSION_NOTIFY_WECOM_WEBHOOK"

    def webhook(self) -> str:
        return self.config.get_str(self.webhook_key)

    def configured(self) -> bool:
        return bool(self.webhook())

    def _deliver(
        self,
        title: str,
        content: str,
        recipient: Optional[str] = None,
        webhook: Optional[str] = None,
    ) -> bool:
        from api.services.wecom_notification_service import send_message

        return bool(send_message(f"{title}\n{content}", self.webhook()))


class _WebhookAdapter(ChannelAdapter):
    """Webhook 类通道的公共部分：POST + 超时 + 不打印地址。

    钉钉 / 飞书是用户级通道：本次投递带 ``webhook`` 时用它，不带才回落运营层地址。
    ``configured()`` 的语义因此是「**本次**有没有地址」，不是「运营端配没配」。
    """

    webhook_key = ""
    user_scoped = True

    def webhook(self) -> str:
        return self.config.get_str(self.webhook_key)

    def configured(self) -> bool:
        return bool(self.webhook())

    def address_ready(self, webhook: Optional[str] = None) -> bool:
        # 本次给了地址就以本次为准；没给才回落运营层凭据的判定。
        if webhook is not None:
            return bool(webhook)
        return self.configured()

    def _post(self, payload: Mapping[str, Any], webhook: Optional[str] = None) -> Dict[str, Any]:
        response = requests.post(
            webhook or self.webhook(),
            json=dict(payload),
            timeout=self.config.get_float("FUSION_NOTIFY_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC),
        )
        response.raise_for_status()
        try:
            return response.json() if response.content else {}
        except ValueError:
            logger.warning("通知通道 %s 返回非 JSON 响应", self.name)
            return {}


class DingtalkAdapter(_WebhookAdapter):
    """钉钉通道：markdown 消息 + 自定义关键词前缀（补强源 ``_send_dingtalk_webhook``）。"""

    name = "dingtalk"
    enable_key = "FUSION_NOTIFY_DINGTALK_ENABLED"
    webhook_key = "FUSION_DINGTALK_WEBHOOK"
    default_keyword = "投研通知"

    def _keyword(self) -> str:
        return self.config.get_str("FUSION_DINGTALK_KEYWORD", self.default_keyword)

    def _deliver(
        self,
        title: str,
        content: str,
        recipient: Optional[str] = None,
        webhook: Optional[str] = None,
    ) -> bool:
        text = f"{self._keyword()}\n\n### {title}\n\n{content}"
        payload = {
            "msgtype": "markdown",
            "markdown": {"title": f"{self._keyword()} {title}", "text": text},
        }
        body = self._post(payload, webhook)
        return int(body.get("errcode", -1)) == 0


class FeishuAdapter(_WebhookAdapter):
    """飞书通道：interactive 卡片消息（补强源 ``_send_feishu_webhook``）。"""

    name = "feishu"
    enable_key = "FUSION_NOTIFY_FEISHU_ENABLED"
    webhook_key = "FUSION_FEISHU_WEBHOOK"

    def _deliver(
        self,
        title: str,
        content: str,
        recipient: Optional[str] = None,
        webhook: Optional[str] = None,
    ) -> bool:
        payload = {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": title},
                    "template": "blue",
                },
                "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": content}}],
            },
        }
        body = self._post(payload, webhook)
        if body.get("code") is not None:
            return int(body.get("code", -1)) == 0
        if body.get("StatusCode") is not None:
            return int(body.get("StatusCode", -1)) == 0
        return False


def _sms_extra(name: str) -> str:
    """读一项未在配置中心声明的短信键（当前只有腾讯云 ``SmsSdkAppId``）。

    配置中心没有声明这一项时静默返回空串：它是对「六项之外还缺什么」的显式说明，
    不在日志里反复报「配置项不存在」。
    """
    try:
        from admin import sysconfig

        if sysconfig.item_spec(name) is None:
            return ""
        return _sms_setting(name)
    except Exception:  # noqa: BLE001 - 缺项按未配置处理
        return ""


class SmsAdapter(ChannelAdapter):
    """短信通道（运营告警专用）：按服务商走 HTTP 签名调用，收件人取运营账号手机号。

    凭据只从运营端配置中心的落库值读取（``admin.sysconfig``），不新增环境变量、不写死
    任何密钥 / 手机号 / 模板 ID；``SMS_PROVIDER`` 为「不启用」或凭据缺失时 ``enabled``
    为假。服务商三家：

    - 阿里云：RPC 签名（HMAC-SHA1），GET ``SendSms``；
    - 腾讯云：TC3-HMAC-SHA256 签名，POST ``SendSms``；
    - 华为云：WSSE UsernameToken 签名，POST 批量发送。

    腾讯云的 ``SendSms`` 还要求 ``SmsSdkAppId``，而卡11 定稿的六项里没有这一项；
    因此该家在六项配置下按「凭据不齐」处理（不把模板 ID 冒充成 AppId）。

    本通道不服务用户级链路：``NotificationRouter.send`` 的默认收件口径是 ``user``，
    会把 ``sms`` 从目标里剔除；只有运营口径才会选到它。
    """

    name = "sms"
    enable_key = "FUSION_NOTIFY_SMS_ENABLED"

    def provider(self) -> str:
        return SMS_PROVIDERS.get(_sms_setting("SMS_PROVIDER"), "")

    def configured(self) -> bool:
        provider = self.provider()
        if not provider:
            return False
        if not _sms_setting("SMS_ACCESS_KEY_ID", secret=True):
            return False
        if not _sms_setting("SMS_ACCESS_KEY_SECRET", secret=True):
            return False
        if not _sms_setting("SMS_SIGN_NAME"):
            return False
        if not _sms_setting("SMS_TEMPLATE_ALERT"):
            return False
        if provider == "tencent" and not _sms_extra("SMS_SDK_APP_ID"):
            return False
        return True

    def _phones(self, recipient: Optional[str]) -> List[str]:
        """本次投递的手机号：显式 ``recipient`` 优先，否则现取运营账号手机号。"""
        if recipient:
            candidates: Sequence[Any] = str(recipient).replace(";", ",").split(",")
        else:
            candidates = operator_recipients()["phones"]
        phones: List[str] = []
        for candidate in candidates:
            phone = _normalize_phone(candidate)
            if phone and phone not in phones:
                phones.append(phone)
        return phones

    def _body(self, title: str, content: str) -> str:
        text = f"{title}：{content}" if str(content).strip() else str(title)
        return text.strip()

    def _deliver(
        self,
        title: str,
        content: str,
        recipient: Optional[str] = None,
        webhook: Optional[str] = None,
    ) -> bool:
        provider = self.provider()
        if not provider:
            logger.info("短信通道服务商为「不启用」或未配置，跳过投递")
            return False
        phones = self._phones(recipient)
        if not phones:
            logger.info("短信通道本次没有可用的运营收件人手机号，跳过投递")
            return False
        text = self._body(title, content)
        if provider == "aliyun":
            sent = self._send_aliyun(phones, text)
        elif provider == "tencent":
            sent = self._send_tencent(phones, text)
        else:
            sent = self._send_huawei(phones, text)
        if not sent:
            logger.warning("短信通道投递失败（服务商 %s，收件人 %d 个）", provider, len(phones))
        return sent

    def _timeout(self) -> float:
        return self.config.get_float("FUSION_NOTIFY_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC)

    def _send_aliyun(self, phones: Sequence[str], text: str) -> bool:
        access_id = _sms_setting("SMS_ACCESS_KEY_ID", secret=True)
        access_secret = _sms_setting("SMS_ACCESS_KEY_SECRET", secret=True)
        sign = _sms_setting("SMS_SIGN_NAME")
        template = _sms_setting("SMS_TEMPLATE_ALERT")
        if not all((access_id, access_secret, sign, template)):
            logger.warning("阿里云短信凭据不齐，跳过投递")
            return False
        params: Dict[str, str] = {
            "AccessKeyId": access_id,
            "Action": "SendSms",
            "Format": "JSON",
            "PhoneNumbers": ",".join(phones),
            "RegionId": "cn-hangzhou",
            "SignName": sign,
            "SignatureMethod": "HMAC-SHA1",
            "SignatureNonce": uuid.uuid4().hex,
            "SignatureVersion": "1.0",
            "TemplateCode": template,
            "TemplateParam": json.dumps({"content": text}, ensure_ascii=False),
            "Timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "Version": "2017-05-25",
        }
        canonical = "&".join(
            f"{quote(str(key), safe='~')}={quote(str(params[key]), safe='~')}"
            for key in sorted(params)
        )
        string_to_sign = f"GET&%2F&{quote(canonical, safe='~')}"
        digest = hmac.new(
            (access_secret + "&").encode("utf-8"),
            string_to_sign.encode("utf-8"),
            hashlib.sha1,
        ).digest()
        signature = base64.b64encode(digest).decode("ascii")
        # 自己拼查询串：签名用的是 RFC3986 编码（空格 %20、~ 不编码），交给 requests
        # 重新编码会把空格写成 +，签名与服务端算出来的不一致。签名参数放最后即可。
        url = f"{SMS_ALIYUN_ENDPOINT}?{canonical}&Signature={quote(signature, safe='~')}"
        response = requests.get(url, timeout=self._timeout())
        response.raise_for_status()
        body = response.json() if response.content else {}
        if str(body.get("Code")) != "OK":
            logger.warning("阿里云短信返回失败：%s", str(body.get("Code") or "unknown"))
            return False
        return True

    def _send_tencent(self, phones: Sequence[str], text: str) -> bool:
        access_id = _sms_setting("SMS_ACCESS_KEY_ID", secret=True)
        access_secret = _sms_setting("SMS_ACCESS_KEY_SECRET", secret=True)
        sign = _sms_setting("SMS_SIGN_NAME")
        template = _sms_setting("SMS_TEMPLATE_ALERT")
        app_id = _sms_extra("SMS_SDK_APP_ID")
        if not all((access_id, access_secret, sign, template, app_id)):
            logger.warning("腾讯云短信凭据不齐（SmsSdkAppId 未在配置中心声明），跳过投递")
            return False
        payload = json.dumps(
            {
                "PhoneNumberSet": list(phones),
                "SmsSdkAppId": app_id,
                "SignName": sign,
                "TemplateId": template,
                "TemplateParamSet": [text],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        )
        timestamp = int(time.time())
        date = time.strftime("%Y-%m-%d", time.gmtime(timestamp))
        content_type = "application/json; charset=utf-8"
        canonical_request = "\n".join(
            [
                "POST",
                "/",
                "",
                f"content-type:{content_type}",
                f"host:{SMS_TENCENT_HOST}",
                "",
                "content-type;host",
                hashlib.sha256(payload.encode("utf-8")).hexdigest(),
            ]
        )
        scope = f"{date}/sms/tc3_request"
        string_to_sign = "\n".join(
            [
                "TC3-HMAC-SHA256",
                str(timestamp),
                scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )

        def _sign(key: bytes, message: str) -> bytes:
            return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()

        secret_date = _sign(("TC3" + access_secret).encode("utf-8"), date)
        secret_service = _sign(secret_date, "sms")
        secret_signing = _sign(secret_service, "tc3_request")
        signature = hmac.new(
            secret_signing, string_to_sign.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        headers = {
            "Authorization": (
                f"TC3-HMAC-SHA256 Credential={access_id}/{scope}, "
                f"SignedHeaders=content-type;host, Signature={signature}"
            ),
            "Content-Type": content_type,
            "Host": SMS_TENCENT_HOST,
            "X-TC-Action": "SendSms",
            "X-TC-Timestamp": str(timestamp),
            "X-TC-Version": SMS_TENCENT_VERSION,
            "X-TC-Region": SMS_TENCENT_REGION,
        }
        response = requests.post(
            SMS_TENCENT_ENDPOINT,
            data=payload.encode("utf-8"),
            headers=headers,
            timeout=self._timeout(),
        )
        response.raise_for_status()
        body = response.json() if response.content else {}
        result = body.get("Response") or {}
        if result.get("Error"):
            logger.warning(
                "腾讯云短信返回失败：%s",
                str((result.get("Error") or {}).get("Code") or "unknown"),
            )
            return False
        statuses = result.get("SendStatusSet") or []
        if not statuses or any(str(item.get("Code")) != "Ok" for item in statuses):
            logger.warning("腾讯云短信未全部受理（收件人 %d 个）", len(phones))
            return False
        return True

    def _send_huawei(self, phones: Sequence[str], text: str) -> bool:
        app_key = _sms_setting("SMS_ACCESS_KEY_ID", secret=True)
        app_secret = _sms_setting("SMS_ACCESS_KEY_SECRET", secret=True)
        sender = _sms_setting("SMS_SIGN_NAME")
        template = _sms_setting("SMS_TEMPLATE_ALERT")
        if not all((app_key, app_secret, sender, template)):
            logger.warning("华为云短信凭据不齐，跳过投递")
            return False
        nonce = uuid.uuid4().hex
        created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        digest = base64.b64encode(
            hashlib.sha256((nonce + created + app_secret).encode("utf-8")).digest()
        ).decode("ascii")
        headers = {
            "Authorization": 'WSSE realm="SDP",profile="UsernameToken",type="Appkey"',
            "X-WSSE": (
                f'UsernameToken Username="{app_key}",PasswordDigest="{digest}",'
                f'Nonce="{nonce}",Created="{created}"'
            ),
            "Content-Type": "application/x-www-form-urlencoded",
        }
        data = {
            "app_key": app_key,
            "sender": sender,
            "template_id": template,
            "to": ",".join(phones),
            "template_params": json.dumps([text], ensure_ascii=False),
        }
        response = requests.post(
            SMS_HUAWEI_ENDPOINT, data=data, headers=headers, timeout=self._timeout()
        )
        response.raise_for_status()
        body = response.json() if response.content else {}
        if str(body.get("code")) != "000000":
            logger.warning("华为云短信返回失败：%s", str(body.get("code") or "unknown"))
            return False
        return True


class NotificationRouter:
    """通知路由：按配置把一条通知分发到已启用的通道，逐个隔离互不影响。

    ``channels`` 是「通道 → 是否启用」的快照；``send()`` 只发给已启用通道，
    单个通道失败只记 ``False``，不中断其它通道。
    """

    adapters: Dict[str, Type[ChannelAdapter]] = {
        "email": EmailAdapter,
        "wecom": WecomAdapter,
        "dingtalk": DingtalkAdapter,
        "feishu": FeishuAdapter,
        "sms": SmsAdapter,
    }

    def __init__(
        self,
        config: Optional[FusionConfig] = None,
        adapters: Optional[Mapping[str, Type[ChannelAdapter]]] = None,
    ) -> None:
        self._config = config if config is not None else FusionConfig()
        classes = dict(adapters or self.adapters)
        unknown = sorted(set(classes) - set(CHANNELS))
        if unknown:
            raise ValueError(f"不支持的通知通道：{','.join(unknown)}")
        self._instances: Dict[str, ChannelAdapter] = {
            name: classes[name](self._config) for name in CHANNELS if name in classes
        }

    # ── 构造 ──

    @classmethod
    def default(cls) -> "NotificationRouter":
        """按内置默认值构造：凭据取自内置默认值，五个通道缺凭据时全部关闭。"""
        return cls(FusionConfig())

    @classmethod
    def from_env(cls) -> "NotificationRouter":
        """按 ``.env`` / 环境变量构造（未显式开启的通道仍为关闭）。"""
        from fusion.config import get_config

        return cls(get_config())

    # ── 状态 ──

    @property
    def channels(self) -> Dict[str, bool]:
        """通道 → 是否启用（开关打开且凭据齐备）。"""
        return {name: adapter.enabled for name, adapter in self._instances.items()}

    @property
    def enabled_channels(self) -> List[str]:
        return [name for name, enabled in self.channels.items() if enabled]

    @property
    def user_scoped_channels(self) -> List[str]:
        """地址按用户走的通道（钉钉 / 飞书）：前端据此不再把它们当运营端凭据看待。"""
        return [name for name, adapter in self._instances.items() if adapter.user_scoped]

    def channel_states(self) -> Dict[str, Dict[str, bool]]:
        """每个通道三列并列：运营是否开放、凭据是否配全、两者同时成立才算启用。

        三列必须分开展示：``switched_on=true, configured=false``（运营开了但凭据没配）
        与 ``switched_on=false``（运营没开）是两种完全不同的故障，压成一个布尔就分不出来。
        """
        return {
            name: {
                "switched_on": adapter.switched_on,
                "configured": adapter.configured(),
                "enabled": adapter.enabled,
            }
            for name, adapter in self._instances.items()
        }

    def status(self) -> Dict[str, Any]:
        """供健康检查聚合的通道状态；只报是否配置，不回显凭据。

        ``user_scoped`` 是通道级标记而不是每通道字典里的新列：``channels`` 的三列形状是
        既有契约，多一列会改变所有历史消费者的读数；单独列出名单，前端按名字判断即可。
        """
        return {
            "channels": self.channel_states(),
            "enabled": self.enabled_channels,
            "user_scoped": self.user_scoped_channels,
        }

    # ── 投递 ──

    def send(
        self,
        title: str,
        content: str,
        channels: Optional[Sequence[str]] = None,
        recipient: Optional[str] = None,
        webhook: Optional[str] = None,
        audience: str = "user",
    ) -> Dict[str, bool]:
        """向指定通道（默认全部已启用通道）投递，返回 ``{通道: 是否成功}``。

        ``audience`` 是收件人口径：默认 ``user``，行为与既有完全一致——``recipient`` /
        ``webhook`` 按次覆盖，邮件缺省发给订阅有效期内的用户，且**永远不选短信**
        （短信是运营专用通道）。``audience="operator"`` 时收件人改由
        :func:`operator_recipients` 现取：邮件只发运营账号邮箱、短信只发运营账号手机号，
        企业微信 / 钉钉 / 飞书仍用运营层地址；此时 ``recipient`` / ``webhook`` 入参不生效
        ——运营告警的收件人不接受调用方改写成某个用户。

        ``recipient`` 落在 ``channels`` 之后：调用方给了收件人就按它发（监控告警私发给
        触发者本人），不给就各通道用自己配置里的默认收件人。``webhook`` 同理是本次投递
        的地址覆盖，只对钉钉 / 飞书生效。
        """
        if audience not in AUDIENCES:
            raise ValueError(f"不支持的通知收件口径：{audience}")
        if audience == "operator":
            recipients = operator_recipients()
            targets = (
                list(channels)
                if channels
                else [
                    name
                    for name in CHANNELS
                    if self._operator_ready(name, recipients)
                ]
            )
            results: Dict[str, bool] = {}
            for channel in targets:
                ok, _ = self._deliver_operator(channel, title, content, recipients)
                results[channel] = ok
            return results
        targets = list(channels) if channels else self.enabled_channels
        # 短信只承载运营告警：用户级链路即便把「sms」显式传进来也不发。
        targets = [name for name in targets if name != "sms"]
        results = {}
        for channel in targets:
            adapter = self._instances.get(channel)
            if adapter is None:
                results[channel] = False
                continue
            results[channel] = adapter.send(
                title, content, recipient=recipient, webhook=webhook
            )
        return results

    # ── 运营告警 ──

    def _operator_ready(self, channel: str, recipients: Mapping[str, List[str]]) -> bool:
        """运营口径下这一路能不能发：不借用用户级收件人做 enabled 判定。"""
        adapter = self._instances.get(channel)
        if adapter is None:
            return False
        if channel == "email":
            return bool(adapter.switched_on and _smtp("host") and recipients.get("emails"))
        if channel == "sms":
            return bool(adapter.enabled and recipients.get("phones"))
        return adapter.enabled

    def _deliver_operator(
        self,
        channel: str,
        title: str,
        content: str,
        recipients: Mapping[str, List[str]],
    ) -> Tuple[bool, str]:
        """运营口径投递一路，返回 ``(是否成功, 失败原因)``；不抛异常。"""
        adapter = self._instances.get(channel)
        if adapter is None:
            return False, "通道不存在"
        if channel == "email":
            if not recipients.get("emails"):
                return False, "运营账号没有可用邮箱"
            if not adapter.switched_on:
                return False, "通道未启用"
            if not _smtp("host"):
                return False, "SMTP 未配置"
            try:
                ok = adapter.send_operator_alert(title, content, recipients["emails"])
            except Exception as exc:  # noqa: BLE001 - 单通道失败不打断三档顺序
                return False, f"投递异常：{type(exc).__name__}"
            return ok, "" if ok else "投递失败"
        if channel == "sms":
            if not adapter.enabled:
                return False, "通道未启用或凭据不齐"
            if not recipients.get("phones"):
                return False, "运营账号没有可用手机号"
            try:
                ok = adapter.send(title, content, recipient=",".join(recipients["phones"]))
            except Exception as exc:  # noqa: BLE001
                return False, f"投递异常：{type(exc).__name__}"
            return ok, "" if ok else "投递失败"
        if not adapter.enabled:
            return False, "通道未启用或凭据不齐"
        try:
            ok = adapter.send(title, content)
        except Exception as exc:  # noqa: BLE001
            return False, f"投递异常：{type(exc).__name__}"
        return ok, "" if ok else "投递失败"

    def send_operator_alert(self, title: str, content: str) -> Dict[str, Any]:
        """运营告警三档发送：已启用通道 → 短信 → 邮件兜底。

        顺序按 V5 条12 的裁定实现：

        1. 先试已启用的即时通道（企业微信 / 钉钉 / 飞书）；任一路成功即收口；
        2. 没有任何一路成功（未配置或全部投递失败）时走短信；
        3. 短信失败则用邮件兜底（邮件同样要求通道启用与 SMTP 已配置）。

        邮件不在第①档提前尝试：裁定把邮件放在第③档「兜底」，若第①档先用掉它，
        「短信失败回落邮件」这条顺序就永远走不到。邮箱收件人同样只取运营账号。

        收件人只在开始时取一次 :func:`operator_recipients`，三档共用这一份，不读订阅
        用户。三档都不成时返回 ``ok=False`` 并写 warning，不抛异常；``attempts`` 按尝试
        顺序给出每一路的 ``tier / channel / ok / reason``，``channel`` 是最终成功的那一路。
        """
        recipients = operator_recipients()
        attempts: List[Dict[str, Any]] = []
        primary = [
            name
            for name in ("wecom", "dingtalk", "feishu")
            if self._operator_ready(name, recipients)
        ]
        for channel in primary:
            ok, reason = self._deliver_operator(channel, title, content, recipients)
            attempts.append({"tier": 1, "channel": channel, "ok": ok, "reason": reason})
            if ok:
                return {"ok": True, "channel": channel, "attempts": attempts}
        ok, reason = self._deliver_operator("sms", title, content, recipients)
        attempts.append({"tier": 2, "channel": "sms", "ok": ok, "reason": reason})
        if ok:
            return {"ok": True, "channel": "sms", "attempts": attempts}
        ok, reason = self._deliver_operator("email", title, content, recipients)
        attempts.append({"tier": 3, "channel": "email", "ok": ok, "reason": reason})
        if ok:
            return {"ok": True, "channel": "email", "attempts": attempts}
        logger.warning(
            "运营告警三档均未送达：%s",
            "；".join(f"{item['channel']}={item['reason']}" for item in attempts),
        )
        return {"ok": False, "channel": None, "attempts": attempts}

    def send_notification(self, title: str, content: str) -> bool:
        """``send`` 的布尔包装：至少一个通道成功即为 ``True``。"""
        return any(self.send(title, content).values())


def _html_escape(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


__all__ = [
    "AUDIENCES",
    "CHANNELS",
    "CHANNELS_SWITCH_KEY",
    "ChannelAdapter",
    "DingtalkAdapter",
    "EmailAdapter",
    "FeishuAdapter",
    "NotificationRouter",
    "SmsAdapter",
    "WecomAdapter",
    "channel_switched_on",
    "operator_recipients",
]
