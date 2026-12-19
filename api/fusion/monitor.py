"""盯盘端点：加配置、看事件时间线、删配置（共 3 个）。

三个端点只读写本地表，不发外部请求：

- ``POST /watch``：新增或覆盖一条盯盘配置（``user_id + symbol`` 唯一）；
- ``GET /events``：告警时间线，同时带出当前盯盘清单与 12 项条件清单——
  定点清单没有独立端点，列表随事件一并返回，前端一次请求渲染整页；
- ``DELETE /watch/{id}``：移除配置。

自动执行开关只做展示与判定：端点不生成委托，委托由实盘通道那一层承担。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from fusion.config import get_config
from fusion.monitor import alert, watch as watch_module
from fusion.monitor.condition import CONDITIONS

from .deps import require_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/monitor", tags=["fusion-monitor"])

#: 时间线默认条数。
DEFAULT_EVENT_LIMIT = 50
MAX_EVENT_LIMIT = 200


class WatchRequest(BaseModel):
    """一条盯盘配置：价格区间 + 弹窗里其余的阈值。"""

    symbol: str = Field(..., description="标的代码，600519 / 600519.SH 均可")
    entry_low: Optional[float] = Field(default=None, description="进场区间下沿")
    entry_high: Optional[float] = Field(default=None, description="进场区间上沿")
    take_profit: Optional[float] = Field(default=None, description="止盈价")
    stop_loss: Optional[float] = Field(default=None, description="止损价")
    enabled: bool = Field(
        default=True,
        description="是否参与轮询；置 false 只用于停止已有配置，库里没有这一行时会被拒绝",
    )
    auto_execute: bool = Field(default=False, description="命中是否自动下单（默认关闭）")
    position_size_pct: Optional[float] = Field(default=20, description="单标的仓位上限（%）")
    conditions: Optional[Dict[str, Any]] = Field(
        default=None,
        description="涨跌幅上下限、量比、换手率、组合方式、冷却时间与逐项开关",
    )


@dataclass
class MonitorService:
    """端点背后的读写封装；引擎可注入，测试用临时库。"""

    engine: Any = None
    router_override: Any = None

    def add_watch(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        watch = watch_module.save_watch(user_id, payload, engine=self.engine)
        return {"status": "success", "watch": watch}

    def events(self, user_id: str, symbol: Optional[str] = None, limit: int = DEFAULT_EVENT_LIMIT) -> Dict[str, Any]:
        config = get_config()
        events = alert.list_events(user_id, symbol=symbol, limit=limit, engine=self.engine)
        watches = watch_module.effective_watches(user_id, engine=self.engine)
        return {
            "status": "success",
            "user_id": str(user_id),
            "auto_execute": config.get_bool("FUSION_AUTO_EXECUTE", True),
            "module_enabled": config.enabled("monitor"),
            "events": events,
            "count": len(events),
            "watches": watches,
            "conditions": [item.to_dict() for item in CONDITIONS.values()],
        }

    def remove_watch(self, user_id: str, watch_id: int) -> Dict[str, Any]:
        if not watch_module.delete_watch(user_id, watch_id, engine=self.engine):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到该盯盘配置")
        return {"status": "success", "deleted": True, "id": watch_id}


def get_monitor_service() -> MonitorService:
    return MonitorService()


def _user_id(current_user: Any) -> str:
    return str(getattr(current_user, "id", "") or "")


@router.post("/watch")
def add_watch(
    request: WatchRequest,
    current_user: Any = Depends(require_user),
    service: MonitorService = Depends(get_monitor_service),
) -> Dict[str, Any]:
    """新增 / 覆盖一条盯盘配置。"""
    payload = request.model_dump()
    try:
        return service.add_watch(_user_id(current_user), payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/events")
def read_events(
    symbol: Optional[str] = Query(default=None, description="只看某个标的"),
    limit: int = Query(default=DEFAULT_EVENT_LIMIT, ge=1, le=MAX_EVENT_LIMIT),
    current_user: Any = Depends(require_user),
    service: MonitorService = Depends(get_monitor_service),
) -> Dict[str, Any]:
    """告警时间线 + 当前盯盘清单 + 12 项条件清单。"""
    return service.events(_user_id(current_user), symbol=symbol, limit=limit)


@router.delete("/watch/{id}")
def remove_watch(
    id: int,
    current_user: Any = Depends(require_user),
    service: MonitorService = Depends(get_monitor_service),
) -> Dict[str, Any]:
    """移除盯盘配置。"""
    return service.remove_watch(_user_id(current_user), id)
