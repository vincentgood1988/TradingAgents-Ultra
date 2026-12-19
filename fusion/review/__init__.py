"""复盘与绩效归因：指标口径、三维归因、快照落库三块各自独立。

- :mod:`fusion.review.metrics`：五项区间指标与持仓天数分布，纯函数、不碰库；
- :mod:`fusion.review.attribution`：策略 / 分析师 / 市场阶段三维归因与逐笔命中判定；
- :mod:`fusion.review.snapshot`：从成交读起、算完落到复盘快照与逐笔归因两张表；
- :mod:`fusion.review.scheduler`：把复盘日更登记进底座任务类型注册表，导入本包时即生效。
"""

from __future__ import annotations

from . import scheduler

__all__ = ["scheduler"]
