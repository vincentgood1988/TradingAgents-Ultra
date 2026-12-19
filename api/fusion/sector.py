"""板块轮动端点：轮动视图（M3）与四维研判。

两个端点都**只读本地信号**：

- ``GET /v1/fusion/sector/rotation``：热力矩阵 + 轮动趋势 + 资金流向榜 + 轮动信号解读；
  ``demo=true`` 用内置样例现算，不读库、不写库、不联网；
- ``POST /v1/fusion/sector/analyze``：宏观策略 / 板块诊断 / 资金流 / 市场情绪四维规则研判，
  ``sync=true`` 时才尝试刷新一次（需 ``FUSION_ENABLE_SECTOR`` 与 ``FUSION_SECTOR_LIVE`` 同时开启）。

本地没有信号时返回 ``status=empty`` 与空列表，不给空壳数字；刷新失败降级为空结果并标
``degraded``，不影响其它端点。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from fusion.sector.heat import normalize_trade_date
from fusion.sector.rotation import SectorService

from .deps import require_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sector", tags=["fusion-sector"])

_service: Optional[SectorService] = None


def get_sector_service() -> SectorService:
    global _service
    if _service is None:
        _service = SectorService()
    return _service


class SectorAnalyzeRequest(BaseModel):
    trade_date: Optional[str] = Field(default=None, description="交易日，留空取本地最新一天")
    top_n: int = Field(default=10, ge=1, le=50, description="研判明细返回的板块数量")
    sync: bool = Field(default=False, description="研判前尝试刷新一次（需开启实采开关）")
    demo: bool = Field(default=False, description="用内置样例现算，不读库不发请求")


def _require_valid_date(value: Optional[str]) -> Optional[str]:
    """日期格式不对时按「留空」处理：让服务回落到本地最新交易日，而不是报 500。"""
    if value is None or not str(value).strip():
        return None
    return normalize_trade_date(value) or None


@router.get("/rotation")
def read_sector_rotation(
    trade_date: Optional[str] = Query(default=None, description="交易日，留空取本地最新一天"),
    demo: bool = Query(default=False, description="用内置样例数据现算，不读库不发请求"),
    current_user: Any = Depends(require_user),
    service: SectorService = Depends(get_sector_service),
) -> Dict[str, Any]:
    """板块轮动：热力矩阵、轮动趋势、资金流向榜与轮动信号解读。"""
    return service.rotation(trade_date=_require_valid_date(trade_date), demo=demo)


@router.post("/analyze")
def analyze_sector(
    request: SectorAnalyzeRequest,
    current_user: Any = Depends(require_user),
    service: SectorService = Depends(get_sector_service),
) -> Dict[str, Any]:
    """四维规则研判：宏观策略 / 板块诊断 / 资金流 / 市场情绪。"""
    day = _require_valid_date(request.trade_date)
    try:
        return service.analyze(
            trade_date=day,
            top_n=request.top_n,
            sync=request.sync,
            demo=request.demo,
        )
    except Exception as exc:  # 研判异常同样降级，不把 500 抛给前端
        logger.exception("板块研判异常，返回降级空结果")
        return {
            "status": "degraded",
            "demo": bool(request.demo),
            "trade_date": day or "",
            "mode": "rule_based",
            "count": 0,
            "message": f"研判异常：{type(exc).__name__}",
            "agents": [],
            "items": [],
            "conclusion": {},
            "summary": {},
        }
