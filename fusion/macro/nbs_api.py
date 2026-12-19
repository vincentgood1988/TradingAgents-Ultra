"""国家统计局数据直连（M5 宏观数据直连）。

直连对象是统计局「国家数据」新版接口（2026 年站点改版后的唯一可用入口）：::

    POST https://data.stats.gov.cn/dg/website/publicrelease/web/external/stream/esData
    {"cid": "<分类 id>", "indicatorIds": ["<指标 id>"], "daCatalogId": "",
     "das": [{"text": "全国", "value": "000000000000"}], "showType": "1",
     "dts": ["202501MM-202610MM"], "rootId": "<月度 / 季度树根 id>"}

响应 ``data`` 是「一期一条」的列表，每条的 ``values`` 里带 ``value`` 与 ``_id``（指标 id）。
月度期间码带 ``MM`` 后缀、季度带 ``SS`` 后缀，本期未发布的月份 ``value`` 是空串。

旧接口 ``easyquery.htm`` 已被站点下线（现拉恒为 ``403 ... reason:UrlACL``，浏览器直开同样 403），
13 条序列因此长期全失败；本模块改为走上面这条接口，指标码换成「分类 id + 指标 id」。

三条硬约束（与改版前一致）：
1. **默认不发请求**：``FUSION_MACRO_LIVE`` 与模块开关同时为 true 才会真正联网；
   任一为 false 时 ``fetch_all`` 直接返回 ``live=false`` 的空结果，不碰网络。
2. **失败不伪造数字**：单条序列失败只记入 ``errors``，不中断整轮；
   整轮失败由调用方回落到上一快照（``stale=true``），绝不返回编造的读数。
3. **口径统一**：``index_minus_100`` 把「上年同月=100」一类指数换算成百分点（``value - 100``），
   其余口径原样保留，单位随序列一起返回。
"""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import requests

from fusion.adapters.errors import FusionError, FusionErrorCode
from fusion.config import get_config

from . import collect
from .collect import finite_number, period_label, period_order
from .indicators import default_values

#: 数据源名（落库 ``source`` 列与 ``attempts`` 里的 provider 同名）。
SOURCE = "nbs"

#: 统计局「国家数据」新版取数接口（旧 ``easyquery.htm`` 已下线，见模块文档）。
NBS_URL = "https://data.stats.gov.cn/dg/website/publicrelease/web/external/stream/esData"

#: 月度树根 id：``esData`` 的 ``rootId``，取错树取不到行。
ROOT_MONTH = "fc982599aa684be7969d7b90b1bd0e84"

#: 季度树根 id。
ROOT_QUARTER = "a94b8b7365a94874968cabbe392cf679"

#: 地区维度固定取全国：分省数据是另一棵树，混进来会把同一条序列写成 31 行。
AREA_ALL = {"text": "", "value": "000000000000"}

#: 单次请求超时与重试（``_safe_request`` 口径：3 次、每次间隔 2 秒）。
REQUEST_TIMEOUT_SEC = 30.0
MAX_RETRIES = 3
RETRY_DELAY_SEC = 2.0

#: 默认取数窗口（月数）：``periods`` 传 ``LAST<N>`` 时按 N 个月算。
DEFAULT_WINDOW = "LAST12"

#: 取数窗口 → 月数；认不出的写法按默认窗口算，不把整条序列丢成空表。
WINDOW_MONTHS: Dict[str, int] = {"LAST12": 12, "LAST24": 24, "LAST60": 60}

#: 业务时区：窗口的「本月」按北京时间算，与落库口径同源。
BUSINESS_TZ = ZoneInfo("Asia/Shanghai")

