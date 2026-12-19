"""运营端配置中心：按业务分组的配置声明、掩码、写入、导出与导入。

**分表口径**：非密项落 ``fusion_config`` 覆盖层（运行期 ``fusion/config/loader.py`` 直接读，
保存即生效）；密文项落 ``admin_config`` 的 ``sysconfig.<KEY>`` 行（``is_secret=1``，
值经 ``auth_service.encrypt_secret`` 加密，``updated_by`` 记操作人）。
不把密文写进 ``fusion_config`` 的原因很具体：那张表没有 ``is_secret`` 列，
而它的读取方不做解密，密文一旦进覆盖层就会被当成明文喂给取数适配器。

对外一个配置中心，前端不感知两张表。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from fastapi import HTTPException

from admin import readonly_capabilities, store
from admin.billing_store import InvalidPayload, NotFound
from admin.runtime_config import runtime_value
from fusion.config.registry import (
    BASE_URL_INVALID,
    DATA_CHAIN_KEY,
    LONGHUBANG_CHAIN_KEY,
    LONGHUBANG_FALLBACKS_KEY,
    LONGHUBANG_PRIMARY_KEY,
    MACRO_CHAIN_KEY,
    MACRO_FALLBACKS_KEY,
    MACRO_PRIMARY_KEY,
    ModelAccessError,
    ModelKeyDecryptError,
    ModelKeyMissing,
    is_secret,
    longhubang_chain_value,
    macro_chain_value,
)
from fusion.trading.broker import BROKERS, DEFAULT_BROKER

LOGGER = logging.getLogger(__name__)

#: 前端提交该值表示「不修改该项」。
MASK = "\u2022" * 8

TABLE_NONSECRET = "fusion_config"
TABLE_SECRET = store.CONFIG_TABLE
SECRET_PREFIX = "sysconfig."

#: 运营端左侧导航只按「分区」出项；组仍是保存单元，``section`` / ``order`` 只决定渲染。
SECTION_LABELS: Dict[str, str] = {
    "system": "系统参数",
    "business_params": "业务参数",
    "suppliers": "数据供应商链",
    "switches": "功能开关",
}

#: 分组下发顺序（与 ``GROUPS`` 的物理顺序一致）；页内顺序仍看各组自己的 ``order``。
GROUP_ORDER: Tuple[str, ...] = (
    "datasource",
    "model",
    "proxy",
    "broker",
    "switches",
    "quota",
    "notify",
    "polling",
    "trading",
    "data_chain",
    "longhubang",
    "sector",
    "macro",
    "monitor",
    "site",
)

#: 佣金规则页「启用分档规则」的保存键：非密项，落 ``fusion_config`` 覆盖层。
COMMISSION_TIERS_KEY = "COMMISSION_TIERS_ENABLED"

#: 佣金规则页「免费试用是否计入」的保存键：非密项，落 ``fusion_config`` 覆盖层。
#: 决定试用期内订单是否计入佣金档位（有效推广人数）；默认关闭，不产生佣金。
COMMISSION_TRIAL_COUNTED_KEY = "COMMISSION_TRIAL_COUNTED"

#: 分档关闭、或 1–9 人这一段没有任何档覆盖时的兜底比例键：非密项，落 ``fusion_config`` 覆盖层，万分比。
COMMISSION_DEFAULT_RATIO_KEY = "COMMISSION_DEFAULT_RATIO_BP"

#: 兜底比例的出厂值（万分比）：与出厂第 2 档（1–9 人）同值，删掉该档不改变多数人的到手比例。
COMMISSION_DEFAULT_RATIO_BP = 2000

#: 功能开关组的界面文案：佣金三行（分档开关 + 试用计入 + 默认比例）+ 9 个功能开关
#: + 运营端二次验证 + 凭据回显 + 6 个实采开关 = 20 行。二验是**单层全局 boolean**
#: （不是 9 个 ``FUSION_ENABLE_*`` 那种模块层 + 用户层双层开关），文案里写明「全局」「仅限运营端」，
#: 页面上按同一组控件展示。凭据回显从原来的「日志与审计」分组并进来：它仍是一项可读写开关，
#: 键名与默认值不变，读它的业务判断（``echo_enabled``）一处没动。
#: 实采开关的文案一律照抄 ``fusion/config/registry.py`` 里各自 ``_item(...)`` 的描述原文。
SWITCH_LABELS: Dict[str, Tuple[str, str]] = {
    COMMISSION_TIERS_KEY: ("启用分档规则", "佣金规则页的分档规则开关，保存值即页面生效值"),
    COMMISSION_TRIAL_COUNTED_KEY: ("免费试用计入佣金档位", "试用期内的订单是否计入有效推广人数与档位；默认关闭，不产生佣金"),
    COMMISSION_DEFAULT_RATIO_KEY: ("兜底佣金比例（无 1-9 人档时使用）", "分档关闭、或规则页没有 1-9 人这一段档位时按此比例结算，万分比"),
    "FUSION_ENABLE_PICKER": ("选股中心", "每日选股与筛选条件执行结果展示"),
    "FUSION_ENABLE_LONGHUBANG": ("龙虎榜", "每日龙虎榜数据与上榜个股解读"),
    "FUSION_ENABLE_SECTOR": ("板块轮动", "板块资金与轮动强度矩阵"),
    "FUSION_ENABLE_MACRO": ("宏观周期", "宏观经济指标与周期阶段"),
    "FUSION_ENABLE_NEWSFLOW": ("新闻中心", "多平台新闻聚合与情绪分析"),
    "FUSION_ENABLE_MONITOR": ("盯盘中心", "实时盯盘与条件提醒"),
    "FUSION_ENABLE_BATCH": ("批量分析", "批量提交多标的分析任务"),
    "FUSION_ENABLE_TRADING": ("实盘交易", "实盘下单与持仓同步"),
    "FUSION_AUTO_EXECUTE": ("自动执行", "条件单自动执行（高风险）"),
    "FUSION_ADMIN_TOTP_REQUIRED": (
        "运营端二次验证",
        "全局强制开关（单层全局 boolean，无用户级那一层）：关闭后运营端登录不再要求动态码，已绑定的账号也跳过；仅限运营端",
    ),
    "FUSION_CREDENTIAL_ECHO": (
        "凭据回显",
        "运营端：是否允许界面回显凭据明文；默认关闭，只显示掩码。",
    ),
    "FUSION_NEWS_LIVE": ("新闻实采", "开启后真实抓取各平台公开热榜接口；关闭时只回占位、不发任何外部请求。"),
    "FUSION_SECTOR_LIVE": ("板块实采", "开启后真实拉取板块行情；关闭时不发任何外部请求。"),
    "FUSION_MARKET_LIVE": ("市场情绪实采", "开启后真实拉取行情计算情绪；关闭时只回占位。"),
    "FUSION_MACRO_LIVE": ("宏观实采", "开启后真实抓取统计局数据；关闭时只回占位"),
    "FUSION_MONITOR_LIVE": ("盯盘实采", "开启后按 tick 拉取实时行情判定触发条件；关闭时不取行情"),
    "FUSION_ACTIVITY_LIVE": ("资金活跃度实采", "开启后真实拉取涨跌停、融资融券与换手率；关闭时不发任何外部请求。"),
}

SMTP_HOST_KEYS = ("MAIL_HOST", "MAIL_SERVER", "SMTP_HOST")
SMTP_PORT_KEYS = ("MAIL_PORT", "SMTP_PORT")
SMTP_FROM_KEYS = ("MAIL_FROM", "SMTP_FROM")
SMTP_USER_KEYS = ("MAIL_USER", "MAIL_USERNAME", "SMTP_USER")
SMTP_PASS_KEYS = ("MAIL_PASS", "MAIL_PASSWORD", "SMTP_PASSWORD")
SMTP_SSL_KEYS = ("MAIL_SSL", "MAIL_STARTTLS")

#: 发送链路按资源名取 SMTP 六项（发信主机 / 端口 / 登录账号 / 口令 / 发件人 / 加密方式）：
#: 每个名字对应一组别名，与通知分组邮件通道那六个配置项的 ``aliases`` 同源（见 ``SMTP_ITEMS``）。
#: 三个发信点（登录验证码 / 投稿邮件 / 通知通道）都走这里，不许再各抄一份字面量别名——
#: 抄出来的三份一旦有一份漏了别名，就又是一处「页面能存、发送不读」。
#:
#: 运营告警的投递对象不在这张表里：由运行期从运营账号表现取（启用状态的运营人员 + 超管），
#: 配置页上没有可手填的投递目标项。
#:
#: ``ssl`` 那一组是**发送链路**的读序（``MAIL_SSL`` 是配置页写入的键，``MAIL_SSL_TLS``
#: 是旧版部署的环境变量名），与 ``MAIL_SSL`` 这一项在配置页上的别名（``MAIL_SSL`` /
#: ``MAIL_STARTTLS``）不是同一张表：后者管「加密方式」这**一项**怎么取值，前者管发信时
#: 怎么判 SSL。两张表各管一件事，不合并。
SMTP_ALIAS_GROUPS: Dict[str, Tuple[str, ...]] = {
    "host": SMTP_HOST_KEYS,
    "port": SMTP_PORT_KEYS,
    "user": SMTP_USER_KEYS,
    "password": SMTP_PASS_KEYS,
    "sender": SMTP_FROM_KEYS,
    "ssl": ("MAIL_SSL", "MAIL_SSL_TLS"),
    "starttls": ("MAIL_STARTTLS", "SMTP_TLS"),
}

SSL_OPTIONS = ("SSL", "STARTTLS", "不加密")


def _options(*values: str) -> List[Dict[str, str]]:
    return [{"value": value, "label": value} for value in values]


#: 券商下拉的选项：值取枚举键（写库、记日志都用它），显示名取声明里的 ``label``。
BROKER_OPTIONS: List[Dict[str, str]] = [
    {"value": key, "label": spec["label"]} for key, spec in BROKERS.items()
]

#: 龙虎榜「数据供应商链」这一项：值是逗号分隔的 provider 名，第一条即主源。
#: 候选按运行期注册表现取；旧的主源 / 降级源链两键仍保留在接口层做存量兼容，
#: 但组内不再作为独立可编辑项下发，由链在保存时写回。
PROVIDER_OPTION_KEYS: Tuple[str, ...] = (
    LONGHUBANG_CHAIN_KEY,
    LONGHUBANG_PRIMARY_KEY,
    LONGHUBANG_FALLBACKS_KEY,
)

#: provider 名 → 中文显示名（裁定表第 18 行）。只负责翻译，**不参与候选排序**：
#: 候选顺序由 ``build_registry().list_names()`` 决定，这里多一个键少一个键都不影响选项集合。
PROVIDER_LABELS: Dict[str, str] = {
    "lhb_exchange": "交易所官方",
    "lhb_akshare": "AKShare",
    "lhb_tushare": "TuShare",
}


def provider_chain_options() -> List[Dict[str, str]]:
    """龙虎榜链的候选：运行期注册了什么 provider 就只允许填什么。

    候选问的是「注册表里有哪些 provider」，不是「某条链眼下取什么值」，所以只认
    ``build_registry().list_names()``。``load_chain()`` / ``DEFAULT_CHAIN`` 是**链的取值**，
    拿它当候选来源会漏掉 provider：``DEFAULT_CHAIN`` 是 ``lhb_akshare,lhb_tushare``，
    不含运行期出厂主源 ``lhb_exchange``——选项里没有它，运营就选不回出厂那条链。
    """
    from fusion.longhubang import fetch as lhb_fetch

    try:
        names = lhb_fetch.build_registry().list_names()
    except Exception as exc:  # noqa: BLE001 - 注册表建不出来不能连累整页配置：降级为「没有候选」
        LOGGER.warning("龙虎榜适配器注册表建不出来，链候选按空处理：%s", exc)
        return []
    return [{"value": name, "label": PROVIDER_LABELS.get(name, name)} for name in names]


def _provider_options(key: str) -> List[Dict[str, str]]:
    """龙虎榜三个链键的候选：每次现取注册表；主源额外给一个「不使用主源」的空值。"""
    options = provider_chain_options()
    if str(key) == LONGHUBANG_PRIMARY_KEY:
        return [{"value": "", "label": "不使用主源"}, *options]
    return options


def _option_values(spec: Mapping[str, Any]) -> List[str]:
    """一项的合法取值：链类键现取注册表，其余读声明里的 options。"""
    key = str(spec.get("key") or "")
    if key in PROVIDER_OPTION_KEYS:
        return [str(option.get("value")) for option in _provider_options(key)]
    return [str(option.get("value")) for option in spec.get("options") or []]


def _sms(
    key: str,
    label: str,
    type_: str = "text",
    options: Sequence[str] = (),
    secret: bool = False,
    description: str = "",
) -> Dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "type": type_,
        "options": _options(*options),
        "secret": secret,
        "default": "",
        "description": description,
        "aliases": (key,),
    }


#: 订阅到期禁用清单的默认值：与运行期判定共用同一份常量（``admin.readonly_capabilities``），
#: 界面上显示的就是真正生效的默认清单，不抄第二份。
DEFAULT_READONLY_DISABLED: Tuple[str, ...] = readonly_capabilities.DEFAULT_DISABLED

#: ``unavailable`` 是整份注册表统一的「不可配置」口径：读路径带理由、写路径一律拒收
#: （``save_group`` 报 400、``import_payload`` 回列），不留「界面置灰但接口照收」这条暗路。
#: 券商两项只登记「用哪家」与「客户端目录」：实盘走本地 ``xtquant``，没有 HTTP 端点，
#: 也没有接口 Key / Secret 可填，故不设凭据位。它们归「券商通道」组（系统参数分区）。
#: 「订阅到期禁用清单」归「免费期配额」组（业务参数分区）。
#: 短信七项与邮箱六项都不在这里：它们分别是通知分组第五路（sms）与邮件通道的参数，
#: 见 ``NOTIFY_EXTRA_ITEMS``。
EXTRA_ITEMS: Tuple[Dict[str, Any], ...] = (
    {
        "key": "BROKER_NAME",
        "label": "券商",
        "type": "select",
        "secret": False,
        "default": DEFAULT_BROKER,
        "options": BROKER_OPTIONS,
        "description": "实盘通道走哪家券商；固定枚举，只能选已对接的通道，没有手填项。",
        "aliases": ("BROKER_NAME",),
    },
    {
        "key": "BROKER_BASE_URL",
        "label": "客户端数据目录",
        "type": "text",
        "secret": False,
        # 出厂值是空串，不取 ``BROKERS`` 里那一格：这一格留空的意思就是「按客户端默认目录查找」。
        # 出厂值一旦是个目录名（相对路径 ``userdata_mini`` 更是如此），运营不动这一格保存一次，
        # 它就原样落库、再被当成目录传给 xtquant，落到哪台机器上都不一样。
        # 典型目录那句提示仍由券商声明的 ``description`` 承担——占位符是占位符，配置值是配置值。
        "default": "",
        "description": BROKERS[DEFAULT_BROKER]["description"],
        "aliases": ("BROKER_BASE_URL",),
    },
    {
        "key": "READONLY_DISABLED_CAPABILITIES",
        "label": "订阅到期禁用清单",
        "type": "text",
        "secret": False,
        "default": ",".join(DEFAULT_READONLY_DISABLED),
        "description": (
            "用户订阅到期后转入只读引导的能力名，逗号分隔（也接受 JSON 数组）；"
            "可选：dashboard / tracking-board / analysis / reports / portfolio / settings / "
            "picker / longhubang / sector / macro / news-flow / monitor / trading / backtest / "
            "review / portfolio-jobs / feedback / invite / wallet / realname / subscription。"
            "留空表示一项都不禁用，保存后下一页请求即生效。"
        ),
        "aliases": ("READONLY_DISABLED_CAPABILITIES", "readonly_disabled_capabilities"),
    },
)

#: 代理IP配置四项：只落 ``fusion_config`` 库表，不读环境变量（取值由代理池的拉取任务消费）。
#: 密钥项走密文通道，接口只回掩码，日志不打印明文。
PROXY_ITEMS: Tuple[Dict[str, Any], ...] = (
    {
        "key": "PROXY_ENABLED",
        "label": "启用代理IP",
        "type": "boolean",
        "secret": False,
        "default": "false",
        "description": "关闭时即使填了拉取地址也一律直连，且不触发代理拉取任务。",
        "aliases": ("PROXY_ENABLED",),
    },
    {
        "key": "PROXY_API_URL",
        "label": "代理服务拉取地址",
        "type": "text",
        "secret": False,
        "default": "",
        "description": "服务商提供的取 IP 接口；返回纯文本或 JSON 皆可。",
        "aliases": ("PROXY_API_URL",),
    },
    {
        "key": "PROXY_API_KEY",
        "label": "代理服务密钥",
        "type": "text",
        "secret": True,
        "default": "",
        "description": "调用代理服务接口所需的 Key；按密钥存储，不在日志打印明文。",
        "aliases": ("PROXY_API_KEY",),
    },
    {
        "key": "PROXY_FETCH_INTERVAL",
        "label": "代理拉取间隔（秒）",
        "type": "text",
        "secret": False,
        "default": "300",
        "description": "到点拉一批进池，旧的一批整批替换。",
        "aliases": ("PROXY_FETCH_INTERVAL",),
    },
)

#: 短信通道的参数（通知分组第五路 sms）：服务商 / 两个 AccessKey / 签名 / 两个模板 ID / 腾讯云 SdkAppId。
#: 发送实现在 ``fusion/adapters/notify_router.py``；凭据缺省即「未配置」，写入口径与同组其它项一致。
SMS_ITEMS: Tuple[Dict[str, Any], ...] = (
    _sms(
        "SMS_PROVIDER",
        "服务商",
        "select",
        ("阿里云", "腾讯云", "华为云", "不启用"),
        description="短信服务商；SdkAppId（腾讯云）只有腾讯云需要填写。",
    ),
    _sms("SMS_ACCESS_KEY_ID", "AccessKey ID", secret=True),
    _sms("SMS_ACCESS_KEY_SECRET", "AccessKey Secret", secret=True),
    _sms("SMS_SIGN_NAME", "短信签名"),
    _sms("SMS_TEMPLATE_CODE", "验证码模板 ID"),
    _sms("SMS_TEMPLATE_ALERT", "告警模板 ID"),
    _sms(
        "SMS_SDK_APP_ID",
        "SdkAppId（腾讯云）",
        description="腾讯云 SendSms 必填的 SmsSdkAppId；阿里云、华为云不用填。",
    ),
)

#: 邮件通道的参数（通知分组邮件一路）：服务器 / 端口 / 加密方式 / 发件邮箱 / 登录账号 / 登录口令。
#: 验证码发信与告警发信读的都是这一份值；凭据缺省即「未配置」，写入口径与同组其它项一致。
SMTP_ITEMS: Tuple[Dict[str, Any], ...] = (
    {
        "key": "MAIL_HOST",
        "label": "SMTP 服务器",
        "type": "text",
        "secret": False,
        "default": "",
        "description": "邮件服务器地址；按 MAIL_HOST / MAIL_SERVER / SMTP_HOST 顺序回退。",
        "aliases": SMTP_HOST_KEYS,
    },
    {
        "key": "MAIL_PORT",
        "label": "端口",
        "type": "integer",
        "secret": False,
        "default": "587",
        "min": 1,
        "max": 65535,
        "description": "SMTP 端口，默认 587；465 按 SSL 处理。",
        "aliases": SMTP_PORT_KEYS,
    },
    {
        "key": "MAIL_SSL",
        "label": "加密方式",
        "type": "select",
        "secret": False,
        "default": "STARTTLS",
        "options": _options(*SSL_OPTIONS),
        "description": "SSL 优先；端口 465 自动按 SSL 处理。写库时同时维护 MAIL_SSL 与 MAIL_STARTTLS。",
        "aliases": SMTP_SSL_KEYS,
    },
    {
        "key": "MAIL_FROM",
        "label": "发件邮箱",
        "type": "text",
        "secret": False,
        "default": "",
        "description": "留空时回退到登录账号。",
        "aliases": SMTP_FROM_KEYS,
    },
    {
        "key": "MAIL_USER",
        "label": "登录账号",
        "type": "text",
        "secret": False,
        "default": "",
        "description": "SMTP 登录账号。",
        "aliases": SMTP_USER_KEYS,
    },
    {
        "key": "MAIL_PASS",
        "label": "登录口令",
        "type": "password",
        "secret": True,
        "default": "",
        "description": "SMTP 登录口令，加密入库并按键回退 MAIL_PASS / MAIL_PASSWORD / SMTP_PASSWORD。",
        "aliases": SMTP_PASS_KEYS,
    },
)

#: 通知分组里不由融合注册表声明的项：第五路开关 + 短信七项 + 邮件六项。
#: 键名前缀与其它四路一致；开关落 ``fusion_config`` 覆盖层，与 ``FUSION_NOTIFY_*_ENABLED`` 同口径。
NOTIFY_EXTRA_ITEMS: Tuple[Dict[str, Any], ...] = (
    {
        "key": "FUSION_NOTIFY_SMS_ENABLED",
        "label": "短信",
        "type": "boolean",
        "secret": False,
        "default": "false",
        "description": "短信通道的逐通道开关；五路单开互斥，开一路即关其余四路。短信发送实现已接入，参数在本卡下方配置。",
        "aliases": ("FUSION_NOTIFY_SMS_ENABLED",),
    },
    *SMS_ITEMS,
    *SMTP_ITEMS,
)

#: 开关类配置项的声明：注册表里没有的非融合键在这里补类型（布尔），
#: 值仍落 ``fusion_config`` 覆盖层，写入路径与其它开关完全一致。
SWITCH_EXTRAS: Tuple[Dict[str, Any], ...] = (
    {
        "key": COMMISSION_TIERS_KEY,
        "label": "启用分档规则",
        "type": "boolean",
        "secret": False,
        "default": "true",
        "description": "佣金规则页「启用分档规则」的保存值；关闭时统一按「兜底佣金比例」结算。",
        "aliases": (COMMISSION_TIERS_KEY,),
    },
    {
        "key": COMMISSION_TRIAL_COUNTED_KEY,
        "label": "免费试用计入佣金档位",
        "type": "boolean",
        "secret": False,
        "default": "false",
        "description": "试用期内的订单是否计入有效推广人数与佣金档位；默认关闭，开关本身不产生佣金。",
        "aliases": (COMMISSION_TRIAL_COUNTED_KEY,),
    },
    {
        "key": COMMISSION_DEFAULT_RATIO_KEY,
        "label": "兜底佣金比例（无 1-9 人档时使用）",
        "type": "integer",
        "secret": False,
        "default": str(COMMISSION_DEFAULT_RATIO_BP),
        "min": 0,
        "max": 10000,
        "description": "分档关闭、或规则页没有 1-9 人这一段档位时统一按此比例结算；万分比，2000 表示 20%。",
        "aliases": (COMMISSION_DEFAULT_RATIO_KEY,),
    },
)

#: 分组：组内顺序即界面顺序。
GROUPS: Tuple[Dict[str, Any], ...] = (
    {
        "key": "datasource",
        "label": "数据源凭据与参数",
        "hint": "多源冗余 · 失败自动降级",
        "kind": "credentials",
        "section": "system",
        "order": 20,
        "keys": (
            "TA_VLM_API_KEY",
            "FUSION_TUSHARE_TOKEN",
            "FUSION_WENCAI_COOKIE",
            "FUSION_TDX_ENDPOINT",
            "FUSION_FETCH_TIMEOUT_SEC",
            "FUSION_SPOT_CACHE_TTL_SEC",
            "FUSION_AUTO_FAILOVER",
            "FUSION_MARKET_ARBR_SYMBOL",
            "FUSION_MARKET_INDEX_SYMBOL",
            "FUSION_SENTIMENT_FLOW_WEIGHT",
            "FUSION_SENTIMENT_PLATFORM_WEIGHT",
            "FUSION_SENTIMENT_KEYWORD_WEIGHT",
        ),
    },
    {
        "key": "model",
        "label": "平台兜底模型接入",
        "hint": "系统兜底模型 · 保存即生效",
        "kind": "model",
        "section": "system",
        "order": 10,
        "keys": (
            "TA_LLM_PROVIDER",
            "TA_BASE_URL",
            "TA_LLM_QUICK",
            "TA_LLM_DEEP",
            "TA_API_KEY",
        ),
    },
    {
        "key": "proxy",
        "label": "代理IP配置",
        "hint": "东财 / 问财降级时防封 · 关闭即直连",
        "kind": "credentials",
        "section": "system",
        "order": 30,
        "keys": tuple(item["key"] for item in PROXY_ITEMS),
    },
    {
        "key": "broker",
        "label": "券商通道",
        "hint": "实盘走哪家券商 · 客户端数据目录",
        "kind": "business",
        "section": "system",
        "order": 40,
        "keys": ("BROKER_NAME", "BROKER_BASE_URL"),
    },
    {
        "key": "switches",
        "label": "功能开关",
        "hint": "运营层总闸 · 出厂默认开启，自动执行出厂关闭",
        "kind": "switches",
        "section": "switches",
        "order": 10,
        "keys": tuple(SWITCH_LABELS),
    },
    {
        "key": "quota",
        "label": "免费期配额",
        "hint": "注册后 N 天内按日限额 · 配自有 Key 不受限",
        "kind": "quota",
        "section": "business_params",
        "order": 40,
        "keys": (
            "FUSION_FREE_TRIAL_DAYS",
            "FUSION_FREE_ANALYSIS_HOURLY",
            "FUSION_FREE_PICKER_HOURLY",
            "FUSION_FREE_ANALYSIS_DAILY",
            "FUSION_FREE_PICKER_DAILY",
            "READONLY_DISABLED_CAPABILITIES",
        ),
    },
    {
        "key": "notify",
        "label": "通知通道与告警策略",
        "hint": "按告警等级分发",
        "kind": "notify",
        "section": "business_params",
        "order": 30,
        "keys": (
            # 统一名单只留读兼容：运行期仍认它，界面上不再渲染成多选项、也不作为写入入口；
            # 页面写入只看下面五个逐通道开关（单开互斥）。
            "FUSION_NOTIFY_CHANNELS",
            "FUSION_NOTIFY_EMAIL_ENABLED",
            "FUSION_NOTIFY_WECOM_ENABLED",
            "FUSION_NOTIFY_WECOM_WEBHOOK",
            "FUSION_NOTIFY_DINGTALK_ENABLED",
            "FUSION_DINGTALK_WEBHOOK",
            "FUSION_DINGTALK_KEYWORD",
            "FUSION_NOTIFY_FEISHU_ENABLED",
            "FUSION_FEISHU_WEBHOOK",
            "FUSION_NOTIFY_SMS_ENABLED",
            "SMS_PROVIDER",
            "SMS_ACCESS_KEY_ID",
            "SMS_ACCESS_KEY_SECRET",
            "SMS_SIGN_NAME",
            "SMS_TEMPLATE_CODE",
            "SMS_TEMPLATE_ALERT",
            "SMS_SDK_APP_ID",
            "MAIL_HOST",
            "MAIL_PORT",
            "MAIL_SSL",
            "MAIL_FROM",
            "MAIL_USER",
            "MAIL_PASS",
            "FUSION_NOTIFY_TIMEOUT_SEC",
        ),
    },
    {
        "key": "polling",
        "label": "采集与轮询参数",
        "hint": "轮询间隔 · 重试策略 · 平台轮换",
        "kind": "polling",
        "section": "business_params",
        "order": 50,
        "keys": (
            "FUSION_NEWS_INTERVAL_SEC",
            "FUSION_NEWS_ITEMS_PER_PLATFORM",
            "FUSION_MONITOR_INTERVAL_SEC",
            "FUSION_MACRO_RETRIES",
            "FUSION_MACRO_RETRY_DELAY_SEC",
            "FUSION_MACRO_FORECAST",
            "FUSION_MARKET_ARBR_PERIOD",
        ),
    },
    {
        "key": "trading",
        "label": "交易与风控",
        "hint": "运行模式 · 金额与笔数上限",
        "kind": "trading",
        "section": "business_params",
        "order": 60,
        "keys": (
            "FUSION_TRADE_MODE",
            "FUSION_TRADE_MAX_ORDER",
            "FUSION_TRADE_MAX_DAILY",
            "FUSION_AUTO_POSITION_SIZE_PCT_MAX",
            "FUSION_AUTO_DAILY_ORDER_LIMIT",
        ),
    },
    {
        "key": "data_chain",
        "label": "数据源降级链",
        "hint": "全项目唯一链入口：各字段只取自己支持的源，按本表顺序尝试",
        "kind": "datasource",
        "section": "suppliers",
        "order": 5,
        "keys": (DATA_CHAIN_KEY,),
    },
    {
        "key": "longhubang",
        "label": "龙虎榜",
        "hint": "席位数据供应商链与取数条数",
        "kind": "datasource",
        "section": "suppliers",
        "order": 10,
        # 链已收敛到「数据源降级链」卡；本卡只留业务参数。
        "keys": ("FUSION_LONGHUBANG_TOP_N",),
    },
    {
        "key": "sector",
        "label": "板块轮动",
        "hint": "板块数据供应商链与取数条数",
        "kind": "datasource",
        "section": "suppliers",
        "order": 20,
        # 链已收敛到「数据源降级链」卡；本卡只留业务参数。
        "keys": ("FUSION_SECTOR_TOP_N",),
    },
    {
        "key": "macro",
        "label": "宏观周期",
        "hint": "主源与降级链 · 宏观数据新鲜度",
        "kind": "datasource",
        "section": "suppliers",
        "order": 30,
        # 链已收敛到「数据源降级链」卡；旧两键仍保留在 API 里做存量兼容。
        "keys": ("FUSION_MACRO_STALE_DAYS",),
    },
    {
        "key": "monitor",
        "label": "盯盘与择时",
        "hint": "分钟级轮询的交易时段窗口",
        "kind": "datasource",
        "section": "business_params",
        "order": 70,
        "keys": ("FUSION_MONITOR_SESSION",),
    },
    {
        "key": "site",
        "label": "站点与链接",
        "hint": "站点根地址 · 只影响外发链接（邀请链接）拼接",
        "kind": "credentials",
        "section": "business_params",
        "order": 20,
        "keys": ("FUSION_SITE_URL",),
    },
)


def _as_bool(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if not text:
        return default
    return text in ("1", "true", "yes", "on")


def _raw(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    return str(value)


#: 模型接入四键在 ``registry.model_config_values()`` 里的字段名。
_MODEL_DISPLAY_FIELD: Dict[str, str] = {
    "TA_LLM_PROVIDER": "preset",
    "TA_BASE_URL": "base_url",
    "TA_LLM_QUICK": "quick_think_llm",
    "TA_LLM_DEEP": "deep_think_llm",
}


def _registry():
    from fusion.config import registry

    return registry


def _spec_from_registry(key: str) -> Dict[str, Any]:
    """注册表里已声明的键直接取元数据，避免运营端再抄一份标签与取值范围。"""
    spec = _registry().item(key) or {}
    label = spec.get("label", key)
    description = spec.get("description", "")
    if key in SWITCH_LABELS:
        label, description = SWITCH_LABELS[key]
    return {
        "key": key,
        "label": label,
        "type": spec.get("type", "text"),
        "secret": bool(spec.get("secret", False)),
        "default": spec.get("default", ""),
        "description": description,
        "min": spec.get("min"),
        "max": spec.get("max"),
        "options": _options(*(spec.get("options") or ())),
        "readonly": bool(spec.get("readonly", False)),
        # 注册表里标了「不可配置」的项（如板块数据供应商链）把标记与理由原样带上来：
        # 页面据此灰显并展示理由，写入口径由 ``save_group`` / ``import_payload`` 拒收。
        "unavailable": bool(spec.get("unavailable", False)),
        "unavailable_reason": spec.get("unavailable_reason"),
        "aliases": (key,),
    }


_ITEM_CACHE: Optional[Dict[str, Dict[str, Any]]] = None


def item_specs() -> Dict[str, Dict[str, Any]]:
    """全部配置项的元数据（组内顺序固定）；键集合由组声明决定。"""
    global _ITEM_CACHE
    if _ITEM_CACHE is not None:
        return _ITEM_CACHE
    extras = {
        item["key"]: dict(item)
        for item in EXTRA_ITEMS + PROXY_ITEMS + NOTIFY_EXTRA_ITEMS + SWITCH_EXTRAS
    }
    specs: Dict[str, Dict[str, Any]] = {}
    for group in GROUPS:
        for key in group["keys"]:
            specs[key] = extras.get(key) or _spec_from_registry(key)
    _ITEM_CACHE = specs
    return specs


def item_spec(key: str) -> Optional[Dict[str, Any]]:
    return item_specs().get(str(key))


def group_spec(group_key: str) -> Dict[str, Any]:
    for group in GROUPS:
        if group["key"] == str(group_key):
            return group
    raise NotFound("配置分组不存在")


def secret_keys() -> Tuple[str, ...]:
    return tuple(key for key, spec in item_specs().items() if spec.get("secret"))


def _pending(key: str) -> bool:
    return key in _registry().PENDING_EFFECT_KEYS


def _nonsecret_values(engine: Any) -> Dict[str, str]:
    return _registry().load_overrides(engine)


def nonsecret_value(key: str, engine: Any = None) -> Any:
    """某一非密项的当前取值：覆盖层有值就用覆盖层，否则用声明的出厂默认值，类型按声明收口。"""
    spec = item_specs().get(str(key))
    if spec is None:
        raise NotFound("配置项不存在")
    raw = _nonsecret_values(engine).get(str(key))
    if raw is None or str(raw).strip() == "":
        raw = _raw(spec.get("default"))
    return _coerce(spec, raw)


def _secret_values(engine: Any) -> Dict[str, str]:
    """读密文项：只有本组声明为 secret 的键才去 admin_config 取，取不到即未配置。"""
    from api.services import auth_service

    prefix = SECRET_PREFIX
    rows = store.config_get_many(prefix, engine=engine)
    values: Dict[str, str] = {}
    for name, cipher in rows.items():
        key = name[len(prefix):] if name.startswith(prefix) else name
        if key not in item_specs():
            continue
        values[key] = auth_service.decrypt_secret(cipher) or ""
    return values


def _values_from(model_values: Mapping[str, Any], engine: Any) -> Dict[str, Any]:
    """按声明类型给出每项的最终取值（密文项已解密，仅供内部与导出前的过滤使用）。

    模型接入四项走注册表的系统层口径（库里 > .env > 默认值），页面显示的就是运行期取值；
    这一份快照由调用方递进来，函数里不再另读一次库——原因与取值必须出自同一个 ``model_config_values()``。
    """
    nonsecret = _nonsecret_values(engine)
    secrets = _secret_values(engine)
    out: Dict[str, Any] = {}
    for key, spec in item_specs().items():
        if spec.get("secret"):
            out[key] = secrets.get(key, "")
            continue
        if key == MACRO_CHAIN_KEY:
            # 新键没配过时由旧的主源 / 降级链合成：存量值不必先跑迁移脚本才能上屏
            out[key] = _coerce(spec, macro_chain_value(nonsecret))
            continue
        if key == LONGHUBANG_CHAIN_KEY:
            # 同上：旧的主源 / 降级链也能被这条有序链读出
            out[key] = _coerce(spec, longhubang_chain_value(nonsecret))
            continue
        if key in _MODEL_DISPLAY_FIELD:
            out[key] = model_values[_MODEL_DISPLAY_FIELD[key]]
            continue
        raw = ""
        for name in spec.get("aliases") or (key,):
            candidate = nonsecret.get(name)
            if candidate is not None and str(candidate).strip() != "":
                raw = str(candidate)
                break
        if raw == "":
            raw = _raw(spec.get("default"))
        out[key] = _coerce(spec, raw)
    out["MAIL_SSL"] = _smtp_encryption(out, nonsecret)
    return out


class _Snapshot(NamedTuple):
    """一次取值的两半：全部分组的 ``values`` + Base URL 那一项的读路径原因 ``base_url_problem``。

    两半只能一起给：分开读会让同一个响应里出现「有值但未配置」「值非空却没有原因」这种自相矛盾组合。
    """

    values: Dict[str, Any]
    base_url_problem: Optional[str]


def read_snapshot(engine: Any = None) -> _Snapshot:
    """一次取值：``model_config_values()`` 只读一次，Base URL 的原因与那些值出自同一次库读。

    库快照的口径（库里 > .env > 默认值）仍只有注册表一处实现；这里只负责把它的两半一起交出去。
    """
    model_values = _registry().model_config_values(engine)
    return _Snapshot(_values_from(model_values, engine), model_values.get("base_url_problem"))


def resolved(engine: Any = None) -> Dict[str, Any]:
    """按声明类型给出每项的最终取值：``read_snapshot()`` 的取值那一半。"""
    return read_snapshot(engine).values


def smtp_value(name: str, default: str = "") -> str:
    """按别名组读一项 SMTP 取值：运营端配置中心落库值优先，库内密文读不到即未配置。

    取值只有一处实现（``fusion.config.runtime.runtime_value``）：运营端密文行 →
    ``fusion_config`` 覆盖层 → *default*；不读环境变量。这里不复制那三层，只把
    「资源名 → 别名组」这张表钉在配置中心里，让三个发信点读同一份口径。

    空串一律算未配置（与配置页「空串即未配置、按默认值展示」同口径），三个发信点
    不再各有一套空值语义：页面把某项清空后，值会落成空串，若把空串当显式取值，
    读到的就是空串而不是下一层，等于把「清空」读成「配成空值」。
    """
    try:
        keys = SMTP_ALIAS_GROUPS[name]
    except KeyError:
        raise KeyError(f"未知的 SMTP 取值名：{name}") from None
    return runtime_value(keys, default)


def _smtp_encryption(values: Mapping[str, Any], nonsecret: Mapping[str, Any]) -> str:
    """加密方式的读口径：SSL 优先，端口 465 自动判 SSL，其余按 STARTTLS 默认开。"""
    ssl_raw = nonsecret.get("MAIL_SSL")
    starttls_raw = nonsecret.get("MAIL_STARTTLS")
    try:
        port = int(values.get("MAIL_PORT") or 0)
    except (TypeError, ValueError):
        port = 0
    if _as_bool(ssl_raw, False) or port == 465:
        return "SSL"
    if starttls_raw is None or str(starttls_raw).strip() == "":
        return "STARTTLS"
    return "STARTTLS" if _as_bool(starttls_raw, True) else "不加密"


def _coerce(spec: Mapping[str, Any], raw: Any) -> Any:
    type_ = spec.get("type")
    if type_ == "boolean":
        return _as_bool(raw, False)
    if type_ == "integer":
        try:
            return int(float(str(raw).strip())) if str(raw).strip() else spec.get("default")
        except (TypeError, ValueError):
            return spec.get("default")
    if type_ == "number":
        try:
            return float(str(raw).strip()) if str(raw).strip() else spec.get("default")
        except (TypeError, ValueError):
            return spec.get("default")
    return "" if raw is None else str(raw)


def _base_url_locked(values: Mapping[str, Any]) -> bool:
    """预设厂商的 Base URL 只读；只有「自定义 OpenAI 兼容」可编辑。"""
    return not _registry().editable_base_url(values.get("TA_LLM_PROVIDER"))


def _base_url_problem_of(key: str, snapshot: _Snapshot) -> Optional[str]:
    """Base URL 这一项的读路径原因：与运行期同一份 ``base_url_problem()``，不另造判据。

    取的是调用方递进来的那份快照上的原因，不再自己读一次库：同一次取值里的 ``value`` 与
    ``readonly`` 必须和这个原因对得上。只有「自定义 OpenAI 兼容」那一支可能产出原因
    （存量非法值被读成未配置时）；没有问题就是 ``None``——对外结构里给 null，不给空串，
    合法地址不会恒挂一条空原因。非 Base URL 项一律不查，也不带这个键。
    """
    if str(key) != "TA_BASE_URL":
        return None
    return snapshot.base_url_problem


def _configured_of(secret: bool, current: Any, base_url_problem: Optional[str]) -> Optional[bool]:
    """``configured`` 的口径：密文项看库里有没有值，Base URL 项看生效地址可不可用，其余非密项不适用。

    Base URL 被读成「未配置」时 ``value`` 已是空串，这里再明确给 False：
    页面不必自己猜空串是「没填」还是「填了但不合法」。
    """
    if secret:
        return bool(str(current or "").strip())
    if base_url_problem is not None:
        return False
    return None


def public_item(key: str, engine: Any = None, snapshot: Optional[_Snapshot] = None) -> Dict[str, Any]:
    """对外的单项结构：密文项一律掩码，非密项给当前值，Base URL 另带读路径原因。

    ``value`` / ``configured`` / ``readonly`` / ``base_url_problem`` 四者全部取自同一个快照：
    取值来自 ``snapshot.values``，原因来自同一次 ``model_config_values()`` 的另半边。
    以前那个「裸 values 映射 + 另起一次库读」的入参已去掉——它允许两半各说各话
    （调用方的值已换、库还没换时，就会出现「有值但未配置」或「值非空却没有原因」）。
    """
    spec = item_specs()[key]
    snap = snapshot if snapshot is not None else read_snapshot(engine)
    current_values = snap.values
    current = current_values.get(key)
    # 链键的候选每次现取运行期注册表，不进 ``item_specs()`` 那份缓存：
    # 缓存的是一份进程级快照，某一次取不到候选（注册表临时建不出来）就会把它冻在空值上，
    # 此后这一项在整个进程生命周期里都没有候选可用
    options = _provider_options(str(key)) if str(key) in PROVIDER_OPTION_KEYS else spec.get("options")
    secret = bool(spec.get("secret"))
    # 密文项一律给掩码：未配置也是掩码，是否已配置由 ``configured`` 表达，界面上不出现空格子。
    shown = MASK if secret else ("" if current is None else current)
    base_url_problem = _base_url_problem_of(key, snap)
    return {
        "key": key,
        "label": spec.get("label", key),
        "type": spec.get("type", "text"),
        "secret": secret,
        "value": shown,
        "configured": _configured_of(secret, current, base_url_problem),
        "description": spec.get("description", ""),
        "options": list(options or []),
        "min": spec.get("min"),
        "max": spec.get("max"),
        "pending": _pending(key),
        "readonly": bool(spec.get("readonly", False)) or (str(key) == "TA_BASE_URL" and _base_url_locked(current_values)),
        "unavailable": bool(spec.get("unavailable", False)),
        "unavailable_reason": spec.get("unavailable_reason"),
        # 读路径的拒绝原因：只有 Base URL 这一项带，没问题时是 None（不挂空串）
        **({"base_url_problem": base_url_problem} if str(key) == "TA_BASE_URL" else {}),
        "aliases": list(spec.get("aliases") or (key,)),
        "default": _raw(spec.get("default")),
    }


def public_group(group_key: str, engine: Any = None) -> Dict[str, Any]:
    """一个分组下所有项：整组共用一次取值，各项之间不会出现「你读这份、我读那份」。"""
    group = group_spec(group_key)
    snap = read_snapshot(engine)
    section = str(group.get("section") or "")
    return {
        "key": group["key"],
        "label": group["label"],
        "hint": group["hint"],
        "kind": group["kind"],
        # 分区只决定导航与页内顺序；保存单元仍是这一层的组 key，不随分区合并而改变。
        "section": section,
        "section_label": SECTION_LABELS.get(section, section),
        "order": group.get("order"),
        "items": [public_item(key, snapshot=snap) for key in group["keys"]],
    }


def public_groups(engine: Any = None) -> List[Dict[str, Any]]:
    return [public_group(key, engine) for key in GROUP_ORDER]


def echo_enabled(engine: Any = None) -> bool:
    """凭据回显开关：读运行期配置（覆盖层 + 声明式默认值），默认关闭。"""
    return bool(resolved(engine).get("FUSION_CREDENTIAL_ECHO"))


def updated_at(engine: Any = None) -> Optional[str]:
    return _registry().latest_updated_at(engine)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def payload(engine: Any = None) -> Dict[str, Any]:
    """配置中心首页结构：分组 + 掩码占位 + 回显开关 + 密文项计数。"""
    return {
        "groups": public_groups(engine),
        "masked": MASK,
        "echo_enabled": echo_enabled(engine),
        "secret_count": len(secret_keys()),
        "updated_at": updated_at(engine),
    }


TRUTHY = ("1", "true", "yes", "on")
FALSY = ("0", "false", "no", "off")


def _normalize(spec: Mapping[str, Any], raw: Any) -> str:
    """按声明类型校验并归一化一个非密/密文取值，返回落库用的字符串。"""
    label = spec.get("label") or spec.get("key")
    type_ = spec.get("type", "text")
    text = "" if raw is None else str(raw).strip()
    if type_ == "boolean":
        if isinstance(raw, bool):
            return "true" if raw else "false"
        lowered = text.lower()
        if lowered in TRUTHY:
            return "true"
        if lowered in FALSY:
            return "false"
        raise InvalidPayload(f"「{label}」只能是开启或关闭")
    if type_ == "integer":
        try:
            number = int(float(text))
        except (TypeError, ValueError):
            raise InvalidPayload(f"「{label}」必须是整数") from None
        return str(number)
    if type_ == "number":
        try:
            return str(float(text))
        except (TypeError, ValueError):
            raise InvalidPayload(f"「{label}」必须是数字") from None
    if type_ == "select":
        options = _option_values(spec)
        if text not in options:
            raise InvalidPayload(
                f"「{label}」只能是：" + "、".join(options) + f"；不认识：{text}"
            )
        return text
    # 长度上限放在链类分支之前：链类也要吃同一条上限，不能因为先 split 就绕过去
    if len(text) > 4096:
        raise InvalidPayload(f"「{label}」最多 4096 个字符")
    if spec.get("key") == LONGHUBANG_CHAIN_KEY:
        # 链键声明成 multiselect（前端与公开项都按多选展示），写入口仍用注册表白名单
        # 与「候选为空拒写」的专用文案，不退回通用的「只能是：」拼接。
        return _normalize_provider_names(spec, text)
    if type_ == "multiselect":
        return _normalize_multiselect(spec, text)
    return text


def _normalize_multiselect(spec: Mapping[str, Any], text: str) -> str:
    """多选枚举：值仍是逗号串（与存量格式一致），但每个名字都要在 ``options`` 里。

    去重保序：同一个名字写两遍对判定毫无影响，存两遍只会让界面拿同一项铺两行。
    未知名一律拒收（400），不做「悄悄丢掉再报成功」—— 那正是自由文本留下的坑：
    值存进去了、页面显示成生效，运行期却把它当「不认识的通道」静默丢掉。
    """
    label = spec.get("label") or spec.get("key")
    options = _option_values(spec)
    names: List[str] = []
    for part in text.split(","):
        name = part.strip()
        if name and name not in names:
            names.append(name)
    unknown = [name for name in names if name not in options]
    if unknown:
        raise InvalidPayload(
            f"「{label}」只能是：" + "、".join(options) + "；不认识：" + "、".join(unknown)
        )
    return ",".join(names)


def _normalize_provider_names(spec: Mapping[str, Any], text: str) -> str:
    """龙虎榜整条链的写入口：只收注册表里的 provider 名，空值照收（= 按出厂默认链取数）。

    写错名字必须在写入口拦下来 —— 运行期遇到未注册 provider 只记一条 attempt 就继续，
    不报错、只静默降级，那正是要消灭的行为。同名只留第一次出现：运行期 ``split_names``
    本来就去重，库里存两遍等于存一条读不出来的链。
    """
    label = spec.get("label") or spec.get("key")
    if not text:
        # 清空永远合法：它是「按出厂默认链取数」的那个值，不该被候选缺失挡住
        return ""
    # 候选现取运行期注册表，不读 ``item_specs()`` 那份缓存里的副本：缓存冻住空值就再也不会自愈
    allowed = [str(option.get("value")) for option in provider_chain_options()]
    if not allowed:
        # 注册表给不出候选时按 fail-closed 拒写，不退回「什么都收」——那等于把上面那条行为放回来
        raise InvalidPayload(f"「{label}」的候选供应商为空（适配器注册表没给出 provider），本次不写入")
    names: List[str] = []
    seen: set = set()
    for part in text.split(","):
        name = part.strip()
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    unknown = [name for name in names if name not in allowed]
    if unknown:
        raise InvalidPayload(
            f"「{label}」的供应商名不可手填，只能是：" + "、".join(allowed)
            + "；不认识：" + "、".join(unknown)
        )
    return ",".join(names)


def _check_bounds(spec: Mapping[str, Any], text: str) -> None:
    label = spec.get("label") or spec.get("key")
    if spec.get("type") in ("integer", "number") and text != "":
        number = float(text)
        low, high = spec.get("min"), spec.get("max")
        if low is not None and number < float(low):
            raise InvalidPayload(f"「{label}」不得小于 {low}")
        if high is not None and number > float(high):
            raise InvalidPayload(f"「{label}」不得大于 {high}")
    minimum = spec.get("min_length")
    if minimum and text and len(text) < int(minimum):
        raise InvalidPayload(f"「{label}」至少 {minimum} 个字符")


MODEL_GROUP = "model"
BASE_URL_LOCKED = "「Base URL」由厂商预设提供；只有「自定义 OpenAI 兼容」可以手填"
#: 模型接入组的键 → 这一项要判什么。一个常量同时充当两份用途：
#: ① 准入判定用的键集（只改 Key 也是本组的一次保存，不能整组跳过校验，所以 Key 也在里面）；
#: ② 逐项校验的清单（``check_model_settings`` 遍历的就是它）。
#: 判定与校验共用同一份键名，才不会出现「判定算进来了、校验没算」。
MODEL_GROUP_RULES: Dict[str, str] = {
    "TA_LLM_PROVIDER": "preset",
    "TA_BASE_URL": "base_url",
    "TA_LLM_QUICK": "model_name",
    "TA_LLM_DEEP": "model_name",
    # Key 只是「要算进本组」：格式与落库由密文表那条路管，本组不取值
    "TA_API_KEY": "secret",
}
#: 准入判定用的键集合：由上面那份清单派生，没有第二份键名表。
MODEL_GROUP_KEYS: Tuple[str, ...] = tuple(MODEL_GROUP_RULES)
#: 模型名两项：同样从清单里按语义摘出来，不另抄一遍键名。
MODEL_NAME_KEYS: Tuple[str, ...] = tuple(
    key for key, rule in MODEL_GROUP_RULES.items() if rule == "model_name"
)


def model_name_required(key: str) -> InvalidPayload:
    """模型名为空时的统一拒绝：保存与测试连接都从这里取文案。"""
    return InvalidPayload(f"「{item_specs()[key]['label']}」不能为空")

#: 测试连接逐模型给出的两组标签（与用户端 warmup 的 targets 同口径）。
PROBE_TARGETS: Tuple[Tuple[str, str], ...] = (
    ("quick_think_llm", "常规模型 · 轻量任务"),
    ("deep_think_llm", "推理模型 · 复杂任务"),
)
#: 预算用时钟：抽成模块级引用，用例按秒推进即可核对「用尽即不再发起调用」。
_MONOTONIC = time.monotonic
#: 总预算用尽时逐模型回的那句话：说清「没发起调用」，不冒充上游报错。
PROBE_BUDGET_EXHAUSTED = "本次测试连接的总时长预算（{budget} 秒）已用尽，未发起调用"


def _preset_rule(values: Mapping[str, Any], current: Mapping[str, Any], registry: Any) -> Dict[str, Any]:
    """厂商那条：只认九项预设；顺带把该预设的协议与运行期 provider 带出来。"""
    preset_id = str(values.get("TA_LLM_PROVIDER") or current["preset"]).strip()
    spec = registry.preset(preset_id)
    if spec is None:
        raise InvalidPayload(
            "「模型厂商」只能是：" + "、".join(item["id"] for item in registry.provider_presets())
        )
    return spec


def _base_url_rule(values: Mapping[str, Any], current: Mapping[str, Any], engine: Any) -> str:
    """Base URL 那条：可编辑的预设按提交值（或库里原值）判合法性，预设厂商只读。

    预设自己取（``_preset_rule``），不接受调用方传进来的 ``spec``：这一条不再靠
    ``MODEL_GROUP_RULES`` 里「厂商」排在前面这个隐式顺序，单独调用也跑得通，
    厂商值不合法时抛的是可读的 ``InvalidPayload``，不是 ``KeyError``。
    """
    registry = _registry()
    spec = _preset_rule(values, current, registry)
    submitted = str(values.get("TA_BASE_URL", "")).strip()
    if not spec["editable_base_url"]:
        if submitted and submitted.rstrip("/") != str(spec["base_url"]).rstrip("/"):
            raise InvalidPayload(BASE_URL_LOCKED)
        return str(spec["base_url"])
    # 提交了就按提交值判（空串也算非法）；没提交才用库里的原值——
    # model_config_values() 的 base_url 已按当前预设归一（不可编辑的预设填的是预设默认值），
    # 拿它当「库里已存值」会把「从 deepseek 改成自定义」放过去，结果库里没有可用 URL
    candidate = submitted if "TA_BASE_URL" in values else registry.stored_base_url(engine)
    problem = registry.base_url_problem(candidate)
    if problem:
        raise InvalidPayload(problem)
    return candidate


def _model_name_rule(
    key: str,
    values: Mapping[str, Any],
    current: Mapping[str, Any],
    *,
    require_unsubmitted: bool = True,
) -> str:
    """模型名那条：提交了这项就按提交值判（空串照旧报错），没提交按库里生效的取值。

    ``require_unsubmitted=False`` 只给保存侧：2026-11-27 口径 B 之后模型名不再有出厂默认值，
    「库里还没配过名字」是合法状态（真正的闸在发起分析处，未填就 400）。保存侧若仍按
    「生效值为空就拒」判，运维清一把平台 Key（只提交 ``TA_API_KEY``）也会被模型名挡住；
    提交了空名字仍然必须报错——那不是「还没配」，是把名字清空了。
    """
    if key in values:
        candidate = str(values[key] or "").strip()
        if not candidate:
            raise model_name_required(key)
        return candidate
    candidate = str(current[_MODEL_DISPLAY_FIELD[key]]).strip()
    if not candidate and require_unsubmitted:
        raise model_name_required(key)
    return candidate


def check_model_settings(
    values: Mapping[str, Any],
    engine: Any = None,
    *,
    require_unsubmitted_model_names: bool = True,
) -> Dict[str, Any]:
    """模型接入组的唯一校验 + 取名实现：保存与「测试连接」都调这一份，没有第二份。

    逐项校验按 ``MODEL_GROUP_RULES`` 那张清单走：判定用的是哪几个键、校验就覆盖哪几项，
    不存在一份键名表两处抄。返回四项生效值（preset / llm_provider / base_url / 两个模型名）；
    任一条不过就抛 ``InvalidPayload`` —— 校验与取值写在同一个函数里，两条路径对同一个输入
    才会永远报同一句文案。

    ``require_unsubmitted_model_names`` 只差在「没提交模型名、库里也没配过」这一种情形：
    保存侧放行（未配置是合法状态，闸在发起分析处），测试连接侧仍拒（没有名字就无从测）。
    """
    registry = _registry()
    current = registry.model_config_values(engine)
    out: Dict[str, Any] = {}
    spec: Dict[str, Any] = {}
    for key, rule in MODEL_GROUP_RULES.items():
        if rule == "preset":
            spec = _preset_rule(values, current, registry)
            out.update({"preset": spec["id"], "protocol": spec["protocol"], "llm_provider": spec["provider"]})
        elif rule == "base_url":
            out["base_url"] = _base_url_rule(values, current, engine)
        elif rule == "model_name":
            out[_MODEL_DISPLAY_FIELD[key]] = _model_name_rule(
                key, values, current, require_unsubmitted=require_unsubmitted_model_names
            )
    return out


def _check_model_group(values: Mapping[str, Any], engine: Any = None) -> None:
    """保存侧入口：本组没有出现任何键就整组跳过，出现了就交给唯一的那份校验（未配置不算错）。"""
    if not any(str(key) in MODEL_GROUP_KEYS for key in values):
        return
    check_model_settings(values, engine, require_unsubmitted_model_names=False)


def _check_cross_keys(pending: Mapping[str, str], engine: Any = None) -> None:
    """按整份生效取值跑跨项判定；任一条不过就整批拒绝，一项都不写。"""
    registry = _registry()
    from fusion.config import validate

    merged = registry.resolve(engine)
    for key, text in pending.items():
        merged[key] = registry.coerce(registry.item(key) or {}, text)
    errors = validate.check_cross_keys(merged)
    if errors:
        raise InvalidPayload(validate.summarize(errors))


#: 配置写入的唯一串行锁：一次保存在「写库 → 同步运行期」这一段里必须独占。
#: 少了它，两个并发保存会各自读到一份旧快照，后落地的那份把对方刚写的值在内存里改回去
#: （库里是新值、运行期是旧值），这正是 E5 说的那个竞态的写入侧入口。
_WRITE_LOCK = threading.RLock()


def _unavailable_text(spec: Mapping[str, Any]) -> str:
    """不可配置项的拒收文案：标记自带理由时原样带上，缺理由也不留空。"""
    label = spec.get("label") or spec.get("key") or "该项"
    reason = str(spec.get("unavailable_reason") or "").strip() or "该项暂不可配置"
    return f"「{label}」不可配置：{reason}"


def _expand_macro_chain(plain: Dict[str, str]) -> None:
    """新宏观链写库时同步写回旧的「主源 / 降级源链」两键。

    运行期 ``fusion/adapters/chain.py`` 仍按旧两键装配宏观链；只写新键会让页面上的
    有序链变成一条没人读的展示值。空链写回两个空串，表示「不设主源、也不跑降级」。
    """
    if MACRO_CHAIN_KEY not in plain:
        return
    names = [part.strip() for part in plain[MACRO_CHAIN_KEY].split(",") if part.strip()]
    plain[MACRO_PRIMARY_KEY] = names[0] if names else ""
    plain[MACRO_FALLBACKS_KEY] = ",".join(names[1:])


def _expand_longhubang_chain(plain: Dict[str, str]) -> None:
    """龙虎榜链写库时同步写回旧的「主源 / 降级源链」两键。

    运行期 ``fetch.load_source_chain`` 在链键留空时仍按旧两键装配；只写新键会让旧字段
    停在上一版的值。空链的语义与宏观不同：龙虎榜的「空」是**出厂默认链**，所以写回的是
    注册表里的出厂两键，而不是两个空串 —— 旧两键一旦被显式写成空串，``build_chain`` 会
    把「空即沿用」读成「主源和降级都不跑」。
    """
    if LONGHUBANG_CHAIN_KEY not in plain:
        return
    names = [part.strip() for part in plain[LONGHUBANG_CHAIN_KEY].split(",") if part.strip()]
    if not names:
        default_names = longhubang_chain_value({}).split(",")
        plain[LONGHUBANG_PRIMARY_KEY] = default_names[0] if default_names else ""
        plain[LONGHUBANG_FALLBACKS_KEY] = ",".join(default_names[1:])
        return
    plain[LONGHUBANG_PRIMARY_KEY] = names[0]
    plain[LONGHUBANG_FALLBACKS_KEY] = ",".join(names[1:])


def _write_values(
    plain: Mapping[str, str],
    secrets: Mapping[str, str],
    *,
    actor: Optional[str] = None,
    engine: Any = None,
) -> None:
    """落库：密文项进密文表，非密项进覆盖层；整段在写入锁内，运行期同步不会读到旧快照。"""
    from api.services import auth_service

    # plain 里出现凭据键时整批拒收，不进入后续写入。
    secret_names = set(secret_keys())
    leaked = sorted(key for key in plain if is_secret(key) or key in secret_names)
    if leaked:
        raise HTTPException(
            status_code=400,
            detail="凭据项必须走密文通道，不得写入覆盖层：" + "、".join(leaked),
        )

    with _WRITE_LOCK:
        for key, text in secrets.items():
            store.config_set(
                SECRET_PREFIX + key,
                auth_service.encrypt_secret(text) if text else "",
                secret=True,
                actor=actor,
                engine=engine,
            )
        if plain:
            _registry().save_overrides(plain, engine=engine)
            _refresh_runtime()
        else:
            _invalidate_runtime_cache()
        # 只改了密文项（如模型 Key）时也要把系统层同步进运行期默认配置
        _sync_model_runtime(engine)


def _sync_model_runtime(engine: Any = None) -> None:
    """把系统层模型接写进 ``DEFAULT_CONFIG``：保存即生效，不重启容器。"""
    try:
        _registry().sync_runtime_defaults(engine)
    except Exception as exc:  # noqa: BLE001 - 库里密文解不开时不影响本次写入结果，读取侧会显式报错
        LOGGER.warning("系统模型接入同步失败（本次写入已生效）：%s", exc)


def _refresh_runtime() -> None:
    """非密项落到 fusion_config 覆盖层后刷新一次运行期快照，下一页请求即按新值生效。"""
    _invalidate_runtime_cache()
    try:
        from fusion.config.loader import reload_config

        reload_config()
    except Exception:  # noqa: BLE001 - 刷新失败不影响本次写入结果，下一次读会重新加载
        pass


def _invalidate_runtime_cache() -> None:
    """让运行期取值缓存立刻作废；失效失败只影响生效延迟，不影响本次写入结果。"""
    try:
        from fusion.config import runtime

        runtime.invalidate_cache()
    except Exception as exc:  # noqa: BLE001 - 降级不静默：留一条 warning 供排查
        LOGGER.warning("运行期配置缓存失效失败，改值将在缓存到期后生效：%s", exc)


def save_group(
    group_key: str,
    values: Mapping[str, Any],
    *,
    actor: Optional[str] = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """按组批量写入：掩码占位符表示不改该项，其余逐项校验后落库。"""
    group = group_spec(group_key)
    allowed = set(group["keys"])
    unknown = sorted(str(key) for key in values if str(key) not in allowed)
    if unknown:
        raise InvalidPayload("不属于该分组的配置项：" + "、".join(unknown))

    plain: Dict[str, str] = {}
    secrets: Dict[str, str] = {}
    skipped: List[str] = []
    for key, raw in values.items():
        spec = item_specs()[str(key)]
        if isinstance(raw, str) and raw == MASK:
            skipped.append(str(key))
            continue
        if spec.get("readonly"):
            raise InvalidPayload(f"「{spec.get('label')}」是只读项，不能写入")
        # 标了不可配置的项一律拒收：这类键配了也不生效（如板块取数链写死两个槽位），
        # 收下再存进覆盖层等于「假装接受后丢弃」，页面还会把它显示成一个生效中的设置。
        if spec.get("unavailable"):
            raise InvalidPayload(_unavailable_text(spec))
        if str(key) == "MAIL_SSL":
            choice = _normalize(spec, raw)
            plain["MAIL_SSL"] = "true" if choice == "SSL" else "false"
            plain["MAIL_STARTTLS"] = "true" if choice == "STARTTLS" else "false"
            continue
        text = _normalize(spec, raw)
        _check_bounds(spec, text)
        if spec.get("secret"):
            secrets[str(key)] = text
            continue
        plain[str(key)] = text

    _expand_macro_chain(plain)
    _expand_longhubang_chain(plain)
    _check_model_group({**plain, **secrets}, engine)
    _check_cross_keys({**plain, **secrets}, engine)
    _write_values(plain, secrets, actor=actor, engine=engine)
    return {
        "saved": len(plain) + len(secrets),
        "skipped": sorted(skipped),
        "saved_keys": sorted(list(plain) + list(secrets)),
        "group": public_group(group_key, engine),
    }


def reveal(key: str, engine: Any = None) -> Dict[str, Any]:
    """解密回显单项明文；调用方负责判定权限与回显开关，并写审计。"""
    spec = item_spec(key)
    if spec is None:
        raise NotFound("配置项不存在")
    if not spec.get("secret"):
        raise InvalidPayload("该项不是凭据，读取分组即可拿到当前值")
    value = _secret_values(engine).get(str(key), "")
    if not value:
        raise NotFound("该项尚未配置凭据")
    return {"key": str(key), "label": spec.get("label", key), "value": value}


# ─── 模型接入：运行期同步、取值与连通性自检 ─────────────────


def model_access(engine: Any = None) -> Dict[str, Any]:
    """模型接入取值（唯一口径在注册表里）；库里密文解不开时在这里显式报错。"""
    return _registry().model_access(engine)


def provider_presets() -> List[Dict[str, Any]]:
    """九个厂商预设（真源在注册表）：运营端下发给页面用，页面不另存一份。"""
    return _registry().provider_presets()


def model_runtime_layer(engine: Any = None, *, skip_key: bool = False) -> Dict[str, Any]:
    """运行期默认配置的系统层覆盖；``skip_key=True`` 表示用户自带 Key，不碰库里密文。"""
    return _registry().model_runtime_layer(engine, skip_key=skip_key)


def probe_settings(values: Mapping[str, Any] = None, engine: Any = None) -> Dict[str, Any]:
    """把「表单当前值 + 库里已有值」合成一次测试连接用的取值（不写库）。

    厂商 / Base URL / 模型名的校验一律交给 ``check_model_settings``：与保存同一份实现、
    同一句文案，内网地址在**发起任何外呼之前**就被拒（这里负责的是取值，不是第二套校验）。
    """
    registry = _registry()
    submitted = dict(values or {})
    settings = check_model_settings(submitted, engine)
    raw_key = submitted.get("TA_API_KEY")
    if isinstance(raw_key, str) and raw_key != MASK:
        # Key 只在这一条分支里解析：提交了就按提交值（空串在保存侧等于「清除 Key」，
        # 测试连接不能一边说成功、一边把旧 Key 拿去测）；没提交才回落到库里的密文 → .env。
        # TA_BASE_URL 与两个模型名不在这条分支里：它们由 check_model_settings 各自的规则解析
        # （同样是「提交了按提交值、没提交按库里生效值」，但那是另一份实现，不共用这一段代码）。
        api_key = raw_key.strip()
        if not api_key:
            raise ModelKeyMissing(registry.KEY_MISSING)
        source = "form"
    else:
        api_key, source = registry.system_model_key(engine)
    return {**settings, "api_key": api_key, "api_key_source": source}


def error_text_of(exc: BaseException) -> str:
    """错误原文：SDK 的原文照抄，再补一层根因（如 Connection refused），不吞、不改写。"""
    text = str(exc).strip() or "unknown error"
    details = []
    current: Any = exc
    for _ in range(4):
        cause = getattr(current, "__cause__", None)
        if cause is None or cause is current:
            break
        detail = str(cause).strip()
        if detail and detail not in text and detail not in details:
            details.append(detail)
        current = cause
    return f"{text}（{' / '.join(details)}）" if details else text


def http_status_of(exc: BaseException) -> Optional[int]:
    """从 SDK 异常里摘出 HTTP 状态码；连接类错误没有状态码，返回 None。"""
    current: Any = exc
    for _ in range(4):
        for name in ("status_code", "http_status", "code"):
            value = getattr(current, name, None)
            if isinstance(value, int):
                return value
        following = getattr(current, "__cause__", None) or getattr(current, "response", None)
        if following is None or following is current:
            return None
        current = following
    return None


def probe_model(
    values: Mapping[str, Any] = None,
    *,
    prompt: str = "你好",
    timeout: float = 60.0,
    budget: Optional[float] = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """用当前表单值各发一次最小调用：逐模型回响应摘要 / HTTP 状态码 / 错误原文；不写库。

    ``budget`` 是两个模型**共用**的总时长：按墙钟算剩余额度，剩余额度不到 1 秒就当已用尽、不再发起调用，
    否则用剩余额度当本次超时 —— 两次调用的超时加起来不会超过一份预算，不会再叠成「两个 60 秒」。
    单次调用自己的超时只是提示，SDK 超出它多少不在这里兜（这条在改动前就存在，一次调用也一样）。
    """
    from tradingagents.llm_clients.factory import create_llm_client

    settings = probe_settings(values, engine=engine)
    started = _MONOTONIC()
    results: List[Dict[str, Any]] = []
    for field, label in PROBE_TARGETS:
        model = settings[field]
        entry: Dict[str, Any] = {
            "model": model,
            "targets": [label],
            "content": None,
            "error": None,
            "http_status": None,
        }
        remaining = None if budget is None else budget - (_MONOTONIC() - started)
        # 剩余额度不到 1 秒已是不可用的余量：既不发起调用，也不用下限把它抬回去
        # （抬成 1 秒会让总时长越过预算，正是这条预算要拦的那个叠加）
        if remaining is not None and remaining < 1.0:
            entry["error"] = PROBE_BUDGET_EXHAUSTED.format(budget=budget)
            results.append(entry)
            continue
        call_timeout = timeout if remaining is None else min(timeout, remaining)
        try:
            client = create_llm_client(
                provider=settings["llm_provider"],
                model=model,
                base_url=settings["base_url"] or None,
                api_key=settings["api_key"],
                timeout=call_timeout,
                max_retries=0,
            )
            response = client.get_llm().invoke(prompt)
            raw = response if isinstance(response, str) else getattr(response, "content", str(response))
            entry["content"] = str(raw).strip() or "<empty>"
            entry["http_status"] = 200
        except Exception as exc:  # noqa: BLE001 - 失败必须如实回给页面，不吞异常
            entry["error"] = error_text_of(exc)
            entry["http_status"] = http_status_of(exc)
        results.append(entry)
    return {
        "prompt": prompt,
        "preset": settings["preset"],
        "protocol": settings["protocol"],
        "provider": settings["llm_provider"],
        "base_url": settings["base_url"],
        "api_key_source": settings["api_key_source"],
        "results": results,
    }


def export_payload(engine: Any = None) -> Dict[str, Any]:
    """导出内容：只包含非密项，密文项一个都不进去。"""
    values = resolved(engine)
    groups: Dict[str, Dict[str, Any]] = {}
    excluded = 0
    for group in GROUPS:
        bucket: Dict[str, Any] = {}
        for key in group["keys"]:
            if item_specs()[key].get("secret"):
                excluded += 1
                continue
            bucket[key] = values.get(key)
        groups[group["key"]] = bucket
    return {
        "format": "ta-config/v1",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "groups": groups,
        "keys": sum(len(bucket) for bucket in groups.values()),
        "excluded_secrets": excluded,
    }


def export_content(engine: Any = None) -> Tuple[str, Dict[str, Any]]:
    body = export_payload(engine)
    return json.dumps(body, ensure_ascii=False, indent=2, sort_keys=True), body


def export_file_name(moment: Optional[datetime] = None) -> str:
    return f"ta-config-{(moment or datetime.now(timezone.utc)).strftime('%Y%m%d')}.json"


def _flatten(content: Any) -> Tuple[Dict[str, Any], List[str]]:
    """把导入内容摊平成 {key: value}；认不出的键原样回列，不静默丢弃。"""
    if not isinstance(content, dict):
        raise InvalidPayload("导入内容必须是 JSON 对象")
    groups = content.get("groups")
    pairs: Dict[str, Any] = {}
    if isinstance(groups, dict):
        for bucket in groups.values():
            if isinstance(bucket, dict):
                pairs.update({str(key): value for key, value in bucket.items()})
    for key, value in content.items():
        if key in ("groups", "format", "exported_at", "keys", "excluded_secrets"):
            continue
        pairs[str(key)] = value
    known = item_specs()
    ignored = sorted(key for key in pairs if key not in known)
    return {key: value for key, value in pairs.items() if key in known}, ignored


def import_payload(
    content: Any,
    *,
    actor: Optional[str] = None,
    engine: Any = None,
) -> Dict[str, Any]:
    """导入配置：按项落库，掩码占位符与未知键跳过并回列。"""
    pairs, ignored = _flatten(content)
    plain: Dict[str, str] = {}
    secrets: Dict[str, str] = {}
    skipped: List[str] = []
    for key, raw in pairs.items():
        spec = item_specs()[key]
        if isinstance(raw, str) and raw == MASK:
            skipped.append(key)
            continue
        if spec.get("readonly"):
            raise InvalidPayload(f"「{spec.get('label')}」是只读项，不能写入")
        # 不可配置项不写库，但要回列：一份整包导出里带着这类键，不能因为一项下架就整包失败。
        if spec.get("unavailable"):
            skipped.append(key)
            continue
        if key == "MAIL_SSL":
            choice = _normalize(spec, raw)
            plain["MAIL_SSL"] = "true" if choice == "SSL" else "false"
            plain["MAIL_STARTTLS"] = "true" if choice == "STARTTLS" else "false"
            continue
        text = _normalize(spec, raw)
        _check_bounds(spec, text)
        if spec.get("secret"):
            secrets[key] = text
            continue
        plain[key] = text
    _expand_macro_chain(plain)
    _expand_longhubang_chain(plain)
    _check_model_group({**plain, **secrets}, engine)
    _check_cross_keys({**plain, **secrets}, engine)
    _write_values(plain, secrets, actor=actor, engine=engine)
    return {
        "saved": len(plain) + len(secrets),
        "skipped": sorted(skipped),
        "ignored": ignored,
        "groups": public_groups(engine),
    }


__all__ = [
    "COMMISSION_DEFAULT_RATIO_BP",
    "COMMISSION_DEFAULT_RATIO_KEY",
    "COMMISSION_TIERS_KEY",
    "COMMISSION_TRIAL_COUNTED_KEY",
    "GROUPS",
    "GROUP_ORDER",
    "MASK",
    "ModelAccessError",
    "ModelKeyDecryptError",
    "ModelKeyMissing",
    "SECRET_PREFIX",
    "SMTP_ALIAS_GROUPS",
    "SMTP_HOST_KEYS",
    "SSL_OPTIONS",
    "nonsecret_value",
    "echo_enabled",
    "export_content",
    "export_file_name",
    "export_payload",
    "group_spec",
    "import_payload",
    "item_spec",
    "item_specs",
    "model_access",
    "model_runtime_layer",
    "now_iso",
    "payload",
    "public_group",
    "public_groups",
    "public_item",
    "provider_presets",
    "probe_model",
    "probe_settings",
    "read_snapshot",
    "resolved",
    "reveal",
    "save_group",
    "secret_keys",
    "smtp_value",
    "updated_at",
]