"""融合配置项声明式注册：默认值、类型、必填与凭据标记都在这里声明。

取值顺序按层分开写，一个键只走其中一条，不存在第二处口径：
普通项 ``resolve()``：``fusion_config`` 覆盖层 > 本文件默认值（凭据不读覆盖层，也不读环境变量）；
模型接入四项 ``model_config_values()``：库里覆盖层 > .env > 声明默认值（保存即生效要求库里的优先）；
系统兜底 Key 与其余凭据 ``decrypt_secret()``：只认 ``admin_config`` 的 ``sysconfig.<KEY>`` 密文行，
解不开直接报错、不回落环境变量（``.env`` 只留九项启动期基础设施）。
凭据类配置在对外结构里只给掩码，前端拿不到明文。
"""

from __future__ import annotations

import ipaddress
import logging
import os
import threading
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Tuple, Union
from urllib.parse import urlsplit

from fusion.adapters.chain import CHAIN_ORDER, FACTORY_CHAIN

_LOGGER = logging.getLogger(__name__)

TABLE = "fusion_config"

#: 覆盖层的读列：``key`` 是 MySQL 保留字，拼语句前一律加反引号。
OVERRIDE_COLUMNS: Tuple[str, ...] = ("key", "value")

#: 凭据掩码；前端提交该值表示「不修改」。
MASK = "\u2022" * 8

