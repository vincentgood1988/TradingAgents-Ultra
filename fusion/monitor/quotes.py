"""盯盘主源：腾讯分钟线 + 当日逐笔。

盯盘需要的是「最新价 + 当日成交额/量 + 活跃度」，腾讯这两个公开接口正好覆盖，
且不封 IP（K 线单入口约 600 次后限流、换入口即恢复，属限流不是封禁）：

- 分钟线 ``appstock/app/minute/query``：当日每分钟 ``HHMM 价 累计量(手) 累计额(元)``，
  末行即最新价与当日累计量额，均价按 ``额 / (量 × 100)`` 自算；
- 逐笔 ``stock.gtimg.cn/data/index.php?appn=detail``：分页的 ``序号/时间/价/涨跌/量/额/方向``，
  本模块只取首页（约 3 秒一笔），用于「当日有没有异动成交」这类判定，不做全量翻页。

快照除价格与量额外，还带 ``change_pct`` / ``turnover_rate`` / ``volume_ratio`` 三个判定字段，
取自同一份分钟线响应里的 ``qt`` 报价数组（见 :data:`QT_PREV_CLOSE_INDEX` 一节的实测口径）：
条件层 ``fusion.monitor.condition`` 的涨跌幅与量比条件读的正是这三个键，主源不给就只能按缺值跳过。

两条边界：

1. **一只都没取到就当作这一级失败**（抛 ``FUSION_UPSTREAM_ERROR``，整批不重试），由链降级到
   TDX / akshare；部分标的取不到不影响整轮，但必须在返回体里留痕：失败的标的写在
   ``MISSING_KEY`` 那个保留位里（全失败时同一条清单也在异常的 ``details.missing``），
   链上的消费方取完行情剥掉它再上屏。不写就等于「这只没数据」与「这只没点名」长得一样。
   归一不出交易所前缀的标的（段外代码）同样写进这张清单：它们不进请求，但也不静默消失；
   元素与行情键同口径（六位代码文本）；连六位本体都没有的入参不是标的读数，只留日志。
2. **北交所不给逐笔**：腾讯逐笔对 ``92/8`` 开头的代码返回空，这类标的只取分钟线。
"""

from __future__ import annotations

import json
import logging
import math
import re
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Tuple

if TYPE_CHECKING:  # 仅类型标注，避免 import 期就拉起适配层
    from fusion.adapters import FusionAdapterRegistry

from fusion.adapters import FusionAdapter, FusionError, FusionErrorCode
from fusion.adapters.chain import UPSTREAM_EXCEPTIONS
from fusion.adapters import http as fusion_http

logger = logging.getLogger(__name__)

NAME = "monitor_tencent"

MINUTE_URL = "https://web.ifzq.gtimg.cn/appstock/app/minute/query"
TICK_URL = "https://stock.gtimg.cn/data/index.php"

REQUEST_TIMEOUT_SEC = 8.0

#: 一轮里同时取数的标的上限：单个标的的慢请求不再把整轮耗时按标的数线性拉长。
FETCH_WORKERS = 8

#: 腾讯行情页域名，逐笔接口不带 Referer 会被拒。
QUOTE_REFERER = "https://gu.qq.com/"

#: 不进逐笔的市场前缀（腾讯对北交所逐笔返回空）。
NO_TICK_PREFIXES = ("bj",)

#: 逐笔摘要里的缺值标记：三个数值都记 0 时，靠它分开「今日零笔」与「这次没取到」。
TICKS_MISSING_KEY = "missing"

#: 返回体里的缺值位：逐只失败但整轮还有行情时，失败的标的列在这里，不混进标的键。
#: 值是同形状的六位代码列表（与行情键同口径），链上的消费方取完行情把它剥掉再上屏。
MISSING_KEY = "__missing__"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
    " (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

