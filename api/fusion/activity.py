"""资金活跃度端点：当日快照（``GET /v1/fusion/activity/snapshot``，唯一一个）。

一个端点三种形态：

- 默认读本地快照（全市场共享一份，不按用户过滤），过期就标 ``stale=true`` 并给出提示语；
- ``sync=true`` 尝试实采一轮涨跌停 / 融资融券 / 换手率并落库，
  实采开关（``FUSION_ACTIVITY_LIVE``）默认开启——关闭时**不发任何外部请求**，
  取数失败回落上一份快照并标 ``stale=true``；
- ``demo=true`` 用内置样例现算，不读库、不写库、不联网。

日常同步由定时任务 ``fusion_activity_daily`` 负责（每日 16:30 后、交易日），端点只读不写：
前端不需要、也没有同步按钮。

市场情绪归新闻情绪那条链路，本模块只做资金活跃度，不重复出端点。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query

from fusion.activity import snapshot
from fusion.config import get_config

from .deps import require_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/activity", tags=["fusion-activity"])


def live_enabled() -> bool:
    """实采开关：默认开启（与注册表默认值同口径），显式关闭时才不发起真实请求。"""
    return get_config().get_bool("FUSION_ACTIVITY_LIVE", True)


class ActivityService:
    """端点背后的读写封装；引擎与取数通道可注入，测试用临时库与假通道。"""

    def __init__(self, engine: Any = None, fetchers: Any = None) -> None:
        self._engine = engine
        self._fetchers = fetchers

    def snapshot(
        self,
        *,
        demo: bool = False,
        sync: bool = False,
        trade_date: Optional[str] = None,
        symbol: Optional[str] = None,
    ) -> Dict[str, Any]:
        if demo:
            body = snapshot.build(demo=True, trade_date=trade_date)
            body["sync"] = _sync_block(requested=bool(sync), live=False, fetched=0, errors=0)
            return body
        if sync:
            return self.sync(trade_date=trade_date, symbol=symbol)
        row = snapshot.load_latest(engine=self._engine, symbol=symbol)
        if row is None:
            body = snapshot.empty_view(snapshot.NO_SNAPSHOT)
            body["sync"] = _sync_block(requested=False, live=False, fetched=0, errors=0)
            return body
        body = snapshot.view_for(row)
        body["stale"] = snapshot.is_stale(row)
        body["message"] = snapshot.message_for(stale=body["stale"], trade_date=row.get("trade_date"))
        body["sync"] = _sync_block(requested=False, live=False, fetched=0, errors=0)
        return body

    def sync(self, *, trade_date: Optional[str] = None, symbol: Optional[str] = None) -> Dict[str, Any]:
        """实采一轮并落库；开关关闭或取数失败都回落上一份快照。

        定时任务与 ``sync=true`` 走同一个入口：不传用户，落的是全市场那一份。
        """
        if not live_enabled():
            body = self.current(message=snapshot.LIVE_OFF, symbol=symbol)
            body["sync"] = _sync_block(requested=True, live=False, fetched=0, errors=0)
            return body
        body = snapshot.build(
            trade_date=trade_date,
            symbol=symbol,
            engine=self._engine,
            fetchers=self._fetchers,
        )
        errors = len(body.get("errors") or [])
        body["sync"] = _sync_block(
            requested=True,
            live=True,
            fetched=max(0, len(snapshot.FETCHERS) - errors),
            errors=errors,
        )
        return body

    def current(self, *, message: str, symbol: Optional[str] = None) -> Dict[str, Any]:
        """当前快照或空响应；用于不发请求的分支，保持响应形状一致。"""
        row = snapshot.load_latest(engine=self._engine, symbol=symbol)
        if row is None:
            return snapshot.empty_view(message)
        body = snapshot.view_for(row)
        body["stale"] = snapshot.is_stale(row)
        body["message"] = message
        return body


def _sync_block(*, requested: bool, live: bool, fetched: int, errors: int) -> Dict[str, Any]:
    return {"requested": requested, "live": live, "fetched": fetched, "errors": errors}


def get_activity_service() -> ActivityService:
    return ActivityService()


@router.get("/snapshot")
def read_activity_snapshot(
    demo: bool = Query(default=False, description="用内置样例数据现算，不读库不发请求"),
    sync: bool = Query(default=False, description="尝试实采一轮资金活跃度并落库（需开启实采开关）"),
    trade_date: Optional[str] = Query(default=None, description="交易日 YYYY-MM-DD，缺省取最近一个已收盘交易日"),
    symbol: Optional[str] = Query(default=None, description="换手率改取单只标的；缺省取全市场均值"),
    # 读数全市场共享，端点不按用户过滤；登录态仍要卡住（未登录不读库）。
    current_user: Any = Depends(require_user),
    service: ActivityService = Depends(get_activity_service),
) -> Dict[str, Any]:
    """资金活跃度当日快照：涨跌停 / 融资融券 / 换手率三项读数。"""
    return service.snapshot(
        demo=demo,
        sync=sync,
        trade_date=trade_date,
        symbol=symbol,
    )