DDL: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_config (
        id         INTEGER NOT NULL AUTO_INCREMENT,
        `key`      VARCHAR(191) NOT NULL,
        `value`    TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (id),
        UNIQUE (`key`)
    )
    """,
)

#: 页面分组顺序；``readonly`` 的组只展示不改写。
GROUPS: Tuple[Dict[str, Any], ...] = (
    {"key": "model", "label": "模型接入", "hint": "运营端维护系统兜底模型 · 保存即生效", "readonly": False},
    {
        "key": "data",
        "label": "数据源与稳定性",
        "hint": "多源冗余 · 失败自动降级",
        "readonly": False,
        "console": "admin",
    },
    {
        "key": "notify",
        "label": "通知与推送",
        "hint": "按告警等级分发",
        "readonly": False,
        "console": "admin",
    },
    {
        "key": "trading",
        "label": "交易与风控",
        "hint": "运行模式 · 金额与笔数上限",
        "readonly": False,
        "console": "admin",
    },
    {
        "key": "suppliers",
        "label": "数据供应商链",
        "hint": "全项目唯一取数优先序",
        "readonly": False,
        "console": "admin",
    },
    {
        "key": "longhubang",
        "label": "龙虎榜",
        "hint": "席位数据供应商链与取数条数",
        "readonly": False,
        "console": "admin",
    },
    {
        "key": "sector",
        "label": "板块轮动",
        "hint": "板块数据供应商链与取数条数",
        "readonly": False,
        "console": "admin",
    },
    {
        "key": "macro",
        "label": "宏观周期",
        "hint": "宏观数据新鲜度",
        "readonly": False,
        "console": "admin",
    },
    {
        "key": "monitor",
        "label": "盯盘与择时",
        "hint": "分钟级轮询的交易时段窗口",
        "readonly": False,
        "console": "admin",
    },
    {
        "key": "admin",
        "label": "运营端接入",
        "hint": "只归运营控制台，不下发用户端设置页",
        "readonly": False,
        "console": "admin",
    },
    {
        "key": "quota",
        "label": "免费期配额",
        "hint": "注册后 N 天内按日限额 · 配自有 Key 不受限",
        "readonly": False,
        "console": "admin",
    },
    {"key": "switches", "label": "功能开关", "hint": "自动执行默认关闭", "readonly": False},
)

#: 模型接入五项：优先级口径只在 ``model_access()`` 一处实现（用户 Key 在调用方合并，最高优先）。
MODEL_ACCESS_KEYS: Tuple[str, ...] = ("TA_LLM_PROVIDER", "TA_BASE_URL", "TA_LLM_QUICK", "TA_LLM_DEEP")
MODEL_KEY = "TA_API_KEY"

#: 配置键 → ``model_config_values()`` 里的字段名。
_RESOLVE_MODEL_FIELD: Dict[str, str] = {
    "TA_LLM_PROVIDER": "preset",
    "TA_BASE_URL": "base_url",
    "TA_LLM_QUICK": "quick_think_llm",
    "TA_LLM_DEEP": "deep_think_llm",
}

#: 凭据在运营端密文表 ``admin_config`` 里的行名前缀（写入口径见 ``admin/sysconfig.py``）。
SECRET_ROW_PREFIX = "sysconfig."

#: 系统兜底 Key 的落库位置：运营端密文表 ``admin_config`` 的 ``sysconfig.<KEY>`` 行（``is_secret=1``）。
MODEL_KEY_ROW = SECRET_ROW_PREFIX + MODEL_KEY

#: 九个厂商预设：与用户端 ``Settings.tsx`` 的 ``PROVIDER_PRESETS`` 同一张表。
#: 第 9 项是「自定义 OpenAI 兼容」，只有它的 Base URL 允许手填。
MODEL_PROVIDER_PRESETS: Tuple[Dict[str, Any], ...] = (
    {"id": "openai", "label": "OpenAI", "provider": "openai", "base_url": "https://api.openai.com/v1", "protocol": "OpenAI", "editable_base_url": False},
    {"id": "anthropic", "label": "Anthropic", "provider": "anthropic", "base_url": "", "protocol": "Anthropic", "editable_base_url": False},
    {"id": "google", "label": "Google Gemini", "provider": "google", "base_url": "", "protocol": "Google", "editable_base_url": False},
    {"id": "dashscope", "label": "阿里云百炼（DashScope）", "provider": "openai", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "protocol": "OpenAI 兼容", "editable_base_url": False},
    {"id": "deepseek", "label": "DeepSeek", "provider": "openai", "base_url": "https://api.deepseek.com/v1", "protocol": "OpenAI 兼容", "editable_base_url": False},
    {"id": "moonshot", "label": "Moonshot AI（Kimi）", "provider": "openai", "base_url": "https://api.moonshot.cn/v1", "protocol": "OpenAI 兼容", "editable_base_url": False},
    {"id": "zhipu", "label": "智谱 AI", "provider": "openai", "base_url": "https://open.bigmodel.cn/api/paas/v4", "protocol": "OpenAI 兼容", "editable_base_url": False},
    {"id": "siliconflow", "label": "硅基流动", "provider": "openai", "base_url": "https://api.siliconflow.cn/v1", "protocol": "OpenAI 兼容", "editable_base_url": False},
    {"id": "custom-openai", "label": "自定义 OpenAI 兼容", "provider": "openai", "base_url": "", "protocol": "OpenAI 兼容", "editable_base_url": True},
)

#: 模型接入组只读项的取值来源（环境变量名优先，未设置则回落到底座默认配置）。
_BASE_SOURCES: Dict[str, Tuple[str, str]] = {
    "TA_LLM_PROVIDER": ("TA_LLM_PROVIDER", "llm_provider"),
    "TA_BASE_URL": ("TA_BASE_URL", "backend_url"),
    "TA_LLM_QUICK": ("TA_LLM_QUICK", "quick_think_llm"),
    "TA_LLM_DEEP": ("TA_LLM_DEEP", "deep_think_llm"),
    "TA_API_KEY": ("TA_API_KEY", "api_key"),
}


def _item(
    group: str,
    label: str,
    type_: str,
    default: Any,
    description: str,
    frontend_visible: bool = True,
    secret: bool = False,
    **extra: Any,
) -> Dict[str, Any]:
    """声明一个配置项。

    ``frontend_visible=False`` 的项只在后端生效（取值仍来自 .env / 覆盖层），
    不下发用户端表单；是否下发由 ``api/fusion/config.py`` 统一过滤。

    ``secret=True`` 表示凭据：密文只落 ``admin_config`` 的 ``sysconfig.<KEY>`` 行，
    不进 ``fusion_config`` 覆盖层（那张表没有 ``is_secret`` 列），前端只拿得到掩码。
    """
    payload: Dict[str, Any] = {
        "group": group,
        "label": label,
        "type": type_,
        "default": default,
        "description": description,
        "required": False,
        "secret": bool(secret),
        "readonly": False,
        "source": "fusion",
        "frontend_visible": bool(frontend_visible),
    }
    payload.update(extra)
    return payload


#: 龙虎榜 / 宏观的数据供应商链都是「有序多选，首个为主源」。旧的 ``PRIMARY`` /
#: ``FALLBACKS`` 两键仍保留在注册表里（存量取值与旧调用点会用），但运营端只展示一条链，
#: 保存时由链写回旧两键；组内不再把旧两键作为独立可编辑项下发。
LONGHUBANG_CHAIN_KEY = "FUSION_LONGHUBANG_CHAIN"
LONGHUBANG_PRIMARY_KEY = "FUSION_LONGHUBANG_PRIMARY"
LONGHUBANG_FALLBACKS_KEY = "FUSION_LONGHUBANG_FALLBACKS"

MACRO_CHAIN_KEY = "FUSION_MACRO_CHAIN"
MACRO_PRIMARY_KEY = "FUSION_MACRO_PRIMARY"
MACRO_FALLBACKS_KEY = "FUSION_MACRO_FALLBACKS"
#: 宏观取数的四个 provider 名（与 ``fusion/macro/scheduler.py`` 的级序标签同源）。
MACRO_PROVIDER_OPTIONS: Tuple[str, ...] = ("macro_official", "nbs", "astock", "akshare")

#: 全项目唯一取数优先序的配置键：各字段只取自己支持的源，按这条总序尝试。
DATA_CHAIN_KEY = "FUSION_DATA_CHAIN"
#: 候选 = 十位链位名 + 22 个具名源，直接引用 ``chain.py`` 的常量，不另抄源名列表。
#: 链位名与同名具名源（``tencent`` / ``lhb_exchange`` 等）在配置值里是同一个 token，
#: 由 ``expand_tokens`` 按链位展开；两层仍共用同一份来源，不新增配置键。
DATA_CHAIN_OPTIONS: Tuple[str, ...] = CHAIN_ORDER + FACTORY_CHAIN


CONFIG_ITEMS: Dict[str, Dict[str, Any]] = {
    # 模型接入（运营端可写：系统兜底层；用户自己的 Key 仍在 user_llm_configs，优先级最高）
    "TA_LLM_PROVIDER": _item(
        "model", "模型厂商", "select", "openai", "九个厂商预设之一；只有「自定义 OpenAI 兼容」允许手填 Base URL。",
        options=tuple(preset["id"] for preset in MODEL_PROVIDER_PRESETS), source="base",
    ),
    "TA_BASE_URL": _item(
        "model", "Base URL", "text", "", "OpenAI 兼容服务的接入地址；预设厂商由预设提供，只有自定义厂商可编辑。",
        source="base",
    ),
    "TA_LLM_QUICK": _item(
        "model", "常规模型 · 轻量任务", "text", "", "意图识别、条件串解析与 JSON 提取使用。",
        source="base",
    ),
    "TA_LLM_DEEP": _item(
        "model", "推理模型 · 复杂任务", "text", "", "深度分析与多空辩论使用。",
        source="base",
    ),
    "TA_API_KEY": _item(
        "model", "模型 Key", "password", "", "系统兜底 Key：密文入库，已保存时只显示掩码，留空表示保持不变。",
        source="base", secret=True,
    ),
    "TA_VLM_API_KEY": _item(
        "model", "视觉模型 Key", "password", "",
        "持仓截图识别所用的视觉模型 Key：密文入库，已保存时只显示掩码，留空表示保持不变。",
        secret=True,
    ),
    # 数据源与稳定性
    "FUSION_TDX_ENDPOINT": _item(
        "data", "本地行情加速（TDX）", "text", "", "本地行情服务的接入地址，留空表示不启用。",
    ),
    "FUSION_TUSHARE_TOKEN": _item(
        "data", "行情主源凭据（Tushare）", "password", "", "Tushare 令牌，留空表示不启用该源。",
        secret=True, min_length=20,
    ),
    "FUSION_WENCAI_COOKIE": _item(
        "data", "问财选股通道凭据", "password", "", "问财通道 Cookie，留空表示不启用该通道。",
        secret=True, min_length=8,
    ),
    "FUSION_FETCH_TIMEOUT_SEC": _item(
        "data", "单源请求超时（秒）", "integer", 15,
        "直连取数（新闻热榜、腾讯行情）的单次请求最长等待时间；走 akshare 的数据源沿用其内置超时。",
        min=1, max=120,
    ),
    "FUSION_EASTMONEY_MIN_INTERVAL_SEC": _item(
        "data", "东财最小请求间隔（秒）", "number", 1.0,
        "东方财富同一来源串行请求的最小间隔；该源共用风控面，调小会被封 IP。", min=0.2, max=30,
    ),
    "FUSION_EASTMONEY_JITTER_SEC": _item(
        "data", "东财抖动上限（秒）", "number", 0.3,
        "在最小间隔之上叠加的随机抖动，避免固定节拍被识别。", min=0, max=5,
    ),
    "FUSION_SPOT_CACHE_TTL_SEC": _item(
        "data", "现价表缓存有效期（秒）", "integer", 180, "全市场现价表的复用时长，过期才重新取数。",
        min=60, max=3600,
    ),
    "FUSION_MACRO_RETRIES": _item(
        "data", "失败自动重试次数", "integer", 3, "取数失败后的重试次数。",
        min=0, max=10,
    ),
    "FUSION_MACRO_RETRY_DELAY_SEC": _item(
        "data", "重试间隔（秒）", "number", 2, "两次重试之间的等待时间。",
        min=0, max=60,
    ),
    "FUSION_NEWS_INTERVAL_SEC": _item(
        "data", "平台请求间隔（秒）", "number", 0.8, "23 平台逐家采集的限流间隔。",
        min=0, max=10,
    ),
    "FUSION_NEWS_ITEMS_PER_PLATFORM": _item(
        "data", "单平台采集条数", "integer", 50, "每个平台每轮最多保留的条目数。",
        min=1, max=500,
    ),
    "FUSION_MONITOR_INTERVAL_SEC": _item(
        "data", "分钟级刷新间隔（秒）", "integer", 60, "盯盘轮询的最短间隔。",
        min=10, max=600,
    ),
    "FUSION_MARKET_ARBR_SYMBOL": _item(
        "data", "ARBR 标的", "text", "510300", "计算人气意愿指标所用的宽基标的代码。",
        min_length=6,
    ),
    "FUSION_MARKET_ARBR_PERIOD": _item(
        "data", "ARBR 周期（日）", "integer", 26, "AR 与 BR 的统计窗口长度。",
        min=5, max=120,
    ),
    "FUSION_MARKET_INDEX_SYMBOL": _item(
        "data", "大盘指数代码", "text", "000001", "大盘情绪取用的指数代码。",
        min_length=6,
    ),
    "FUSION_SENTIMENT_FLOW_WEIGHT": _item(
        "data", "情绪因子 · 流量规模（%）", "integer", 40, "三因子合成里流量规模项的权重。",
        min=0, max=100,
    ),
    "FUSION_SENTIMENT_PLATFORM_WEIGHT": _item(
        "data", "情绪因子 · 财经活跃度（%）", "integer", 30, "三因子合成里财经平台活跃度项的权重。",
        min=0, max=100,
    ),
    "FUSION_SENTIMENT_KEYWORD_WEIGHT": _item(
        "data", "情绪因子 · 关键词（%）", "integer", 30, "三因子合成里关键词覆盖项的权重。",
        min=0, max=100,
    ),
    # 通知与推送
    # 通道是**集合**语义（顺序不影响判定），所以用多选而不是链式：值仍是逗号串（不动存量格式），
    # 但只认下面这四个名字，写侧按白名单拒收未知名——自由文本存进去，运行期只会把它当
    # 「不认识的通道」静默丢掉，页面上却显示成一个生效中的开关。
    "FUSION_NOTIFY_CHANNELS": _item(
        "notify", "启用通道", "multiselect", "email,wecom,dingtalk,feishu",
        "只在这四个通道里多选；未勾选即该通道不开放。",
        options=("email", "wecom", "dingtalk", "feishu"),
    ),
    "FUSION_NOTIFY_EMAIL_ENABLED": _item(
        "notify", "邮件推送", "boolean", False, "开启后告警与定时报告按告警等级发邮件。",
    ),
    # 收件人不落库、也不手填：值等于「订阅有效期内的全部用户」，运行期现取，页面只读展示人数。
    "FUSION_NOTIFY_EMAIL_TO": _item(
        "notify", "收件人", "text", "",
        "收件人 = 订阅有效期内的全部用户，运行期自动取；本项只读，不接收手填邮箱串。",
        readonly=True,
    ),
    "FUSION_NOTIFY_WECOM_ENABLED": _item(
        "notify", "企业微信推送", "boolean", False, "开启后推送企业微信文本消息。",
    ),
    "FUSION_NOTIFY_WECOM_WEBHOOK": _item(
        "notify", "企业微信 Webhook", "password", "", "群机器人回调地址，已保存时只显示掩码。",
        secret=True, min_length=16,
    ),
    "FUSION_NOTIFY_DINGTALK_ENABLED": _item(
        "notify", "钉钉机器人", "boolean", False, "开启后推送钉钉 markdown 消息。",
    ),
    "FUSION_DINGTALK_WEBHOOK": _item(
        "notify", "钉钉机器人 Webhook", "password", "", "群机器人回调地址，已保存时只显示掩码。",
        secret=True, min_length=16,
    ),
    "FUSION_DINGTALK_KEYWORD": _item(
        "notify", "钉钉安全关键词", "text", "", "钉钉机器人安全设置要求的关键词前缀。",
    ),
    "FUSION_NOTIFY_FEISHU_ENABLED": _item(
        "notify", "飞书机器人", "boolean", False, "开启后推送飞书卡片消息。",
    ),
    "FUSION_FEISHU_WEBHOOK": _item(
        "notify", "飞书机器人 Webhook", "password", "", "群机器人回调地址，已保存时只显示掩码。",
        secret=True, min_length=16,
    ),
    "FUSION_NOTIFY_TIMEOUT_SEC": _item(
        "notify", "推送超时（秒）", "integer", 10, "单次推送请求的最长等待时间。",
        min=1, max=120,
    ),
    # 后台功能开关（8 个功能开关未配置即开启；自动执行出厂关闭。只由 fusion_config
    # 覆盖层控制，不下发用户端表单）
    "FUSION_ENABLE_PICKER": _item(
        "switches", "问财选股", "boolean", True, "用自然语言条件串筛选候选池。",
        frontend_visible=False,
    ),
    "FUSION_ENABLE_LONGHUBANG": _item(
        "switches", "龙虎榜席位", "boolean", True, "查看当日活跃席位与净买入排行。",
        frontend_visible=False,
    ),
    "FUSION_ENABLE_SECTOR": _item(
        "switches", "板块轮动", "boolean", True, "板块热力、轮动趋势与资金流向。",
        frontend_visible=False,
    ),
    "FUSION_ENABLE_MACRO": _item(
        "switches", "宏观周期", "boolean", True, "周期阶段定位与宏观指标跟踪。",
        frontend_visible=False,
    ),
    "FUSION_ENABLE_NEWSFLOW": _item(
        "switches", "新闻流量", "boolean", True, "23 平台加权新闻流与情绪热度。",
        frontend_visible=False,
    ),
    "FUSION_ENABLE_MONITOR": _item(
        "switches", "AI 盯盘与告警", "boolean", True, "自定义触发条件并按时间线推送。",
        frontend_visible=False,
    ),
    "FUSION_ENABLE_BATCH": _item(
        "switches", "批量分析", "boolean", True, "对候选池或自选池一次发起多标的分析。",
        frontend_visible=False,
    ),
    "FUSION_ENABLE_TRADING": _item(
        "switches", "实盘交易通道", "boolean", True, "把结论下发到真实交易接口，未配置时视为开启。",
        frontend_visible=False,
    ),
    "FUSION_AUTO_EXECUTE": _item(
        "switches", "自动执行", "boolean", False, "条件命中后自动下单，高危项、未配置时视为关闭。",
        frontend_visible=False,
    ),
    # 运营端二次验证是**单层全局 boolean**，与上面那些「模块层 + 用户层」双层开关不同：
    # 二验没有用户可自选的那一层，关闭即对全部运营账号生效（已绑定的也跳过）。
    # 只由运营端登录读（``api/admin/auth.py``），用户端鉴权路径不读它。
    "FUSION_ADMIN_TOTP_REQUIRED": _item(
        "switches", "运营端二次验证", "boolean", True,
        "运营端登录是否强制二次验证；关闭后已绑定的账号也跳过动态码。仅限运营端。",
        frontend_visible=False,
    ),
    # 实采开关（后台可见可改）：关闭时对应模块只回占位、不发任何外部请求。
    "FUSION_NEWS_LIVE": _item(
        "switches", "新闻实采", "boolean", True,
        "开启后真实抓取各平台公开热榜接口；关闭时只回占位、不发任何外部请求。",
        frontend_visible=True,
    ),
    "FUSION_SECTOR_LIVE": _item(
        "switches", "板块实采", "boolean", True,
        "开启后真实拉取板块行情；关闭时不发任何外部请求。",
        frontend_visible=True,
    ),
    "FUSION_MARKET_LIVE": _item(
        "switches", "市场情绪实采", "boolean", True,
        "开启后真实拉取行情计算情绪；关闭时只回占位。",
        frontend_visible=True,
    ),
    "FUSION_MACRO_LIVE": _item(
        "switches", "宏观实采", "boolean", True,
        "开启后真实抓取统计局数据；关闭时只回占位",
        frontend_visible=True,
    ),
    "FUSION_MONITOR_LIVE": _item(
        "switches", "盯盘实采", "boolean", True,
        "开启后按 tick 拉取实时行情判定触发条件；关闭时不取行情",
        frontend_visible=True,
    ),
    # 资金活跃度实采默认开启（Boss 2026-11-07 定稿）：每日 16:30 的定时同步负责取数，
    # 关闭时不发任何外部请求。
    "FUSION_ACTIVITY_LIVE": _item(
        "switches", "资金活跃度实采", "boolean", True,
        "开启后真实拉取涨跌停、融资融券与换手率；关闭时不发任何外部请求。",
        frontend_visible=True,
    ),
    # 运营层参数（第 6.6 条 · Boss 定 ④ A）：全部入 ``fusion_config``，只归运营端。
    # 逐项都在运营控制台可见可改；用户端设置页既不展示也不接受写入。
    "FUSION_AUTO_FAILOVER": _item(
        "data", "主源失败自动切换备用源", "boolean", True,
        "运营端：行情主源失败时自动降级到备用源，关闭后直接报错。",
    ),
    # 档 A（Boss 2026-11-14 批复 D-5①）：W22 只收口开关状态、不做联动。
    # 宏观页当前没有任何预测数据源，预测算法归二期需求（见 docs/二期需求.md）；
    # 这里标成不可配置：运营端灰显并给出理由，写入口径见 ``fusion/config/validate.py``
    # （标了 ``unavailable`` 的项一律拒收）。
    "FUSION_MACRO_FORECAST": _item(
        "data", "宏观指标预测", "boolean", False,
        "本项暂不生效：宏观页当前没有预测数据，演示与否都不影响页面。",
        unavailable=True,
        unavailable_reason="宏观页当前没有预测数据；预测算法归二期需求，本期不接线",
    ),
    "FUSION_CREDENTIAL_ECHO": _item(
        "data", "凭据回显", "boolean", False,
        "运营端：是否允许界面回显凭据明文；默认关闭，只显示掩码。",
    ),
    # 用户端站点根地址：只用于拼接外发链接（当前是邀请链接），不猜域名。
    "FUSION_SITE_URL": _item(
        "admin", "站点地址", "text", "",
        "用户端站点根地址（形如 https://example.com），用于拼接邀请链接；留空表示不生成邀请链接。",
        frontend_visible=False,
    ),
    # 运营端接入参数：只归运营控制台，不下发用户端设置页（frontend_visible=False）。
    "TA_ADMIN_PATH": _item(
        "admin", "运营端入口路径", "text", "admin",
        "运营端路由前缀，形如 /{值}/api/** 与 /{值}/**；改动后重启生效，无需重新构建前端。",
        frontend_visible=False,
    ),
    "TA_ADMIN_SESSION_HOURS": _item(
        "admin", "运营端登录有效期（小时）", "integer", 8,
        "运营端令牌有效期；与用户端令牌互不通用。", min=1, max=72,
        frontend_visible=False,
    ),
    # 交易与风控（运营端参数：每一条都直接决定下单闸门的判定）
    "FUSION_TRADE_MODE": _item(
        "trading", "运行模式", "select", "sim",
        "sim 模拟盘 / live 实盘；不写 live 一律按模拟盘处理，实盘另需实盘开关同时开启。",
        options=("sim", "live"),
    ),
    "FUSION_TRADE_MAX_ORDER": _item(
        "trading", "单笔金额上限（元）", "number", 500000,
        "单笔委托金额超过此值即拒单。", min=1, max=10000000,
    ),
    "FUSION_TRADE_MAX_DAILY": _item(
        "trading", "日累计金额上限（元）", "number", 500000,
        "按自然日累计的委托金额上限。",
        min=1, max=100000000,
    ),
    "FUSION_AUTO_POSITION_SIZE_PCT_MAX": _item(
        "trading", "单标的仓位上限（%）", "number", 20,
        "自动单超过上限时先截断到上限再下单，不拒单。", min=1, max=100,
    ),
    "FUSION_AUTO_DAILY_ORDER_LIMIT": _item(
        "trading", "日自动下单笔数上限", "integer", 10,
        "当日自动单用满即停，需人工重置后才继续。", min=1, max=10000,
    ),
    # 全项目唯一取数链：运营端只此一个链入口，旧的分模块链键保留给存量运行期。
    "FUSION_DATA_CHAIN": _item(
        "suppliers", "数据供应商总优先序", "multiselect", "",
        "全项目共用的取数优先序：各字段只取自己支持的源，按本表顺序尝试；留空或未配置时沿用出厂优先序。",
        options=DATA_CHAIN_OPTIONS,
    ),
    # 龙虎榜
    "FUSION_LONGHUBANG_CHAIN": _item(
        "longhubang", "数据供应商链", "multiselect", "",
        "按顺序选择供应商，第一个为主源；保存时同步写回「主源」与「降级源链」两个旧键。留空表示按出厂默认链取数。",
    ),
    "FUSION_LONGHUBANG_TOP_N": _item(
        "longhubang", "取数条数", "integer", 20,
        "单次取回的席位条目数，上限 100。", min=1, max=100,
    ),
    # 兼容两键：运行期 ``fetch.load_source_chain`` 仍读它们，存量覆盖值也仍有效。
    # 运营端不单独展示，只由上面那条有序链在保存时写回。
    "FUSION_LONGHUBANG_PRIMARY": _item(
        "longhubang", "主源", "select", "lhb_exchange",
        "主源标识（沪深交易所官方）；留空表示不使用主源，只跑降级链。",
    ),
    "FUSION_LONGHUBANG_FALLBACKS": _item(
        "longhubang", "降级源链", "multiselect", "lhb_akshare,lhb_tushare",
        "按顺序选择降级源；原有 akshare / tushare 定义保留，只标降级。留空表示不跑降级链。",
    ),
    # 板块轮动
    # 档 B（Boss 2026-11-20 拍板）：本项配了完全不生效 —— 取数循环写死
    # ``("sector_board", "sector_flow")`` 两个槽位（``fusion/sector/rotation.py:692``），
    # 从不读 chain；真正的供应商顺序是 ``heat.BOARD_LOADERS`` / ``FLOW_LOADERS``。真接取数链归二期，
    # 这里只把它标成不可配置：运营端灰显并给出理由，写入口径见 ``admin/sysconfig.py`` /
    # ``fusion/config/validate.py``（标了 ``unavailable`` 的项一律拒收）。
    "FUSION_SECTOR_CHAIN": _item(
        "sector", "数据供应商链", "text", "",
        "本项暂不生效：板块取数顺序由内置的供应商链固定，填什么都不影响取数。",
        unavailable=True,
        unavailable_reason="板块行情按 东财→同花顺→新浪、资金流按 东财→同花顺，均不可配置",
    ),
    "FUSION_SECTOR_TOP_N": _item(
        "sector", "取数条数", "integer", 20,
        "单次取回的板块条目数，上限 60。", min=1, max=60,
    ),
    # 宏观周期：运营端只展示一条有序链，首个为主源；保存时同步写回旧的主源 / 降级链两键。
    "FUSION_MACRO_CHAIN": _item(
        "macro", "数据供应商链", "multiselect", "",
        "按顺序选择宏观数据源，第一个为主源；保存时同步写回「主源」与「降级源链」两个旧键。",
        options=MACRO_PROVIDER_OPTIONS,
    ),
    # 兼容两键：旧调用点（``fusion/adapters/chain.py`` 的 build_chain）与存量覆盖值仍读它们。
    # 运营端不单独展示，只由上面那条有序链在保存时写回。
    "FUSION_MACRO_PRIMARY": _item(
        "macro", "主源", "text", "macro_official",
        "主源标识（人民银行 / 统计局 / 中债官方口径）；留空表示只跑降级链。",
    ),
    "FUSION_MACRO_FALLBACKS": _item(
        "macro", "降级源链", "text", "akshare,nbs",
        "逗号分隔的降级顺序；原有 akshare 与统计局直连保留，只标降级。留空表示不跑降级链。",
    ),
    "FUSION_MACRO_STALE_DAYS": _item(
        "macro", "数据过期天数", "integer", 30,
        "数据所属期落后超过此天数即视为过期。", min=1, max=365,
    ),
    # 盯盘与择时
    "FUSION_MONITOR_PRIMARY": _item(
        "monitor", "主源", "text", "monitor_tencent",
        "主源标识（腾讯分钟线 / 当日逐笔）；留空表示只跑降级链。",
    ),
    "FUSION_MONITOR_FALLBACKS": _item(
        "monitor", "降级源链", "text", "tdx,cn_akshare",
        "逗号分隔的降级顺序；原有行情源保留，只标降级。留空表示不跑降级链。",
    ),
    "FUSION_MONITOR_SESSION": _item(
        "monitor", "交易时段窗口", "text", "0915-1130,1300-1500",
        "逗号分隔的 HHMM-HHMM 时段；时段外盯盘只报休市、不取行情。", min_length=1,
    ),
    # 免费期配额（每小时 + 每日两个桶）：只归运营控制台，不下发用户端设置页。
    # 计数对象只有「走系统兜底 Key、免费期内、未订阅」的调用：自带模型 Key 与已订阅用户
    # 完全不受这几项限制，因此五项都不带凭据语义，也不过用户端表单。
    "FUSION_FREE_TRIAL_DAYS": _item(
        "quota", "免费期天数", "integer", 7,
        "注册起这么多天内、且没配自有模型 Key 的调用按日限额；超期后沿用订阅与只读引导口径。",
        min=0, max=365,
    ),
    "FUSION_FREE_ANALYSIS_HOURLY": _item(
        "quota", "智能分析每小时次数", "integer", 1,
        "免费期内每个整点这一小时内最多发起多少次批量分析；与每日额度并存，任一用满即拦，0 表示本小时一次都不放行。",
        min=0, max=100,
    ),
    "FUSION_FREE_PICKER_HOURLY": _item(
        "quota", "智能选股每小时次数", "integer", 1,
        "免费期内每个整点这一小时内最多执行多少次选股；与每日额度并存，任一用满即拦，0 表示本小时一次都不放行。",
        min=0, max=100,
    ),
    "FUSION_FREE_ANALYSIS_DAILY": _item(
        "quota", "智能分析每日次数", "integer", 5,
        "免费期内每天最多发起多少次批量分析；与选股额度各算各的，0 表示当天一次都不放行。",
        min=0, max=1000,
    ),
    "FUSION_FREE_PICKER_DAILY": _item(
        "quota", "智能选股每日次数", "integer", 5,
        "免费期内每天最多执行多少次选股；与分析额度各算各的，0 表示当天一次都不放行。",
        min=0, max=1000,
    ),
}

#: 尚未接入真实消费的配置键：注册进配置表但运行期无人读取。
#: 运营端据此在界面上标注「暂未生效」，避免用户以为改了就会生效。
#: 保留展示、仍可写库（Boss 定 B 方案）；接入消费后从这里删掉即可去掉标注。
#: 注意：``FUSION_FETCH_TIMEOUT_SEC`` 已被取数超时真实消费，不在此列。
#: 只归运营控制台的配置键：用户端设置页既不展示也不接受写入。
ADMIN_ONLY_KEYS: FrozenSet[str] = frozenset(
    key for key, spec in CONFIG_ITEMS.items() if spec.get("group") == "admin"
)

PENDING_EFFECT_KEYS: FrozenSet[str] = frozenset()


def _db() -> Any:
    from fusion import db as fusion_db

    return fusion_db


def item(key: str) -> Optional[Dict[str, Any]]:
    return CONFIG_ITEMS.get(key)


def macro_chain_value(overrides: Mapping[str, Any]) -> str:
    """宏观有序链的取值：新键优先；没有新键时由旧的主源 + 降级链合成。

    只做**读迁移**：库里只存过旧两键时，页面上的新键要能原样读出那条链；
    空串也是显式值（运营清空整条链），所以判「有没有配过」用键是否存在，不看值。
    """
    if MACRO_CHAIN_KEY in overrides:
        return str(overrides.get(MACRO_CHAIN_KEY) or "")
    primary = overrides.get(MACRO_PRIMARY_KEY)
    if primary is None:
        primary = CONFIG_ITEMS[MACRO_PRIMARY_KEY]["default"]
    fallbacks = overrides.get(MACRO_FALLBACKS_KEY)
    if fallbacks is None:
        fallbacks = CONFIG_ITEMS[MACRO_FALLBACKS_KEY]["default"]
    names: List[str] = []
    for raw in (primary, fallbacks):
        for part in str(raw or "").split(","):
            name = part.strip()
            if name and name not in names:
                names.append(name)
    return ",".join(names)


def longhubang_chain_value(overrides: Mapping[str, Any]) -> str:
    """龙虎榜有序链的取值：新键优先；没有新键时由旧的主源 + 降级链合成。

    与 ``macro_chain_value`` 同一口径：库里只存过旧两键时，新链键要能原样读出那条链；
    空串是显式值（运营清空整条链），判「有没有配过」看键是否存在，不看值。
    """
    if LONGHUBANG_CHAIN_KEY in overrides:
        return str(overrides.get(LONGHUBANG_CHAIN_KEY) or "")
    primary = overrides.get(LONGHUBANG_PRIMARY_KEY)
    if primary is None:
        primary = CONFIG_ITEMS[LONGHUBANG_PRIMARY_KEY]["default"]
    fallbacks = overrides.get(LONGHUBANG_FALLBACKS_KEY)
    if fallbacks is None:
        fallbacks = CONFIG_ITEMS[LONGHUBANG_FALLBACKS_KEY]["default"]
    names: List[str] = []
    for raw in (primary, fallbacks):
        for part in str(raw or "").split(","):
            name = part.strip()
            if name and name not in names:
                names.append(name)
    return ",".join(names)


def is_secret(key: str) -> bool:
    return bool(CONFIG_ITEMS.get(key, {}).get("secret"))


def secret_keys() -> List[str]:
    """全部凭据键：密文只落 ``admin_config``，不进覆盖层、不读环境变量。"""
    return [key for key, spec in CONFIG_ITEMS.items() if spec.get("secret")]


def mask_value(value: Any) -> str:
    """非空凭据一律换成掩码，空值保持空串。"""
    if value is None or str(value).strip() == "":
        return ""
    return MASK


def group_of(key: str) -> str:
    return str(CONFIG_ITEMS.get(key, {}).get("group") or "switches")


def keys_of(group: str) -> List[str]:
    return [key for key, spec in CONFIG_ITEMS.items() if spec["group"] == group]


def ensure_schema(engine: Any = None) -> Any:
    return _db().ensure_schema(DDL, engine)


def _as_raw(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    return str(value)


def _coerce(spec: Mapping[str, Any], raw: Any) -> Any:
    """按声明类型还原取值；解析不出来的项退回默认值。"""
    type_ = spec.get("type")
    default = spec.get("default")
    if raw is None:
        return default
    if type_ == "boolean":
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    if type_ == "integer":
        try:
            return int(float(str(raw).strip()))
        except (TypeError, ValueError):
            return default
    if type_ == "number":
        try:
            return float(str(raw).strip())
        except (TypeError, ValueError):
            return default
    return str(raw)


def coerce(spec: Mapping[str, Any], raw: Any) -> Any:
    """按声明类型把原始值还原成运行时类型（供校验层复用）。"""
    return _coerce(spec, raw)


def _base_value(key: str) -> Any:
    env_name, config_name = _BASE_SOURCES[key]
    raw = os.getenv(env_name)
    if raw is not None and str(raw).strip() != "":
        return raw
    try:
        from tradingagents.default_config import DEFAULT_CONFIG

        return DEFAULT_CONFIG.get(config_name, CONFIG_ITEMS[key]["default"])
    except Exception:
        return CONFIG_ITEMS[key]["default"]


def load_overrides(engine: Any = None) -> Dict[str, str]:
    """读取 ``fusion_config`` 覆盖层；表还不存在时按空集合处理。"""
    try:
        ensure_schema(engine)
        database = _db()
        rows = database.fetch_all(
            f"SELECT {database.quote_columns(OVERRIDE_COLUMNS)} FROM {TABLE}", engine=engine
        )
    except Exception:
        return {}
    return {str(row["key"]): "" if row.get("value") is None else str(row["value"]) for row in rows}


def latest_updated_at(engine: Any = None) -> Optional[str]:
    try:
        ensure_schema(engine)
        row = _db().fetch_one(f"SELECT MAX(updated_at) AS updated_at FROM {TABLE}", engine=engine)
    except Exception:
        return None
    return (row or {}).get("updated_at")


def save_overrides(values: Mapping[str, str], engine: Any = None) -> int:
    """按键 upsert，未提交的键保持原值（等价于按行合并）。"""
    ensure_schema(engine)
    database = _db()
    statement = database.upsert_sql(
        TABLE,
        ("key", "value", "updated_at"),
        conflict_columns=("key",),
        update_columns=("value", "updated_at"),
    )
    stamp = database.now_iso()
    for key, value in values.items():
        database.execute(
            statement,
            {"key": key, "value": _as_raw(value), "updated_at": stamp},
            engine=engine,
        )
    return len(values)


def clear_overrides(engine: Any = None) -> int:
    ensure_schema(engine)
    return _db().execute(f"DELETE FROM {TABLE}", engine=engine)


# ─── 模型接入取值：优先级只在这里实现一处 ─────────────────────


class ModelAccessError(RuntimeError):
    """模型接入取值失败；``str(exc)`` 可直接上屏。"""


class ModelKeyMissing(ModelAccessError):
    """库里没有系统兜底 Key。"""


class ModelKeyReadError(ModelKeyMissing):
    """密文表整体读不到（库不可用等）：带上读库失败的原因，不并成「未配置」。"""


class ModelKeyDecryptError(ModelAccessError):
    """库里的密文解不开：显式报错，绝不当成空 Key。"""


KEY_MISSING = "未配置模型 Key：请在 系统配置 · 平台兜底模型接入 填写模型 Key"
KEY_READ_FAILED = "系统模型 Key 读取失败：admin_config 的密文读不出来（{reason}）"
#: Key 来源：库里密文（唯一来源；``.env`` 不再兜底）。
KEY_SOURCE_ADMIN = "admin_config"
KEY_DECRYPT_FAILED = (
    "系统模型 Key 解密失败：admin_config 里的密文无法解开，"
    "请在 系统配置 · 平台兜底模型接入 重新填写模型 Key"
)

PRESET_CUSTOM = "custom-openai"


def provider_presets() -> List[Dict[str, Any]]:
    """九个厂商预设的副本（前端只拿得到 id / label / protocol 这些公开字段）。"""
    return [dict(preset) for preset in MODEL_PROVIDER_PRESETS]


def preset(preset_id: Any) -> Optional[Dict[str, Any]]:
    text = str(preset_id or "").strip()
    for candidate in MODEL_PROVIDER_PRESETS:
        if candidate["id"] == text:
            return dict(candidate)
    return None


def infer_preset(provider: Any, base_url: Any) -> str:
    """按 provider + Base URL 反推预设，与用户端 ``inferPreset`` 同口径。"""
    wanted_provider = str(provider or "").strip().lower()
    wanted_url = str(base_url or "").strip().rstrip("/").lower()
    for candidate in MODEL_PROVIDER_PRESETS:
        if candidate["provider"] != wanted_provider:
            continue
        if not candidate["base_url"] and candidate["id"] != PRESET_CUSTOM:
            return str(candidate["id"])
        if candidate["base_url"].rstrip("/").lower() == wanted_url:
            return str(candidate["id"])
    if wanted_provider == "openai":
        return PRESET_CUSTOM
    return wanted_provider or "openai"


def preset_by_base_url(base_url: Any) -> Optional[Dict[str, Any]]:
    """按 Base URL 反查预设：库里存了九项以外的历史值时，URL 是唯一可靠的线索。"""
    wanted = str(base_url or "").strip().rstrip("/").lower()
    if not wanted:
        return None
    for candidate in MODEL_PROVIDER_PRESETS:
        if str(candidate["base_url"]).rstrip("/").lower() == wanted:
            return dict(candidate)
    return None


def editable_base_url(preset_id: Any) -> bool:
    """预设厂商的 Base URL 由预设提供且只读；只有自定义 OpenAI 兼容可手填。"""
    current = preset(preset_id)
    return bool(current and current["editable_base_url"])


#: 允许把 Base URL 指到内网 / 回环 / 链路本地：默认关闭。
#: 自建网关就在同一内网（10.x / 127.0.0.1）时才显式打开；打开后仍然只认 http(s)。
ALLOW_PRIVATE_ENDPOINT_ENV = "FUSION_LLM_ENDPOINT_ALLOW_PRIVATE"

BASE_URL_INVALID = "「Base URL」必须是 http(s):// 开头的合法地址"
#: 内网 / 回环 / 链路本地的拒绝文案：与「格式不对」分开说，运营才知道该换地址而不是改写法。
BASE_URL_BLOCKED = "「Base URL」不能指向内网、回环或链路本地地址（含云元数据服务）"
#: 库里存着一个不合法的 Base URL（旧数据 / 直接改库）时的读口径说明：按未配置处理，但要说清原因。
BASE_URL_STORED_INVALID = "库里存的「Base URL」不合法，已按未配置处理：{reason}"

#: 点名拦掉的主机名：这些名字只在本机 / 内网解析，外网根本不指这台机器。
#: 云厂商的元数据服务名字（metadata / instance-data）一并列上，它们是 SSRF 最常见的靶子。
_BLOCKED_HOSTS = frozenset({"localhost", "metadata", "instance-data", "metadata.google.internal"})
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")


def private_endpoint_allowed() -> bool:
    """内网端点开关：每次调用现读环境变量，不改进程状态。"""
    return str(os.getenv(ALLOW_PRIVATE_ENDPOINT_ENV) or "").strip().lower() in ("1", "true", "yes", "on")


#: 老式 IPv4 写法最多四段：``127.1`` / ``0x7f.1`` 这类简写表达的仍是同一个地址。
_IPV4_MAX_PARTS = 4


def _legacy_ipv4_octet(part: str) -> int:
    """一段老式 IPv4 写法归一成整数：``0x7f`` 十六进制、``0177`` 八进制、其余十进制。"""
    if part.startswith("0x"):
        return int(part, 16)
    if len(part) > 1 and part.startswith("0"):
        return int(part, 8)
    return int(part, 10)


def literal_host_ip(host: Any) -> Optional[Union[ipaddress.IPv4Address, ipaddress.IPv6Address]]:
    """把主机名归一成真实地址；不是地址形态（真域名）返回 None。

    十进制整数（``2130706433``）、十六进制（``0x7f.0.0.1``）、八进制（``0177.0.0.1``）、
    两段 / 三段简写（``127.1``）与 IPv4-mapped IPv6（``::ffff:127.0.0.1``）都算同一个地址：
    只认点分十进制，等于换个写法就能绕过「不许指内网」这条判定。
    不查 DNS：解析结果随时可改（DNS rebinding），拿它当门禁只会给出一份假的安全感。
    """
    name = str(host or "").strip().strip("[]").rstrip(".").lower()
    if not name:
        return None
    try:
        parsed = ipaddress.ip_address(name)
    except ValueError:
        parsed = None
    if isinstance(parsed, ipaddress.IPv6Address):
        # 映射写法在 IPv6 口径下既不算回环也不算私有，要按内嵌的那个 v4 判
        return parsed.ipv4_mapped or parsed
    if isinstance(parsed, ipaddress.IPv4Address):
        return parsed
    parts = name.split(".")
    if len(parts) > _IPV4_MAX_PARTS:
        return None
    try:
        numbers = [_legacy_ipv4_octet(part) for part in parts]
    except ValueError:
        return None
    if any(number < 0 for number in numbers):
        return None
    if len(numbers) == 1:
        value = numbers[0]
    elif len(numbers) == 2:
        value = (numbers[0] << 24) | numbers[1]
    elif len(numbers) == 3:
        value = (numbers[0] << 24) | (numbers[1] << 16) | numbers[2]
    else:
        value = (numbers[0] << 24) | (numbers[1] << 16) | (numbers[2] << 8) | numbers[3]
    try:
        return ipaddress.IPv4Address(value)
    except ValueError:
        return None


def _blocked_host_problem(host: Any) -> Optional[str]:
    """主机名本身是否落在内网段：地址形态先归一成真地址再判，主机名只拦显式的本机名与内网后缀。

    不查 DNS（见 ``literal_host_ip``）：域名原样放行，只有「这个主机名本身就是个地址」时才判网段。
    """
    name = str(host or "").strip().strip("[]").rstrip(".").lower()
    if not name:
        return BASE_URL_INVALID
    if name in _BLOCKED_HOSTS or name.endswith(_BLOCKED_HOST_SUFFIXES):
        return BASE_URL_BLOCKED
    address = literal_host_ip(name)
    if address is None:
        return None
    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    ):
        return BASE_URL_BLOCKED
    return None


def base_url_problem(base_url: Any) -> Optional[str]:
    """Base URL 的唯一校验口径：合法返回 None，不合法返回要上屏的拒绝文案。

    两条：① 只认 http(s):// 且带主机名；② 不许指向内网段 / 回环 / 链路本地（含 169.254.169.254
    这类云元数据地址）。第 ② 条挡的不是「填错」：运营端的「测试连接」会照这个地址发请求，
    不拦就等于给了一个拿服务器当跳板打内网的入口。
    """
    text = str(base_url or "").strip()
    if not text:
        return BASE_URL_INVALID
    parsed = urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return BASE_URL_INVALID
    if private_endpoint_allowed():
        return None
    return _blocked_host_problem(parsed.hostname or "")


def base_url_valid(base_url: Any) -> bool:
    """Base URL 合法性（``base_url_problem`` 的布尔形态）。"""
    return base_url_problem(base_url) is None


def _layer_raw(overrides: Mapping[str, str], key: str) -> str:
    """非密项的读口径：库里的覆盖层 > .env > 声明默认值（保存即生效要求库里的优先）。"""
    stored = str(overrides.get(key) or "").strip()
    if stored:
        return stored
    return str(os.getenv(key) or "").strip()


def stored_base_url(engine: Any = None) -> str:
    """库里（或 .env）的 Base URL 原值：不按预设表归一，用于「这次没提交这一项」时的校验。"""
    return _layer_raw(load_overrides(engine), "TA_BASE_URL")


def _read_base_url(overrides: Mapping[str, str], current: Mapping[str, Any]) -> Tuple[str, Optional[str]]:
    """读口径的 Base URL 与它的说明：两个值一起出，调用点拿不到「不合法却被当成合法」的那一半。

    可编辑的预设（自定义 OpenAI 兼容）走写路径同一份 ``base_url_problem()``：库里的值不合法
    （旧数据 / 直接改库）就按未配置返回，并把原因带出来，不让它一路带到运行期；
    预设厂商的 Base URL 由预设给，不参与这条判定（anthropic / google 本来就是空串）。
    """
    if not current["editable_base_url"]:
        return str(current["base_url"]), None
    stored = _layer_raw(overrides, "TA_BASE_URL")
    problem = base_url_problem(stored)
    if problem is None:
        return stored, None
    return "", BASE_URL_STORED_INVALID.format(reason=problem)


def model_config_values(engine: Any = None) -> Dict[str, Any]:
    """系统层模型接入的四个非密取值；不碰密钥，页面展示与字段校验共用这一份。

    ``base_url_problem`` 非空表示库里那份地址不合法、``base_url`` 已按未配置返回：
    读路径与写路径共用同一份校验，不合法值绝不静默当合法地址用。
    """
    overrides = load_overrides(engine)
    stored_preset = _layer_raw(overrides, "TA_LLM_PROVIDER")
    current = preset(stored_preset)
    if current is None:
        # 库里存了九项以外的历史值：先按 Base URL 反查（URL 是唯一可靠的线索），
        # 反查不到就落到 openai 这个显式兜底。
        # 这里**不调** infer_preset()：它的第一个参数是 provider、不是预设 id，
        # 把 id 硬塞进去是语义不对的调用；残值本身也推不出预设（九项的 provider 全是预设 id）
        stored_url = _layer_raw(overrides, "TA_BASE_URL")
        current = preset_by_base_url(stored_url) or preset("openai")
    base_url, base_url_problem_text = _read_base_url(overrides, current)
    return {
        "preset": current["id"],
        "preset_label": current["label"],
        "protocol": current["protocol"],
        "llm_provider": current["provider"],
        "base_url": base_url,
        "base_url_problem": base_url_problem_text,
        "quick_think_llm": _layer_raw(overrides, "TA_LLM_QUICK"),
        "deep_think_llm": _layer_raw(overrides, "TA_LLM_DEEP"),
        "editable_base_url": bool(current["editable_base_url"]),
    }


# ─── 凭据密文：读库并解密的唯一实现 ─────────────────────────


class SecretCipherError(RuntimeError):
    """凭据密文读取失败：调用方按「未配置」处理或上屏，由它决定口径。"""


class SecretReadError(SecretCipherError):
    """``admin_config`` 的密文行整体读不出来（库不可用等）。"""


class SecretDecryptError(SecretCipherError):
    """密文行存在但解不开（缺 Fernet key、密文损坏等）。"""


def secret_row(key: str) -> str:
    """凭据键在 ``admin_config`` 里的行名（``sysconfig.<KEY>``）。"""
    return SECRET_ROW_PREFIX + str(key)


def decrypt_secret(key: str, engine: Any = None) -> str:
    """取 ``sysconfig.<key>`` 行里的明文；未配置返回空串。

    凭据只认这一条路：``.env`` / 进程环境里的同名变量一律不读，也不写回环境变量。
    读库失败抛 :class:`SecretReadError`，密文解不开抛 :class:`SecretDecryptError`：
    调用方不许把密文当明文往下传，也不许把「读不出来」并成「未配置」。
    """
    from admin import store
    from api.services import auth_service

    try:
        cipher = str(store.config_get(secret_row(key), engine=engine) or "").strip()
    except Exception as exc:  # noqa: BLE001 - 密文表不可读 = 读不到值，交调用方决定口径
        raise SecretReadError(str(exc)) from exc
    if not cipher:
        return ""
    try:
        plain = auth_service.decrypt_secret(cipher)
    except Exception as exc:  # noqa: BLE001 - 解密本身炸（缺 Fernet key / 构造失败）与「解不开」同一档
        raise SecretDecryptError(str(exc)) from exc
    if plain is None:
        # 解密器把「密文不合法」归一成 None（不抛异常）：留空消息，由调用方决定怎么说
        raise SecretDecryptError()
    return str(plain).strip()


def system_model_key(engine: Any = None) -> Tuple[str, str]:
    """系统兜底 Key：只认库里 ``sysconfig.TA_API_KEY`` 的密文；未配置 / 解不开各自报错。

    读库失败抛 ``ModelKeyReadError``（``ModelKeyMissing`` 的子类：调用方按「没有 Key」
    兜底，但原因要带上屏）；密文解不开抛 ``ModelKeyDecryptError``（另一条分支，
    不许并成空 Key 混过去）。两种失败都不回落 ``.env``。
    """
    try:
        plain = decrypt_secret(MODEL_KEY, engine=engine)
    except SecretReadError as exc:
        raise ModelKeyReadError(KEY_READ_FAILED.format(reason=exc)) from exc
    except SecretDecryptError as exc:
        detail = str(exc).strip()
        raise ModelKeyDecryptError(
            f"{KEY_DECRYPT_FAILED}（根因：{detail}）" if detail else KEY_DECRYPT_FAILED
        ) from exc
    if plain:
        return plain, KEY_SOURCE_ADMIN
    raise ModelKeyMissing(KEY_MISSING)


def model_access(engine: Any = None) -> Dict[str, Any]:
    """模型接入的唯一取值口径：用户 Key（调用方合并，最高）> 库里系统 Key > 未配置。"""
    values = model_config_values(engine)
    api_key, source = system_model_key(engine)
    values.update({"api_key": api_key, "api_key_source": source})
    return values


def model_runtime_layer(engine: Any = None, *, skip_key: bool = False) -> Dict[str, Any]:
    """运行期默认配置的覆盖层：``skip_key`` 表示用户自带 Key，此时完全不碰库里密文。

    Key 的两种失败分开处置：``ModelKeyMissing``（含读库失败的子类）当未配置、``api_key`` 置空；
    ``ModelKeyDecryptError`` 不是它的子类，原样抛出，交给上游按 ``ModelAccessError`` 处置。
    ``.env`` 不再是任何一档兜底。
    """
    values = model_config_values(engine)
    layer: Dict[str, Any] = {
        "llm_provider": values["llm_provider"],
        # Anthropic / Google 由协议自带端点，预设表里的 Base URL 是空串：空串不能当成
        # 「运营端显式配了这个端点」写进运行期默认配置，改成 None 交给客户端用它自己的默认端点
        "backend_url": values["base_url"] or None,
        "quick_think_llm": values["quick_think_llm"],
        "deep_think_llm": values["deep_think_llm"],
    }
    if not skip_key:
        try:
            layer["api_key"] = system_model_key(engine)[0]
        except ModelKeyDecryptError as exc:
            # 解密失败是 ModelAccessError 的另一个分支、不是 ModelKeyMissing 的子类：下面的 ``except``
            # 只该接「没有 Key」，绝不能把密文解不开并成空 Key 混过去 —— 原样抛给上游，
            # 由上游按 ModelAccessError 处置：HTTP 请求报 400，后台报告任务把原文记进 job.failed
            _LOGGER.error("系统模型 Key 解密失败，本次运行层不写 api_key：%s", exc)
            raise
        except ModelKeyMissing:
            # 库里没有 Key（含读库失败的 ModelKeyReadError 子类）：当未配置，置空，不造 Key
            layer["api_key"] = ""
    return layer


#: 运行期默认配置的写锁：写侧在锁内换引用，读侧永远拿到完整的一份。
_DEFAULT_CONFIG_LOCK = threading.RLock()


def sync_runtime_defaults(engine: Any = None) -> Dict[str, Any]:
    """把系统层写进 ``DEFAULT_CONFIG``：保存后本进程下一次调用就读到新值，不用重启。

    写侧不原地 ``update``：先在锁内拼一份新 dict，再把模块属性整体换掉。原地改的时候，
    同时读快照的一方（``deepcopy(DEFAULT_CONFIG)`` 那种）可能读到「新 quick + 旧 deep」
    这种半更新状态；换引用之后它读到的要么是换之前的一整份、要么是换之后的一整份。

    「在导入时就把名字绑到旧对象」的读者会停在旧值上，唯一可靠的办法是**用的时候读模块属性**：
    ``api/main.py`` 的 ``_build_runtime_config`` 就是 ``deepcopy(tradingagents.default_config.DEFAULT_CONFIG)``。
    装配时再取一遍系统层只能补回模型那四项，别的键补不回来，不能拿它代替这条约定。
    """
    from tradingagents import default_config

    layer = model_runtime_layer(engine)
    with _DEFAULT_CONFIG_LOCK:
        merged = dict(default_config.DEFAULT_CONFIG)
        merged.update(layer)
        default_config.DEFAULT_CONFIG = merged
    return layer


def resolve(engine: Any = None) -> Dict[str, Any]:
    """按声明类型给出每项的最终取值（凭据不掩码，仅供内部使用）。

    模型接入四项走 ``model_config_values()``：系统层口径（库里 > .env）只实现一次，
    密钥项仍交给运营端密文表，这里不回显。凭据键不读环境变量：``.env`` 只留启动期
    基础设施，凭据只认 ``admin_config`` 的密文行（``decrypt_secret()``）。
    """
    overrides = load_overrides(engine)
    result: Dict[str, Any] = {}
    model_values = model_config_values(engine)
    for key, spec in CONFIG_ITEMS.items():
        if key in MODEL_ACCESS_KEYS:
            result[key] = model_values[_RESOLVE_MODEL_FIELD[key]]
            continue
        if key == MODEL_KEY:
            result[key] = ""
            continue
        if spec.get("source") == "base":
            result[key] = _base_value(key)
            continue
        if key == MACRO_CHAIN_KEY:
            # 新键没配过时由旧的主源 / 降级链合成，存量值因此不需要迁移脚本
            result[key] = macro_chain_value(overrides)
            continue
        if key == LONGHUBANG_CHAIN_KEY:
            # 同上：旧的主源 / 降级链也能被这条有序链读出
            result[key] = longhubang_chain_value(overrides)
            continue
        raw = overrides.get(key)
        if raw is None:
            raw = spec.get("default")
        result[key] = _coerce(spec, raw)
    return result


def model_key_configured(engine: Any = None) -> bool:
    """系统兜底 Key 是否已配置：只认「库里这台有没有密文」。

    ``resolve()`` 对 ``TA_API_KEY`` 恒返回空串（明文一律不出注册表），拿这个值反推
    ``configured`` 会把「库里有 Key」显示成未配置。状态从密文行读，与掩码值无关。
    """
    from admin import store

    try:
        return bool(str(store.config_get(MODEL_KEY_ROW, engine=engine) or "").strip())
    except Exception as exc:  # noqa: BLE001 - 密文表读不到时按「未配置」展示，不让整张表单跟着红
        _LOGGER.warning("系统模型 Key 状态读取失败，本次按未配置展示：%s", exc)
        return False


def _public_item(
    key: str,
    spec: Mapping[str, Any],
    value: Any,
    configured: Optional[bool] = None,
) -> Dict[str, Any]:
    display = mask_value(value) if spec.get("secret") else ("" if value is None else value)
    # 凭据项的 configured 由调用方按「库里有没有密文」给；拿不到才回落到「值非空」这条旧判据
    secret_configured = configured if configured is not None else bool(str(value or "").strip())
    if spec.get("secret") and secret_configured and display == "":
        # 已配置却没有可展示的值（TA_API_KEY 的明文一律不出注册表）：对外**必须**给掩码，
        # 否则页面拿到的是「已配置 + 空格子」，与掩码约定自相矛盾
        display = MASK
    return {
        "key": key,
        "label": spec.get("label", key),
        "type": spec.get("type", "text"),
        "description": spec.get("description", ""),
        "required": bool(spec.get("required", False)),
        "secret": bool(spec.get("secret", False)),
        "readonly": bool(spec.get("readonly", False)),
        # 注册表标了「不可配置」的项（如板块数据供应商链）把标记与理由下发给用户端：
        # 写路径已由 ``fusion/config/validate.py`` 拒收，用户端读不到理由就只会看到
        # 「改不动又没说为什么」。口径与运营端 ``admin/sysconfig.py`` 的公开项一致。
        "unavailable": bool(spec.get("unavailable", False)),
        "unavailable_reason": spec.get("unavailable_reason"),
        "value": display,
        "configured": secret_configured if spec.get("secret") else None,
        "min": spec.get("min"),
        "max": spec.get("max"),
        "min_length": spec.get("min_length"),
        "options": list(spec.get("options") or []),
        "frontend_visible": bool(spec.get("frontend_visible", True)),
    }


def describe(engine: Any = None, include_admin: bool = False) -> List[Dict[str, Any]]:
    """拼装前端表单结构：分组 + 逐项元数据 + 当前值（凭据掩码）。

    ``console="admin"`` 的组只在 ``include_admin=True`` 时返回：运营参数归运营控制台，
    用户端设置页连键名都不该看到。
    """
    values = resolve(engine)
    groups: List[Dict[str, Any]] = []
    for group in GROUPS:
        if group.get("console") == "admin" and not include_admin:
            continue
        keys = [key for key in CONFIG_ITEMS if CONFIG_ITEMS[key]["group"] == group["key"]]
        groups.append(
            {
                "key": group["key"],
                "label": group["label"],
                "hint": group["hint"],
                "readonly": bool(group.get("readonly", False)),
                "items": [
                    _public_item(
                        key,
                        CONFIG_ITEMS[key],
                        values.get(key),
                        model_key_configured(engine) if key == MODEL_KEY else None,
                    )
                    for key in keys
                ],
            }
        )
    return groups


def catalog() -> List[Dict[str, Any]]:
    """纯元数据清单（不含当前值），供前端类型定义与文档复用。"""
    return [
        {"key": key, **{name: spec.get(name) for name in ("group", "label", "type", "default", "description")}}
        for key, spec in CONFIG_ITEMS.items()
    ]
