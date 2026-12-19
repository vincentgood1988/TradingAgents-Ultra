"""运营端总览看板：四张指标卡、七日趋势与宏观数据同步状态，权限点 ``view_log``。

读数全部来自看板存储层的现算结果，接口只负责拼装响应与标出当前操作者；
宏观数据同步状态只读已落库的统计快照，不触发同步、不写库、不碰外部数据源。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from fastapi import APIRouter, Depends

from admin import dashboard_store
from admin.accounts import AdminAccount
from api.admin import support
from api.admin.deps import require_view_log
from fusion.macro import nbs_api, scheduler

router = APIRouter(tags=["admin-dashboard"])

#: 还没有统计快照时的提示：本卡只回放已落库的读数，补采走「平台任务 › 宏观每日 › run-now」。
NO_MACRO_SNAPSHOT = "还没有宏观统计快照：宏观每日任务跑过一轮后，这里才回放已落库的读数"

#: 序列 → 所属数据集：键取自 ``nbs_api.NBS_SERIES``，不另抄一份清单。
SERIES_DATASET: Dict[str, str] = {
    str(item.get("key") or ""): str(item.get("dataset") or "")
    for item in nbs_api.NBS_SERIES
    if str(item.get("key") or "")
}


def _dataset_errors(errors: Any) -> Dict[str, str]:
    """逐数据集的失败原因：按 ``series`` 归到数据集，同一条原因只留一次。

    读不出来源的序列不进任何数据集：硬塞给某个数据集等于替它认领一次它没报过的失败。
    """
    reasons: Dict[str, List[str]] = {}
    for item in errors or []:
        if not isinstance(item, Mapping):
            continue
        key = SERIES_DATASET.get(str(item.get("series") or ""))
        if not key:
            continue
        # 主源的 ``error`` 只是异常类名，人读的那句话在 ``message``；先取人话。
        text = str(item.get("message") or item.get("error") or item.get("reason") or "").strip()
        if text and text not in reasons.setdefault(key, []):
            reasons[key].append(text)
    return {key: "；".join(items) for key, items in reasons.items()}


def _snapshot_dataset_row(
    spec: Mapping[str, str],
    row: Mapping[str, Any],
    period: Optional[str],
    count: int,
    synced_at: Optional[str],
    error: str,
) -> Dict[str, Any]:
    """一个数据集的只读状态：采到过才有同步时刻，没采到就明说「未采到」。"""
    collected = bool(count) or bool(period)
    return {
        "key": spec["key"],
        "name": spec["name"],
        "path": spec["path"],
        "period": period,
        "count": count,
        # 从没采到过时 ``synced_at`` 为 null：不拿批次时刻给空数据集伪造一条同步记录。
        "last_sync": synced_at if collected else None,
        "collected": collected,
        "status": str(row.get("status") or ("synced" if collected else "pending")),
        "status_label": str(row.get("status_label") or ("已同步" if collected else "待同步")),
        "error": error,
    }


def macro_datasets(engine: Any = None) -> Dict[str, Any]:
    """五个数据集的最新快照状态：只读 ``fusion_macro_stat_snapshot`` 的正文，不现采。"""
    stored = scheduler.load_stat_snapshot(engine=engine)
    payload = dict(stored.get("payload") or {}) if stored else {}
    periods = dict(payload.get("dataset_periods") or {})
    rows = {
        str(item.get("key") or ""): item
        for item in (payload.get("datasets") or [])
        if isinstance(item, Mapping)
    }
    counts: Dict[str, int] = {}
    for item in payload.get("series") or []:
        if not isinstance(item, Mapping):
            continue
        # 老快照的序列行可能只有 ``series_code``：按同一份 ``NBS_SERIES`` 反查数据集。
        key = str(
            item.get("dataset")
            or SERIES_DATASET.get(str(item.get("series_code") or ""))
            or ""
        )
        if key:
            counts[key] = counts.get(key, 0) + 1
    reasons = _dataset_errors(payload.get("errors"))
    computed_at = str(stored.get("computed_at") or "") if stored else ""
    datasets = []
    for spec in nbs_api.DATASETS:
        key = spec["key"]
        row = rows.get(key) or {}
        count = int(row.get("count") if row.get("count") is not None else counts.get(key, 0))
        datasets.append(
            _snapshot_dataset_row(
                spec,
                row,
                periods.get(key),
                count,
                computed_at or None,
                reasons.get(key, ""),
            )
        )
    return {
        "status": "ok" if stored else "empty",
        "computed_at": computed_at or None,
        "data_date": str(payload.get("data_date") or ""),
        "message": "" if stored else NO_MACRO_SNAPSHOT,
        "datasets": datasets,
    }


@router.get("/dashboard")
def dashboard(current: AdminAccount = Depends(require_view_log)) -> Dict[str, Any]:
    """注册用户、有效订阅、今日收入、待审批与最近七天的趋势。"""
    body = dashboard_store.payload()
    body.update(support.viewer_payload(current))
    return body


@router.get("/macro/datasets")
def read_macro_datasets(current: AdminAccount = Depends(require_view_log)) -> Dict[str, Any]:
    """五个数据集的上次同步与是否采到：只读已落库快照，不触发同步。"""
    return macro_datasets()


__all__ = ["router"]