#: 数据集（页面上「统计局数据直连」表的五行，顺序固定）。
DATASETS: Tuple[Dict[str, str], ...] = (
    {"key": "pmi", "name": "PMI 月度", "path": "stats.gov.cn / 月度数据"},
    {"key": "cpi_ppi", "name": "CPI / PPI 月度", "path": "stats.gov.cn / 价格指数"},
    {"key": "social_financing_m2", "name": "社融与货币供应", "path": "stats.gov.cn / 金融数据"},
    {"key": "gdp", "name": "GDP 与产业增加值", "path": "stats.gov.cn / 国民经济"},
    {"key": "trade", "name": "进出口月度", "path": "stats.gov.cn / 对外贸易"},
)

DATASET_MAP: Dict[str, Dict[str, str]] = {item["key"]: item for item in DATASETS}

#: 13 条统计局序列（``key`` 是行里的 ``series_code``）。
#:
#: ``catalog_id`` 是分类 id（``esData`` 的 ``cid``）、``indicator_id`` 是指标 id；
#: ``root`` 选月度 / 季度那棵树。``indicator`` 指向九维指标键，空串只入 ``series``。
NBS_SERIES: Tuple[Dict[str, Any], ...] = (
    {
        "key": "gdp_yoy",
        "name": "GDP 当季同比",
        "dataset": "gdp",
        "root": ROOT_QUARTER,
        "catalog_id": "f9b694c9b79e4ce5958bc88c6410fa67",
        "indicator_id": "170e7f00f8c24ede863c0526b42ae81f",
        "unit": "%",
        "transform": "index_minus_100",
        "indicator": "",
    },
    {
        "key": "gdp_second_yoy",
        "name": "第二产业增加值同比",
        "dataset": "gdp",
        "root": ROOT_QUARTER,
        "catalog_id": "f9b694c9b79e4ce5958bc88c6410fa67",
        "indicator_id": "db8aa034185e4b09a345bf4bb36be0eb",
        "unit": "%",
        "transform": "index_minus_100",
        "indicator": "",
    },
    {
        "key": "gdp_third_yoy",
        "name": "第三产业增加值同比",
        "dataset": "gdp",
        "root": ROOT_QUARTER,
        "catalog_id": "f9b694c9b79e4ce5958bc88c6410fa67",
        "indicator_id": "bb45bc3960bd443caa67eb3b0118f123",
        "unit": "%",
        "transform": "index_minus_100",
        "indicator": "",
    },
    {
        "key": "cpi_yoy",
        "name": "CPI 当月同比",
        "dataset": "cpi_ppi",
        "root": ROOT_MONTH,
        "catalog_id": "5c7452825c7c4dcba391db5ca7f335c5",
        "indicator_id": "53180dfb9c14411ba4b762307c85920c",
        "unit": "%",
        "transform": "index_minus_100",
        "indicator": "cpi",
    },
    {
        "key": "cpi_mom",
        "name": "CPI 环比",
        "dataset": "cpi_ppi",
        "root": ROOT_MONTH,
        "catalog_id": "b4fad2cf9e0e4af7815b7e9e2e95c5c7",
        "indicator_id": "f3904a1f5a384d54a3944ec6e2df3d1c",
        "unit": "%",
        "transform": "index_minus_100",
        "indicator": "",
    },
    {
        "key": "ppi_yoy",
        "name": "PPI 当月同比",
        "dataset": "cpi_ppi",
        "root": ROOT_MONTH,
        "catalog_id": "60e8b361f11c4a878c652a6487a25561",
        "indicator_id": "150633e52b9a470a9a9fd1b296dd6c5b",
        "unit": "%",
        "transform": "index_minus_100",
        "indicator": "ppi",
    },
    {
        "key": "ppi_mom",
        "name": "PPI 环比",
        "dataset": "cpi_ppi",
        "root": ROOT_MONTH,
        "catalog_id": "677cfbb4f06941af8c1761c4804e58cf",
        "indicator_id": "e64079bae9064aebad1c4c5fe0c8a6ef",
        "unit": "%",
        "transform": "index_minus_100",
        "indicator": "",
    },
    {
        "key": "pmi",
        "name": "制造业 PMI",
        "dataset": "pmi",
        "root": ROOT_MONTH,
        "catalog_id": "93ffbb1aa85740d3aa2618371508b606",
        "indicator_id": "a09aa989bdcf4cffa2021795722eb916",
        "unit": "",
        "transform": "none",
        "indicator": "pmi",
    },
    {
        "key": "non_pmi",
        "name": "非制造业商务活动指数",
        "dataset": "pmi",
        "root": ROOT_MONTH,
        "catalog_id": "7a64a6e25aec4a8e9dde044ecd9e2cce",
        "indicator_id": "88a150208f6e4a1db8babe41ae700f66",
        "unit": "",
        "transform": "none",
        "indicator": "",
    },
    {
        "key": "m2_yoy",
        "name": "M2 余额同比",
        "dataset": "social_financing_m2",
        "root": ROOT_MONTH,
        "catalog_id": "82130c6621a745cda3d64b090e733383",
        "indicator_id": "e03f2232631f41cd9d754a7d7feb4a81",
        "unit": "%",
        "transform": "none",
        "indicator": "m2",
    },
    {
        "key": "social_financing",
        "name": "社会融资规模增量",
        "dataset": "social_financing_m2",
        "root": ROOT_MONTH,
        # 社融是人民银行的统计口径：统计局月度数据里没有这一条，只有货币供应量。
        # 空 ``catalog_id`` 表示「统计局没有这个口径」，按缺口登记（见 ``UNAVAILABLE``），
        # 由二级源（央行社融）承接，不拿别的指标顶替。
        "catalog_id": "",
        "indicator_id": "",
        "unit": "万亿",
        "transform": "none",
        "indicator": "social_financing",
    },
    {
        "key": "sales_area_yoy",
        "name": "商品房销售面积同比",
        "dataset": "social_financing_m2",
        "root": ROOT_MONTH,
        "catalog_id": "0ae633cdb85f4a8397650831b2b27e50",
        "indicator_id": "50a37fbef1d04be68f15d82b711783bf",
        "unit": "%",
        "transform": "none",
        "indicator": "sales_area",
    },
    {
        "key": "export_yoy",
        "name": "出口金额同比",
        "dataset": "trade",
        "root": ROOT_MONTH,
        "catalog_id": "7e11b47c828d4e4e925f1c5a98305558",
        "indicator_id": "788f44b0f310403fbd308b77d6f83890",
        "unit": "%",
        "transform": "none",
        "indicator": "",
    },
)

