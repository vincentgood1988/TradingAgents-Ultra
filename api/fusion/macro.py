"""宏观端点：周期定位（M4）与宏观数据直连（M5，按数据集的三级链取数）。

两个端点都是 GET 且只读：

- ``GET /v1/fusion/macro/cycle``：康波阶段 + 美林时钟象限 + 政策取向 + 九维指标 +
  行业映射 + 逐数据集最新期（``dataset_periods``），快照过期时标 ``stale=true``；
- ``GET /v1/fusion/macro/stat``：宏观数据清单与九维指标（序列正文不下发，字段留空列表），
  ``sync=true`` 时按数据集的三级链（统计局 → a-stock-data → akshare）尝试实采并落库。

``/macro/stat`` 优先读定时任务算好的统计快照，本地没有快照时才现场渲染，
两条路径都带 ``computed_live``：读快照回 ``false``，现场计算回 ``true``。

默认关闭：``FUSION_ENABLE_MACRO`` 与 ``FUSION_MACRO_LIVE`` 任一为 false 时
``sync=true`` **不发任何外部请求**，只回提示；``demo=true`` 用内置样例现算，
不读库、不写库、不联网。取数失败回落到上一快照并标注 ``stale=true``，
本地没有快照时返回 ``status=empty``，不给数字。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Mapping, Optional

from fastapi import APIRouter, Depends, Query

from fusion.macro import nbs_api, scheduler, snapshot

from .deps import require_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/macro", tags=["fusion-macro"])

#: 读快照与现场渲染共用的空同步结果（``sync`` 字段必填；每次取用时复制一份）。
NO_SYNC = {"requested": False, "live": False, "fetched": 0, "errors": 0}

#: 本地没有快照时的提示语（不含任何数字）。
NO_SNAPSHOT = "本地尚无宏观快照，可用手动触发一次宏观数据同步（统计局 → a-stock-data → akshare 逐数据集三级链）"
LIVE_OFF = "实采开关未开启，未发起外部请求"
SOURCE_DOWN = "宏观数据源（统计局 → a-stock-data → akshare，按数据集逐级）全部不可用，返回上一快照并标注 stale=true"


class MacroService:
    """把快照库、按数据集的三级链（统计局 → a-stock-data → akshare）取数与演示样例拼成两个端点的响应体。"""

    def __init__(self, engine: Any = None, fetcher: Any = None) -> None:
        self._engine = engine
        self._fetcher = fetcher

    # -- 端点实现 ---------------------------------------------------------

    def cycle(self, demo: bool = False) -> Dict[str, Any]:
        """周期定位：优先演示样例，其次本地最新快照。"""
        if demo:
            view = snapshot.cycle_view(self._demo_payload(), demo=True)
            view["message"] = ""
            return view
        row = snapshot.load_latest(self._engine)
        if row is None:
            return snapshot.empty_cycle(NO_SNAPSHOT)
        view = snapshot.cycle_view(row)
        view["stale"] = snapshot.is_stale(row)
        view["message"] = snapshot.message_for(
            stale=view["stale"], snapshot_date=row.get("snapshot_date")
        )
        return view

    def stat(self, demo: bool = False, sync: bool = False) -> Dict[str, Any]:
        """宏观数据（取数走统计局 → a-stock-data → akshare 逐数据集三级链）：演示样例 / 实采同步 / 读统计快照 / 现场渲染。"""
        if demo:
            return self._stamp_live(self._demo_stat(sync), live=True)
        if sync:
            return self._stamp_live(self._sync(), live=True)
        stored = scheduler.load_stat_snapshot(engine=self._engine)
        if stored is not None:
            return self._stored_stat(stored)
        return self._stamp_live(self._live_stat(), live=True)

    def _stored_stat(self, stored: Mapping[str, Any]) -> Dict[str, Any]:
        """读快照路径：正文取自快照，**新鲜度按当下重算**，不沿用写入时刻的旧判定。

        快照落盘时的 ``stale`` / ``stale_state`` / ``data_lag_*`` / ``message``
        是那一刻算的，而 ``staleness()`` 是拿 ``data_date`` 跟北京时间的今天比。
        原样回放旧值会让一份越放越旧的快照长期报「新鲜」，等于拿旧数据冒充新数据；
        故这里用同一份 ``stat_view`` 重渲染一次：取数与统计仍来自快照，
        新鲜度判定一律用当下时间；序列正文不下发（见 ``_stat_for_response``）。
        """
        payload = dict(stored.get("payload") or {})
        view = snapshot.stat_view(payload, include_series=False)
        view["as_of"] = payload.get("as_of")
        view["sync"] = dict(payload.get("sync") or NO_SYNC)
        view["computed_live"] = False
        view["computed_at"] = stored.get("computed_at")
        return view

    def _demo_stat(self, sync: bool) -> Dict[str, Any]:
        view = snapshot.stat_view(self._demo_payload(), demo=True, include_series=False)
        view["sync"] = {"requested": bool(sync), "live": False, "fetched": 0, "errors": 0}
        return view

    def _live_stat(self) -> Dict[str, Any]:
        """现场渲染路径：按最新一次宏观快照渲染，空库时只回状态与提示。"""
        row = snapshot.load_latest(self._engine)
        if row is None:
            view = snapshot.empty_stat(NO_SNAPSHOT)
            view["sync"] = {"requested": False, "live": False, "fetched": 0, "errors": 0}
            return view
        return self._stat_for_response(row)

    @staticmethod
    def _stat_for_response(row: Mapping[str, Any]) -> Dict[str, Any]:
        """接口响应用的渲染：字段与落快照的 ``scheduler.stat_body`` 一致，只是不下发序列正文。

        落快照那条路必须留全量序列（内部重算 ``datasets`` 与回放都靠它），
        这里于是只取 ``stat_body`` 的字段口径，渲染改由本函数传 ``include_series=False``。
        """
        view = snapshot.stat_view(row, include_series=False)
        view["sync"] = dict(NO_SYNC)
        return view

    @staticmethod
    def _stamp_live(view: Dict[str, Any], live: bool) -> Dict[str, Any]:
        """给现场计算出的响应补上两个必填标记：是否现算、算的时刻。"""
        from fusion import db as fusion_db

        view["computed_live"] = bool(live)
        view["computed_at"] = fusion_db.now_iso()
        return view

    # -- 实采 -------------------------------------------------------------

    def _sync(self) -> Dict[str, Any]:
        """实采一轮：按数据集跑 ``scheduler.collect_chain()`` 的三级链（统计局 → a-stock-data → akshare）。

        逐数据集三级链是唯一取数口径：一级统计局直连，缺的序列由二级 a-stock-data 补
        （社融口径只有它有），再由三级 akshare 兜底。成功落库，一级一条都没取到时回落上一快照。
        """
        if not nbs_api.live_enabled():
            view = self._current_stat_or_empty(LIVE_OFF)
            view["sync"] = {"requested": True, "live": False, "fetched": 0, "errors": 0}
            return view
        result = self._fetch()
        rows: List[Dict[str, Any]] = list(result.get("series") or [])
        errors: List[Dict[str, Any]] = list(result.get("errors") or [])
        if not rows:
            view = self._current_stat_or_empty(SOURCE_DOWN, stale=True)
            view["sync"] = {"requested": True, "live": True, "fetched": 0, "errors": len(errors)}
            return view
        payload = snapshot.compose(
            values=nbs_api.indicator_overrides(rows),
            series=rows,
            errors=errors,
            source=str(result.get("source") or "nbs"),
        )
        stored = snapshot.record(payload, engine=self._engine)
        view = snapshot.stat_view(stored, include_series=False)
        view["sync"] = {"requested": True, "live": True, "fetched": len(rows), "errors": len(errors)}
        return view

    def _fetch(self) -> Dict[str, Any]:
        """取数：注入 ``fetcher`` 时走单级；否则走按数据集的三级链（见 ``scheduler``）。"""
        if self._fetcher is None:
            chain = scheduler.collect_chain()
            return {
                "source": str(chain.get("source") or ""),
                "series": list(chain.get("series") or []),
                "errors": list(chain.get("errors") or []),
                "message": str(chain.get("message") or ""),
            }
        try:
            return self._fetcher()
        except Exception as exc:  # 单级取数整体异常同样走上一快照回落
            logger.warning("宏观取数异常：%s", type(exc).__name__)
            return {"series": [], "errors": [{"series": "", "error": type(exc).__name__}]}

    def _current_stat_or_empty(self, message: str, stale: bool = False) -> Dict[str, Any]:
        row = snapshot.load_latest(self._engine)
        if row is None:
            view = snapshot.empty_stat(message, stale=stale)
            view["message"] = message
            return view
        view = scheduler.stat_body(row, include_series=False)
        if stale:
            view["stale"] = True
        view["message"] = message
        return view

    # -- 演示样例 ---------------------------------------------------------

    def _demo_payload(self) -> Dict[str, Any]:
        series = nbs_api.demo_series()
        return snapshot.compose(
            values=nbs_api.indicator_overrides(series),
            series=series,
            source="nbs",
            demo=True,
        )


_service: Optional[MacroService] = None


def get_macro_service() -> MacroService:
    global _service
    if _service is None:
        _service = MacroService()
    return _service


@router.get("/cycle")
def read_macro_cycle(
    demo: bool = Query(default=False, description="用内置样例数据现算，不读库不发请求"),
    current_user: Any = Depends(require_user),
    service: MacroService = Depends(get_macro_service),
) -> Dict[str, Any]:
    """周期定位：康波阶段 + 美林时钟象限 + 政策取向 + 九维指标 + 行业映射。"""
    return service.cycle(demo=demo)


@router.get("/stat")
def read_macro_stat(
    demo: bool = Query(default=False, description="用内置样例数据现算，不读库不发请求"),
    sync: bool = Query(
        default=False,
        description="按数据集的三级链（统计局 → a-stock-data → akshare）尝试实采并落库（需开启实采开关）",
    ),
    current_user: Any = Depends(require_user),
    service: MacroService = Depends(get_macro_service),
) -> Dict[str, Any]:
    """宏观数据清单与序列（取数走逐数据集三级链：统计局 → a-stock-data → akshare）；实采失败回落到上一快照并标注 stale=true。"""
    return service.stat(demo=demo, sync=sync)
