"""融合 API 层（前缀 ``/v1/fusion``）；只被 ``api/main.py`` 引用，不被底座模块反向依赖。"""

from __future__ import annotations

from .router import router

__all__ = ["router"]
