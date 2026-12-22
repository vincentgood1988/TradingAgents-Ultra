"""选股端点：策略清单、执行选股、查看候选池。"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from admin import quota_store
from fusion.picker.base import PickerUnavailable, StrategyError, StrategyExecutionError
from fusion.picker.service import StockPickerService

from .deps import ensure_module_effective, require_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/picker", tags=["fusion-picker"])

#: 执行期崩溃的对外文案：错误原文（驱动报错、连接串、堆栈）不进响应体，只进日志与运行记录。
PICKER_EXECUTION_FAILED = "选股执行异常（服务端问题，本次已计入当日次数，请稍后重试或反馈）"

_service: Optional[StockPickerService] = None


def get_picker_service() -> StockPickerService:
    global _service
    if _service is None:
        _service = StockPickerService()
    return _service


class PickerRunRequest(BaseModel):
    strategy_id: Optional[str] = Field(default=None, description="策略标识，留空走主力选股")
    text: Optional[str] = Field(default=None, description="自然语言条件串，给定时优先于策略标识")
    top_n: Optional[int] = Field(default=None, ge=1, le=100)
    params: Dict[str, Any] = Field(default_factory=dict, description="条件串占位符参数")


@router.get("/strategies")
def list_picker_strategies(
    current_user: Any = Depends(require_user),
    service: StockPickerService = Depends(get_picker_service),
) -> Dict[str, Any]:
    """列出可用策略及其条件串模板，不发任何外部请求。"""
    strategies: List[Dict[str, Any]] = service.list_strategies()
    return {"strategies": strategies, "total": len(strategies)}


def _user_model_overrides(current_user: Any) -> Dict[str, Any]:
    """本账号在设置里保存的模型接入（含解密后的自带 Key）；没登录 / 没配 / 读不到都返回空字典。

    取值口径复用 ``api.main._user_config_overrides``（与「发起分析」同源，Key 由它解密），
    只在键名上把 ``backend_url`` 归一成解析层认的 ``base_url``。读不到就返回空，由解析层
    回落到系统兜底 Key，不在这里抛错打断选股。
    """
    user_id = getattr(current_user, "id", None)
    if not user_id:
        return {}
    from api.main import _user_config_overrides  # 局部导入避免与 api.main 的装配顺序打架

    try:
        overrides = dict(_user_config_overrides(str(user_id)))
    except Exception as exc:  # noqa: BLE001 - 读用户配置失败不拦选股，交由系统兜底 Key
        logger.warning("读取用户模型配置失败，本次走系统兜底模型：%s", type(exc).__name__)
        return {}
    base_url = overrides.pop("backend_url", None)
    if base_url:
        overrides["base_url"] = base_url
    return overrides


async def _refund_picker_quota(current_user: Any, counted_at: Optional[datetime] = None) -> None:
    """把这次扣掉的选股额度还回去；退款自身出错只留痕，不许盖掉调用方的原始错误。

    ``counted_at`` 是 ``ensure_quota`` 返回的「这次计次用的那个时刻」，两个桶的退款都按它算
    日期键与小时键：退款不能自己重新取钟，跨整点时那样会把扣在 10 点的那一次退到 11 点的
    行上（10 点那格白挂着、11 点那格被凭空减一）。

    ``refund_quota`` 内部已经把写库失败吞成日志与 ``None``，这里再包一层是为了兜住别的
    意外（取用户 id、线程调度）：400/503 的语义比「退没退成功」重要，原始异常必须照常抛出去。
    """
    try:
        await asyncio.to_thread(
            quota_store.refund_quota, current_user, quota_store.KIND_PICKER, now=counted_at
        )
    except Exception as exc:  # noqa: BLE001 - 退款失败不改变这次请求的失败语义
        logger.warning("选股失败后的配额退款未生效：%s", type(exc).__name__)


@router.post("/run")
async def run_picker(
    request: PickerRunRequest,
    current_user: Any = Depends(require_user),
    service: StockPickerService = Depends(get_picker_service),
) -> Dict[str, Any]:
    """执行一次选股；本地兜底筛法优先，本地缺字段时才向问财要。"""
    # 合并生效值（运营层 AND 本账号用户层）判定要打一次库，放进线程跑：
    # 这里是 async 处理函数，同步打库会把事件循环堵住。
    await asyncio.to_thread(ensure_module_effective, "picker", current_user)
    # 免费期配额：与智能分析各算各的，自带 Key 与已过免费期的用户直接放行。
    # 判定要连查几张表，放进线程跑：这里是 async 处理函数，同步打库会把事件循环堵住。
    # 返回值是这次计次用的时刻，400/503 两条退款分支都拿它算桶，退款不重新取钟。
    counted_at = await asyncio.to_thread(
        quota_store.ensure_quota, current_user, quota_store.KIND_PICKER
    )
    # 本账号自带模型接入（含解密后的 Key）：读库放线程跑，避免同步打库堵住事件循环。
    # 没配 / 读不到返回空，解析层会回落到系统兜底 Key。
    model_overrides = await asyncio.to_thread(_user_model_overrides, current_user)
    try:
        return await service.run(
            strategy_id=request.strategy_id,
            text=request.text,
            top_n=request.top_n,
            params=request.params,
            model_overrides=model_overrides,
        )
    except StrategyExecutionError as exc:
        # 策略执行期抛的未预期异常是我们自己的错：这一次照常算数，不退额度，
        # 也不给「重试就能绕过配额」留口子。分支必须排在父类 StrategyError 之前。
        logger.warning("选股执行失败（服务端异常）：%s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=PICKER_EXECUTION_FAILED,
        ) from exc
    except StrategyError as exc:
        # 策略或参数不合法：用户没拿到结果，这一次不该留在额度里。
        await _refund_picker_quota(current_user, counted_at)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except PickerUnavailable as exc:
        # 上游取数整条链都不可用：上游挂着的那段时间反复点，不能每点一次少一次。
        await _refund_picker_quota(current_user, counted_at)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.get("/pool")
def read_picker_pool(
    strategy_id: Optional[str] = Query(default=None, description="按策略过滤，留空返回全部"),
    limit: int = Query(default=50, ge=1, le=200),
    current_user: Any = Depends(require_user),
    service: StockPickerService = Depends(get_picker_service),
) -> Dict[str, Any]:
    """读取候选池；只查本地库，不发外部请求。"""
    items = service.pool(strategy_id=strategy_id, limit=limit)
    return {
        "items": items,
        "total": len(items),
        "latest_run": service.latest_run(strategy_id=strategy_id),
    }
