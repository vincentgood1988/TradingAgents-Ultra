"""配置取值：读一个有界正浮点，全仓只留这一份实现。

配置层异常、非有限值与非正值一律回落到调用点给的那份兜底值；取值再按注册表给该键声明的
上下界收口 —— 写入侧已按 ``min`` / ``max`` 校验，直接落库或写坏的取值在读路径上同样收口，
避免出现「配置页拒绝、运行期照用」。

两条取数通道原先各抄了一份同样的逻辑、读的又是同一个键：改一处忘一处，两条通道就会静默
拿到不同的取值。所以读取逻辑收在这里，通道各自只保留自己的兜底常量。
"""

from __future__ import annotations

import logging
import math

from . import registry
from .loader import get_config

logger = logging.getLogger(__name__)


def positive_float(key: str, default: float) -> float:
    """读一个必须为正的浮点配置；配置层异常或取值非正时回落到 ``default``。

    越界取值打 warning 后取边界值，返回值统一转成 ``float``。
    """
    try:
        value = get_config().get_float(key, default)
    except Exception:  # 配置层异常不许拖垮取数
        return default
    bounds = registry.CONFIG_ITEMS.get(key) or {}
    if not math.isfinite(value) or value <= 0:
        return default
    low, high = bounds.get("min"), bounds.get("max")
    if isinstance(low, (int, float)) and value < low:
        logger.warning("%s=%s 低于下限，按 %s 生效", key, value, low)
        value = float(low)
    if isinstance(high, (int, float)) and value > high:
        logger.warning("%s=%s 高于上限，按 %s 生效", key, value, high)
        value = float(high)
    return float(value)
