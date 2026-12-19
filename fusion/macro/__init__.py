"""宏观周期（M4）+ 宏观数据直连（M5）：九维指标 / 康波 / 美林时钟 / 快照。

对外入口按需惰性导入——**除了 ``scheduler``**：

- ``indicators.INDICATORS``：九维指标定义（不增不减）；
- ``clock.PHASES``：美林投资时钟四象限（复苏 / 过热 / 滞胀 / 衰退）；
- ``kondratieff.judge``：康波长波阶段判定；
- ``nbs_api.fetch_all``：国家统计局直连（按数据集取数的一级源）；
- ``astock_api.fetch_all``：a-stock-data 宏观通道（二级源，补统计局没有的央行社融口径）；
- ``akshare_api.fetch_all``：akshare 宏观序列取数（三级兜底源）；
- ``official_api``：人行 / 中债 / 东财官方口径（社融增量那条被 ``astock_api`` 复用）；
- ``collect``：三个取数源共用的骨架（逐条容错、缺口记账、行形状、期码口径）；
- ``snapshot.compose / record / cycle_view / stat_view / context_text``：
  快照组帧、落库、两个端点的出参，以及供 ``macro_analyst`` 注入的上游上下文；
- ``scheduler``：把宏观日更登记进底座任务类型注册表。

``scheduler`` 是本包唯一**急切导入**的子模块，因此**不**在 ``__all__`` 里：登记必须发生在
导入链上，晚一步就没有宏观日更这个任务类型，惰性对它无从谈起；把它留在 ``__all__`` 只会让
这份「按需取用」的名单宣称一件代码没做的事。它仍是本包的真实属性（``fusion.macro.scheduler``），
``from fusion.macro import scheduler`` 照常可用，只是 ``from fusion.macro import *`` 不再带它。
它是唯一会拉起 ``fusion.adapters``（连带 ``requests``）的子模块，所以「导入本包不加载
网络依赖」这句话对本包不成立；其余子模块（``__all__`` 里那份名单）仍是惰性导入，
第一次取用时才加载（``nbs_api`` / ``akshare_api`` 的 ``requests`` / ``akshare`` / ``pandas``
都在那一层）。
"""

from __future__ import annotations

from importlib import import_module
from types import ModuleType

__all__ = [
    "akshare_api",
    "astock_api",
    "clock",
    "collect",
    "indicators",
    "kondratieff",
    "nbs_api",
    "official_api",
    "snapshot",
]


def __getattr__(name: str) -> ModuleType:
    """惰性暴露子模块：``__all__`` 里的名字都还没被导入，取用时才加载其依赖。"""
    if name in __all__:
        return import_module(f"{__name__}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# 登记必须发生在导入链上：这里显式导入调度子模块，任务类型随之登记。它是本包唯一的急切
# 导入，所以不在 ``__all__``（惰性名单）里——名单与行为对不上时，人读的是名单。
from . import scheduler  # noqa: E402  (放在 __getattr__ 之后，保持惰性入口在前)
