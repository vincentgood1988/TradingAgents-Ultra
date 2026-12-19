"""23 平台热榜采集：串行限流、内容去重、落库。

采集是**串行**的：一次只抓一个平台，平台之间按最小间隔排队，单轮把当前启用的平台各跑一遍
（上限见 :func:`platform_cap`：取定义表条数与启用家数中更小的那个，配了
``MAX_PLATFORMS_PER_RUN`` 再按它收紧；被挡在门外的启用平台由 :func:`platform_unrun` 点名）。
这样既不触发平台风控，也不会在一次请求里拉满全网；限流节奏由
``FUSION_NEWS_INTERVAL_SEC`` 控制，令牌桶实现复用融合适配层。

三个默认关闭的开关共同决定是否真的发请求：
``FUSION_ENABLE_NEWSFLOW``（模块开关）、``FUSION_NEWS_LIVE``（真实抓取）、
``FUSION_NEWS_ITEMS_PER_PLATFORM``（每个平台取多少条）。任一不满足都只返回
``status=disabled``，不向外发任何网络请求。

入库前按内容摘要去重：同一标题同一链接只留首条，摘要列建唯一索引。
只有 ``enabled`` 为真且 ``channel=http``（有公开热榜接口）的平台会被抓取；
``enabled`` 为假的平台不参与取数、不发起任何请求，
``channel=browser`` 的平台没有公开接口，记为 ``no_endpoint`` 并跳过。
"""

from __future__ import annotations

import html
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import requests
from sqlalchemy import text

from fusion.adapters.base import FusionAdapter, RateLimiter
from fusion.adapters.errors import FusionError, FusionErrorCode
from fusion.adapters.http import response_text
from fusion.config import get_config
from fusion.config.values import positive_float

from fusion import db

from . import dedup, score
from . import platforms as platform_mod

logger = logging.getLogger(__name__)

TABLE = "fusion_news_raw"
DEFAULT_INTERVAL_SEC = 0.8
DEFAULT_ITEMS_PER_PLATFORM = 50
MAX_ITEMS_PER_PLATFORM = 100
REQUEST_TIMEOUT_SEC = 10.0
FETCH_TIMEOUT_KEY = "FUSION_FETCH_TIMEOUT_SEC"
#: 单轮最多抓取的平台数：``None`` 表示不额外收紧（上限就是启用家数），给数值即人工压上限。
#: 实际跑几家见 :func:`platform_cap`；被上限挡住的启用平台见 :func:`platform_unrun`。
MAX_PLATFORMS_PER_RUN: Optional[int] = None


def platform_ceiling() -> int:
    """硬顶 = 定义表当前条数，每次调用现算。

    在 import 期把条数存成常量，定义表里再长出一条时上限还是旧值：平台全开也跑不到，
    而且「上限 = 定义表全量」这句话从此不成立，读配置的人无从发现。
    """
    return len(platform_mod.PLATFORMS)


def platform_cap() -> int:
    """单轮上限 = ``min(硬顶, 当前启用家数)``；硬顶 = 定义表条数，配了常量就取更小的那个。

    两件事分开读：

    1. 启用集合本来就是定义表的子集，所以「定义表条数」这一项从来不额外收紧——它只保证
       上限不会比定义表还大。真正让上限小于「整表全量」的是两件事：新增平台默认关着，
       或者 :data:`MAX_PLATFORMS_PER_RUN` 显式压了一个更小的数。
    2. 被上限挡在门外的启用平台不是「没启用」，是「这一轮不跑」：这份名单由
       :func:`platform_unrun` 交给调用方留痕，不靠读配置的人自己比对两份集合。
    """
    ceiling = platform_ceiling()
    if MAX_PLATFORMS_PER_RUN is not None:
        ceiling = max(0, min(ceiling, int(MAX_PLATFORMS_PER_RUN)))
    return max(0, min(ceiling, len(platform_mod.enabled_keys())))


def plan_targets(keys: Optional[Sequence[str]] = None) -> Dict[str, List[str]]:
    """这一轮的安排：实跑、被上限挡住、调用方没点名，三份名单同出一处。

    「跑不到」有两种来源，成因不同、处置也不同：被单轮上限挡住的（配置收紧的结果），
    以及调用方只点名了一部分、剩下的启用平台没被安排的（调用方口径的结果）。合成一份
    名单时，「上限 10 家挡掉 16 家」与「只点名了 10 家」在日志里长得一模一样。
    """
    known = platform_mod.enabled_keys()
    named = [str(key) for key in keys] if keys else []
    picked = [key for key in dict.fromkeys(named) if key in known] if named else list(known)
    cap = platform_cap()
    return {
        "targets": picked[:cap],
        "capped": picked[cap:],
        "unnamed": [key for key in known if key not in picked],
    }