SERIES_MAP: Dict[str, Dict[str, Any]] = {item["key"]: item for item in NBS_SERIES}

#: 统计局**没有**的口径：登记成缺口而不是失败，交给降级源承接（与 akshare 同一个字段）。
UNAVAILABLE: Tuple[Dict[str, str], ...] = (
    {
        "series": "social_financing",
        "name": "社会融资规模增量",
        "reason": "统计局月度数据无社融口径（社融由人民银行发布），按缺口交给二级源",
    },
)

#: 数据集里没有九维读数覆盖时（如 GDP / 进出口）在演示模式下的「已入库条数」。
#: 数字取自 ``UI-prime/13-宏观周期.html`` 的直连清单（历史入库量，演示口径）。
DEMO_DATASET_COUNTS: Dict[str, int] = {
    "pmi": 118,
    "cpi_ppi": 96,
    "social_financing_m2": 72,
    "gdp": 0,
    "trade": 48,
}

#: 演示模式下的期间标签（与视觉稿「数据截止 2026-02」一致）。
DEMO_PERIOD = "2026-02"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
    " (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

#: 期间码后缀：月度 ``202610MM``、季度 ``202603SS``（第三个季度）。
PERIOD_PATTERN = re.compile(r"^(\d{4})(\d{2})(MM|SS)$")


# ---------------------------------------------------------------------------
# 开关
# ---------------------------------------------------------------------------

