"""逐序列取数的公共骨架：宏观三个取数源共用一套「容错 + 记账」的循环。

三级的差别只在「怎么取一条」与「哪条没有口径」，剩下的三件事是一样的：
跳过的登记成缺口（``missing``）、失败的把异常类名**与消息**一起记进 ``errors``、
一条失败不中断整轮。
这三件事各写一遍就是三份会各自漂移的实现——一份记了 ``name``、另一份忘了，
运维在回执里读到的缺口形状就跟着变。

实采开关未开启时的空结果也在这里生成（``disabled_payload``）：形状与真正取数的返回一致，
免得某个源在开关关闭时少给一个键，调用方按 ``.get`` 读就永远发现不了。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

#: 实采开关未开启时的统一提示语（用户可见文案不带环境变量名）。
LIVE_OFF_MESSAGE = "实采开关未开启"

#: 回执里失败文字的字符上限：回执会经 ``snapshot.compose`` 落进 ``raw_json``，
#: 也进 ``/v1/fusion/macro/stat`` 的响应体。上游偶尔把整页 HTML / 多行堆栈塞进异常消息，
#: 原样带上只是把运维页撑爆；完整文字留在 WARNING 日志里，回执只留够复核的一段。
ERROR_TEXT_LIMIT = 300


def period_label(code: str) -> str:
    """期间码 → 可读期间：``202602`` → ``2026-02``；季度码 ``2026Q3`` 与年份原样返回。"""
    text = str(code or "").strip()
    if len(text) == 6 and text.isdigit():
        return f"{text[:4]}-{text[4:]}"
    if len(text) == 4 and text.isdigit():
        return text
    return text


def period_order(code: Any) -> Tuple[int, str]:
    """期间码的排序键：``202610`` 与 ``2026Q3`` 先归一成「年 * 12 + 月」，再比。

    纯字符串序只对同形态的期码成立。同一个数据集里混两种形态时它就错：``gdp`` 既有季度码
    又有月码，同一年里 ``'Q' > '1'``，还没发布的 ``2026Q4`` 会盖住 ``202611``——最新期
    变成一个还没到的季度。归一到月份序后按时点比，同一时点再按原码兜底，排序稳定；
    年份码（``2026``）按年末算，它对这一年里任何一期都是更晚的时点。
    """
    text = str(code or "").strip()
    if re.match(r"^\d{4}$", text):
        return int(text) * 12 + 11, text
    match = re.match(r"^(\d{4})(\d{2})$", text)
    if match and 1 <= int(match.group(2)) <= 12:
        return int(match.group(1)) * 12 + int(match.group(2)) - 1, text
    match = re.match(r"^(\d{4})[QqBb]([1-4])$", text)
    if match:
        return int(match.group(1)) * 12 + (int(match.group(2)) - 1) * 3, text
    return -1, text


def finite_number(value: Any) -> Optional[float]:
    """宽松取数：空值 / 非数字 / NaN / inf 一律按缺值处理（不伪造 0）。

    三个取数源读上游数值只走这一份实现：``float("nan")`` 与 ``float("inf")`` 都是合法浮点，
    不滤掉就会当成读数落库（统计局 ``esData`` 对未发布的期回 ``"inf"`` / ``"Infinity"``，
    落到页头就是一个假读数）。各源各抄一份时，只滤 NaN 不滤 inf 的那份就成了盲区。
    """
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def missing_caliber(
    default_reason: str, available: Callable[[Mapping[str, Any]], bool]
) -> Callable[[Mapping[str, Any]], str]:
    """「这条序列这一级有没有口径」的判定器：没有就给出缺口原因。

    各源判「有没有」的依据不同（akshare 看取数函数名、a-stock-data 看登记表），
    但「有口径返回空串、没口径返回一句原因」这件事只有一个形状。
    """

    def _reason(spec: Mapping[str, Any]) -> str:
        if available(spec):
            return ""
        return str(spec.get("reason") or default_reason)

    return _reason


def failure_text(exc: BaseException) -> str:
    """一条序列失败的完整文字：``类名: 消息``，多行压成单行。

    压单行是给日志用的：消息里带换行时，一行告警会被上游的 HTML 切成十几行，
    ``grep`` 一条失败要拼半天；类名照留，运维仍能按异常类型分组。
    """
    name = type(exc).__name__
    text = " ".join(str(exc).split())
    return f"{name}: {text}" if text else name


def receipt_text(text: str) -> str:
    """回执里的失败文字：截到 :data:`ERROR_TEXT_LIMIT`，截断留一个省略号。

    完整文字在日志里，回执只留够复核的一段：回执要落库、要进接口响应、要在运维页上显示。
    """
    if len(text) <= ERROR_TEXT_LIMIT:
        return text
    return text[: ERROR_TEXT_LIMIT - 1].rstrip() + "…"


def disabled_payload(source: str) -> dict:
    """开关未开启时的空结果：形状与取数成功时一致，只把 ``live`` 记为假。"""
    return {
        "source": str(source),
        "live": False,
        "series": [],
        "errors": [],
        "missing": [],
        "message": LIVE_OFF_MESSAGE,
    }


def fetch_specs(
    default_specs: Iterable[Mapping[str, Any]],
    series_list: Optional[Iterable[Mapping[str, Any]]],
    *,
    source: str,
    live: Optional[bool],
    enabled: Callable[[], bool],
    fetch_one: Callable[[Mapping[str, Any]], Sequence[Mapping[str, Any]]],
    skip_reason: Callable[[Mapping[str, Any]], str],
) -> dict:
    """一级源 ``fetch_all`` 的全部骨架：开关判定 + 逐条取数 + 记账。

    三级各自只剩「登记表」「怎么取一条」「哪条没口径」三件事，其余都走这里：
    开关关闭时少给一个键、缺口的 ``name`` 少抄一个字段这类分叉，都是从复制粘贴开始的。
    """
    specs = list(series_list if series_list is not None else default_specs)
    is_live = enabled() if live is None else bool(live)
    if not is_live:
        return disabled_payload(source)
    return collect_series(
        specs, fetch_one=fetch_one, skip_reason=skip_reason, source=source
    )


def source_fetch_all(
    default_specs: Iterable[Mapping[str, Any]],
    *,
    source: str,
    enabled: Callable[[], bool],
    skip_reason: Callable[[Mapping[str, Any]], str],
    make_fetch: Callable[..., Callable[[Mapping[str, Any]], Sequence[Mapping[str, Any]]]],
    doc: str = "",
) -> Callable[..., dict]:
    """生成一个取数源的 ``fetch_all``：登记表 / 开关 / 取数口子 / 缺口口径由调用方绑死。

    三个源原先各写一份同样的 ``fetch_all``：签名、开关判定、结果形状逐字相同，只有
    「登记表」与「怎么取一条」不同。三份里任意一份多抄或少抄一个键，调用方就得按来源
    分叉读——这里只留一份实现，三个模块各自绑一次。
    """

    def fetch_all(
        series_list: Optional[Iterable[Mapping[str, Any]]] = None,
        *,
        live: Optional[bool] = None,
        fetch_one: Any = None,
        **options: Any,
    ) -> dict:
        fetch = fetch_one or make_fetch(**options)
        return fetch_specs(
            default_specs,
            series_list,
            source=source,
            live=live,
            enabled=enabled,
            fetch_one=fetch,
            skip_reason=skip_reason,
        )

    fetch_all.__doc__ = doc or f"拉取 {source} 登记的全部序列：逐条容错并记账。"
    return fetch_all


def make_row(
    spec: Mapping[str, Any],
    *,
    period_code: str,
    value: Any,
    transform: str,
    nbs_code: str = "",
    period: Optional[str] = None,
) -> dict:
    """一行序列的唯一形状：三个取数源都按它出行，读侧不必按来源分叉。

    十个键是 :func:`fusion.macro.nbs_api.parse_payload` 的既有契约（快照、九维覆盖表、
    直连清单都按它读），任何源少抄一个键，下游就得多一条 ``or ""``。
    """
    return {
        "series_code": str(spec.get("key") or ""),
        "nbs_code": str(nbs_code or ""),
        "name": str(spec.get("name") or ""),
        "dataset": str(spec.get("dataset") or ""),
        "indicator": str(spec.get("indicator") or ""),
        "period_code": str(period_code),
        # 期间文案由各源自己给：akshare 那一路是「2026年9月」，统计局是「2026-09」，
        # 落库的 period 列两种历史值都有，改格式等于改已入库数据的口径。
        "period": str(period if period is not None else period_label(period_code)),
        "value": value,
        "unit": str(spec.get("unit") or ""),
        "transform": str(transform or "none"),
    }


def collect_series(
    specs: Iterable[Mapping[str, Any]],
    *,
    fetch_one: Callable[[Mapping[str, Any]], Sequence[Mapping[str, Any]]],
    skip_reason: Callable[[Mapping[str, Any]], str],
    source: str,
) -> dict:
    """逐条取数并记账：``skip_reason`` 非空的登记成缺口，取数抛异常的登记成错误。"""
    rows: list = []
    errors: list = []
    missing: list = []
    for spec in specs:
        key = str(spec.get("key") or "")
        name = str(spec.get("name") or "")
        reason = str(skip_reason(spec) or "")
        if reason:
            missing.append({"series": key, "name": name, "reason": reason})
            continue
        try:
            rows.extend(fetch_one(spec))
        except Exception as exc:  # 单条失败不中断整轮
            # 只记类名时，同一个 ``ConnectionError`` 背后的 DNS 失败 / 对端 502 / 字段解析错
            # 在回执里长得一模一样，运维没法复核现场；类名之后带上 ``str(exc)``。
            # 日志留全文（压成单行），回执留截断版：回执要落库、进接口响应、上运维页。
            detail = failure_text(exc)
            logger.warning("%s 序列 %s 取数失败：%s", source, key, detail)
            errors.append({"series": key, "name": name, "error": receipt_text(detail)})
    return {
        "source": str(source),
        "live": True,
        "series": rows,
        "errors": errors,
        "missing": missing,
        "message": "",
    }