#: 允许的标的写法，整串必须这么长：``600519`` / ``sh600519`` / ``600519.SH`` / ``SH.600519``。
#: 这条式子只负责剥「交易所标记」这层外壳，六位本身仍交给
#: :func:`fusion.picker.sources.normalize_code` 判——两处用的是同一把尺子，不放宽也不另立一套。
CODE_FORMS = re.compile(r"^(?:(sh|sz|bj)[.\-]?)?(\d{6})(?:[.\-](sh|sz|bj))?$")


def tencent_code(symbol: Any) -> str:
    """``600519`` / ``sh600519`` → ``sh600519``；判不出交易所返回空串。

    交易所分段只认 ``fusion.picker.sources`` 里那张唯一的段位表：920（北交所现段）与
    900（沪 B）同以 9 开头、200（深 B）与 204（沪市回购）同以 2 开头，按首位一刀切必然分错；
    分错的后果是腾讯回空数据、标的静默落进 missing 而不抛异常。所以这里不写第二套表。

    代码归一同样只认那份唯一实现 :func:`fusion.picker.sources.normalize_code`：整串恰好六位
    （或 ``sh`` / ``sz`` / ``bj`` + 六位）。**不在整串里搜数字、也不截前六位**——
    ``'600519.5'`` 与 ``'600519,000001'`` 截出来都是另一只票，猜错等于把别所的票当成这只。
    """
    match = CODE_FORMS.match(str(symbol or "").strip().lower())
    if match is None:
        return ""
    prefix, body, suffix = match.groups()
    from fusion.picker.sources import normalize_code

    digits = normalize_code(body)
    if not digits:
        return ""
    # 调用方自己写了交易所标记（前缀或后缀）就按它拼：这是入参给的凭据，不用段位表去改判。
    marker = prefix or suffix
    return f"{marker}{digits}" if marker else _segment_marker(digits)


def _segment_marker(digits: str) -> str:
    """没有交易所标记时按唯一段位表拼前缀；判不出来返回空串（不猜一个所）。

    段位表判不出来时 ``exchange_marker_for`` 给的是 ``None``：先把这一步判掉再拼串，
    否则拼出来的字面量是 ``"None600519"`` —— 一只不存在的标的，却长得像合法代码。
    """
    from fusion.picker.sources import exchange_marker_for

    found = exchange_marker_for(digits)
    return f"{found}{digits}" if found else ""


def needs_ticks(code: str) -> bool:
    """这一只要不要取逐笔：北交所一律不取。

    只看拼出来的前缀不够：调用方自己写了交易所标记时前缀按入参走（``sz430047`` 就是
    这样拼出来的），北交所的票会被送去逐笔接口。那边返回空，读数于是变成「当日 0 笔」，
    与真实「没有异动成交」长得一样。六位本体属于哪个所仍只认 ``fusion.picker.sources``
    那一份段位表，这里不另立一套。
    """
    if not code or code.startswith(NO_TICK_PREFIXES):
        return False
    from fusion.picker.sources import exchange_marker_for

    return exchange_marker_for(code[2:]) != "bj"


def _parsed_number(value: Any) -> Optional[float]:
    """按数值读这一格：读得动就返回，``NaN`` / ``±inf`` 也原样返回。

    与 :func:`_number` 的分工：这一格根本不是数（``abc`` / 空串）才算读不动；
    是数但不是有限数（``1e999``）是「值坏了」，形状上仍是一条读数。
    """
    try:
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _number(value: Any) -> Optional[float]:
    """取有限数：读不成数、NaN、``±inf`` 都返回 ``None``。

    只挡 NaN 不够：``1e999`` 这种字样读出来是 ``inf``，会一路进快照——``change_pct``
    变成 ``inf`` 之后，条件层「涨幅 ≥ 3%」对它恒成立，盯盘会一直报异动。
    """
    number = _parsed_number(value)
    return number if number is not None and math.isfinite(number) else None


