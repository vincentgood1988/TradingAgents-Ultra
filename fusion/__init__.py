"""融合业务实现的包根。

分层约定：
- ``fusion/adapters``  融合适配层（provider 注册、``route_to_vendor`` 兜底、统一错误码、统一限流）
- ``fusion/config``    融合配置加载（``.env`` 带默认值，全部开关默认关闭）
- 业务子模块（picker / longhubang / sector / ...）由后续任务在 ``fusion/`` 下新增

本包只被 ``api/fusion/`` 与 ``fusion/`` 内部引用，底座代码不反向依赖。
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
