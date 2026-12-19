"""运营端运行参数：入口路径前缀与令牌有效期。

取值顺序固定为 ``fusion_config`` 覆盖层 → 注册表默认值；路径与有效期属业务参数，
只认数据库，不读进程环境，避免同一个库在两台机器上装出不同入口。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Optional

from fusion.config import registry

LOGGER = logging.getLogger(__name__)

PATH_KEY = "TA_ADMIN_PATH"
SESSION_KEY = "TA_ADMIN_SESSION_HOURS"
DEFAULT_PATH = str(registry.CONFIG_ITEMS[PATH_KEY]["default"])
DEFAULT_SESSION_HOURS = int(registry.CONFIG_ITEMS[SESSION_KEY]["default"])

MIN_SESSION_HOURS = int(registry.CONFIG_ITEMS[SESSION_KEY].get("min") or 1)
MAX_SESSION_HOURS = int(registry.CONFIG_ITEMS[SESSION_KEY].get("max") or 72)

_PATH_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def _table_value(key: str, engine: Any = None) -> Optional[str]:
    try:
        return registry.load_overrides(engine).get(key)
    except Exception as exc:  # noqa: BLE001 - 读库失败按默认值继续，但要留下痕迹
        LOGGER.warning("运营端参数 %s 读取失败，回落到默认值：%s", key, type(exc).__name__)
        return None


def normalize_path(raw: Optional[str]) -> Optional[str]:
    """只接受小写字母数字与 ``-``/``_``，长度 1..32；其余一律判非法。"""
    text = (raw or "").strip().strip("/").lower()
    if not text or not _PATH_RE.match(text):
        return None
    return text


def admin_path(engine: Any = None) -> str:
    raw = _table_value(PATH_KEY, engine)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_PATH
    normalized = normalize_path(str(raw))
    if normalized is None:
        LOGGER.warning("运营端入口路径取值非法（%r），回落到默认值 %s", raw, DEFAULT_PATH)
        return DEFAULT_PATH
    return normalized


def session_hours(engine: Any = None) -> int:
    raw = _table_value(SESSION_KEY, engine)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_SESSION_HOURS
    try:
        value = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        LOGGER.warning("运营端令牌有效期取值非法（%r），回落到默认值 %s", raw, DEFAULT_SESSION_HOURS)
        return DEFAULT_SESSION_HOURS
    return min(MAX_SESSION_HOURS, max(MIN_SESSION_HOURS, value))


__all__ = [
    "DEFAULT_PATH",
    "DEFAULT_SESSION_HOURS",
    "PATH_KEY",
    "SESSION_KEY",
    "admin_path",
    "normalize_path",
    "session_hours",
]
