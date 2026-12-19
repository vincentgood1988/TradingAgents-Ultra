"""宏观取数用例的公共行夹具：主源与降级源用同一种序列行形状。

同一份行形状在多个批次的用例里重复拼过，抽成一处：字段多一个少一个都会让
``snapshot.compose`` 的读数对不上，用例不该各拼各的。
"""

from __future__ import annotations

from typing import Any, Dict, Tuple


#: 默认期间：绝大多数用例只关心读数，期数用同一份固定值。
DEFAULT_PERIOD_CODE = "202609"
DEFAULT_PERIOD = "2026-09"


def _period_pair(period: Any = None) -> Tuple[str, str]:
    """期数 → ``(period_code, period)``：``2026-10`` 与 ``202610`` 两种写法都收。

    ``period_code`` 原样保留（读侧按它排序、按它算最新期）；``period`` 是可读期间，
    六位月码换成 ``YYYY-MM``，其余写法（季度码一类）原样留着。
    """
    text = str(period or "").strip()
    if not text:
        return DEFAULT_PERIOD_CODE, DEFAULT_PERIOD
    digits = "".join(ch for ch in text if ch.isdigit())
    label = f"{digits[:4]}-{digits[4:]}" if len(digits) == 6 else text
    return text, label


def series_row(
    code: str,
    dataset: str = "",
    value: float = 50.0,
    *,
    nbs_code: str = "",
    period: Any = None,
) -> Dict[str, Any]:
    """一条宏观序列行：``nbs_code`` 缺省与 ``series_code`` 同名（官方口径就是这么对齐的）。

    ``period`` 给 ``202610`` 或 ``2026-10`` 都可以：``period_code`` 原样保留（读侧按它排序），
    ``period`` 是可读期间；不给就用 :data:`DEFAULT_PERIOD_CODE`。
    """
    period_code, label = _period_pair(period)
    return {
        "series_code": code,
        "nbs_code": nbs_code or code,
        "name": code,
        "dataset": dataset,
        "indicator": "",
        "period_code": period_code,
        "period": label,
        "value": value,
        "unit": "",
        "transform": "none",
    }