#: 分钟线节点里 ``qt`` 报价数组的字段位（同一份数组在 ``qt.gtimg.cn`` 报价串里也能读到）。
#:
#: 位置按真实报文核对，不按「第一个价格在第几位」猜。实测 ``sh600519`` 那次响应：
#: ``[4]`` = 昨收 1452.00、``[32]`` = 涨跌幅 0.07（与 ``(1453.00 / 1452.00 - 1) * 100`` 一致）、
#: ``[38]`` = 换手率 0.34（成交额 619953 万 ÷ 流通市值 18163.69 亿）、``[49]`` = 量比 0.65；
#: 同一时刻 ``qt.gtimg.cn`` 报价串的 4 / 32 / 38 / 49 位给出同样的四个值。
#: 数组长度随标的类型变（个股 88 段、北交所 87 段），所以逐位取之前先判长度。
QT_PREV_CLOSE_INDEX = 4
QT_TURNOVER_RATE_INDEX = 38
QT_VOLUME_RATIO_INDEX = 49


def _qt_row(node: Mapping[str, Any], symbol: str) -> Optional[Sequence[str]]:
    """节点里的 ``qt`` 报价数组（``{"<code>": [字段...]}``）；没有或形状不对返回 ``None``。"""
    qt = node.get("qt")
    if not isinstance(qt, Mapping):
        return None
    row = qt.get(symbol)
    return row if isinstance(row, list) else None


def _at(row: Optional[Sequence[Any]], index: int) -> Optional[float]:
    """按位取值：越界或读不成数都返回 ``None``（缺值不拿 0 顶替）。"""
    if row is None or index >= len(row):
        return None
    return _number(row[index])


def _judge_fields(node: Mapping[str, Any], symbol: str, price: float) -> Dict[str, Any]:
    """判定要读的三个字段：涨跌幅、换手率、量比。

    ``fusion.monitor.condition`` 的涨跌幅与量比条件读的就是 ``change_pct`` /
    ``volume_ratio`` / ``turnover_rate``：主源快照不带这三个键时，主源一成功，
    每一只盯盘标的的这两项都会按「快照没有该字段」判成 ``skipped``，客户端的默认阈值
    （涨幅 ≥ 3% / 跌幅 ≤ -2% / 量比 ≥ 1.8）在实盘上一辈子不生效。

    涨跌幅自己按 ``最新价 / 昨收 - 1`` 算，不取 ``[32]``：分母用同一份快照里的昨收，
    价格与涨跌幅就不会来自两个时刻。三个值取不到就不写这个键，交给条件层判 ``skipped``。
    """
    row = _qt_row(node, symbol)
    fields: Dict[str, Any] = {}
    prev_close = _at(row, QT_PREV_CLOSE_INDEX)
    if prev_close is not None and prev_close > 0:
        fields["prev_close"] = prev_close
        fields["change_pct"] = round((price / prev_close - 1.0) * 100, 2)
    turnover_rate = _at(row, QT_TURNOVER_RATE_INDEX)
    if turnover_rate is not None:
        fields["turnover_rate"] = turnover_rate
    volume_ratio = _at(row, QT_VOLUME_RATIO_INDEX)
    if volume_ratio is not None:
        fields["volume_ratio"] = volume_ratio
    return fields


def _minute_node(payload: Any, symbol: str) -> Optional[Mapping[str, Any]]:
    """定位到本标的的节点。

    外层信封形如 ``{"code", "msg", "data": {<代码>: <节点>}}``：``data`` 的键就是代码，
    按代码取那一格；取不到就返回 ``None``——**不再往下剥第二层去猜别的分支**，
    错读一个节点比不读更坏。

    判层按形状，不按信封的字段名：``code`` / ``msg`` 不是信封的专属键——节点自己的
    报价块里也可能有同名键，反过来整份信封也可能一个都不带。只有「``data`` 是以本标的
    为键的映射」才是信封，其余都当节点本身用（节点里的行容器再按 ``data`` 取一次）。
    """
    if not isinstance(payload, Mapping):
        return None
    envelope = payload.get("data")
    if isinstance(envelope, Mapping) and symbol in envelope:
        node = envelope[symbol]
        return node if isinstance(node, Mapping) else None
    if isinstance(envelope, Mapping) and "data" not in envelope:
        # 信封是按代码分格的那种，里面没有本标的：这只这次没有数据，不再拿整份信封当节点。
        # 节点自带的包装是 ``{"data": [...], "date": ...}``，它有 ``data`` 键，走下面那一支。
        return None
    return payload