def live_enabled() -> bool:
    """实采开关：``FUSION_ENABLE_MACRO`` 与 ``FUSION_MACRO_LIVE`` 同时为 true 才联网。"""
    config = get_config()
    return config.enabled("macro") and config.get_bool("FUSION_MACRO_LIVE", False)


def _config_retries() -> int:
    return max(0, get_config().get_int("FUSION_MACRO_RETRIES", MAX_RETRIES))


def _config_delay() -> float:
    return max(0.0, get_config().get_float("FUSION_MACRO_RETRY_DELAY_SEC", RETRY_DELAY_SEC))


# ---------------------------------------------------------------------------
# 口径变换与解析
# ---------------------------------------------------------------------------

def transform_value(value: Optional[float], transform: str = "none") -> Optional[float]:
    """单位与口径变换：``index_minus_100`` 把指数换算成百分点。"""
    if value is None:
        return None
    number = float(value)
    if transform == "index_minus_100":
        return round(number - 100.0, 2)
    return number


def period_code_of(raw: str) -> str:
    """接口期间码 → 落库期间码：``202610MM`` → ``202610``、``202603SS`` → ``2026Q3``。

    季度的第二段是季度序号（1~4），不是月份：``202603SS`` 是 2026 年第三季度。
    """
    text = str(raw or "").strip()
    match = PERIOD_PATTERN.match(text)
    if not match:
        return ""
    year, second, suffix = match.group(1), int(match.group(2)), match.group(3)
    if suffix == "MM":
        return f"{year}{second:02d}" if 1 <= second <= 12 else ""
    return f"{year}Q{second}" if 1 <= second <= 4 else ""


