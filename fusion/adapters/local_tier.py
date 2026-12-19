"""本地存储层（降级链第 0 级）：声明、新鲜度判定与落后即投递补数。

:func:`judge_freshness` 只做纯判定；声明了 ``compare`` 的时间戳字段先验定宽形状
（形状不符按 ``stale``）。:func:`ensure_local_fresh` 在判定之后多做一件事：
``stale`` / ``empty`` 时把补数交给后台调度器，投递立即返回，不阻塞本次取数。
执行器仍按原口径继续走网络链——补数是后台补，不是等它补完再用。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from typing import Callable, Literal, Optional

logger = logging.getLogger(__name__)

#: 时间戳字段的定宽形状：``%Y-%m-%d %H:%M:%S.%f``，26 个字符。
#: 定宽同格式是「字符串字典序 = 时间先后」的前提；比较前先验形状，不解析时区。
TIMESTAMP_STAMP_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{6}$")
TIMESTAMP_STAMP_FORMAT = "%Y-%m-%d %H:%M:%S.%f"


@dataclass(frozen=True)
class LocalTier:
    """一个字段的本地存储层声明。"""

    field: str
    table: str
    expected_key: Callable[[], str]
    latest_key: Callable[[], Optional[str]]
    backfill: Callable[[str, str], int]
    #: 时间戳字段用时间比较；不传时保持旧的「业务键相等」判据。
    compare: Optional[Callable[[str, str], bool]] = None


@dataclass(frozen=True)
class Freshness:
    """一次新鲜度判定的结果；``state`` 取值 ``fresh`` / ``stale`` / ``empty``。

    ``backfill_scheduled`` 只在 :func:`ensure_local_fresh` 走过投递时为真；纯判定
    （:func:`judge_freshness`）不投递，该字段保持 ``False``，现有调用方行为不变。
    """

    state: Literal["fresh", "stale", "empty"]
    expected: str
    local_latest: Optional[str]
    backfill_scheduled: bool = False


def is_canonical_stamp(value: object) -> bool:
    """是不是 :data:`TIMESTAMP_STAMP_FORMAT` 的定宽串（26 字符，形状检查，不解析时区）。"""
    if not isinstance(value, str) or len(value) != 26:
        return False
    return TIMESTAMP_STAMP_PATTERN.match(value) is not None


def judge_freshness(tier: LocalTier) -> Freshness:
    """判定本地数据是否新鲜：本地无数据为 ``empty``，判据成立为 ``fresh``，其余为 ``stale``。

    默认判据仍是 ``latest == expected``（业务键相等），现有字段一行不改；声明了
    ``compare`` 的时间戳字段按 ``compare(latest, expected)`` 判定，例如
    ``lambda latest, expected: latest >= expected``。

    ``compare`` 分支只对 :func:`is_canonical_stamp` 认的定宽时间戳成立：字符串字典序
    只有在两侧格式、宽度一致时才等于时间先后。形状不符（如少了微秒、换了分隔符）
    一律按 ``stale`` 处理并留一条 warning，绝不让 ``latest >= expected`` 静默判成 fresh。
    """
    expected = tier.expected_key()
    latest = tier.latest_key()
    if latest is None:
        return Freshness(state="empty", expected=expected, local_latest=None)
    if tier.compare is None:
        fresh = latest == expected
    elif not is_canonical_stamp(latest) or not is_canonical_stamp(expected):
        logger.warning(
            "字段 %s 的时间戳不是定宽格式 %s（latest=%r, expected=%r），按 stale 处理",
            tier.field,
            TIMESTAMP_STAMP_FORMAT,
            latest,
            expected,
        )
        return Freshness(state="stale", expected=expected, local_latest=latest)
    else:
        fresh = bool(tier.compare(latest, expected))
    if fresh:
        return Freshness(state="fresh", expected=expected, local_latest=latest)
    return Freshness(state="stale", expected=expected, local_latest=latest)


def ensure_local_fresh(tier: LocalTier, *, scheduler: object = None) -> Freshness:
    """判定本地新鲜度；落后或空时投递一次后台补数并立即返回状态。

    - ``fresh``：只返回状态，不投递；
    - ``stale`` / ``empty``：把 ``(本地最新键或应有键, 应有键)`` 交给补数调度器。
      投递立即返回，不等待执行；补数失败只记日志与状态，不抛给调用方。

    判定仍由 :func:`judge_freshness` 完成，结果原样返回，只把
    ``backfill_scheduled`` 置为「本次是否已有补数在跑 / 已投递」。
    ``scheduler`` 仅用于注入（测试与定点复核），缺省用进程内共享调度器。
    """
    freshness = judge_freshness(tier)
    if freshness.state == "fresh":
        return freshness

    # 局部导入：补数调度器依赖字段注册表，而字段注册表又导入本模块；
    # 模块顶层互相导入会成环，只有真正要投递时才把这一侧接进来。
    from fusion.market.backfill_scheduler import (
        SUBMIT_REUSED,
        SUBMIT_SUBMITTED,
        default_scheduler,
    )

    active = scheduler if scheduler is not None else default_scheduler()
    start = freshness.local_latest or freshness.expected
    outcome = active.submit(tier, start, freshness.expected)
    return replace(
        freshness,
        backfill_scheduled=outcome in (SUBMIT_SUBMITTED, SUBMIT_REUSED),
    )


__all__ = [
    "Freshness",
    "LocalTier",
    "ensure_local_fresh",
    "is_canonical_stamp",
    "judge_freshness",
]
