"""实盘交易端点：账户快照、下单、撤单、模拟盘资金读写（共 5 个）。

这些端点自身不取任何行情、不连券商：

- ``GET /account``：账户快照 + 九道闸门状态 + 当日台账 + 最近委托；模块未启用时照常返回，
  页面可先看清闸门再决定是否开启；
- ``POST /order``：需二次确认凭据（``confirm_token``），闸门判定与审计由
  :class:`fusion.trading.order.TradingService` 承担，拒单一律 403/400 并在审计表留痕；
- ``POST /cancel``：只对未成交的挂单生效，撤单结果回写审计表状态；
- ``GET|PUT /sim-capital``：当前登录用户的模拟盘初始资金。**每用户一份**，用户自己在交易页改；
  ``user_id`` 只从 ``require_user`` 取，不从请求体、不从查询参数取。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from fusion.trading.order import DEFAULT_TRADE_LIMIT, MAX_TRADE_LIMIT, TradingService

from .deps import require_user

router = APIRouter(prefix="/trading", tags=["fusion-trading"])


class OrderRequest(BaseModel):
    """一笔委托：标的 + 方向 + 数量 + 价格 + 二次确认凭据。"""

    symbol: str = Field(..., description="标的代码，600519 / 600519.SH 均可")
    side: str = Field(..., description="方向：buy 买入 / sell 卖出")
    qty: int = Field(..., description="数量（100 股的整数倍）")
    price: float = Field(
        ...,
        allow_inf_nan=False,
        description="委托价（元）；只接受有限数，NaN / ±Inf 一律拒绝，不降级为 0 或任何默认价",
    )
    price_type: str = Field(default="limit", description="价格类型：limit 限价 / market 市价")
    confirm_token: Optional[str] = Field(
        default=None, description="二次确认凭据；人工单必填，缺失即被闸门④ 拒绝"
    )
    source: str = Field(default="manual", description="来源：manual 手动 / auto 自动")
    watch_id: Optional[int] = Field(default=None, description="自动单必填：触发的盯盘配置")
    event_id: Optional[int] = Field(default=None, description="自动单必填：触发的盯盘事件")
    report_id: Optional[str] = Field(default=None, description="复盘关联：该标的当时的分析报告")
    pool_id: Optional[int] = Field(default=None, description="复盘关联：候选池记录")


class CancelRequest(BaseModel):
    """撤单请求：按券商或模拟盘的委托单号撤销未成交的挂单。"""

    order_id: str = Field(..., description="委托单号")


class SimCapitalRequest(BaseModel):
    """模拟盘初始资金：只收这一个字段。

    请求体里**没有** ``user_id``：谁登录就是谁的账户，多带一个身份字段只会让人以为
    可以替别人改资金。正负与有限性由服务层判（422），这里不做第二份口径。
    """

    initial_cash: float = Field(..., description="模拟盘初始资金（元），必须是大于 0 的有限数")


def get_trading_service() -> TradingService:
    return TradingService()


def _user_id(current_user: Any) -> str:
    return str(getattr(current_user, "id", "") or "")


@router.get("/account")
def read_account(
    limit: int = Query(default=DEFAULT_TRADE_LIMIT, ge=1, le=MAX_TRADE_LIMIT),
    current_user: Any = Depends(require_user),
    service: TradingService = Depends(get_trading_service),
) -> Dict[str, Any]:
    """账户概览 + 九道闸门 + 最近委托。"""
    return service.account(_user_id(current_user), limit=limit)


@router.post("/order")
def place_order(
    request: OrderRequest,
    current_user: Any = Depends(require_user),
    service: TradingService = Depends(get_trading_service),
) -> Dict[str, Any]:
    """下单：先过九道闸门，再落 ``fusion_trade_log``。"""
    try:
        return service.submit(_user_id(current_user), request.model_dump())
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/sim-capital")
def read_sim_capital(
    current_user: Any = Depends(require_user),
    service: TradingService = Depends(get_trading_service),
) -> Dict[str, Any]:
    """当前用户的模拟盘初始资金；没设置过回出厂默认值，状态码仍是 200（不是 404）。"""
    return service.sim_capital(_user_id(current_user))


@router.put("/sim-capital")
def update_sim_capital(
    request: SimCapitalRequest,
    current_user: Any = Depends(require_user),
    service: TradingService = Depends(get_trading_service),
) -> Dict[str, Any]:
    """改本用户的模拟盘初始资金：非法值 422，成功回读同一份（不回显请求里的原值）。"""
    return service.save_sim_capital(_user_id(current_user), request.initial_cash)


@router.post("/cancel")
def cancel_order(
    request: CancelRequest,
    current_user: Any = Depends(require_user),
    service: TradingService = Depends(get_trading_service),
) -> Dict[str, Any]:
    """撤单：只对未成交的挂单生效。"""
    try:
        return service.cancel(_user_id(current_user), request.model_dump())
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