def parse_payload(payload: Mapping[str, Any], spec: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """解析 ``data[]``：一期一条，取本条序列的指标值，按口径变换后转成行。"""
    data = payload.get("data") if isinstance(payload, Mapping) else None
    indicator_id = str(spec.get("indicator_id") or "")
    rows: List[Dict[str, Any]] = []
    for item in data or []:
        if not isinstance(item, Mapping):
            continue
        code = period_code_of(str(item.get("code") or ""))
        if not code:
            continue
        value = finite_number(_value_of(item.get("values"), indicator_id))
        if value is None:  # 未发布的期间接口给空串，直接丢
            continue
        rows.append(
            collect.make_row(
                spec,
                nbs_code=f"{spec.get('catalog_id') or ''}/{indicator_id}",
                period_code=code,
                value=transform_value(value, str(spec.get("transform") or "none")),
                transform=str(spec.get("transform") or "none"),
            )
        )
    rows.sort(key=lambda item: item["period_code"])
    return rows


def _value_of(values: Any, indicator_id: str) -> Any:
    """一期里的指标值：优先按指标 id 命中，只带一条时直接用那一条。"""
    items = [item for item in (values or []) if isinstance(item, Mapping)]
    for item in items:
        if indicator_id and str(item.get("_id") or "") == indicator_id:
            return item.get("value")
    return items[0].get("value") if len(items) == 1 else None


# ---------------------------------------------------------------------------
# 直连
# ---------------------------------------------------------------------------

def _today() -> datetime:
    return datetime.now(BUSINESS_TZ)


def _window_months(periods: str) -> int:
    text = str(periods or "").strip().upper()
    if text in WINDOW_MONTHS:
        return WINDOW_MONTHS[text]
    if text.startswith("LAST") and text[4:].isdigit():
        return max(1, int(text[4:]))
    return WINDOW_MONTHS[DEFAULT_WINDOW]


def _shift(end: int, back: int, size: int) -> int:
    """从「年 * size + 序号(0 起)」往回退 ``back`` 步，返回 ``年 * 100 + 序号(1 起)``。"""
    year, index = divmod(end - back, size)
    return year * 100 + index + 1


def build_window(spec: Mapping[str, Any], periods: str = DEFAULT_WINDOW, *, now: Any = None) -> List[str]:
    """取数窗口 ``["<起>MM-<止>MM"]``：按本条序列是月度还是季度决定后缀与步长。

    ``LAST12`` 对月度是 12 个月、对季度是 12 个月里的 4 个季度（窗口按月份折算），
    两条腿拿到的是同一段时间，比较时不会一边三年一边一年。
    """
    day = now or _today()
    quarter = str(spec.get("root") or "") == ROOT_QUARTER
    size, width = (4, 3) if quarter else (12, 1)
    index = (day.month - 1) // 3 + 1 if quarter else day.month
    end = day.year * size + index - 1
    back = max(0, _window_months(periods) // width - 1)
    suffix = "SS" if quarter else "MM"
    start = _shift(end, back, size)
    return [f"{start:06d}{suffix}-{day.year * 100 + index:06d}{suffix}"]


def build_request(spec: Mapping[str, Any], periods: str = DEFAULT_WINDOW, *, now: Any = None) -> Dict[str, Any]:
    """构造 ``esData`` 请求体：分类 id + 指标 id + 全国 + 期间窗口。"""
    return {
        "cid": str(spec.get("catalog_id") or ""),
        "indicatorIds": [str(spec.get("indicator_id") or "")],
        "daCatalogId": "",
        "das": [dict(AREA_ALL)],
        "showType": "1",
        "dts": build_window(spec, periods, now=now),
        "rootId": str(spec.get("root") or ROOT_MONTH),
    }


def fetch_series(
    spec: Mapping[str, Any],
    *,
    timeout: float = REQUEST_TIMEOUT_SEC,
    retries: Optional[int] = None,
    retry_delay: Optional[float] = None,
    session: Any = None,
    periods: str = DEFAULT_WINDOW,
) -> List[Dict[str, Any]]:
    """拉取单条序列；失败按 ``retries`` 重试，最终抛 ``FusionError`` 由调用方记账。"""
    if not str(spec.get("catalog_id") or ""):
        return []  # 统计局没有这个口径：不请求，交给调用方按缺口处理
    attempts = _config_retries() if retries is None else max(0, int(retries))
    delay = _config_delay() if retry_delay is None else max(0.0, float(retry_delay))
    client = session if session is not None else requests
    body = build_request(spec, periods)
    last_error: Optional[BaseException] = None
    for index in range(attempts + 1):
        try:
            response = client.post(
                NBS_URL,
                json=body,
                headers={
                    "User-Agent": USER_AGENT,
                    "Referer": "https://data.stats.gov.cn/dg/website/page.html",
                    "Content-Type": "application/json",
                },
                timeout=timeout,
            )
            response.raise_for_status()
            return parse_payload(response.json(), spec)
        except FusionError:
            raise
        except Exception as exc:  # 网络 / 解析异常统一按重试处理
            last_error = exc
            if index >= attempts:
                break
            if delay:
                time.sleep(delay)
    detail = type(last_error).__name__ if last_error else "unknown"
    raise FusionError(
        FusionErrorCode.PROVIDER_UNAVAILABLE,
        f"统计局序列 {spec.get('key')} 拉取失败：{detail}",
        provider="nbs",
        details={"series": spec.get("key"), "error": detail},
    )


def _make_fetch(*, periods: str = DEFAULT_WINDOW) -> Any:
    """这一级的取数口子：按 ``periods`` 窗口逐条打统计局。"""
    return lambda spec: fetch_series(spec, periods=periods)


def _unavailable_series(spec: Mapping[str, Any]) -> str:
    """这一条在统计局有没有口径：``catalog_id`` 为空即「没有」，返回缺口原因。"""
    if str(spec.get("catalog_id") or ""):
        return ""
    return _unavailable_reason(str(spec.get("key") or ""))


def _unavailable_reason(key: str) -> str:
    for item in UNAVAILABLE:
        if item.get("series") == key:
            return str(item.get("reason") or "")
    return "统计局无此口径"


fetch_all = collect.source_fetch_all(
    NBS_SERIES,
    source=SOURCE,
    enabled=live_enabled,
    skip_reason=_unavailable_series,
    make_fetch=_make_fetch,
    doc="拉取全部序列：逐条容错，失败只记 ``errors``，无口径的序列只记 ``missing``。",
)


# ---------------------------------------------------------------------------
# 演示数据与读数映射
# ---------------------------------------------------------------------------

def demo_series() -> List[Dict[str, Any]]:
    """演示用最新一期序列：九维里可直连的维度各一条（GDP 未同步，故不出现）。"""
    values = default_values()
    rows: List[Dict[str, Any]] = []
    for spec in NBS_SERIES:
        indicator = str(spec.get("indicator") or "")
        if not indicator or indicator not in values:
            continue
        rows.append(
            {
                "series_code": spec["key"],
                "nbs_code": f"{spec.get('catalog_id') or ''}/{spec.get('indicator_id') or ''}",
                "name": spec["name"],
                "dataset": spec["dataset"],
                "indicator": indicator,
                "period_code": "202602",
                "period": DEMO_PERIOD,
                "value": round(float(values[indicator]), 2),
                "unit": spec["unit"],
                "transform": spec["transform"],
            }
        )
    return rows


def dataset_counts(rows: Sequence[Mapping[str, Any]], demo: bool = False) -> List[Dict[str, Any]]:
    """按数据集统计已入库条数并给同步状态（演示模式取视觉稿口径）。"""
    counter: Dict[str, int] = {}
    for row in rows:
        key = str(row.get("dataset") or "")
        counter[key] = counter.get(key, 0) + 1
    result: List[Dict[str, Any]] = []
    for item in DATASETS:
        key = item["key"]
        count = DEMO_DATASET_COUNTS.get(key, 0) if demo else counter.get(key, 0)
        status, label, tone = _status(count)
        result.append(
            {
                "key": key,
                "name": item["name"],
                "path": item["path"],
                "status": status,
                "status_label": label,
                "tone": tone,
                "count": count,
            }
        )
    return result


def dataset_periods(rows: Sequence[Mapping[str, Any]], demo: bool = False) -> Dict[str, Optional[str]]:
    """按数据集各自算最新期：``{"pmi": "2026-10", ...}``，取不到的数据集置 ``None``。

    旧口径取全部序列 ``period_code`` 的最大值，社融一路的发布月（``202604``）会把四路
    真实所属期（``202508``）盖住；这里按数据集分开算，谁也不盖谁。
    """
    latest: Dict[str, str] = {}
    for row in rows:
        key = str(row.get("dataset") or "")
        if key not in DATASET_MAP:
            continue
        code = str(row.get("period_code") or "")
        if not code:
            continue
        # 比的是时点，不是字符串：同一个数据集里混着季度码与月码时（``gdp`` 就是），
        # ``'Q' > '0'`` 会把还没到的季度排到实际最新的月份之上。
        if key not in latest or period_order(code) > period_order(latest[key]):
            latest[key] = code
    return {
        item["key"]: (DEMO_PERIOD if demo else period_label(latest[item["key"]]))
        if (demo or item["key"] in latest)
        else None
        for item in DATASETS
    }


def _status(count: int) -> Tuple[str, str, str]:
    if count > 0:
        return "synced", "已同步", "emerald"
    return "pending", "待同步", "amber"


def indicator_overrides(rows: Sequence[Mapping[str, Any]]) -> Dict[str, float]:
    """序列 → 九维读数覆盖表；同一维度取期间最新的一条。"""
    latest: Dict[str, Tuple[str, float]] = {}
    for row in rows:
        key = str(row.get("indicator") or "")
        if not key:
            continue
        value = finite_number(row.get("value"))
        if value is None:
            continue
        period = str(row.get("period_code") or "")
        if key not in latest or period >= latest[key][0]:
            latest[key] = (period, value)
    return {key: value for key, (_, value) in latest.items()}
