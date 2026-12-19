"""融合配置：统一导出 ``get_config``，外部调用写法保持不变。"""

from __future__ import annotations

# ``fusion.adapters`` 的包初始化会导入 ``notify_router``，它顶层读 ``FusionConfig``。
# 先导入 loader 把 ``FusionConfig`` 绑定到本包，注册表再导入 ``fusion.adapters.chain``
# 才不会在包初始化中途反向取不到它（循环导入）。
from .loader import (
    DEFAULT_ENV,
    ENV_PREFIX,
    MODULE_SWITCHES,
    FusionConfig,
    get_config,
    load,
    reload_config,
)
from . import registry, runtime, validate

__all__ = [
    "DEFAULT_ENV",
    "ENV_PREFIX",
    "MODULE_SWITCHES",
    "FusionConfig",
    "get_config",
    "load",
    "registry",
    "reload_config",
    "runtime",
    "validate",
]