def planned_targets(keys: Optional[Sequence[str]] = None) -> Tuple[List[str], List[str]]:
    """这一轮真要跑的平台，与因此跑不到的启用平台：两处读同一份判定。

    跑不到的有两种来源，都要点名：被上限挡住的，以及调用方只点名了一部分、剩下的启用
    平台这一轮没被安排。「启用 26 家、上限 10 家」时多出来的 16 家既不在回执里、也不会
    在任何地方出现，一次误开的批量启用与「只配了 10 家」于是读起来一模一样。
    两种来源各自的家数与名单由 :func:`plan_targets` 分开给出。
    """
    plan = plan_targets(keys)
    return plan["targets"], [
        key for key in platform_mod.enabled_keys() if key not in plan["targets"]
    ]


def platform_unrun(keys: Optional[Sequence[str]] = None) -> List[str]:
    """这一轮跑不到的启用平台（被上限挡住的与点名之外的都算），顺序按启用表。"""
    return planned_targets(keys)[1]


STATUS_OK = "ok"
STATUS_PARTIAL = "partial"
STATUS_DISABLED = "disabled"
STATUS_DEMO = "demo"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
    " (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def _fetch_timeout(default: float) -> float:
    """统一取数超时：配置优先，读不到用调用点自己的兜底值。

    与现价表那条读路径共用同一份读取实现——同一个键在两条通道上就读不到两个不同的超时值。
    """
    return positive_float(FETCH_TIMEOUT_KEY, default)


_TAG_PATTERN = re.compile(r"<[^>]*>")
_WHITESPACE_PATTERN = re.compile(r"\s+")
#: 清洗后仍带这些符号的标题说明上游给的是结构体表示，不是可读标题。
_STRUCTURE_CHARS: Sequence[str] = ("{", "}", "<", ">")

#: 热榜条目里常见的标题键与热度键（按优先级取第一个非空）。
TITLE_KEYS: Sequence[str] = ("title", "name", "word", "query", "note", "content", "desc")
URL_KEYS: Sequence[str] = ("url", "link", "share_url", "mobile_url", "jump_url")
HOT_KEYS: Sequence[str] = ("hot", "hotValue", "heat", "num", "score", "hot_score", "view", "index")

#: 结构体下沉时继续下探的键：标题类优先，其次正文/简介类。
NESTED_TITLE_KEYS: Sequence[str] = (
    "title",
    "name",
    "word",
    "query",
    "note",
    "text",
    "content",
    "desc",
    "brief",
)
#: 标题的最短长度：空白、单字与纯标点不足以成为话题。
MIN_TITLE_LEN = 2

DDL: Sequence[str] = (
    """
    CREATE TABLE IF NOT EXISTS fusion_news_raw (
        id           INTEGER NOT NULL AUTO_INCREMENT,
        platform     VARCHAR(191) NOT NULL,
        category     TEXT,
        title        TEXT NOT NULL,
        url          TEXT,
        hot_value    REAL,
        weight       REAL,
        stance       REAL,
        content_hash VARCHAR(191) NOT NULL,
        fetched_at   VARCHAR(191),
        UNIQUE(content_hash),
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE INDEX idx_fusion_news_raw_platform ON fusion_news_raw(platform)
    """,
    """
    CREATE INDEX idx_fusion_news_raw_fetched ON fusion_news_raw(fetched_at)
    """,
)

RAW_COLUMNS: Sequence[str] = (
    "platform",
    "category",
    "title",
    "url",
    "hot_value",
    "weight",
    "stance",
    "content_hash",
    "fetched_at",
)

#: 样例主题词，覆盖四个类目的常见话题。
DEMO_SUBJECTS: Sequence[str] = (
    "白酒",
    "消费",
    "新能源",
    "半导体",
    "人工智能",
    "光伏",
    "医药",
    "券商",
    "房地产",
    "汽车",
    "银行",
    "有色金属",
    "军工",
    "煤炭",
)

#: 样例标题模板，正负表述各占一部分，用于情绪与告警链路自检。
DEMO_PATTERNS: Sequence[str] = (
    "{subject}板块早盘走强，主力资金净流入扩大",
    "{subject}产业链景气回升，龙头上调全年指引",
    "热议：{subject}回调之后估值性价比如何",
    "{subject}库存去化，价格企稳回升",
    "{subject}相关企业获机构增持，评级上调",
    "风险提示：{subject}竞争加剧，毛利率承压下滑",
)


def set_engine(engine: Any) -> None:
    db.set_engine(engine)


def get_engine() -> Any:
    return db.get_engine()


def ensure_schema(engine: Any = None) -> Any:
    return db.ensure_schema(DDL, engine)


