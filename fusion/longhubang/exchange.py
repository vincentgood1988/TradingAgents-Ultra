"""龙虎榜主源：沪深交易所官方公开信息（含营业部席位）。

数据取自交易所自己发布的「竞价交易公开信息」，不引第三方库、不复制 a-stock-data 源码，
只借鉴它的端点与字段口径：

- 深交所：``ShowReport/data``（``CATALOGID=1842_xxpl`` 当日榜单，
  ``1842_detal`` 逐标的买卖前五营业部，字段 ``zqdm/zqjc/cjje/plyy`` 与 ``zsmc/mrje/mcje``）；
- 上交所：``showTradePublicFile.do`` 每日交易信息全文（固定宽度文本），
  按「证券代码 / 买入营业部名称 / 卖出营业部名称」分段解析。

两家都只给「买入金额 / 卖出金额」，净额按 ``买入 - 卖出`` 自算；这是与 akshare
``stock_lhb_stock_detail_em`` 口径一致的做法（换手率、融资余额等字段的差异见
``docs/B8-a-stock-data接入-完成清单.md`` 的对齐表）。

两个硬边界：

1. **交易所官方是低频源**：同一轮内的逐标的明细请求串行排队，相邻请求之间留间隔，
   不做并发；单标的明细失败只记 ``warnings``，不拖垮整轮。
2. **解析不出就报错，不返回半截假数据**：榜单响应结构变了（有行却取不到证券代码）时抛
   ``FUSION_UPSTREAM_ERROR``，由上层降级到 akshare / tushare。
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from fusion import db
from fusion.adapters import FusionAdapter, FusionError, FusionErrorCode
from fusion.adapters import http as fusion_http
from fusion.adapters.errors import error_text
from fusion.trading_days import normalize_trade_date

logger = logging.getLogger(__name__)

#: provider 名（链上的主源标识）。
NAME = "lhb_exchange"

#: 深交所两个报表：日榜单与逐标的明细。
SZSE_LIST_URL = "https://www.szse.cn/api/report/ShowReport/data"
SZSE_LIST_CATALOG = "1842_xxpl"
SZSE_DETAIL_CATALOG = "1842_detal"

#: 上交所每日交易信息公开文件。
SSE_FILE_URL = "https://query.sse.com.cn/infodisplay/showTradePublicFile.do"

SZSE_REFERER = "https://www.szse.cn/disclosure/supervision/dealinfo/index.html"
SSE_REFERER = "https://www.sse.com.cn/disclosure/diclosure/public/"

REQUEST_TIMEOUT_SEC = 15.0

#: 同一轮内相邻请求的最小间隔（秒）：交易所官方是低频源，实测单轮 30 只明细
#: 串行排队约 6 秒，不并发、不重试打扰对端。
OFFICIAL_MIN_INTERVAL_SEC = 0.2

#: 默认抓取席位的标的上限（与 ``FUSION_LONGHUBANG_TOP_N`` 上限一致）。
MAX_DETAIL_SYMBOLS = 100

#: 市场标识 → 中文名：返回体与提示语里点名的就是它，别在两处各写一套。
MARKET_NAMES: Dict[str, str] = {"szse": "深交所", "sse": "上交所"}

#: 沪市文本里的一行席位：``(1) 营业部名称        金额``。
#:
#: 金额组与 :data:`SSE_SUMMARY_PATTERN` / :func:`_amount` 同口径，认千分位分隔符：
#: 写成 ``1,234.56`` 的席位行按 ``[\d.]+`` 匹配不上，这一块就没有任何席位记录，
#: 标的随「没有记录就不留」一起消失，收盘后看谁都少一只。
#:
#: 这一组只用来认出「这行是席位行」，不用来判金额是否可读：它匹配的是字符集合，
#: ``,`` / ``..`` 同样落在集合里。金额有没有数字由 :func:`_seat_amount` 判，
#: 读不出数字的行按解析失败计，不落成一条金额 0 的席位记录。
SSE_SEAT_PATTERN = re.compile(r"^\s*\((\d+)\)\s*(.+?)\s{2,}([\d,.]+)\s*$")

#: 沪市榜单行：``(1) 600569 安阳钢铁 10.18% 113800476 20849.10``（末列单位万元）。
SSE_SUMMARY_PATTERN = re.compile(
    r"^\s*\((\d+)\)\s+(\d{6})\s+(\S+)\s+(-?[\d.]+)%\s+([\d,]+)\s+([\d,.]+)\s*$"
)

#: 深市上榜原因里的换手率：``日换手率达到37.30%`` → 37.30（交易所不单列该字段）。
SZSE_TURNOVER_PATTERN = re.compile(r"换手率达到\s*([\d.]+)\s*%")
SSE_SYMBOL_PATTERN = re.compile(r"证券代码:\s*(\d{6})")
SSE_NAME_PATTERN = re.compile(r"证券简称:\s*(\S+)")
SSE_SECTION_PATTERN = re.compile(r"^\s*([一二三四五六七八九十]+、.*)$")
SSE_BUY_HEAD = "买入营业部名称"
SSE_SELL_HEAD = "卖出营业部名称"

def _amount(value: Any) -> float:
    """千分位与空值都要能读：``"38,846,886"`` → ``38846886.0``，读不出记 0。

    解析只在 :func:`fusion.db.finite_number` 一处（全仓金额归一的唯一实现），
    这里与 :func:`_known_amount` 只差「读不出来怎么落」。
    """
    number = db.finite_number(value)
    return 0.0 if number is None else number


def _known_amount(value: Any) -> Optional[float]:
    """能读成有限数就返回；缺值 / 读不成数 / ``NaN`` / ``±inf`` 返回 ``None``，与真实的 0 分开。"""
    return db.finite_number(value)


def _number(value: Any) -> Optional[float]:
    """能读成有限数就返回，读不出返回 ``None``（缺值不拿 0 顶替）。"""
    return db.finite_number(value)


def _seat_amount(value: Any) -> Optional[float]:
    """席位行的金额：至少含一个数字才算金额，返回 ``None`` 表示这一行读不出。

    ``SSE_SEAT_PATTERN`` 的金额组 ``[\\d,.]+`` 认的是千分位（``1,234.56``），代价是
    ``,`` / ``..`` 这种「一个数字都没有」的串也能匹配上整行。这类行若走到 :func:`_amount`
    出口，会被记成「金额真是 0」的一条席位记录并进该块的买卖合计：解析失败与真实的 0
    在载荷里变成同一个读数，事后谁也分不出这一笔是没读到还是真的 0。
    这里与 :func:`_known_amount` 同一把尺：能读成有限数就给数，读不出就给 ``None``。
    """
    text = str(value if value is not None else "").strip()
    if not any(char.isdigit() for char in text):
        return None
    return db.finite_number(text)


def _symbol(value: Any) -> str:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    return digits.zfill(6) if digits else ""


def _turnover_of(reason: str) -> Optional[float]:
    """上榜原因里带换手率时取出来；不带或读不成数就是缺值（不拿别的比率顶替）。

    ``[0-9.]+`` 也能匹配 ``1.2.3`` / 一个孤零零的 ``.``：直接 ``float()`` 会抛
    ``ValueError``，而 ``_szse_rows`` 没有守卫、异常会一路穿到基类被归一成
    ``UPSTREAM_ERROR``（可重试），于是整份深市榜单因为一行坏文本作废。改走 ``_number``。
    """
    match = SZSE_TURNOVER_PATTERN.search(str(reason or ""))
    return _number(match.group(1)) if match else None


#: 席位买卖类别：实测交易所既有「买入 / 卖出」也有「买 / 卖」两种写法。
SEAT_SIDE_BUY = "buy"
SEAT_SIDE_SELL = "sell"


def _seat_side(label: Any) -> str:
    """买卖类别归一：``买入`` / ``买`` → ``buy``，``卖出`` / ``卖`` → ``sell``，认不出返回空串。"""
    text = str(label or "").strip()
    if text.startswith("买"):
        return SEAT_SIDE_BUY
    if text.startswith("卖"):
        return SEAT_SIDE_SELL
    return ""


def _zbdm_of(row: Mapping[str, Any]) -> str:
    """深交所明细入口的内码（``ZBDM``）只出现在 ``bz`` 的跳转参数里。"""
    match = re.search(r"ZBDM=(\d+)", str(row.get("bz") or ""))
    return match.group(1) if match else ""


#: 两家的取数入口（市场码, 方法名）：失败家数按这张表的条数判，不写死在实现里。
MARKETS: Tuple[Tuple[str, str], ...] = (("szse", "_fetch_szse"), ("sse", "_fetch_sse"))


class ExchangeLhbAdapter(FusionAdapter):
    """沪深交易所官方龙虎榜通道（主源）。"""

    name = NAME
    module = "longhubang"

    def __init__(
        self,
        *args: Any,
        http: Any = None,
        interval_sec: float = OFFICIAL_MIN_INTERVAL_SEC,
        sleep: Any = time.sleep,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._http = http
        self.interval_sec = max(0.0, float(interval_sec))
        self._sleep = sleep

    @property
    def http(self) -> Any:
        if self._http is None:
            import requests

            self._http = requests
        return self._http

    def health(self) -> Dict[str, Any]:
        payload = super().health()
        payload.update(
            {
                "source": "sse_szse_official",
                "endpoints": ["szse.ShowReport/1842_xxpl", "sse.showTradePublicFile"],
                "min_interval_sec": self.interval_sec,
            }
        )
        return payload

    # -- 取数 -----------------------------------------------------------

    def _fetch(
        self, trade_date: str, top_n: int = 20, include_seats: bool = True
    ) -> Dict[str, Any]:
        day = normalize_trade_date(trade_date)
        if not day:
            raise FusionError(FusionErrorCode.INVALID_PARAM, f"交易日不合法：{trade_date}")
        limit = max(1, min(MAX_DETAIL_SYMBOLS, int(top_n)))
        warnings: List[Dict[str, str]] = []
        seat_warnings: List[Dict[str, str]] = []
        stocks: List[Dict[str, Any]] = []
        records: List[Dict[str, Any]] = []
        failures = 0
        markets = [(market, getattr(self, method)) for market, method in MARKETS]

        for market, worker in markets:
            try:
                picked, seats = worker(day, limit, include_seats)
            except FusionError as exc:
                failures += 1
                warnings.append({"market": market, "error": exc.code, "message": exc.message})
                logger.warning("交易所官方龙虎榜 %s 取数失败：%s", market, exc.code)
                continue
            except Exception as exc:  # 解析代码里的编程错误同样只算这一家失败
                # 只接 ``FusionError`` 时，解析层的 ``KeyError`` / ``AttributeError`` /
                # ``TypeError`` 会绕过下面的 ``failures`` 与 ``missing_markets`` 组装，
                # 整份榜单反而连「缺半张」都不如。这里按同一条降级路径记账并继续另一家，
                # 完整栈照旧留在日志里，缺陷不被掩盖。
                failures += 1
                warnings.append(
                    {
                        "market": market,
                        "error": str(getattr(exc, "code", "") or FusionErrorCode.UPSTREAM_ERROR.code),
                        # 裁定表第 22 行（任务 I-7）：这里的 message 按出口分级——运营端读原文，
                        # 用户端读「摘要 + request_id」。完整栈照旧由下面的 logger.exception 留下。
                        "message": error_text(exc),
                        "unexpected": True,
                    }
                )
                logger.exception(
                    "交易所官方龙虎榜 %s 解析抛出非上游类异常（%s），按该家失败处理",
                    market,
                    type(exc).__name__,
                )
                continue
            stocks.extend(picked)
            records.extend(seats)
            for stock in picked:
                # 榜单行取到了、席位明细没取到或没解析出来：这一只仍旧在榜上（缺值），但必须留痕，
                # 否则「少了几只票的席位」只能靠人肉对比两次抓取才发现。
                if not stock.get("seats_missing"):
                    continue
                seat_warnings.append(
                    {
                        "market": market,
                        "symbol": str(stock.get("symbol") or ""),
                        "message": "席位明细没取到或解析不出，已按缺值保留这一行",
                    }
                )
                logger.warning(
                    "交易所官方龙虎榜 %s 的 %s 席位明细没取到或解析不出，按缺值保留",
                    market,
                    stock.get("symbol"),
                )

        if failures == len(markets):
            raise FusionError(
                FusionErrorCode.PROVIDER_UNAVAILABLE,
                "沪深交易所官方龙虎榜均不可用",
                provider=self.name,
                details={"warnings": warnings},
            )
        missing_markets = [str(item.get("market") or "") for item in warnings]
        stocks.sort(key=lhb_sort_key)
        return {
            "source": self.name,
            "trade_date": day,
            "stocks": stocks,
            "records": records,
            "warnings": warnings,
            "seat_warnings": seat_warnings,
            # 半张榜：一家交易所失败、另一家还在，这份榜单是残缺的。只把失败写在
            # ``warnings`` 里等于没说——链上按「这一级成功」记，健康检查还是全绿，
            # 操作员永远不知道半个市场缺了。``degraded`` / ``missing_markets`` 是给上层读的。
            "degraded": bool(missing_markets),
            "missing_markets": missing_markets,
        }

    def _pace(self) -> None:
        """同一轮内相邻请求之间留间隔：交易所官方不做并发，也不连发。"""
        if self.interval_sec > 0:
            self._sleep(self.interval_sec)

    def _get_json(self, url: str, params: Mapping[str, Any], referer: str) -> Any:
        return fusion_http.get_json(
            self.http,
            url,
            params,
            headers=_official_headers(referer),
            timeout=REQUEST_TIMEOUT_SEC,
            provider=self.name,
        )

    # -- 深交所 ---------------------------------------------------------

    def _fetch_szse(
        self, day: str, limit: int, include_seats: bool
    ) -> Any:
        payload = self._get_json(
            SZSE_LIST_URL,
            {
                "SHOWTYPE": "JSON",
                "CATALOGID": SZSE_LIST_CATALOG,
                "TABKEY": "tab1",
                "txtStart": day,
                "txtEnd": day,
                "random": "0.9",
            },
            SZSE_REFERER,
        )
        rows = _szse_rows(payload)
        if rows is None:
            raise FusionError(
                FusionErrorCode.UPSTREAM_ERROR, "深交所榜单结构改变，取不到数据行", provider=self.name
            )
        picked = rows[:limit]
        records: List[Dict[str, Any]] = []
        for row in picked:
            # 「这次要不要席位」由调用方给，「解析出没解析出席位」在这里合成：不取席位的
            # 那一轮，行上没有席位记录属于预期，不算缺值。
            row["seats_missing"] = False
            if not include_seats:
                continue
            zbcd = str(row.get("detail_key") or "")
            seats: Optional[List[Dict[str, Any]]] = None
            if zbcd:
                self._pace()
                try:
                    detail = self._get_json(
                        SZSE_LIST_URL,
                        {
                            "SHOWTYPE": "JSON",
                            "CATALOGID": SZSE_DETAIL_CATALOG,
                            "TABKEY": "tab1,tab2",
                            "DQRQ": day,
                            "ZQDM": row["symbol"],
                            "ZBDM": zbcd,
                        },
                        SZSE_REFERER,
                    )
                except FusionError as exc:
                    logger.warning("深交所席位明细 %s 取数失败：%s", row["symbol"], exc.code)
                else:
                    seats = _szse_seats(detail, row)
                    if seats is not None:
                        records.extend(seats)
            # 明细没取到或结构不认：这一行照旧留在榜上（金额仍是缺值），但标记必须写出来，
            # 否则「解析不出」与「这只没有席位」在上层长得一样，少了几只票的席位只能靠人肉对比。
            row["seats_missing"] = seats is None
        return _renumber(picked, records, day)

    # -- 上交所 ---------------------------------------------------------

    def _fetch_sse(self, day: str, limit: int, include_seats: bool) -> Any:
        response = fusion_http.request(
            self.http,
            SSE_FILE_URL,
            {"jsonCallBack": "cb", "isPagination": "false", "dateTx": day},
            headers=_official_headers(SSE_REFERER),
            timeout=REQUEST_TIMEOUT_SEC,
            provider=self.name,
        )
        # 解码走 ``response_text``，不走 ``response.text``：SSE 这份正文全是中文，
        # 响应没带 charset 时 ``requests`` 会猜成 ISO-8859-1，``parse_sse_file`` 里那几条
        # 中文锚点（``证券代码:`` / ``买入营业部名称``）一条也匹配不上，整份榜单静默变成空表。
        text = fusion_http.response_text(response)
        try:
            body = json.loads(text[text.index("(") + 1 : text.rindex(")")])
        except (ValueError, AttributeError) as exc:
            raise FusionError(
                FusionErrorCode.UPSTREAM_ERROR, "上交所每日交易信息不是 JSONP", provider=self.name
            ) from exc
        lines = body.get("fileContents") if isinstance(body, Mapping) else None
        if not isinstance(lines, list):
            raise FusionError(
                FusionErrorCode.UPSTREAM_ERROR, "上交所每日交易信息缺 fileContents", provider=self.name
            )
        blocks = parse_sse_file(lines)
        picked = blocks[:limit]
        return _renumber(
            [
                {
                    "trade_date": day,
                    "symbol": block["symbol"],
                    "name": block["name"],
                    "reason": block["reason"],
                    "deviation_pct": block["deviation_pct"],
                    "turnover_amount": block["turnover_amount"],
                    "buy_amt": block["buy_amt"],
                    "sell_amt": block["sell_amt"],
                    "net_amt": block["buy_amt"] - block["sell_amt"],
                    # 缺值标记必须显式写出来（与深市行同一个键）：不写，下游按「金额已知」
                    # 处理，缺金额的沪市行就会混进「净额 0」的那一堆里，排序看谁都一样。
                    "amount_missing": not (block["buy_amt"] or block["sell_amt"]),
                    # 席位明细没解析出来（与深市明细请求失败同一种处置）：这一行留在榜上，
                    # 但不许当成「已取到席位」——不取席位时本就没有记录，不算缺。
                    # 「解析没解析出席位」由 ``seats_parsed`` 表达，「这次要不要席位」在这里
                    # 合成，解析函数不必知道调用方取不取席位。
                    "seats_missing": bool(include_seats) and not bool(block.get("seats_parsed")),
                    # 版式变了（有席位行、没有买卖分区标题）时这里大于 0：席位缺席的原因
                    # 因此能分出「这次没取到」与「对方结构换了」两种。
                    "seats_unmatched": int(block.get("seats_unmatched") or 0),
                    # 席位行读不进 ``records`` 的另一种成因：金额位读不出数（有分区标题、
                    # 行也像席位行）。与上面那条同级同类型，读回执的人才能分出是哪一种；
                    # 只留在日志里等于把两种成因在载荷里合并成「席位少了」。
                    "seats_bad_amount": int(block.get("seats_bad_amount") or 0),
                }
                for block in picked
            ],
            [row for block in picked for row in block["records"]] if include_seats else [],
            day,
        )


def _user_agent() -> str:
    return (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
        " (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )


def _official_headers(referer: str) -> Dict[str, str]:
    """两家交易所都校验 UA 与 Referer，缺 Referer 会被重定向到首页。"""
    return {"User-Agent": _user_agent(), "Referer": referer}


def _szse_rows(payload: Any) -> Optional[List[Dict[str, Any]]]:
    """深交所榜单 → 统一股票行；返回 ``None`` 表示结构不认（调用方按上游异常处理）。

    「结构不认」有三种形态：正文不是列表、列表里没有 ``data`` 数组、**有行却一行都取不到
    证券代码**（字段改名之类）。第三种最容易漏：把读不出代码的行逐条 ``continue`` 掉，
    本函数就返回 ``[]``，与「这一天确实没有龙虎榜」长得一样，上层只能记一次成功。
    """
    if not isinstance(payload, list):
        return None
    data: Any = None
    for item in payload:
        if isinstance(item, Mapping) and isinstance(item.get("data"), list):
            data = item["data"]
            break
    if data is None:
        return None
    rows: List[Dict[str, Any]] = []
    dropped = 0
    for record in data:
        if not isinstance(record, Mapping):
            dropped += 1
            continue
        symbol = _symbol(record.get("zqdm"))
        if not symbol:
            dropped += 1
            continue
        reason = str(record.get("plyy") or "").strip()
        rows.append(
            {
                "trade_date": normalize_trade_date(record.get("dqrq")) or "",
                "symbol": symbol,
                "name": str(record.get("zqjc") or "").strip(),
                "reason": reason,
                # 深交所榜单的成交金额单位是亿元，统一换成元，与交易所明细的金额同口径。
                "turnover_amount": round(_amount(record.get("cjje")) * 1e8, 2),
                "turnover": _turnover_of(reason),
                "detail_key": _zbdm_of(record),
                # 席位明细还没取到：金额此刻是缺值而不是「净额 0」。
                # 下游按 ``amount_missing`` 区分缺值与真实的 0，不拿 0 当中性读数。
                "buy_amt": 0.0,
                "sell_amt": 0.0,
                "net_amt": 0.0,
                "amount_missing": True,
            }
        )
    if dropped and not rows:
        # 结构里有行、却一行都读不出证券代码（例如 ``zqdm`` 改名）：这是版式变了，
        # 不是「今天没有龙虎榜」。返回 ``[]`` 会让上层把它当成一次成功的空结果，
        # 榜单少半个市场而链上照旧记成功。
        logger.warning("深交所榜单 %d 行取不到证券代码，按结构改变处理", dropped)
        return None
    if dropped:
        # 部分行读不出：可读的行照旧交付，丢掉的行数必须留痕，否则只能靠人肉比对。
        logger.warning("深交所榜单 %d 行取不到证券代码，已丢弃这些行", dropped)
    return rows


def _szse_seats(payload: Any, stock: Mapping[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """深交所明细 tab2：``买1..买5 / 卖1..卖5`` 的营业部与买卖金额。

    ``None`` = 明细结构不认：非列表、没有 tab2 候选块、或块里有行却一行都读不出营业部 /
    买卖类别。``[]`` 才是「结构认了、这一块确实没有席位行」。两种情形在调用方那里必须
    分开记：混成 ``[]`` 就把解析失败读成「这只没有席位」，一行都不告警。
    """
    if not isinstance(payload, list):
        return None
    blocks: List[List[Any]] = []
    for item in payload:
        if not isinstance(item, Mapping) or not isinstance(item.get("data"), list):
            continue
        # ``metadata`` 只在键缺失时才拿到默认值：值为 ``null`` 或者是字符串 / 数字时
        # ``.get("tabkey")`` 会抛 ``AttributeError``，一条结构异常的分支就能连累整份榜单
        # 被归一成可重试的上游错误。标记读不出时按候选块处理——席位行还有 ``zsmc`` /
        # ``mmlb`` 两道字段守卫，tab1 的榜单行进不来。
        metadata = item.get("metadata")
        tabkey = str(metadata.get("tabkey") or "") if isinstance(metadata, Mapping) else ""
        if tabkey and tabkey != "tab2":
            continue
        blocks.append(item["data"])
    if not blocks:
        return None
    rows: List[Dict[str, Any]] = []
    dropped = 0
    for data in blocks:
        for record in data:
            if not isinstance(record, Mapping):
                dropped += 1
                continue
            seat = str(record.get("zsmc") or "").strip()
            label = str(record.get("mmlb") or "").strip()
            if not seat or not label:
                dropped += 1
                continue
            side = _seat_side(label)
            buy = _amount(record.get("mrje"))
            sell = _amount(record.get("mcje"))
            # 买卖类别只用来判「这一行的金额与类别对不对得上」，不用来搬金额：
            # 类别说「买」而买入额是 0、卖出额非 0，既可能是对端把金额落错列，也可能是
            # 这个席位当天只卖不买（买入前五里的席位照样有卖出腿），两种形状在载荷里
            # 一个字节都不差。按类别把卖出额搬进买入列，等于拿一个猜出来的数替换对方
            # 给的读数：净额方向会反、股票级买卖合计跟着错，而且落库后看不出被动过。
            # 金额一律按对方给的列记，对不上的事实写日志。
            if (side == SEAT_SIDE_BUY and buy == 0.0 and sell > 0.0) or (
                side == SEAT_SIDE_SELL and sell == 0.0 and buy > 0.0
            ):
                logger.warning(
                    "深交所席位明细 %s 的买卖类别与金额列对不上（mmlb=%s，买入 %s / 卖出 %s），按金额列原样记账",
                    stock.get("symbol"),
                    label,
                    buy,
                    sell,
                )
            elif not side:
                logger.warning(
                    "深交所席位明细 %s 的买卖类别无法识别（mmlb=%s），按金额列原样记账",
                    stock.get("symbol"),
                    label,
                )
            rows.append(
                {
                    "trade_date": stock.get("trade_date") or "",
                    "symbol": stock["symbol"],
                    "name": stock.get("name", ""),
                    "seat": seat,
                    "buy_amt": buy,
                    "sell_amt": sell,
                    "net_amt": buy - sell,
                    "reason": stock.get("reason", ""),
                }
            )
    if dropped and not rows:
        # 块里确实给了行，却一行都读不出营业部 / 买卖类别：这是结构变了，不是「没有席位」。
        logger.warning(
            "深交所席位明细 %s 的 %d 行读不出营业部或买卖类别，按解析失败处理",
            stock.get("symbol"),
            dropped,
        )
        return None
    return rows


def parse_sse_file(lines: Sequence[Any]) -> List[Dict[str, Any]]:
    """上交所每日交易信息全文 → 逐标的块（含买卖两侧席位）。

    文本是固定宽度排版，只能按「证券代码」分块、按「买入/卖出营业部名称」分节解析：
    分块头给出代码与简称，节内每行 ``(序号) 营业部名称    金额``。
    """
    blocks: List[Dict[str, Any]] = []
    summary: Dict[str, Dict[str, Any]] = {}
    current: Optional[Dict[str, Any]] = None
    section_reason = ""
    side: Optional[str] = None
    for raw in lines:
        line = str(raw or "")
        if not line.strip():
            continue
        header = SSE_SECTION_PATTERN.match(line)
        if header:
            section_reason = header.group(1).strip()
        listed = SSE_SUMMARY_PATTERN.match(line)
        if listed:
            # 榜单行只给代码、偏离度与成交额（万元），用于补齐标的级字段。
            # 偏离度与成交额走同一把尺（读不出即 ``None``）：两组的字符集合都能匹配 ``..`` /
            # ``1.2.3`` / 一个孤零零的 ``,``，直接 ``float()`` 会让整份沪市文本解析失败。
            # 一边按缺值、另一边按 :func:`_amount` 塌成 0，同一行就会读出
            # 「偏离度缺值 + 成交额真是 0」这种自相矛盾的组合，成交额 0 还会被排序键当真读数用。
            turnover = _known_amount(listed.group(6))
            summary[_symbol(listed.group(2))] = {
                "deviation_pct": _number(listed.group(4)),
                "turnover_amount": None if turnover is None else round(turnover * 1e4, 2),
            }
            continue
        code = SSE_SYMBOL_PATTERN.search(line)
        if code:
            if current is not None:
                blocks.append(current)
            name_match = SSE_NAME_PATTERN.search(line)
            symbol = _symbol(code.group(1))
            extra = summary.get(symbol) or {}
            current = {
                "symbol": symbol,
                "name": name_match.group(1) if name_match else "",
                "reason": section_reason,
                "deviation_pct": extra.get("deviation_pct"),
                "turnover_amount": extra.get("turnover_amount"),
                "buy_amt": 0.0,
                "sell_amt": 0.0,
                "records": [],
                # 本块里「像席位行、但前面没有买卖分区标题」的行数：版式不再给那两个标题时，
                # 这些行一条也进不了 ``records``，整块看上去就是「没有席位」。
                "seats_unmatched": 0,
                # 本块里「像席位行、金额位却读不出数」的行数：这些行同样进不了 ``records``。
                # 与 ``seats_unmatched`` 分开记：一处是分区标题没了，一处是金额坏了，
                # 处置相同（不落记录、不按 0 记账），看日志的人要能分出是哪种。
                "seats_bad_amount": 0,
            }
            side = None
            continue
        if current is None:
            continue
        if SSE_BUY_HEAD in line:
            side = "buy"
            continue
        if SSE_SELL_HEAD in line:
            side = "sell"
            continue
        seat = SSE_SEAT_PATTERN.match(line)
        if seat is None:
            # 既不是分区标题、也不是席位行：席位分区到这里就结束了。不复位的话，
            # 下一只票的席位行会带着上一只票的买卖方向落进上一块，方向还是错的。
            side = None
            continue
        if side is None:
            # 席位行先于买入/卖出标题出现：不猜它属于哪一侧，但必须记账。
            current["seats_unmatched"] += 1
            continue
        amount = _seat_amount(seat.group(3))
        if amount is None:
            # 金额位一个数字都没有（``,`` / ``..``）：解析失败，不是「这一笔金额是 0」。
            # 落成一条 0 的记录等于把读不出说成读得出，这一笔还会进该块的买卖合计。
            # 不据此复位 ``side``：分区标题还在，后面同区的席位行照旧归位。
            current["seats_bad_amount"] += 1
            logger.warning(
                "上交所席位明细 %s 有一行金额读不出（%r），按解析失败计，不按金额 0 记",
                current["symbol"],
                seat.group(3),
            )
            continue
        record = {
            "trade_date": "",
            "symbol": current["symbol"],
            "name": current["name"],
            "seat": seat.group(2).strip(),
            "buy_amt": amount if side == "buy" else 0.0,
            "sell_amt": amount if side == "sell" else 0.0,
            "net_amt": amount if side == "buy" else -amount,
            "reason": current["reason"],
        }
        current["records"].append(record)
        if side == "buy":
            current["buy_amt"] += amount
        else:
            current["sell_amt"] += amount
    if current is not None:
        blocks.append(current)
    _backfill_from_summary(blocks, summary)
    # 席位行解析不出时这一块仍然留在榜上：深市那条路对「明细取失败」的标的就是这么处置的
    # （照样出行、金额标缺值），沪市若在这里整块丢掉，同一只票在两家交易所会有两种下场，
    # 而且丢掉这件事只在日志之外的地方都看不见。
    #
    # 这里只报一个事实：本块解析出了几条席位行。``seats_missing`` 是「这次要不要席位」
    # 与本事实的合成结果，只有调用方知道 ``include_seats``，所以由调用方算——解析函数
    # 自己标 ``seats_missing`` 时，任何人单独调用它都会把「没取席位」读成「缺席位」。
    for block in blocks:
        block["seats_parsed"] = bool(block["records"])
        if block["seats_bad_amount"] and not block["records"]:
            # 一整块席位行都是坏金额时，这块看上去与「这只没有席位」一模一样：
            # 上面那行 warning 只提单行，这里把整块的结论点到。
            logger.warning(
                "上交所席位明细 %s 的 %d 行席位行金额都读不出，整块没有席位记录",
                block["symbol"],
                block["seats_bad_amount"],
            )
        if block["seats_unmatched"] and not block["records"]:
            # 块里有席位行却一条都没归位：这是版式不再给买卖分区标题（或改了名），
            # 不是「这只没有席位」。不写这一行，整块结构与空数据长得一模一样。
            logger.warning(
                "上交所席位明细 %s 有 %d 行席位行没有买卖分区标题，整块没有席位记录",
                block["symbol"],
                block["seats_unmatched"],
            )
    return blocks


def _backfill_from_summary(
    blocks: Iterable[Dict[str, Any]], summary: Mapping[str, Mapping[str, Any]]
) -> None:
    """冻结前按证券代码再补一次标的级字段。

    榜单行与逐标的块在全文里的先后顺序不固定：块先出现时，扫到证券代码那一刻
    ``summary`` 里还没有这只票，``turnover_amount`` / ``deviation_pct`` 只能是空。
    冻结前再补一次，缺字段的原因就只剩「全文确实没有这只票的榜单行」，
    而不是「谁先被扫到」——后者会让同一份文本的解析结果取决于版式顺序。
    """
    for block in blocks:
        extra = summary.get(str(block.get("symbol") or "")) or {}
        if block.get("deviation_pct") is None:
            block["deviation_pct"] = extra.get("deviation_pct")
        if block.get("turnover_amount") is None:
            block["turnover_amount"] = extra.get("turnover_amount")


def _order_amount(item: Mapping[str, Any], primary: str) -> float:
    """排序用的金额：主字段**缺值**才用这行自己的买入 + 卖出合计，最后才退到 0。

    ``_amount(None)`` 给的是 ``0.0``：沪市标的没匹配上榜单行时成交额是空的，
    整组的成交额比较会一起塌成 0，顺序退化成输入顺序（等于没排）。这行自己的席位金额
    仍是交易所给的实数，拿它顶上才留着「哪只更重」的信息。

    判「缺值」按 ``None`` / 空串／读不成数，**不按真假**：净额真的为 0（买卖相抵）是
    一条读数，按真假判会让它退到买卖合计，一只净额 0、成交额巨大的票就此排到
    净额上亿的票前面。
    """
    value = _known_amount(item.get(primary))
    if value is not None:
        return value
    return _amount(item.get("buy_amt")) + _amount(item.get("sell_amt"))


def lhb_sort_key(item: Mapping[str, Any]) -> Tuple[int, float]:
    """榜单排序键：缺席位金额的行排在已取到金额的行之后，组内按成交额排。

    缺值的行如果按「净额 0」参与排序会沉到最底，实质上是把真实上榜标的挤出榜单；
    它们只是缺了席位明细，成交额仍是交易所给的，用成交额排才不失真。
    两段都取不到时退到这行自己的买卖合计（见 :func:`_order_amount`），不拿 0 当中性读数。
    """
    if item.get("amount_missing"):
        return (1, -abs(_order_amount(item, "turnover_amount")))
    return (0, -abs(_order_amount(item, "net_amt")))


def _renumber(
    stocks: Iterable[Mapping[str, Any]], records: Iterable[Mapping[str, Any]], day: str
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """补齐交易日与汇总口径：买卖额优先按席位合计回填，其次用行里交易所给的金额。

    ``amount_missing`` 在这里定稿：席位合计非零、或这一行自己带着非零买卖额，都算金额已知；
    两处都没有才是缺值。只按「有没有席位记录」判会把带着金额的行一起留成缺值，
    而缺值的行在 :func:`lhb_sort_key` 里沉到最后一段，还可能被 ``top_n`` 直接截掉。
    """
    seat_totals: Dict[str, Dict[str, float]] = {}
    rows: List[Dict[str, Any]] = []
    for record in records:
        symbol = str(record.get("symbol") or "")
        totals = seat_totals.setdefault(symbol, {"buy": 0.0, "sell": 0.0})
        # 席位金额同样只认有限数：``json.loads`` 认 ``NaN`` / ``Infinity`` 两个字面量，
        # 这里直接 ``float()`` 会把一个 NaN 摊进整只票的合计，再一路进排序与落库。
        totals["buy"] += _amount(record.get("buy_amt"))
        totals["sell"] += _amount(record.get("sell_amt"))
        item = dict(record)
        item["trade_date"] = str(item.get("trade_date") or day)
        # 落库那一份同样只认有限数：席位金额是 ``_amount`` 的出口，可 ``json.loads`` 认
        # ``NaN`` / ``Infinity`` 两个字面量，原样带回去等于把坏值写进库里。
        item["buy_amt"] = _amount(item.get("buy_amt"))
        item["sell_amt"] = _amount(item.get("sell_amt"))
        net = _known_amount(item.get("net_amt"))
        item["net_amt"] = net if net is not None else item["buy_amt"] - item["sell_amt"]
        rows.append(item)
    picked: List[Dict[str, Any]] = []
    for stock in stocks:
        entry = dict(stock)
        entry["trade_date"] = str(entry.get("trade_date") or day)
        totals = seat_totals.get(str(entry["symbol"]))
        if totals and (totals["buy"] or totals["sell"]):
            entry["buy_amt"] = round(totals["buy"], 2)
            entry["sell_amt"] = round(totals["sell"], 2)
            entry["net_amt"] = round(totals["buy"] - totals["sell"], 2)
            entry["amount_missing"] = False
        else:
            buy = _amount(entry.get("buy_amt"))
            sell = _amount(entry.get("sell_amt"))
            if buy or sell:
                # 没有席位明细可回填，但这一行自己带着交易所给的买卖金额（沪市
                # parse_sse_file 已按席位合计过）：金额是**已知**的，净额按同一口径算。
                # 留在「缺值」里会让 lhb_sort_key 把它沉到底，还可能被 top_n 截掉。
                entry["buy_amt"] = round(buy, 2)
                entry["sell_amt"] = round(sell, 2)
                entry["net_amt"] = round(buy - sell, 2)
                entry["amount_missing"] = False
            else:
                # 两处都没有金额：这行的金额确实是缺的，标记必须留着，净额不许当成真实的 0。
                entry["amount_missing"] = bool(entry.get("amount_missing", True))
                entry["net_amt"] = float(entry.get("net_amt") or 0.0)
        picked.append(entry)
    return picked, rows


def market_label(code: Any) -> str:
    """市场标识转中文名；认不出的标识原样返回（不猜一个所）。"""
    text = str(code or "").strip()
    return MARKET_NAMES.get(text, text)


def build_adapter(**kwargs: Any) -> ExchangeLhbAdapter:
    return ExchangeLhbAdapter(**kwargs)


__all__ = [
    "ExchangeLhbAdapter",
    "NAME",
    "OFFICIAL_MIN_INTERVAL_SEC",
    "SSE_FILE_URL",
    "SZSE_LIST_URL",
    "build_adapter",
    "MARKET_NAMES",
    "lhb_sort_key",
    "market_label",
    "parse_sse_file",
]
