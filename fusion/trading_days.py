"""融合层共用交易日工具：日期归一 + 「最近一个已收盘交易日」判定。

龙虎榜、板块轮动与资金活跃度都要把 ``YYYYMMDD`` / ``YYYY-MM-DD`` / ``date`` 统一成
``YYYY-MM-DD``，再决定缺省日期取哪一天。三处口径完全一致，收敛到这里一份实现，
避免各模块各抄一段。底座交易日历不可用时退回周末规则，不让取数链路整体失败。
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

logger = logging.getLogger(__name__)


def normalize_trade_date(value: Any = None) -> str:
    """接受 ``YYYY-MM-DD`` / ``YYYYMMDD`` / ``date``，统一成 ``YYYY-MM-DD``。"""
    if value is None:
        return ""
    text = str(value).strip()
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) != 8:
        return ""
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"


def is_trade_day(trade_date: str) -> bool:
    """交易日判定：复用底座交易日历；日历不可用时退回周末规则。"""
    day = normalize_trade_date(trade_date)
    if not day:
        return False
    try:
        from tradingagents.dataflows.trade_calendar import is_cn_trading_day

        return bool(is_cn_trading_day(day))
    except Exception as exc:  # 日历不可用只影响精度，不让调用方失败
        logger.warning("交易日历不可用，退回周末规则：%s", exc)
        from datetime import datetime

        return datetime.strptime(day, "%Y-%m-%d").weekday() < 5


def resolve_trade_date(value: Any = None) -> str:
    """未指定日期时取最近一个已收盘的交易日；日历不可用退回系统日期。"""
    explicit = normalize_trade_date(value)
    if explicit:
        return explicit
    try:
        from tradingagents.dataflows.trade_calendar import (
            cn_market_phase,
            cn_today_str,
            previous_cn_trading_day,
        )

        today = cn_today_str()
        if is_trade_day(today) and cn_market_phase() == "post_close":
            return today
        return previous_cn_trading_day(today)
    except Exception as exc:
        logger.warning("交易日历不可用，退回系统日期：%s", exc)
        return date.today().isoformat()