def _pick(payload: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        value = payload.get(key)
        if value not in (None, ""):
            return value
    return None


def _clean_title(value: str) -> Optional[str]:
    """去标签、解实体、压空白；清洗后仍带结构符号则视为非法标题。"""
    cleaned = _TAG_PATTERN.sub(" ", str(value))
    cleaned = html.unescape(cleaned)
    cleaned = _WHITESPACE_PATTERN.sub(" ", _TAG_PATTERN.sub(" ", cleaned)).strip()
    if len(cleaned) < MIN_TITLE_LEN:
        return None
    if any(char in cleaned for char in _STRUCTURE_CHARS):
        return None
    return cleaned


def _title_of(node: Any, depth: int = 0) -> Optional[str]:
    """把任意节点收敛成一条标题：只认字符串叶子，结构体逐层下探。"""
    if depth > 4:
        return None
    if isinstance(node, str):
        return _clean_title(node)
    if isinstance(node, Mapping):
        for key in NESTED_TITLE_KEYS:
            if key in node:
                title = _title_of(node.get(key), depth + 1)
                if title:
                    return title
        return None
    if isinstance(node, (list, tuple)):
        for item in node:
            title = _title_of(item, depth + 1)
            if title:
                return title
    return None


def _entry_title(entry: Mapping[str, Any]) -> Optional[str]:
    """条目标题：按标题键逐个收敛，取不到返回 ``None`` 由调用方丢弃该条。"""
    for key in TITLE_KEYS:
        if key not in entry:
            continue
        title = _title_of(entry.get(key))
        if title:
            return title
    return None


def _entry_url(entry: Mapping[str, Any]) -> str:
    """条目链接：只接受字符串，结构体与空值一律记空串。"""
    value = _pick(entry, URL_KEYS)
    return value.strip() if isinstance(value, str) else ""


def _largest_list(node: Any, depth: int = 0) -> List[Mapping[str, Any]]:
    """在任意嵌套结构里找「最像热榜」的列表：元素是字典且能取出合法标题。"""
    if depth > 6:
        return []
    if isinstance(node, list):
        dicts = [item for item in node if isinstance(item, dict)]
        titled = [item for item in dicts if _entry_title(item)]
        if titled:
            return titled
        candidates = [_largest_list(item, depth + 1) for item in node]
    elif isinstance(node, dict):
        candidates = [_largest_list(value, depth + 1) for value in node.values()]
    else:
        return []
    best: List[Mapping[str, Any]] = []
    for candidate in candidates:
        if len(candidate) > len(best):
            best = candidate
    return best


def parse_hot_list(payload: Any, limit: int = DEFAULT_ITEMS_PER_PLATFORM) -> List[Dict[str, Any]]:
    """把平台响应解析成统一条目；取不出合法标题的条目直接丢弃。"""
    entries = _largest_list(payload)
    items: List[Dict[str, Any]] = []
    for entry in entries[: max(0, int(limit))]:
        title = _entry_title(entry)
        if not title:
            continue
        hot = _pick(entry, HOT_KEYS)
        try:
            hot_value = float(hot) if hot is not None else 0.0
        except (TypeError, ValueError):
            hot_value = 0.0
        items.append({"title": title, "url": _entry_url(entry), "hot_value": hot_value})
    return items


class HotListAdapter(FusionAdapter):
    """单个平台的热榜通道：公开接口直连，响应交给通用解析器归一。"""

    module = "newsflow"

    def __init__(
        self,
        spec: Mapping[str, Any],
        *,
        http: Any = None,
        interval_sec: float = DEFAULT_INTERVAL_SEC,
        config: Any = None,
        **kwargs: Any,
    ) -> None:
        rate = 1.0 / interval_sec if interval_sec > 0 else 1.0
        super().__init__(config, rate_limit_per_sec=rate, max_retries=1, **kwargs)
        self.spec = dict(spec)
        self.name = f"news_{self.spec.get('key', '')}"
        self._http = http

    @property
    def http(self) -> Any:
        return self._http if self._http is not None else requests

    def health(self) -> Dict[str, Any]:
        payload = super().health()
        payload["channel"] = self.spec.get("channel")
        payload["endpoint"] = bool(self.spec.get("endpoint"))
        return payload

    def _fetch(self, limit: int = DEFAULT_ITEMS_PER_PLATFORM) -> List[Dict[str, Any]]:
        endpoint = str(self.spec.get("endpoint") or "")
        if self.spec.get("channel") != "http" or not endpoint:
            raise FusionError(
                FusionErrorCode.NOT_CONFIGURED,
                f"{self.spec.get('name', self.name)} 无公开热榜接口",
                provider=self.name,
            )
        response = self.http.get(
            endpoint,
            timeout=_fetch_timeout(REQUEST_TIMEOUT_SEC),
            headers={"User-Agent": USER_AGENT, "Referer": endpoint},
        )
        if getattr(response, "status_code", 200) >= 400:
            raise FusionError(
                FusionErrorCode.UPSTREAM_ERROR,
                f"HTTP {getattr(response, 'status_code', 0)}",
                provider=self.name,
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise FusionError(FusionErrorCode.UPSTREAM_ERROR, "响应不是 JSON", provider=self.name) from exc
        return parse_hot_list(payload, limit)


def _status_code(value: Any) -> Tuple[int, bool]:
    """状态码读成整数：返回 ``(状态码, 是否转换成功)``，读不成数按「没有状态码」给 ``(0, False)``。

    调用点按 ``<= 0`` 走「作废这一天、赴更早一天」那一支：状态码的形状变化只该影响
    那一天，不该用 ``ValueError`` / ``TypeError`` 把整条通道的三天回退一起打断。
    第二个返回值让回执分得清「压根没有状态码 / 对方给的就是 0」与「给了个转换不了的形状」。
    """
    if value is None:
        # 「响应没有状态码」是正常取值，不是转换失败：单独一支写出来，别让它落到异常里。
        return 0, True
    try:
        return int(value), True
    except (TypeError, ValueError):
        return 0, False


def _response_text(response: Any) -> str:
    """响应正文：央视页不带 charset，解码口径与宏观四条官方通道共用同一份实现。"""
    return response_text(response)


class CctvAdapter(HotListAdapter):
    """《新闻联播》通道：央视网每日条目页是 HTML，不是 JSON 热榜。

    只取标题与链接：逐条打开详情页取正文要再发约 15 次请求，新闻流只要标题加权，
    不为正文付出这些请求量（正文口径见完成清单）。
    """

    def _page_url(self, endpoint: str, day: str) -> str:
        """日期页地址；端点模板缺占位符或用错占位符是配置问题，当场报，不拿三天去试。"""
        try:
            return endpoint.format(ymd=day)
        except (KeyError, IndexError, ValueError) as exc:
            raise FusionError(
                FusionErrorCode.NOT_CONFIGURED,
                f"{self.spec.get('name', self.name)} 端点模板不合法（{type(exc).__name__}）",
                provider=self.name,
            ) from exc

    def _fetch(self, limit: int = DEFAULT_ITEMS_PER_PLATFORM) -> List[Dict[str, Any]]:
        endpoint = str(self.spec.get("endpoint") or "")
        if not endpoint:
            raise FusionError(
                FusionErrorCode.NOT_CONFIGURED,
                f"{self.spec.get('name', self.name)} 缺少端点",
                provider=self.name,
            )
        last_status = 0
        last_reason = ""
        for index, day in enumerate(cctv_candidates()):
            if index:
                # 基类只在进入 _fetch 之前取一个令牌，这条通道一天最多退三次：
                # 后两次自己排队，否则三个请求挤在同一个令牌窗口里连发出去。
                self.limiter.acquire()
            url = self._page_url(endpoint, day)
            try:
                response = self.http.get(
                    url,
                    timeout=_fetch_timeout(REQUEST_TIMEOUT_SEC),
                    headers={"User-Agent": USER_AGENT, "Referer": "https://tv.cctv.com/lm/xwlb/"},
                )
            except FusionError:
                raise
            except Exception as exc:
                # 超时 / 断连只作废这一天：一次网络抖动不该让整条通道放弃更早的日期页。
                last_status = 0
                last_reason = f"{type(exc).__name__}"
                logger.warning(
                    "新闻联播 %s 页面请求失败（%s），回退到更早一天", day, type(exc).__name__
                )
                continue
            # 状态码要么是对方真给的值，要么没有：``None`` / ``0`` 不是 200。
            # 把它们改写成 200 之后，一次传输失败会落进「页面解析不出条目」那一支，
            # 真正的原因只剩一条 warning，回执里看不出这一天是没连上还是没发布。
            status = getattr(response, "status_code", None)
            last_status, converted = _status_code(status)
            if last_status <= 0:
                # 读不成整数（字符串 / 替身对象）与「压根没有状态码」同一种处置：只作废这一天。
                # 让 ``int()`` 的异常冲出循环，一次状态码形状变化就会顶替掉「回退三天」的设计，
                # 报出来的还是 Python 异常类型，看不出是哪一天、哪一条通道。
                if converted:
                    last_reason = "无状态码"
                else:
                    last_reason = f"无状态码（{type(status).__name__} 不能转成整数）"
                # 日志带上原始状态码：`"not-a-number"` 与「响应没有这个属性」在
                # 只看响应类名时长得一样，而排障要的正是「对方到底给了个什么」。
                logger.warning(
                    "新闻联播 %s 页面没有可用状态码（status_code=%r，%s），回退到更早一天",
                    day,
                    status,
                    type(response).__name__,
                )
                continue
            if last_status >= 400:
                # 当日页约 20:00 才生成：凌晨取当天必然是 404，回退一天再试。
                last_reason = f"HTTP {last_status}"
                continue
            try:
                return parse_cctv_list(_response_text(response), limit, provider=self.name)
            except FusionError as exc:
                # HTTP 200 但正文没条目（被挡页 / 空壳页 / 版式改了）与「还没发布」是同一种处置：
                # 这一天取不到就退到更早一天。原样往外抛会让三天里的第一天一次失败就作废整条通道，
                # 而 200 空正文恰恰是最该继续回退的那一种。
                last_reason = exc.message
                logger.warning("新闻联播 %s 页面解析不出条目（%s），回退到更早一天", day, exc.message)
                continue
        raise FusionError(
            FusionErrorCode.UPSTREAM_ERROR,
            f"新闻联播近三天页面都取不到（最后一次 {last_reason or f'HTTP {last_status}'}）",
            provider=self.name,
            # 三天回退已经把这条通道这次取数的请求量用完。基类把 UPSTREAM_ERROR 当可重试，
            # 整轮重试会让三天的页面再发一遍（6 次而不是 3 次），与上面「一天最多退三次」
            # 的节奏声明相反；对端没发布或整片页面取不到，重打一遍也还是同一份结果。
            # 所以这一级只在本轮报一次，下一次轮询再试。
            retryable=False,
        )


#: 《新闻联播》的平台标识：端点按日期拼装，通道类与解析错误归属都用它做默认值。
CCTV_PLATFORM_KEY = "cctv"

#: 平台标识 → 专用通道：端点需要按日期等参数拼装、或响应不是 JSON 的平台。
ADAPTER_CLASSES: Dict[str, Any] = {CCTV_PLATFORM_KEY: CctvAdapter}


def cctv_day(now: Any = None, back_days: int = 0) -> str:
    """《新闻联播》日期页按北京时间算：``back_days`` 往前推几天。"""
    moment = now or datetime.now(timezone.utc)
    if getattr(moment, "tzinfo", None) is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(CCTV_TZ) - timedelta(days=max(0, int(back_days)))
    return local.strftime("%Y%m%d")


def cctv_candidates(now: Any = None) -> List[str]:
    """当日页约 20:00 才生成：从今天往前最多试三天，取到哪天的就算哪天。"""
    return [cctv_day(now, back) for back in range(0, CCTV_LOOKBACK_DAYS)]


#: 央视网日期页按北京时间归档。
CCTV_TZ = timezone(timedelta(hours=8))

#: 当日页发布晚于凌晨：往前最多试三天。
CCTV_LOOKBACK_DAYS = 3

#: 整期节目视频不是一条新闻，解析时跳过。
#:
#: 两条式子的共同点是「整条标题就是它」：``《新闻联播》 20261106 19:00`` 与
#: ``新闻联播完整版 20261106``。所以整条例只从标题开头起算、后接空白或结束；
#: 不再用「这六个字有没有在某处出现过」判——``评论：新闻联播完整版上线十周年``
#: 这类真新闻标题会被一起丢掉，而丢掉的条目没有任何地方会再被看见。
CCTV_WHOLE_SHOW = re.compile(r"^(?:《新闻联播》\s*\d{8}|新闻联播完整版)(?=\s|$)")


def parse_cctv_list(
    html_text: str,
    limit: int = DEFAULT_ITEMS_PER_PLATFORM,
    *,
    provider: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """央视网条目页 → ``[{title, url, hot_value}]``；一条都解析不出时按上游异常报错。

    报错里的 ``provider`` 由调用方按自己的通道名传入（``CctvAdapter`` 传 ``self.name``）：
    平台键改了或被复用到这里时，失败归属仍然指向真正发请求的那条通道，不会写成别的源。
    """
    items: List[Dict[str, Any]] = []
    for chunk in str(html_text or "").split("<li")[1:]:
        link = re.search(r'href="([^"]*/VIDE[^"]+)"', chunk)
        if not link:
            continue
        href = link.group(1)
        title = (
            re.search(r'title="([^"]+)"', chunk)
            or re.search(r'class="title">(.*?)</div>', chunk, re.S)
            or re.search(r"<a[^>]*>(.*?)</a>", chunk, re.S)
        )
        if title is None:
            continue
        # 解实体交给 _clean_title 统一做一次：这里再解一遍会把 &amp;lt; 变成 "<"，
        # 随后被结构符号判据当成非法标题丢掉。
        text = _clean_title(_TAG_PATTERN.sub("", title.group(1)))
        if not text:
            continue
        # 先剥「[视频]」再判整期节目：整期那条常写成 ``[视频]《新闻联播》 20261106``，
        # 先判会把开头不再是「《新闻联播》」的整期漏过去。
        text = re.sub(r"^\[视频\]", "", text).strip()
        if not text or CCTV_WHOLE_SHOW.search(text):
            continue
        items.append(
            {
                "title": text,
                "url": ("https:" + href) if href.startswith("//") else href,
                "hot_value": 0.0,
            }
        )
        if len(items) >= max(0, int(limit)):
            break
    if not items:
        raise FusionError(
            FusionErrorCode.UPSTREAM_ERROR,
            "新闻联播页面没有解析出条目",
            provider=provider or f"news_{CCTV_PLATFORM_KEY}",
        )
    return items


def build_adapters(
    specs: Optional[Sequence[Mapping[str, Any]]] = None,
    http: Any = None,
    interval_sec: float = DEFAULT_INTERVAL_SEC,
    config: Any = None,
) -> List[HotListAdapter]:
    """为一组平台建通道；默认只建启用中的平台，通道共享同一份配置快照。"""
    items = list(specs) if specs is not None else platform_mod.enabled_platforms()
    adapters: List[HotListAdapter] = []
    for spec in items:
        factory = ADAPTER_CLASSES.get(str(spec.get("key") or ""), HotListAdapter)
        adapters.append(factory(spec, http=http, interval_sec=interval_sec, config=config))
    return adapters


#: 样例数据里条数明显偏多的平台，用于演示「异常波动平台」与「流量高潮」两条判定。
DEMO_HEAVY_KEYS: Sequence[str] = ("jinritoutiao",)


def demo_rows(limit_per_platform: int = 10) -> List[Dict[str, Any]]:
    """内置样例数据：启用中的平台各取若干条，条数按平台分档，标题覆盖四类目话题。"""
    rows: List[Dict[str, Any]] = []
    fetched_at = "2026-01-01T00:00:00+00:00"
    for index, item in enumerate(platform_mod.enabled_platforms()):
        count = max(1, int(limit_per_platform))
        if item["key"] in DEMO_HEAVY_KEYS:
            count = max(count, count * 3 + 6)
        for offset in range(count):
            subject = DEMO_SUBJECTS[(index * 3 + offset) % len(DEMO_SUBJECTS)]
            pattern = DEMO_PATTERNS[offset % len(DEMO_PATTERNS)]
            rows.append(
                {
                    "platform": item["key"],
                    "category": item["category"],
                    "title": pattern.format(subject=subject),
                    "url": f"https://example.invalid/{item['key']}/{index}-{offset}",
                    "hot_value": float((count - offset) * 1000 + item["weight"]),
                    "weight": float(item["weight"]),
                    "fetched_at": fetched_at,
                }
            )
    return rows


def prepare_rows(rows: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """补齐内容摘要与立场分，并去掉批内重复行。"""
    enriched: List[Dict[str, Any]] = []
    for row in rows:
        item = dedup.with_hash(row)
        item["stance"] = score.classify_stance(item.get("title"))
        enriched.append(item)
    fresh, duplicates = dedup.split_new(enriched)
    for item in fresh:
        item["stance"] = score.classify_stance(item.get("title"))
    return {"rows": fresh, "duplicates": duplicates}


class NewsCollector:
    """串行限流采集器：抓取 → 去重 → 落库，返回逐平台结果。"""

    def __init__(
        self,
        config: Any = None,
        *,
        http: Any = None,
        interval_sec: Optional[float] = None,
        items_per_platform: Optional[int] = None,
        adapters: Optional[Sequence[HotListAdapter]] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._config = config
        raw_interval = interval_sec if interval_sec is not None else self.config.get_float(
            "FUSION_NEWS_INTERVAL_SEC", DEFAULT_INTERVAL_SEC
        )
        self.interval_sec = max(0.0, float(raw_interval))
        self.items_per_platform = self._limit_items(
            items_per_platform
            if items_per_platform is not None
            else self.config.get_int("FUSION_NEWS_ITEMS_PER_PLATFORM", DEFAULT_ITEMS_PER_PLATFORM)
        )
        self._adapters = list(adapters) if adapters is not None else None
        self._http = http
        self._clock = clock
        self._sleep = sleep
        # 节奏器只放一个令牌，保证「上一个请求返回后至少间隔 interval_sec 再发下一个」
        self._limiter: Optional[RateLimiter] = (
            RateLimiter(1.0 / self.interval_sec, burst=1) if self.interval_sec > 0 else None
        )

    @property
    def config(self) -> Any:
        if self._config is None:
            self._config = get_config()
        return self._config

    @property
    def adapters(self) -> List[HotListAdapter]:
        if self._adapters is None:
            self._adapters = build_adapters(
                http=self._http, interval_sec=self.interval_sec, config=self.config
            )
        return self._adapters

    @staticmethod
    def _limit_items(value: Any) -> int:
        try:
            count = int(value)
        except (TypeError, ValueError):
            count = DEFAULT_ITEMS_PER_PLATFORM
        return max(1, min(MAX_ITEMS_PER_PLATFORM, count))

    def enabled(self) -> bool:
        """真实抓取的两个开关：模块开关与实采开关。"""
        return bool(self.config.enabled("newsflow")) and self.config.get_bool("FUSION_NEWS_LIVE", False)

    def collect(self, demo: bool = False, keys: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """跑一轮采集；``demo`` 用样例数据走同一条去重与落库链路。"""
        targets = self._targets(keys)
        if demo:
            rows = [row for row in demo_rows() if row["platform"] in targets]
            return self._finish(rows, targets, status=STATUS_DEMO, requested=len(targets))
        if not self.enabled():
            return {
                "status": STATUS_DISABLED,
                "requested": len(targets),
                "fetched": 0,
                "stored": 0,
                "duplicates": 0,
                "platforms": [
                    {"key": key, "status": STATUS_DISABLED, "count": 0} for key in targets
                ],
                "message": "采集开关未开启，未发起任何请求",
            }
        rows: List[Dict[str, Any]] = []
        reports: List[Dict[str, Any]] = []
        for adapter in self.adapters:
            key = str(adapter.spec.get("key") or "")
            if key not in targets or not adapter.spec.get("enabled", True):
                continue
            report = self._collect_one(adapter)
            reports.append(report)
            rows.extend(report.pop("rows"))
        finished = self._finish(rows, targets, status=STATUS_OK, requested=len(targets))
        finished["platforms"] = reports
        failed = [item for item in reports if item["status"] not in ("ok", "no_endpoint")]
        if failed:
            finished["status"] = STATUS_PARTIAL
        self._log_round(targets, reports, keys=keys)
        return finished

    @staticmethod
    def _log_round(
        targets: Sequence[str],
        reports: Sequence[Mapping[str, Any]],
        keys: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """一轮采集结束后的固定留痕：实跑、跳过、成功、失败、本轮未点名五类家数。

        ``skipped`` 一律按**启用表**算（启用家数 − 实跑家数）：按定义表算时，没启用的
        平台也会被算进「跳过」，同一份日志在两种调用下不可比。调用方只点名了一部分时，
        没被点名的那几家另有一列，不让一个字段背两种含义。
        """
        plan = plan_targets(keys)
        enabled_total = len(platform_mod.enabled_keys())
        skipped = enabled_total - len(targets)
        succeeded = sum(1 for item in reports if item["status"] == "ok")
        counts = {
            "targets": len(targets),
            "skipped": skipped,
            "succeeded": succeeded,
            "failed": len(reports) - succeeded,
            "unnamed": len(plan["unnamed"]),
        }
        logger.info(
            "新闻采集：本轮实跑 %d 家 / 跳过 %d 家 / 成功 %d 家 / 失败 %d 家 / 本轮未点名 %d 家",
            counts["targets"],
            counts["skipped"],
            counts["succeeded"],
            counts["failed"],
            counts["unnamed"],
        )
        return counts

    def _targets(self, keys: Optional[Sequence[str]]) -> List[str]:
        plan = plan_targets(keys)
        targets, capped, unnamed = plan["targets"], plan["capped"], plan["unnamed"]
        if capped or unnamed:
            # 没被安排的启用平台必须点名：它们既不在这一轮的回执里，也不会出现在别处，
            # 与「本来就没启用」读起来一模一样。两种来源分开写：被上限挡住的是配置收紧的
            # 结果，没被点名的是调用方口径的结果，合成一个数时分不出该改哪一个。
            logger.warning(
                "新闻采集单轮上限 %d 家，本轮实跑 %d 家，本轮到不了 %d 家启用平台"
                "（被上限挡住 %d 家：%s；本轮未点名 %d 家：%s）",
                platform_cap(),
                len(targets),
                len(capped) + len(unnamed),
                len(capped),
                ",".join(capped) or "无",
                len(unnamed),
                ",".join(unnamed) or "无",
            )
        return targets

    def _collect_one(self, adapter: HotListAdapter) -> Dict[str, Any]:
        key = str(adapter.spec.get("key") or "")
        name = str(adapter.spec.get("name") or key)
        if adapter.spec.get("channel") != "http":
            return {"key": key, "name": name, "status": "no_endpoint", "count": 0, "rows": []}
        if self._limiter is not None:
            self._limiter.acquire()
        try:
            items = adapter.fetch(self.items_per_platform)
        except FusionError as exc:
            logger.warning("平台 %s 采集失败：%s", key, exc.code)
            return {"key": key, "name": name, "status": exc.code, "count": 0, "rows": []}
        fetched_at = db.now_iso()
        rows = [
            {
                "platform": key,
                "category": adapter.spec.get("category"),
                "title": item["title"],
                "url": item["url"],
                "hot_value": item["hot_value"],
                "weight": float(adapter.spec.get("weight") or 0),
                "fetched_at": fetched_at,
            }
            for item in items
        ]
        return {"key": key, "name": name, "status": "ok", "count": len(rows), "rows": rows}

    def _finish(
        self,
        rows: Iterable[Mapping[str, Any]],
        targets: Sequence[str],
        status: str,
        requested: int,
    ) -> Dict[str, Any]:
        prepared = prepare_rows(rows)
        stored, existing = self.store(prepared["rows"])
        counts: Dict[str, int] = {}
        for item in prepared["rows"]:
            counts[item["platform"]] = counts.get(item["platform"], 0) + 1
        reports = [
            {
                "key": key,
                "name": (platform_mod.platform(key) or {}).get("name", key),
                "status": "ok" if counts.get(key) else "empty",
                "count": counts.get(key, 0),
            }
            for key in targets
        ]
        return {
            "status": status,
            "requested": requested,
            "fetched": len(prepared["rows"]) + prepared["duplicates"],
            "stored": stored,
            "duplicates": prepared["duplicates"] + existing,
            "platforms": reports,
        }

    def store(self, rows: Iterable[Mapping[str, Any]]) -> tuple:
        """按内容摘要入库；已存在的行直接跳过。返回 (写入条数, 命中重复条数)。"""
        ensure_schema()
        items = list(rows)
        if not items:
            return (0, 0)
        target = get_engine()
        statement = db.insert_ignore_sql("fusion_news_raw", RAW_COLUMNS)
        inserted = 0
        with target.begin() as conn:
            for item in items:
                payload = {name: item.get(name) for name in RAW_COLUMNS}
                result = conn.execute(text(statement), payload)
                inserted += int(result.rowcount or 0)
        return (inserted, len(items) - inserted)

    def stats(self) -> Dict[str, Any]:
        """逐平台条数与最近采集时间，供页面页头徽章显示在线平台数。"""
        ensure_schema()
        statement = text(
            "SELECT platform, COUNT(*) AS total, MAX(fetched_at) AS latest"
            " FROM fusion_news_raw GROUP BY platform"
        )
        with get_engine().begin() as conn:
            rows = conn.execute(statement).fetchall()
        found = {str(row[0]): {"count": int(row[1]), "latest": row[2]} for row in rows}
        table = []
        for item in platform_mod.PLATFORMS:
            hit = found.get(item["key"], {})
            table.append(
                {
                    "key": item["key"],
                    "name": item["name"],
                    "count": int(hit.get("count") or 0),
                    "latest": hit.get("latest"),
                    "online": bool(hit.get("count")),
                    "enabled": bool(item.get("enabled")),
                }
            )
        online = {row["key"]: row["online"] for row in table}
        return {
            "platforms": table,
            "total": len(table),
            "online": sum(1 for value in online.values() if value),
            "items": sum(row["count"] for row in table),
        }


def stats() -> Dict[str, Any]:
    """逐平台条数与最近采集时间（模块级只读入口，供只读端点直接调用）。"""
    return NewsCollector().stats()


def load_rows(limit: int = 500, engine: Any = None) -> List[Dict[str, Any]]:
    """读最近的原文行；只查本地库，不发请求。"""
    ensure_schema(engine)
    statement = text(
        "SELECT platform, category, title, url, hot_value, weight, stance, fetched_at"
        " FROM fusion_news_raw ORDER BY fetched_at DESC, id DESC LIMIT :limit"
    )
    with (engine if engine is not None else get_engine()).begin() as conn:
        rows = conn.execute(statement, {"limit": int(limit)}).fetchall()
    return [
        {
            "platform": row[0],
            "category": row[1],
            "title": row[2],
            "url": row[3],
            "hot_value": row[4],
            "weight": row[5],
            "stance": row[6],
            "fetched_at": row[7],
        }
        for row in rows
    ]


def latest_fetched_at(engine: Any = None) -> Optional[str]:
    ensure_schema(engine)
    with (engine if engine is not None else get_engine()).begin() as conn:
        row = conn.execute(text("SELECT MAX(fetched_at) FROM fusion_news_raw")).fetchone()
    return str(row[0]) if row and row[0] else None


__all__ = [
    "ADAPTER_CLASSES",
    "CctvAdapter",
    "DEMO_HEAVY_KEYS",
    "DEMO_PATTERNS",
    "DEMO_SUBJECTS",
    "HotListAdapter",
    "MAX_ITEMS_PER_PLATFORM",
    "MAX_PLATFORMS_PER_RUN",
    "plan_targets",
    "planned_targets",
    "platform_cap",
    "platform_unrun",
    "platform_ceiling",
    "NewsCollector",
    "TABLE",
    "build_adapters",
    "cctv_day",
    "demo_rows",
    "ensure_schema",
    "latest_fetched_at",
    "load_rows",
    "parse_cctv_list",
    "parse_hot_list",
    "prepare_rows",
    "set_engine",
]
