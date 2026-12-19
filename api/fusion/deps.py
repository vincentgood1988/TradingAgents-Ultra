"""融合端点公共依赖：鉴权沿用底座，模块开关统一判定。"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from fusion.config import get_config

_auth_scheme = HTTPBearer(auto_error=False)


def require_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_auth_scheme),
    request: Request = None,
) -> Any:
    """复用底座 ``RequireUser``，不引入第二套鉴权。

    ``request`` 透传给底座依赖：API 令牌只读判定需要按 HTTP 方法放行（写操作 403）。
    """
    from api.main import RequireUser

    return RequireUser(allow_api_token=True)(credentials, request)


#: 用户在本账号关掉某功能时的拒绝口径（403）；这条会原样上屏，故不夹带配置键名。
USER_LAYER_DENIED = "你已在本账号关闭该功能"


def ensure_module_enabled(module: str) -> None:
    """运营层判定：该功能是否已在运营端上线（合并判定的第一段，口径不变）。"""
    if not get_config().enabled(module):
        key = get_config().switch_key(module)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"融合模块未启用（{key}=false）",
        )


def ensure_module_effective(module: str, current_user: Any) -> None:
    """合并生效值判定：运营层开 **且** 该用户用户层开才放行。

    两段 403 的措辞不同，前端与排障靠它区分「运营没上线」与「你自己关了」：运营层为关时
    沿用 :func:`ensure_module_enabled` 的原文，运营层开而用户层为关时说清是本账号自己关的。

    用户层这一支**不写**配置键名：这条 detail 会被 ``fusionApi`` 原样上屏给普通用户
    （「业务拒绝原因继续上屏」），键名对用户没有可操作性 —— 用户要做的只有两件事，
    去设置页打开，或换个账号；端点本身已经指明是哪个模块。运营层那一支保留键名，
    因为那句是给运营排障看的，得知道该去开哪一个。

    合并口径只读 ``prefs.merged_prefs``，不在本文件另写一遍 ``operator and user`` —— 那样
    前端与放行判定迟早走偏。键不在双层表里（未登记模块）按不放行处理：这里是放行门，
    拿不到生效值就当关，不默认开。
    """
    ensure_module_enabled(module)
    key = get_config().switch_key(module)
    # 局部导入：``api.fusion.prefs`` 在模块级导入了本文件的 ``require_user``，顶层反向导入成环。
    from api.fusion.prefs import merged_prefs

    user_id = str(getattr(current_user, "id", "") or "")
    if any(
        row.get("key") == key and bool(row.get("effective")) for row in merged_prefs(user_id)
    ):
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=USER_LAYER_DENIED,
    )
