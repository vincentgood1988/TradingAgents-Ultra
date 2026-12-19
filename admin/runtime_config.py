"""底座服务读运行期配置的转出层：实现在 ``fusion.config.runtime``，这里只转名。

``api/`` 下的模块不许直接依赖融合层（架构边界用例逐行扫描拦截），底座服务因此
从运营端包取这个入口；取值顺序、降级与缓存全部由融合层那份实现负责，本文件不复制逻辑。
"""

from __future__ import annotations

from fusion.config.runtime import (
    CACHE_TTL_SEC,
    SECRET_PREFIX,
    invalidate_cache,
    runtime_value,
    stats,
)

__all__ = [
    "CACHE_TTL_SEC",
    "SECRET_PREFIX",
    "invalidate_cache",
    "runtime_value",
    "stats",
]