#: ``parse_minute`` 判「取不到」的原因。前两个是「对方这次没给这只的数据」，
#: 后四个是「响应的形状与预期不符」——上游结构变了，不能与「没有数据」混成一支。
NO_NODE = "no_node"
EMPTY_ROWS = "empty_rows"
NOT_A_MAPPING = "not_a_mapping"
ROWS_NOT_A_LIST = "rows_not_a_list"
SHORT_ROW = "short_row"
BAD_PRICE = "bad_price"

#: 形状不符的那几种原因：调用方要单独留痕，否则一次结构变更会被读成「这只没数据」。
SHAPE_REASONS: Tuple[str, ...] = (NOT_A_MAPPING, ROWS_NOT_A_LIST, SHORT_ROW, BAD_PRICE)


def parse_minute_detail(payload: Any, symbol: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """分钟线响应 → ``(行情快照, 取不到的原因)``；取到时原因为空串。

    层数固定一条路径：信封 → ``data[<code>]`` → 该节点的 ``data`` → 行列表。
    节点里的 ``data`` 可能是行列表本身，也可能是 ``{"data": [行...], "date": ...}``
    这层包装（腾讯把行放在 ``data.data``）：只在这个位置判一次，不按调用形态猜层数。

    判「取不到」时要分开两种情形：对方没给这只的数据（:data:`NO_NODE` /
    :data:`EMPTY_ROWS`），与响应的形状不再是预期的那个（:data:`SHAPE_REASONS`）。
    合成一个 ``None`` 交出去，一次上游结构变更与一只有停牌的数据长得一模一样。
    """
    if not isinstance(payload, Mapping):
        return None, NOT_A_MAPPING
    node = _minute_node(payload, symbol)
    if node is None:
        return None, NO_NODE
    rows: Any = node.get("data")
    if isinstance(rows, Mapping):
        rows = rows.get("data")
    if not isinstance(rows, list):
        return None, ROWS_NOT_A_LIST
    if not rows:
        return None, EMPTY_ROWS
    last = str(rows[-1] or "").split()
    if len(last) < 4:
        return None, SHORT_ROW
    price = _number(last[1])
    volume = _number(last[2])
    amount = _number(last[3])
    if price is None:
        return None, BAD_PRICE
    quote: Dict[str, Any] = {
        "price": price,
        "time": str(last[0]),
        "volume": volume,
        "amount": amount,
        "minute_rows": len(rows),
    }
    # 均价比最新价更适合做「当日成本」判定：额 / 股数（量在腾讯是手）。
    if volume and amount and volume > 0:
        quote["avg_price"] = round(amount / (volume * 100.0), 4)
    # 判定要读的涨跌幅 / 换手率 / 量比同响应里就有，不另发请求；取不到的键不补 0。
    quote.update(_judge_fields(node, symbol, price))
    return quote, ""


def parse_minute(payload: Any, symbol: str) -> Optional[Dict[str, Any]]:
    """分钟线响应 → 行情快照；取不到返回 ``None``（原因见 :func:`parse_minute_detail`）。"""
    return parse_minute_detail(payload, symbol)[0]


def _page_echo_matches(echo: Any, page: Any) -> Optional[bool]:
    """响应回显的页码与请求的页码：``True`` 对得上、``False`` 明确对不上、``None`` 没得比。

    回显值可能是 JSON 数字、带引号的字符串、按 1 起计（请求 0、回显 1）或干脆是
    ``null``。逐笔正文里的页码是**回显**，不是这份正文的结构要求：把「回显值」当成
    结构判据，一次编号口径的变化就会让整页读数一起作废。
    """
    if page is None:
        return None
    try:
        asked = int(str(page).strip())
    except (TypeError, ValueError):
        return None
    if echo is None or isinstance(echo, bool):
        return None
    try:
        echoed = int(str(echo).strip())
    except (TypeError, ValueError):
        return None
    if echoed == asked:
        return True
    # 0 起计与 1 起计是同一条口径的两种写法：请求第 0 页、对方回显第 1 页。
    # 这条偏移特判只在请求第 0 页时成立；原先写成 ``echoed == asked + 1``，等于把
    # 「回显比请求多一页」一律当成同一页：多点分页时对方真回错一页也永远判成对得上。
    if asked == 0 and echoed == 1:
        return True
    return False


def parse_ticks(text: str, page: int = 0) -> Optional[List[Dict[str, Any]]]:
    """逐笔首页 → 记录列表；格式不符返回 ``None``，空内容返回空列表。

    逐条记录字段数不是 7 时**跳过这一条**，不让它作废整页：末页最后一行被截断是
    单条记录的残件，一页里其余记录仍是对方给的读数。字段数够、价那一格却根本不是数
    的行同样跳过：它也不是一条读数，一整页都是这种行时按结构不符处理。整页一条都
    读不出来才算结构不符（对方改了版式，与「当日没有逐笔」不是一件事），返回 ``None``；
    跳过的条数按两种原因各写一条 WARNING，静默丢行会让版式漂移永远看不见。

    页号只按回显处理（见 :func:`_page_echo_matches`）：对不上时留一条 WARNING 照常解析
    这一页的记录，不把整页读数当成结构不符丢掉——页号写错与「没有逐笔」是两件事，
    而丢掉的是对方真给的读数。
    """
    raw = str(text or "").strip()
    if not raw:
        return []
    head = raw.split("=", 1)
    if len(head) != 2:
        return None
    body = head[1].strip().rstrip(";")
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    if not isinstance(parsed, list) or len(parsed) < 2:
        return None
    if _page_echo_matches(parsed[0], page) is False:
        logger.warning(
            "腾讯逐笔请求第 %s 页、响应回显第 %s 页，按回显的那一页照常解析", page, parsed[0]
        )
    items = str(parsed[1] or "")
    if not items:
        return []
    records: List[Dict[str, Any]] = []
    dropped = 0
    unreadable = 0
    for chunk in items.split("|"):
        fields = chunk.split("/")
        if len(fields) != 7:
            dropped += 1
            continue
        if _parsed_number(fields[2]) is None:
            # 七个字段都在、价那一格根本不是数：这不是一条读数。原先只按字段数判结构，
            # 一整页这种行会以「条数 = 整页条数、价全空」的样子交出去，摘要再把它读成
            # 「今日有 N 笔成交」。价是数但非有限（``1e999``）不算这一类：那是值坏了。
            unreadable += 1
            continue
        records.append(
            {
                "seq": fields[0],
                "time": fields[1],
                "price": _number(fields[2]),
                "volume": _number(fields[4]),
                "amount": _number(fields[5]),
                "side": fields[6],
            }
        )
    if (dropped or unreadable) and not records:
        return None
    if dropped:
        logger.warning(
            "腾讯逐笔第 %s 页有 %d 条记录字段数不是 7，按残行跳过，保留 %d 条", page, dropped, len(records)
        )
    if unreadable:
        logger.warning(
            "腾讯逐笔第 %s 页有 %d 条记录的价不是数，按无效行跳过，保留 %d 条",
            page,
            unreadable,
            len(records),
        )
    return records


class MonitorTencentAdapter(FusionAdapter):
    """腾讯分钟线 + 当日逐笔（主源）。"""

    name = NAME
    module = "monitor"

    def __init__(
        self,
        *args: Any,
        http: Any = None,
        with_ticks: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._http = http
        self.with_ticks = bool(with_ticks)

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
                "source": "tencent_minute_tick",
                "endpoints": ["web.ifzq.gtimg.cn/appstock/app/minute/query", "stock.gtimg.cn/data/index.php"],
                "with_ticks": self.with_ticks,
            }
        )
        return payload

    def _get(self, url: str, params: Mapping[str, Any]) -> Any:
        """一次 HTTP 取数：先过令牌桶，再发请求。

        基类是在 ``fetch`` 入口取一次令牌，一次轮询里逐标的（开了逐笔再加一次）
        并发出去的请求一个都没被限速：``rate_limit_per_sec`` 写着 2，实际一轮能突发
        十几条。限速落在每次请求上才是它写下的那个意思。
        """
        self.limiter.acquire()
        return fusion_http.request(
            self.http,
            url,
            params,
            headers={"User-Agent": USER_AGENT, "Referer": QUOTE_REFERER},
            timeout=REQUEST_TIMEOUT_SEC,
            provider=self.name,
        )

    def _fetch(self, symbols: Sequence[Any], **_kwargs: Any) -> Dict[str, Dict[str, Any]]:
        # 归一不出交易所前缀的标的（7 开头的申购配号、14/17/19、201/21x 一类段外代码）
        # 不发给腾讯，但也**不许就这样消失**：既没进请求、又不在缺值清单里，
        # 调用方看到的只是「少了几只」，与「这几只没点名」长得一样。
        #
        # 两类入参分开记：六位本体的段外代码进缺值清单（与行情键同口径），
        # 连六位本体都没有的入参不是「这一只没读数」而是配错了，只留日志与异常明细。
        codes: List[str] = []
        unreadable: List[str] = []
        not_a_code: List[str] = []
        for item in symbols or ():
            code = tencent_code(item)
            if code:
                codes.append(code)
                continue
            text = str(item or "").strip()
            if not text:
                continue
            from fusion.picker.sources import normalize_code

            body = normalize_code(text)
            if body:
                unreadable.append(body)
            else:
                not_a_code.append(text)
        if not_a_code:
            logger.warning(
                "腾讯分钟线跳过 %d 个不是六位代码的入参：%s", len(not_a_code), ",".join(not_a_code)
            )
        if not codes:
            raise FusionError(
                FusionErrorCode.INVALID_PARAM,
                "没有可取的标的",
                provider=self.name,
                details={"missing": [], "unreadable": unreadable, "not_a_code": not_a_code},
            )
        quotes: Dict[str, Dict[str, Any]] = {}
        failures: List[str] = []
        for code, quote in zip(codes, self._fetch_each(codes)):
            if quote is None:
                failures.append(code)
                continue
            quotes[code[2:]] = quote
        if not quotes:
            raise FusionError(
                FusionErrorCode.UPSTREAM_ERROR,
                f"腾讯分钟线一只都没取到（{len(failures)} 只失败）",
                provider=self.name,
                # 「一只都没取到」是**确定结果**：逐只失败已经在 _quote_one 里吞进 failures，
                # 这里再整批重跑一遍重复的只是同一份已知结果，代价是 N 只标的 × 8 秒超时，
                # 把盯盘轮询拖长到赶不上下一轮。所以整批不重试，交给链上的降级段兜。
                # 单次请求**没有**重试：``_quote_one`` 直接调 fusion_http.request（一次 GET，
                # 见 fusion/adapters/http.py 的 request），基类 ``fetch`` 的退避循环在这一支
                # 不参与——逐只请求不是经 ``fetch`` 发出去的。所以「整批不重试」的意思就是
                # 这一轮的瞬时抖动不会在这里重来一遍，缺口与原因照实写进 details 与日志。
                retryable=False,
                # ``missing`` 的元素是带交易所前缀的请求代码，这个形状已被既有断言钉住；
                # 段外代码与不是代码的入参各归各的键，也不静默消失。
                details={
                    "missing": failures,
                    "unreadable": unreadable,
                    "not_a_code": not_a_code,
                },
            )
        payload: Dict[str, Any] = dict(quotes)
        missing = {code[2:] for code in failures} | set(unreadable)
        if missing:
            # 部分标的没取到也留痕：只写在「一只都没取到」的异常里，调用方就分不清
            # 「这只这次没数据」与「这只根本没点名」，也无法把缺的标的说给人听。
            # 段外代码与取数失败的标的写在同一张清单里：两者都是「这一只没读数」。
            payload[MISSING_KEY] = sorted(missing)
        return payload

    def _fetch_each(self, codes: Sequence[str]) -> List[Optional[Dict[str, Any]]]:
        """逐标的取数：结果与 ``codes`` 同序，一只失败只影响这一位。

        一轮的耗时原先按标的数线性叠加（每只一次分钟线请求，开了逐笔再各加一次），
        10 只标的碰上 8 秒超时就是 ~80 秒起步，已经越过默认 60 秒的轮询间隔：
        这一轮还没收尾，下一轮就该起了。并发在这里只放到有界的 :data:`FETCH_WORKERS`，
        不随标的数增长；单只标的并发上限也不受其它标的拖累。
        """
        if len(codes) <= 1 or FETCH_WORKERS <= 1:
            return [self._quote_one(code) for code in codes]
        with ThreadPoolExecutor(
            max_workers=min(FETCH_WORKERS, len(codes)), thread_name_prefix="monitor-quote"
        ) as pool:
            futures = [pool.submit(self._quote_one, code) for code in codes]
            return [future.result() for future in futures]

    def _quote_one(self, code: str) -> Optional[Dict[str, Any]]:
        """取一只标的的分钟线（要逐笔就一并取）；取不到返回 ``None``，原因留在日志里。"""
        try:
            payload = self._get(MINUTE_URL, {"code": code})
            # 与官方通道同一份解码：``response.text`` 对没带 charset 的响应按猜的编码解，
            # 中文简称会解成乱码再进快照。
            body = json.loads(fusion_http.response_text(payload) or "{}")
            quote, reason = parse_minute_detail(body, code)
        except FusionError as exc:
            # HTTP >= 400 与退避重试后仍失败的 FusionError 都只算「这一只失败」：
            # 抛出去会让一个坏代码（停牌、退市、被风控）作废整批标的，
            # 与本模块「部分标的取不到只进 missing、不影响整轮」的约定相反。
            logger.warning("腾讯分钟线 %s 取数失败：%s", code, exc.code)
            return None
        except Exception as exc:  # 单标的不拖垮整轮
            if isinstance(exc, UPSTREAM_EXCEPTIONS):
                logger.warning("腾讯分钟线 %s 取数失败：%s", code, type(exc).__name__)
            else:
                # 走到这里的是真正意外的异常（适配器自己写错的编程错误），不是「这只这次
                # 没数据」：混成一行 warning 就等于把真缺陷埋进正常降级里，永远看不见。
                # 响应形状与预期不符的几支不走这里，它们在下面按 ``SHAPE_REASONS`` 单独留痕。
                logger.exception(
                    "腾讯分钟线 %s 解析出编程错误（%s），按这一只失败处理，属适配器缺陷",
                    code,
                    type(exc).__name__,
                )
            return None
        if quote is None:
            if reason in SHAPE_REASONS:
                # 结构不符不是「这只今天没数据」：只把标的丢进失败清单，一次上游改版
                # 会被读成一堆停牌，日志里一个字都看不到。
                logger.warning(
                    "腾讯分钟线 %s 响应结构与预期不符（%s），按这一只失败处理", code, reason
                )
            return None
        quote["source"] = self.name
        quote["symbol"] = code[2:]
        if self.with_ticks and needs_ticks(code):
            quote["ticks"] = self._tick_summary(code)
        return quote

    def _tick_summary(self, code: str) -> Dict[str, Any]:
        """逐笔首页摘要：笔数与主动买卖额；取不到只影响这一块，不动行情快照。

        「取不到就记 0」这半句要配 ``missing`` 才成立：三个数值都记 0 之后，
        「今日一笔没成交」与「逐笔这次没取到」在快照里长得一模一样，任何按
        ``count`` / ``buy_amount`` 判异动的条件都会把缺数据读成「交易很清淡」。
        单笔成交额读不出来时同样记缺失：那是一份少算了一笔的聚合值，不是完整读数。
        """
        empty = {"count": 0, "buy_amount": 0.0, "sell_amount": 0.0, TICKS_MISSING_KEY: True}
        try:
            response = self._get(TICK_URL, {"appn": "detail", "action": "data", "c": code, "p": 0})
            records = parse_ticks(fusion_http.response_text(response), page=0)
        except FusionError as exc:
            logger.warning("腾讯逐笔 %s 取数失败：%s", code, exc.code)
            return dict(empty)
        except Exception as exc:
            if isinstance(exc, UPSTREAM_EXCEPTIONS):
                logger.warning("腾讯逐笔 %s 取数失败：%s", code, type(exc).__name__)
            else:
                logger.exception(
                    "腾讯逐笔 %s 解析出编程错误（%s），逐笔摘要按缺失处理，属适配器缺陷",
                    code,
                    type(exc).__name__,
                )
            return dict(empty)
        if records is None:
            # 字段数与预期不符：这是对方结构变了，不是「当日没有逐笔」，
            # 静默折成 0 会让结构性问题永远看不见。摘要值仍按缺失处理，只把事实写进日志。
            logger.warning("腾讯逐笔 %s 响应结构与预期不符（字段数），逐笔摘要按缺失处理", code)
            return dict(empty)
        rows = list(records)
        buy = 0.0
        sell = 0.0
        unreadable = 0
        for row in rows:
            amount = row.get("amount")
            price = row.get("price")
            if amount is None or price is None:
                # 额或价读不出来的一笔都是「这一笔少读了东西」：只认额的话，价全空的一页
                # 会带着一份「完整读数」的标记交出去。额能读的照实累加，标记仍按缺失算。
                unreadable += 1
            if amount is None:
                # 成交额读不出来的一笔不许按 0 加进去：那样「这一笔的额缺了」与「这一笔额真是 0」
                # 在摘要里同形，聚合值看上去还是一份完整读数。
                continue
            if row.get("side") == "B":
                buy += float(amount)
            elif row.get("side") == "S":
                sell += float(amount)
        if unreadable:
            # 计数口径是「额或价读不出来」：只写成交额，价坏掉的那一笔会被读成额坏掉，
            # 排障顺着成交额那一列去找，永远对不上。
            logger.warning(
                "腾讯逐笔 %s 有 %d 笔的价或成交额读不出来，逐笔摘要按缺失处理", code, unreadable
            )
        return {
            "count": len(rows),
            "buy_amount": round(buy, 2),
            "sell_amount": round(sell, 2),
            TICKS_MISSING_KEY: bool(unreadable),
        }


def build_registry(http: Any = None) -> "FusionAdapterRegistry":
    """主源注册表：只放腾讯一路，降级段仍走底座现有的 TDX / akshare 行情源。"""
    from fusion.adapters import FusionAdapterRegistry

    registry = FusionAdapterRegistry()
    registry.register(MonitorTencentAdapter(http=http))
    return registry


def build_adapter(**kwargs: Any) -> MonitorTencentAdapter:
    return MonitorTencentAdapter(**kwargs)


__all__ = [
    "MINUTE_URL",
    "MonitorTencentAdapter",
    "NAME",
    "NO_TICK_PREFIXES",
    "TICK_URL",
    "build_adapter",
    "build_registry",
    "needs_ticks",
    "parse_minute",
    "parse_ticks",
    "tencent_code",
]
