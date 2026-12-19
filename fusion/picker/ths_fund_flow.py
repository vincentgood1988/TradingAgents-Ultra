"""同花顺个股资金流：自建分页取数，产出「股票代码 + 净额」二维表。

akshare 的 ``stock_fund_flow_individual(symbol="即时")`` 把每页 ``read_html`` 结果直接
concat，再按位置硬写 10 个列名：任何一页结构变化（越界页只有 7 列、反爬码过期返回空表、
隐藏列把单元格数撑到 13）都会让整表崩掉。本模块只负责取数这一层：

1. 列名取页面表头，不按位置；只输出 ``股票代码`` 与 ``净额`` 两列，``净额(元)`` 的
   「万 / 亿」单位原样保留，换算留给上层。
2. 总页数只取 ``page_info``（形如 ``1/105``）；解析不出来直接报错，不猜默认页数。
3. 每页请求前重新生成 hexin-v，js 与 py_mini_racer 复用 akshare 现成实现。
4. 单页失败（请求异常或结构无效）最多重试两次；仍失败则记下页号继续下一页。
5. 空页、列数少于 10、缺关键列的页一律跳过，绝不 concat 进结果。
6. 一行都没取到抛 :class:`FundFlowFetchError`，不返回空表。
"""

from __future__ import annotations

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

#: 分页地址：页号替换 ``{page}``；排序与 akshare 的翻页分支保持一致。
PAGE_URL = (
    "http://data.10jqka.com.cn/funds/ggzjl/field/zdf/order/desc/page/{page}/ajax/1/free/1/"
)
REFERER = "http://data.10jqka.com.cn/funds/hyzjl/"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/90.0.4430.85 Safari/537.36"
)

#: 源页面列名（按名字取，不按位置）。
SOURCE_CODE_COLUMN = "股票代码"
SOURCE_AMOUNT_COLUMN = "净额(元)"
SOURCE_TURNOVER_COLUMN = "成交额(元)"

#: 输出列名：消费侧 :mod:`fusion.picker.fin_snapshot` 按这两个名字取值。
OUTPUT_CODE_COLUMN = "股票代码"
OUTPUT_AMOUNT_COLUMN = "净额"

#: 一页至少应有的列数（含「序号」）。
PAGE_COLUMN_COUNT = 10

#: 关键列：缺任何一列都说明这页不是「即时资金流」结构，整页跳过。
REQUIRED_COLUMNS = (
    SOURCE_CODE_COLUMN,
    SOURCE_AMOUNT_COLUMN,
    SOURCE_TURNOVER_COLUMN,
)

#: 单页首次请求之外最多重试两次（合计最多 3 次）。
PAGE_RETRIES = 2

#: 并发上限与超时：105 页串行会把选股接口拖成 503。
FETCH_WORKERS = 8
REQUEST_TIMEOUT_SEC = 10.0
TOTAL_TIMEOUT_SEC = 90.0

_PAGE_INFO_RE = re.compile(r"\d+\s*/\s*(\d+)")


class FundFlowFetchError(RuntimeError):
    """同花顺个股资金流取数失败：页数读不出、或一行都没取到。"""


@dataclass
class _PageResult:
    """单页取数结果：``status`` 为 ``ok`` / ``invalid`` / ``error``。"""

    page: int
    status: str
    reason: str = ""
    rows: List[Dict[str, str]] = field(default_factory=list)


@lru_cache(maxsize=1)
def _ths_js() -> str:
    """akshare 自带的 ths.js（hexin-v 算法），只读一次。"""
    from akshare.datasets import get_ths_js

    with open(get_ths_js("ths.js"), encoding="utf-8") as handle:
        return handle.read()


def _hexin_v() -> str:
    """生成一枚新的 hexin-v 反爬码；复用 akshare 的 js 与 py_mini_racer。"""
    import py_mini_racer

    engine = py_mini_racer.MiniRacer()
    engine.eval(_ths_js())
    return engine.call("v")


def _headers() -> Dict[str, str]:
    return {
        "Accept": "text/html, */*; q=0.01",
        "Accept-Encoding": "gzip, deflate",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "hexin-v": _hexin_v(),
        "Host": "data.10jqka.com.cn",
        "Pragma": "no-cache",
        "Referer": REFERER,
        "User-Agent": USER_AGENT,
        "X-Requested-With": "XMLHttpRequest",
    }


def _request_page(page: int, *, timeout: float) -> str:
    """抓一页 HTML；测试替换本函数即可完全离线。"""
    import requests

    response = requests.get(PAGE_URL.format(page=page), headers=_headers(), timeout=timeout)
    response.raise_for_status()
    return response.text


def _soup(text: str) -> Any:
    from bs4 import BeautifulSoup

    return BeautifulSoup(text, features="lxml")


def _parse_total_pages(text: str) -> int:
    """从 ``page_info`` 读总页数；读不出就报错，绝不猜默认值。"""
    info = _soup(text).find("span", class_="page_info")
    raw = info.get_text(strip=True) if info is not None else ""
    match = _PAGE_INFO_RE.search(raw)
    if match is None:
        raise FundFlowFetchError(f"同花顺个股资金流总页数解析失败：page_info={raw!r}")
    total = int(match.group(1))
    if total < 1:
        raise FundFlowFetchError(f"同花顺个股资金流总页数非法：{total}")
    return total


