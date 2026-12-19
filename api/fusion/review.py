"""复盘端点：跑一次复盘、区间总览、逐笔归因、逐笔回溯、反哺建议（共 5 个）。

五个端点都不发外部请求、不下单、不改交易与持仓：

- ``POST /run``：按区间与范围触发一次复盘，算出快照与逐笔归因后返回主快照编号；
- ``GET /summary``：区间指标总览；有快照读快照，没有就按当前成交现算（不落库）；
- ``GET /attribution``：逐笔归因明细，含「当时论据 vs 实际走势」；
- ``GET /trades``：逐笔回溯，带报告、候选池与盯盘事件的来处；
- ``POST /feedback``：只出反哺建议，不写任何配置、不改策略与提示词。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from fusion.review import snapshot as review_snapshot

from .deps import require_user

router = APIRouter(prefix="/review", tags=["fusion-review"])


class RunRequest(BaseModel):
    """一次复盘的范围与区间。"""

    start: Optional[str] = Field(default=None, description="区间起（含），YYYY-MM-DD，留空取最近 30 天")
    end: Optional[str] = Field(default=None, description="区间止（含），YYYY-MM-DD，留空取今天")
    scope: str = Field(
        default="all",
        description="复盘范围：all 全维度 / strategy 按策略 / analyst 按分析师 / market_phase 按市场阶段",
    )


class FeedbackRequest(BaseModel):
    """反哺建议的统计区间。"""

    start: Optional[str] = Field(default=None, description="区间起（含），YYYY-MM-DD")
    end: Optional[str] = Field(default=None, description="区间止（含），YYYY-MM-DD")


@dataclass
class ReviewService:
    """端点背后的复盘读写封装；引擎可注入，便于用临时库验证。"""

    engine: Any = None

    def run(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return review_snapshot.run(
            user_id,
            start=payload.get("start"),
            end=payload.get("end"),
            scope=str(payload.get("scope") or "all"),
            engine=self.engine,
        )

    def summary(self, user_id: str, start: Optional[str], end: Optional[str]) -> Dict[str, Any]:
        return review_snapshot.summary(user_id, start, end, engine=self.engine)

    def attribution(self, user_id: str, snapshot_id: Optional[int]) -> Dict[str, Any]:
        return review_snapshot.attributions(user_id, snapshot_id=snapshot_id, engine=self.engine)

    def trades(
        self,
        user_id: str,
        start: Optional[str],
        end: Optional[str],
        limit: int,
        include_open: bool,
    ) -> Dict[str, Any]:
        return review_snapshot.trade_trail(
            user_id,
            start,
            end,
            limit=limit,
            include_open=include_open,
            engine=self.engine,
        )

    def feedback(self, user_id: str, start: Optional[str], end: Optional[str]) -> Dict[str, Any]:
        return review_snapshot.feedback(user_id, start, end, engine=self.engine)


def get_review_service() -> ReviewService:
    return ReviewService()


def _user_id(current_user: Any) -> str:
    return str(getattr(current_user, "id", "") or "")


def _bad_request(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/run")
def run_review(
    request: RunRequest,
    current_user: Any = Depends(require_user),
    service: ReviewService = Depends(get_review_service),
) -> Dict[str, Any]:
    """跑一次复盘并落快照；同一区间重跑覆盖旧快照，不堆历史。"""
    try:
        return service.run(_user_id(current_user), request.model_dump())
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.get("/summary")
def read_summary(
    start: Optional[str] = Query(default=None, description="区间起（含），YYYY-MM-DD"),
    end: Optional[str] = Query(default=None, description="区间止（含），YYYY-MM-DD"),
    current_user: Any = Depends(require_user),
    service: ReviewService = Depends(get_review_service),
) -> Dict[str, Any]:
    """区间总览：五项指标、持仓天数分布与三维分组。"""
    try:
        return service.summary(_user_id(current_user), start, end)
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.get("/attribution")
def read_attribution(
    snapshot_id: Optional[int] = Query(default=None, description="快照编号；留空取最新一次复盘"),
    current_user: Any = Depends(require_user),
    service: ReviewService = Depends(get_review_service),
) -> Dict[str, Any]:
    """逐笔归因：当时论据与实际走势并列，附四值结论与理由。"""
    return service.attribution(_user_id(current_user), snapshot_id)


@router.get("/trades")
def read_trades(
    start: Optional[str] = Query(default=None, description="区间起（含），YYYY-MM-DD"),
    end: Optional[str] = Query(default=None, description="区间止（含），YYYY-MM-DD"),
    limit: int = Query(default=100, ge=1, le=500, description="返回条数上限"),
    include_open: bool = Query(default=True, description="是否包含尚未平仓的买入"),
    current_user: Any = Depends(require_user),
    service: ReviewService = Depends(get_review_service),
) -> Dict[str, Any]:
    """逐笔回溯：每笔成交回到当时的分析结论与候选池来处。"""
    try:
        return service.trades(_user_id(current_user), start, end, limit, include_open)
    except ValueError as exc:
        raise _bad_request(exc) from exc


@router.post("/feedback")
def read_feedback(
    request: Optional[FeedbackRequest] = None,
    current_user: Any = Depends(require_user),
    service: ReviewService = Depends(get_review_service),
) -> Dict[str, Any]:
    """反哺建议：只出建议，改参数需人工确认后才生效。"""
    payload = request or FeedbackRequest()
    try:
        return service.feedback(_user_id(current_user), payload.start, payload.end)
    except ValueError as exc:
        raise _bad_request(exc) from exc
