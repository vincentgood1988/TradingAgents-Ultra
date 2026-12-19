"""龙虎榜端点：抓取当日榜单、席位排行、规则研判。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from fusion.longhubang.fetch import LonghubangService, failure_text, normalize_trade_date

from .deps import ensure_module_effective, require_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/longhubang", tags=["fusion-longhubang"])

_service: Optional[LonghubangService] = None


def get_longhubang_service() -> LonghubangService:
    global _service
    if _service is None:
        _service = LonghubangService()
    return _service


class LonghubangFetchRequest(BaseModel):
    trade_date: Optional[str] = Field(default=None, description="交易日，留空取最近一个已收盘交易日")
    top_n: Optional[int] = Field(default=None, ge=1, le=100, description="抓取席位明细的标的数量")
    include_seats: bool = Field(default=True, description="是否抓取买卖席位明细")


class LonghubangAnalyzeRequest(BaseModel):
    trade_date: Optional[str] = Field(default=None, description="交易日，留空取本地最新一天")
    top_n: int = Field(default=10, ge=1, le=50)


def _failure_message(exc: BaseException) -> str:
    """降级回执里的失败说明：异常类名 + 原始错误文本，两段都留着。

    只写类名（``抓取异常：OperationalError``）时四种情况在回执里长得一模一样：MySQL 拒了
    写入、某个源连不上、解析炸了、配置读不出来。原文照抄，不截断、不概括——排障要的是
    那句 ``'sell_amt': nan`` 或 ``(1054, "Unknown column …")``，不是四字类型名。
    """
    detail = failure_text(exc)
    name = type(exc).__name__
    return f"抓取异常：{name}：{detail}" if detail else f"抓取异常：{name}"


def _require_valid_date(value: Optional[str]) -> Optional[str]:
    if value is None or not str(value).strip():
        return None
    day = normalize_trade_date(value)
    if not day:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="trade_date 需为 YYYY-MM-DD 或 YYYYMMDD",
        )
    return day


@router.post("/fetch")
async def fetch_longhubang(
    request: LonghubangFetchRequest,
    current_user: Any = Depends(require_user),
    service: LonghubangService = Depends(get_longhubang_service),
) -> Dict[str, Any]:
    """抓取当日榜单与席位明细并落库；数据源异常时返回降级空结果。"""
    # 合并生效值（运营层 AND 本账号用户层）判定要打一次库，放进线程跑：
    # 这里是 async 处理函数，同步打库会把事件循环堵住。
    await asyncio.to_thread(ensure_module_effective, "longhubang", current_user)
    day = _require_valid_date(request.trade_date)
    try:
        return await asyncio.to_thread(
            service.fetch, day, request.top_n, request.include_seats
        )
    except Exception as exc:
        logger.exception("龙虎榜抓取异常，返回降级空结果")
        return {
            "trade_date": day or "",
            "status": "degraded",
            "degraded": True,
            "source": "",
            "count": 0,
            "seat_rows": 0,
            "message": _failure_message(exc),
            "summary": {},
            "items": [],
            "sources": [],
            "attempts": [],
        }


@router.get("/ranking")
def read_longhubang_ranking(
    trade_date: Optional[str] = Query(default=None, description="交易日，留空取本地最新一天"),
    limit: int = Query(default=20, ge=1, le=200),
    symbol: Optional[str] = Query(default=None, description="给定时附带该标的的席位明细"),
    current_user: Any = Depends(require_user),
    service: LonghubangService = Depends(get_longhubang_service),
) -> Dict[str, Any]:
    """读取席位排行与营业部画像；只查本地库，不发外部请求。"""
    day = _require_valid_date(trade_date)
    return service.ranking(trade_date=day, limit=limit, symbol=symbol)


@router.post("/analyze")
async def analyze_longhubang(
    request: LonghubangAnalyzeRequest,
    current_user: Any = Depends(require_user),
    service: LonghubangService = Depends(get_longhubang_service),
) -> Dict[str, Any]:
    """对当日榜单做规则研判：五维打分、席位画像、游资追踪。"""
    # 同上：合并判定打库走线程，不堵事件循环。
    await asyncio.to_thread(ensure_module_effective, "longhubang", current_user)
    day = _require_valid_date(request.trade_date)
    return await asyncio.to_thread(service.analyze, day, request.top_n)