def _parse_page(page: int, text: str) -> _PageResult:
    """解析一页：表头按列名取；结构异常整页作废，不把半页数据拼进结果。"""
    table = _soup(text).find("table")
    if table is None:
        return _PageResult(page, "invalid", "没有表格")

    headers = [cell.get_text(strip=True) for cell in table.find_all("th")]
    if len(headers) < PAGE_COLUMN_COUNT:
        return _PageResult(page, "invalid", f"列数 {len(headers)} < {PAGE_COLUMN_COUNT}")
    missing = [column for column in REQUIRED_COLUMNS if column not in headers]
    if missing:
        return _PageResult(page, "invalid", "缺少关键列：" + "、".join(missing))

    tbody = table.find("tbody")
    raw_rows = []
    if tbody is not None:
        raw_rows = [
            [cell.get_text(strip=True) for cell in row.find_all("td")]
            for row in tbody.find_all("tr")
        ]
    if not raw_rows:
        return _PageResult(page, "invalid", "空页")

    index = {name: position for position, name in enumerate(headers)}
    code_at = index[SOURCE_CODE_COLUMN]
    amount_at = index[SOURCE_AMOUNT_COLUMN]
    rows: List[Dict[str, str]] = []
    for cells in raw_rows:
        if len(cells) != len(headers):
            return _PageResult(
                page, "invalid", f"单元格数 {len(cells)} != 表头数 {len(headers)}"
            )
        rows.append(
            {
                OUTPUT_CODE_COLUMN: cells[code_at],
                OUTPUT_AMOUNT_COLUMN: cells[amount_at],
            }
        )
    return _PageResult(page, "ok", rows=rows)


def _remaining(deadline: float, timeout: float) -> float:
    return max(0.1, min(timeout, deadline - time.monotonic()))


def _fetch_total_pages(*, timeout: float, deadline: float) -> int:
    """先取一次列表页拿总页数；请求异常或页面结构异常都重试，最终仍失败就报错。"""
    last = "未知原因"
    for _ in range(PAGE_RETRIES + 1):
        if time.monotonic() >= deadline:
            last = "总超时"
            break
        try:
            text = _request_page(1, timeout=_remaining(deadline, timeout))
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"
            continue
        try:
            return _parse_total_pages(text)
        except FundFlowFetchError as exc:
            last = str(exc)
    raise FundFlowFetchError(f"同花顺个股资金流列表页取数失败：{last}")


def _fetch_one(page: int, *, timeout: float, deadline: float) -> _PageResult:
    """抓取并校验一页，失败重试；返回最后一次的结果供汇总。"""
    last = _PageResult(page, "error", "总超时")
    for _ in range(PAGE_RETRIES + 1):
        if time.monotonic() >= deadline:
            break
        try:
            text = _request_page(page, timeout=_remaining(deadline, timeout))
        except Exception as exc:
            last = _PageResult(page, "error", f"{type(exc).__name__}: {exc}")
            continue
        result = _parse_page(page, text)
        if result.status == "ok":
            return result
        # 反爬码过期会返回结构不对的空页；重试换一枚新的 hexin-v。
        last = result
    return last


def _fetch_all_pages(total: int, *, timeout: float, deadline: float) -> Dict[int, _PageResult]:
    """并发抓 1..total 页，结果按页号存；到总超时还没回来的页记为失败。"""
    pages = list(range(1, total + 1))
    results: Dict[int, _PageResult] = {}
    pool = ThreadPoolExecutor(
        max_workers=min(FETCH_WORKERS, len(pages)), thread_name_prefix="ths-fund-flow"
    )
    try:
        futures = {
            pool.submit(_fetch_one, page, timeout=timeout, deadline=deadline): page
            for page in pages
        }
        try:
            for future in as_completed(
                futures, timeout=max(0.1, deadline - time.monotonic())
            ):
                page = futures[future]
                try:
                    results[page] = future.result()
                except Exception as exc:
                    results[page] = _PageResult(page, "error", f"{type(exc).__name__}: {exc}")
        except TimeoutError:
            pass
    finally:
        # 到点不再等剩余请求：它们各自带 timeout，回来后也不会改写已定稿的结果。
        pool.shutdown(wait=False, cancel_futures=True)

    for page in pages:
        results.setdefault(page, _PageResult(page, "error", "总超时"))
    return results


def fetch_fund_flow_table(*, timeout: float = REQUEST_TIMEOUT_SEC) -> Any:
    """抓同花顺个股资金流全表，返回只含 ``股票代码`` 与 ``净额`` 两列的 DataFrame。

    单页失败重试后仍失败只影响该页：请求层失败记入失败页，结构异常记入跳过页，
    两者都在日志里点名。任何一页都没取到、或总页数读不出时抛
    :class:`FundFlowFetchError`，不返回空表。
    """
    import pandas as pd

    deadline = time.monotonic() + TOTAL_TIMEOUT_SEC
    total = _fetch_total_pages(timeout=timeout, deadline=deadline)
    results = _fetch_all_pages(total, timeout=timeout, deadline=deadline)

    rows: List[Dict[str, str]] = []
    skipped: List[int] = []
    failed: List[int] = []
    for page in range(1, total + 1):
        result = results[page]
        if result.status == "ok":
            rows.extend(result.rows)
        elif result.status == "invalid":
            skipped.append(page)
            logger.warning(
                "同花顺个股资金流第 %d 页结构异常，已跳过：%s", page, result.reason
            )
        else:
            failed.append(page)
            logger.warning(
                "同花顺个股资金流第 %d 页取数失败：%s", page, result.reason
            )

    logger.info(
        "同花顺个股资金流取数：总页数=%d，跳过页=%s（%d），失败页=%s（%d），行数=%d",
        total,
        skipped,
        len(skipped),
        failed,
        len(failed),
        len(rows),
    )
    if not rows:
        raise FundFlowFetchError(
            "同花顺个股资金流一行都没取到"
            f"（总页数 {total}，跳过 {len(skipped)} 页，失败 {len(failed)} 页）"
        )
    return pd.DataFrame(rows, columns=[OUTPUT_CODE_COLUMN, OUTPUT_AMOUNT_COLUMN])
