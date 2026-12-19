"""订阅到期只读引导的能力清单：页面路由、接口前缀与禁用清单的读取。

这张表是**唯一一份**能力定义：运行期判定（``api/fusion/subscription_gate``）与运营端
配置中心（``admin/sysconfig``）都从这里取，避免两处各写一份 11 项清单。

禁用的是「能力」而不是「接口」：运营端只增删能力名，接口前缀由本表派生，
因此新增一个接口只要登记前缀，改能力名也不会漏拦接口。
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from fusion.config import registry

LOGGER = logging.getLogger(__name__)

#: 禁用清单的配置键；覆盖层里两种写法都认（大小写不敏感）。
CONFIG_KEY = "READONLY_DISABLED_CAPABILITIES"
CONFIG_ALIASES: Tuple[str, ...] = (CONFIG_KEY, "readonly_disabled_capabilities")
ENV_KEYS: Tuple[str, ...] = (CONFIG_KEY, "FUSION_READONLY_DISABLED_CAPABILITIES")

#: 能力清单：页面路由与后端接口前缀一一对应，``api_prefixes`` 按最长前缀匹配。
CAPABILITIES: Tuple[Dict[str, Any], ...] = (
    {"key": "dashboard", "label": "控制台", "page": "/", "api_prefixes": ("/v1/dashboard",)},
    {
        "key": "tracking-board",
        "label": "盯盘看板",
        "page": "/tracking-board",
        "api_prefixes": ("/v1/dashboard/tracking-board",),
    },
    {
        "key": "analysis",
        "label": "智能分析",
        "page": "/analysis",
        "api_prefixes": ("/v1/analyze", "/v1/jobs", "/v1/chat", "/v1/fusion/batch"),
    },
    {"key": "reports", "label": "分析报告", "page": "/reports", "api_prefixes": ("/v1/reports",)},
    {
        "key": "portfolio",
        "label": "自选与定时",
        "page": "/portfolio",
        "api_prefixes": ("/v1/portfolio", "/v1/watchlist", "/v1/scheduled"),
    },
    {"key": "settings", "label": "设置", "page": "/settings", "api_prefixes": ("/v1/config", "/v1/tokens")},
    {"key": "picker", "label": "选股中心", "page": "/picker", "api_prefixes": ("/v1/fusion/picker",)},
    {"key": "longhubang", "label": "龙虎榜", "page": "/longhubang", "api_prefixes": ("/v1/fusion/longhubang",)},
    {"key": "sector", "label": "板块轮动", "page": "/sector", "api_prefixes": ("/v1/fusion/sector",)},
    {"key": "macro", "label": "宏观周期", "page": "/macro", "api_prefixes": ("/v1/fusion/macro",)},
    {"key": "news-flow", "label": "新闻流量", "page": "/news-flow", "api_prefixes": ("/v1/fusion/news",)},
    {"key": "monitor", "label": "盯盘中心", "page": "/monitor", "api_prefixes": ("/v1/fusion/monitor",)},
    {"key": "trading", "label": "实盘交易", "page": "/trading", "api_prefixes": ("/v1/fusion/trading",)},
    {"key": "backtest", "label": "回测", "page": "/backtest", "api_prefixes": ("/v1/backtest",)},
    {"key": "review", "label": "复盘", "page": "/review", "api_prefixes": ("/v1/fusion/review",)},
    {
        "key": "portfolio-jobs",
        "label": "持仓跟踪",
        "page": "/portfolio-jobs",
        "api_prefixes": ("/v1/fusion/portfolio",),
    },
    {"key": "feedback", "label": "反馈留言", "page": "/feedback", "api_prefixes": ("/v1/feedbacks",)},
    {"key": "invite", "label": "我的邀请与佣金", "page": "/invite", "api_prefixes": ("/v1/billing/invite",)},
    {
        "key": "wallet",
        "label": "钱包与提现",
        "page": "/wallet",
        "api_prefixes": ("/v1/billing/wallet", "/v1/billing/withdraw"),
    },
    {"key": "realname", "label": "实名认证", "page": "/wallet/realname", "api_prefixes": ("/v1/billing/realname",)},
    {
        "key": "subscription",
        "label": "订阅与续费",
        "page": "/subscription",
        "api_prefixes": ("/v1/billing/subscription", "/v1/billing/plans"),
    },
)

#: 默认禁用清单：运营端未配置该键时按这一份生效。
DEFAULT_DISABLED: Tuple[str, ...] = (
    "portfolio",
    "analysis",
    "picker",
    "longhubang",
    "sector",
    "macro",
    "news-flow",
    "monitor",
    "trading",
    "backtest",
    "review",
)

#: 到期也一直可用的能力：这四项是「续费与收款」的入口，禁用会把用户关在门外。
ALWAYS_AVAILABLE: Tuple[str, ...] = ("invite", "wallet", "realname", "subscription")

_CAPABILITY_BY_KEY: Dict[str, Dict[str, Any]] = {item["key"]: item for item in CAPABILITIES}
_CAPABILITY_ORDER = {item["key"]: position for position, item in enumerate(CAPABILITIES)}


def capability(key: str) -> Optional[Dict[str, Any]]:
    return _CAPABILITY_BY_KEY.get(str(key))


def capability_keys() -> Tuple[str, ...]:
    return tuple(item["key"] for item in CAPABILITIES)


def capability_for_path(path: str) -> Optional[str]:
    """按最长接口前缀把请求路径归到一个能力上；归不上（如 /v1/fusion/health）返回 ``None``。"""
    target = str(path or "")
    best_key: Optional[str] = None
    best_length = -1
    for item in CAPABILITIES:
        for prefix in item["api_prefixes"]:
            if (target == prefix or target.startswith(prefix + "/")) and len(prefix) > best_length:
                best_key = str(item["key"])
                best_length = len(prefix)
    return best_key


def _raw_from_env() -> Optional[str]:
    for name in ENV_KEYS:
        raw = os.getenv(name)
        if raw is not None and str(raw).strip():
            return str(raw)
    return None


def _raw_from_config(engine: Any = None) -> Optional[str]:
    """读 ``fusion_config`` 覆盖层：行不存在返回 ``None``，行存在但为空返回空串。

    两者必须区分——没配置过就用默认清单；运营端显式清空则表示「一项都不禁用」。
    """
    try:
        overrides = registry.load_overrides(engine)
    except Exception as exc:  # noqa: BLE001 - 读不到配置按未配置处理，不因读库失败把用户关在门外
        LOGGER.warning("禁用清单读取失败，按默认清单处理：%s", type(exc).__name__)
        return None
    lowered = {str(name).lower(): value for name, value in overrides.items()}
    for name in CONFIG_ALIASES:
        if name in overrides:
            return "" if overrides[name] is None else str(overrides[name])
        if name.lower() in lowered:
            value = lowered[name.lower()]
            return "" if value is None else str(value)
    return None


def parse(value: Any) -> Tuple[str, ...]:
    """把配置值解析成能力名元组：逗号/空格/换行分隔，也接受 JSON 数组；未知名字丢弃。"""
    text_value = str(value if value is not None else "").strip()
    if not text_value:
        return ()
    items: Iterable[Any]
    if text_value.startswith("["):
        try:
            decoded = json.loads(text_value)
        except ValueError:
            decoded = None
        items = decoded if isinstance(decoded, list) else text_value.split(",")
    else:
        items = text_value.replace(",", " ").split()
    keys: List[str] = []
    for item in items:
        key = str(item or "").strip().strip('"').lower()
        if not key:
            continue
        if key not in _CAPABILITY_BY_KEY:
            LOGGER.warning("禁用清单里的能力名不存在，已忽略：%s", key)
            continue
        if key not in keys:
            keys.append(key)
    keys.sort(key=lambda name: _CAPABILITY_ORDER.get(name, len(_CAPABILITY_ORDER)))
    return tuple(keys)


def disabled_keys(engine: Any = None) -> Tuple[str, ...]:
    """当前生效的禁用清单：环境变量 > ``fusion_config`` 覆盖层 > 本文件默认值。"""
    raw = _raw_from_env()
    if raw is None:
        raw = _raw_from_config(engine)
    if raw is None:
        return DEFAULT_DISABLED
    return parse(raw)


def disabled_pages(engine: Any = None) -> Tuple[str, ...]:
    return tuple(
        _CAPABILITY_BY_KEY[key]["page"] for key in disabled_keys(engine) if key in _CAPABILITY_BY_KEY
    )


def payload(locked: bool, engine: Any = None) -> Dict[str, Any]:
    """能力开关：前端据此渲染引导页与菜单徽标（禁用项不隐藏菜单）。

    回执口径必须与闸门一致：``ALWAYS_AVAILABLE`` 里的能力即使写进了禁用清单也一律放行
    （见 :func:`api.fusion.subscription_gate.blocked_reason`），所以这里算 ``disabled`` /
    ``disabled_pages`` / ``enabled`` 三项时同样排除它们，否则后端放行、前端却按「已禁用」渲染。
    ``disabled_keys`` 本身语义不变：闸门仍靠它判其它能力，完整清单在 ``always_available`` 里回给前端。
    """
    disabled = tuple(key for key in disabled_keys(engine) if key not in ALWAYS_AVAILABLE)
    return {
        "disabled": list(disabled),
        "disabled_pages": [item["page"] for item in CAPABILITIES if item["key"] in disabled],
        "enabled": [item["key"] for item in CAPABILITIES if item["key"] not in disabled],
        "labels": {item["key"]: item["label"] for item in CAPABILITIES},
        "always_available": list(ALWAYS_AVAILABLE),
        "locked": bool(locked),
    }


__all__ = [
    "ALWAYS_AVAILABLE",
    "CAPABILITIES",
    "CONFIG_ALIASES",
    "CONFIG_KEY",
    "DEFAULT_DISABLED",
    "ENV_KEYS",
    "capability",
    "capability_for_path",
    "capability_keys",
    "disabled_keys",
    "disabled_pages",
    "parse",
    "payload",
]
