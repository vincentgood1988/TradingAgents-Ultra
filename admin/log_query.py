"""日志类检索的公共骨架：取行、计数、日期边界与分页响应体。

系统日志、操作审计与登录日志三处检索共用这一套，避免各自重写一遍拼条件。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional

from admin import ops_schema, store


def rows(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> List[Dict[str, Any]]:
    ops_schema.ensure_tables(engine)
    return store.fetch_all(sql, params=params, engine=engine)


def scalar(sql: str, params: Optional[Mapping[str, Any]] = None, engine: Any = None) -> int:
    fetched = rows(sql, params=params, engine=engine)
    if not fetched:
        return 0
    return int(list(fetched[0].values())[0] or 0)


def date_bounds(date_from: Any, date_to: Any) -> Dict[str, Optional[str]]:
    """把 `YYYY-MM-DD` 收敛成当天整段的时间串；空值不产生边界。"""
    start = str(date_from or "").strip()
    end = str(date_to or "").strip()
    return {
        "from": f"{start}T00:00:00" if start else None,
        "to": f"{end}T23:59:59.999999" if end else None,
    }


def date_clause(
    clauses: List[str],
    params: Dict[str, Any],
    bounds: Mapping[str, Optional[str]],
    column: str,
) -> None:
    if bounds.get("from"):
        clauses.append(f"{column} >= :from")
        params["from"] = bounds["from"]
    if bounds.get("to"):
        clauses.append(f"{column} <= :to")
        params["to"] = bounds["to"]


class Filters:
    """检索条件的收集器：等值、模糊、关键字与日期边界都往这里加。"""

    def __init__(self) -> None:
        self.clauses: List[str] = []
        self.params: Dict[str, Any] = {}

    def eq(self, column: str, value: Any) -> None:
        """等值条件；空值不产生条件。"""
        picked = str(value or "").strip()
        if not picked:
            return
        self.clauses.append(f"{column} = :{column}")
        self.params[column] = picked

    def like(self, column: str, value: Any, name: str = "") -> None:
        """包含条件（两侧自动补 %）；空值不产生条件。"""
        picked = str(value or "").strip()
        if not picked:
            return
        key = name or f"{column}_like"
        self.clauses.append(f"{column} LIKE :{key}")
        self.params[key] = f"%{picked}%"

    def keyword(self, columns: tuple, value: Any) -> None:
        keyword_clause(self.clauses, self.params, value, columns)

    def dates(self, date_from: Any, date_to: Any, column: str = "created_at") -> None:
        date_clause(self.clauses, self.params, date_bounds(date_from, date_to), column)


def paginate(
    table: str,
    columns: str,
    filters: "Filters",
    *,
    order: str,
    page: int,
    page_size: int,
    engine: Any = None,
) -> Dict[str, Any]:
    """按条件取一页并给出总数、页码与总页数。"""
    clauses = filters.clauses
    params = filters.params
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    total = scalar(f"SELECT COUNT(*) FROM {table}{where}", params=params, engine=engine)
    paged = dict(params)
    paged.update({"limit": page_size, "offset": (page - 1) * page_size})
    items = rows(
        f"SELECT {columns} FROM {table}{where} ORDER BY {order} LIMIT :limit OFFSET :offset",
        params=paged,
        engine=engine,
    )
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": (total + page_size - 1) // page_size if page_size else 0,
    }


def keyword_clause(
    clauses: List[str],
    params: Dict[str, Any],
    keyword: Any,
    columns: tuple,
    name: str = "kw",
) -> None:
    """一个关键字在若干列里任一命中；空关键字不产生条件。"""
    text = str(keyword or "").strip()
    if not text:
        return
    parts = " OR ".join(f"{column} LIKE :{name}" for column in columns)
    clauses.append(f"({parts})")
    params[name] = f"%{text}%"


#: 各日志检索的口径表：表名、列、排序、可筛字段与日期列都只在这里声明一次。
PAGE_SPECS: Dict[str, Dict[str, Any]] = {
    "system": {
        "table": "system_log",
        "columns": "id, level, source, message, detail, created_at",
        "order": "created_at DESC, id DESC",
        "equals": ("level", "source"),
        "keyword": ("message", "source", "detail"),
        "dates": "created_at",
    },
    "audit": {
        "table": "admin_audit_log",
        "columns": "id, actor, action, target, before_json, after_json, ip, created_at",
        "order": "created_at DESC, id DESC",
        "equals": ("action",),
        "likes": ("actor",),
        "keyword": ("action", "target", "actor", "before_json", "after_json"),
        "dates": "created_at",
    },
    "login": {
        "table": "admin_login_log",
        "columns": "id, email, ip, ua, result, reason, created_at",
        "order": "created_at DESC, id DESC",
        "equals": ("result",),
        "likes": ("email",),
        "keyword": ("email", "ip", "reason", "ua"),
        "dates": "created_at",
    },
    "run": {
        "table": "platform_task_run",
        "columns": "id, task_type, status, started_at, finished_at, duration_ms, message",
        "order": "started_at DESC, id DESC",
        "equals": ("task_type", "status"),
        "keyword": (),
        "dates": "started_at",
    },
}


def paged_rows(
    kind: str,
    values: Mapping[str, Any],
    *,
    page: int,
    page_size: int,
    engine: Any = None,
    enums: Optional[Mapping[str, tuple]] = None,
    decorate: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """取一页并逐行整形：整形函数由调用方给，只作用于本页的 items。"""
    body = paged(kind, values, page=page, page_size=page_size, engine=engine, enums=enums)
    if decorate is not None:
        body["items"] = [decorate(row) for row in body["items"]]
    return body


def paged(
    kind: str,
    values: Mapping[str, Any],
    *,
    page: int,
    page_size: int,
    engine: Any = None,
    enums: Optional[Mapping[str, tuple]] = None,
) -> Dict[str, Any]:
    """按口径表取一页：筛选字段与排序都由口径表给，调用方只交取值。

    `enums` 声明「只接受固定取值的字段」，取值不在白名单里时按未筛选处理。
    """
    picked_values = dict(values)
    for field, allowed in (enums or {}).items():
        candidate = str(picked_values.get(field) or "").strip().lower()
        picked_values[field] = candidate if candidate in tuple(allowed) else ""
    values = picked_values
    spec = PAGE_SPECS[kind]
    filters = Filters()
    for column in spec.get("equals", ()):
        filters.eq(column, values.get(column))
    for column in spec.get("likes", ()):
        filters.like(column, values.get(column))
    if spec.get("keyword"):
        filters.keyword(tuple(spec["keyword"]), values.get("keyword"))
    filters.dates(values.get("date_from"), values.get("date_to"), spec.get("dates", "created_at"))
    return paginate(
        spec["table"],
        spec["columns"],
        filters,
        order=spec["order"],
        page=page,
        page_size=page_size,
        engine=engine,
    )


__all__ = [
    "Filters",
    "PAGE_SPECS",
    "date_bounds",
    "paged",
    "paged_rows",
    "date_clause",
    "keyword_clause",
    "paginate",
    "rows",
    "scalar",
]
