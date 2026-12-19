"""持仓增强端点：定时分析任务的增删改查与手动触发（共 5 个）。

任务按用户级配置：``schedule_cron`` 到点后对该用户当前的全部底座导入持仓逐只提交分析。
本层只做配置与触发，持仓事实仍以底座导入持仓表为唯一来源：

- ``GET /jobs``：任务列表（附持仓概况与自动执行持仓账，供页面一次取全）；
- ``POST /jobs``：按周期新建任务，默认不启用；
- ``PATCH /jobs/{id}``：改周期或启停；
- ``DELETE /jobs/{id}``：删除任务；
- ``POST /jobs/{id}/trigger``：立即跑一次，语义同底座定时任务的「手动触发」。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from fusion.portfolio import job as job_module

from .deps import require_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/portfolio", tags=["fusion-portfolio"])


class JobCreateRequest(BaseModel):
    """新建定时分析任务。"""

    schedule_cron: str = Field(default=job_module.DEFAULT_CRON, description="5 段 cron：分 时 日 月 周")
    enabled: bool = Field(default=False, description="是否启用（默认不启用）")


class JobUpdateRequest(BaseModel):
    """修改任务：只覆盖显式传入的字段。"""

    schedule_cron: Optional[str] = Field(default=None, description="5 段 cron：分 时 日 月 周")
    enabled: Optional[bool] = Field(default=None, description="启用 / 停用")


@dataclass
class PortfolioService:
    """端点背后的读写封装；提交器与引擎都可注入。"""

    engine: Any = None
    submitter: Optional[Callable[..., Any]] = None

    def overview(self, user_id: str) -> Dict[str, Any]:
        jobs = job_module.list_jobs(user_id, engine=self.engine)
        holdings = job_module.holdings(user_id, engine=self.engine)
        market_value = 0.0
        for item in holdings:
            try:
                market_value += float(item.get("market_value") or 0.0)
            except (TypeError, ValueError):
                continue
        return {
            "status": "success",
            "jobs": jobs,
            "count": len(jobs),
            "default_cron": job_module.DEFAULT_CRON,
            "holdings": {
                "count": len(holdings),
                "market_value": round(market_value, 2),
                "symbols": [str(item.get("symbol")) for item in holdings],
            },
            "positions": job_module.list_positions(user_id, engine=self.engine),
        }

    def create(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        job = job_module.create_job(
            user_id,
            schedule_cron=payload.get("schedule_cron"),
            enabled=bool(payload.get("enabled")),
            engine=self.engine,
        )
        return {"status": "success", "job": job}

    def patch(self, user_id: str, job_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        job = job_module.update_job(user_id, job_id, payload, engine=self.engine)
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到该定时分析任务")
        return {"status": "success", "job": job}

    def remove(self, user_id: str, job_id: int) -> Dict[str, Any]:
        if not job_module.delete_job(user_id, job_id, engine=self.engine):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到该定时分析任务")
        return {"status": "success", "deleted": True, "id": job_id}

    def trigger(self, user_id: str, job_id: int) -> Dict[str, Any]:
        outcome = job_module.run_job(
            user_id,
            job_id,
            submitter=self.submitter,
            engine=self.engine,
        )
        if outcome.get("status") == "missing":
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到该定时分析任务")
        return {"status": "success", "run": outcome}


def get_portfolio_service() -> PortfolioService:
    return PortfolioService()


def _user_id(current_user: Any) -> str:
    return str(getattr(current_user, "id", "") or "")


@router.get("/jobs")
def list_jobs(
    current_user: Any = Depends(require_user),
    service: PortfolioService = Depends(get_portfolio_service),
) -> Dict[str, Any]:
    """列出本用户的持仓定时分析任务。"""
    return service.overview(_user_id(current_user))


@router.post("/jobs", status_code=status.HTTP_201_CREATED)
def create_job(
    request: JobCreateRequest,
    current_user: Any = Depends(require_user),
    service: PortfolioService = Depends(get_portfolio_service),
) -> Dict[str, Any]:
    """新建任务：周期 + 是否启用。"""
    try:
        return service.create(_user_id(current_user), request.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.patch("/jobs/{id}")
def patch_job(
    id: int,
    request: JobUpdateRequest,
    current_user: Any = Depends(require_user),
    service: PortfolioService = Depends(get_portfolio_service),
) -> Dict[str, Any]:
    """改周期 / 启停。"""
    try:
        return service.patch(_user_id(current_user), id, request.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/jobs/{id}")
def delete_job(
    id: int,
    current_user: Any = Depends(require_user),
    service: PortfolioService = Depends(get_portfolio_service),
) -> Dict[str, Any]:
    """删除任务。"""
    return service.remove(_user_id(current_user), id)


@router.post("/jobs/{id}/trigger")
def trigger_job(
    id: int,
    current_user: Any = Depends(require_user),
    service: PortfolioService = Depends(get_portfolio_service),
) -> Dict[str, Any]:
    """立即跑一次：逐只提交底座单标的分析。"""
    return service.trigger(_user_id(current_user), id)
