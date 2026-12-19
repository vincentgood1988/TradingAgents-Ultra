"""列表筛选条件拼装：模糊匹配、时间区间与「邮箱或 ID 二选一」。

四个财务列表（佣金、邀请、提现、订单）的条件写法收敛在这里，
调用方只声明列名与取值，不再各写一份 WHERE 拼装。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Dict, List, Mapping, Optional

from admin import billing_store


def contains(clauses: List[str], params: Dict[str, Any], column: str, value: Any, name: Optional[str] = None) -> None:
    """模糊匹配：空值不产生条件。"""
    text = str(value or "").strip()
    if not text:
        return
    key = name or column
    clauses.append(f"{column} LIKE :{key}")
    params[key] = f"%{text}%"


def exact(clauses: List[str], params: Dict[str, Any], column: str, value: Any, name: Optional[str] = None) -> None:
    text = str(value or "").strip()
    if not text:
        return
    key = name or column
    clauses.append(f"{column} = :{key}")
    params[key] = text


def by_user(clauses: List[str], params: Dict[str, Any], column: str, value: Any) -> None:
    """邮箱命中账号表就按 ID 过滤，否则退回 ID 前缀模糊匹配。"""
    text = str(value or "").strip()
    if not text:
        return
    key = column.replace(".", "_")
    user_id = billing_store.user_id_by_email(text)
    if user_id:
        clauses.append(f"{column} = :{key}_id")
        params[f"{key}_id"] = user_id
        return
    clauses.append(f"{column} LIKE :{key}_like")
    params[f"{key}_like"] = f"%{text}%"


def between(clauses: List[str], params: Dict[str, Any], column: str, values: Mapping[str, Any],
            from_key: str, to_key: str) -> None:
    """闭区间时间/数值范围：任一端为空就只加另一端。

    「至」端只给日期（``YYYY-MM-DD``）时按「含当天整天」比较：上界取次日零点并用 ``<``，
    否则 ``created_at`` 这类 ISO 时间戳字符串全都大于结束日日期串，整天会被漏掉。
    值里带时间部分（``YYYY-MM-DDTHH:MM`` 等）时维持 ``<=`` 的字面比较。
    """
    from_raw = str(values.get(from_key) or "").strip()
    if from_raw:
        clauses.append(f"{column} >= :{from_key}")
        params[from_key] = from_raw

    raw = str(values.get(to_key) or "").strip()
    if not raw:
        return
    try:
        next_day = (date.fromisoformat(raw) + timedelta(days=1)).isoformat()
    except ValueError:
        clauses.append(f"{column} <= :{to_key}")
        params[to_key] = raw
    else:
        clauses.append(f"{column} < :{to_key}")
        params[to_key] = next_day


__all__ = ["between", "by_user", "contains", "exact"]
