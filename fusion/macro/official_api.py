"""宏观主源：人民银行 / 国家统计局 / 中债 / 申万官方口径。

与 :mod:`fusion.macro.akshare_api`（金十）和 :mod:`fusion.macro.nbs_api`（统计局直连）
产出**同一行格式**：``series_code / nbs_code / name / dataset / indicator /
period_code / period / value / unit / transform``。这样 ``snapshot.compose``、
``indicator_overrides``、``dataset_counts`` 一个字节都不用改。

四个官方口径的落地情况（口径差异见 ``docs/B8-a-stock-data接入-完成清单.md``）：

- **国家统计局**：``data.stats.gov.cn/easyquery.htm``。该端点已由 :mod:`nbs_api`
  唯一实现，主源**直接复用**它，不写第二份同端点代码。
- **人民银行**：社融增量统计表，索引页 → 年度页 → 专题页 → xls 附件（三级跳）。
  表内单位亿元，九维口径是万亿元，按 ``yi_to_wanyi`` 换算；未发布月份整行丢弃。
- **中债**：``yield.chinabond.com.cn`` 历史收益率表，取 10 年期国债收益率。
  九维里没有与它同口径的维度（``DR007`` 是回购利率，不是国债收益率），
  故只入序列、不覆盖任何指标读数。
- **申万**：行业分类归板块轮动（本期禁改），本模块不取申万数据，见 ``SW_SERIES``。
- **东财（仅限其独有数据）**：1 年期 LPR 在东财数据中心的报表 ``RPTA_WEB_RATE`` 里是结构化全历史，
  官方 LPR 页面没有可用接口。东财系接口共用一套风控面，一律走
  :mod:`fusion.adapters.eastmoney` 的串行限流通道，参数见该模块的实测读数。

三条约束与另两个通道一致：默认不发请求（``FUSION_ENABLE_MACRO`` + ``FUSION_MACRO_LIVE``）、
单条序列失败只进 ``errors``、取不到就留空而不是拿别的指标顶替。
"""

from __future__ import annotations

import inspect
import io
import logging
import re
from typing import Any, Dict, Iterable, List, Mapping, MutableMapping, Optional, Sequence, Tuple
from urllib.parse import urljoin

from fusion.adapters import FusionAdapter, FusionError, FusionErrorCode
from fusion.adapters.chain import UPSTREAM_EXCEPTIONS, defect_cause
from fusion.adapters.http import response_text
from fusion.config import get_config

from . import nbs_api

logger = logging.getLogger(__name__)

#: 数据源名（落库 ``source`` 列与前端标签共用）。
SOURCE = "macro_official"

#: 口径变换：与另两个通道同名同义。
TRANSFORM_NONE = "none"
TRANSFORM_INDEX_MINUS_100 = "index_minus_100"
TRANSFORM_YI_TO_WANYI = "yi_to_wanyi"

#: 官方来源标识。
PROVIDER_NBS = "nbs"
PROVIDER_PBC = "pbc"
PROVIDER_CHINABOND = "chinabond"
PROVIDER_EASTMONEY = "eastmoney"

#: 官方端点。
PBC_INDEX_URL = "https://www.pbc.gov.cn/diaochatongjisi/116219/116319/index.html"
CHINABOND_URL = "https://yield.chinabond.com.cn/cbweb-pbc-web/pbc/historyQuery"

#: 中债：国债曲线的 ``qxId``、表头列序与目标期限列。
CHINABOND_TREASURY = "hzsylqx"
CHINABOND_HEADER: Tuple[str, ...] = (
    "曲线名称", "日期", "3月", "6月", "1年", "3年", "5年", "7年", "10年", "30年",
)
CHINABOND_TENOR_10Y = 8

#: 收益率表里国债那一行的曲线名前缀：只有这一行是 10 年期国债读数，
#: 别的曲线同表出现时整行跳过，缺列也只看这一行。
CHINABOND_TREASURY_CURVE = "中债国债"

REQUEST_TIMEOUT_SEC = 30.0

#: 中债 10Y 收益率无参取数时的回溯天数：三年足够覆盖同比所需的历史，又不会拉成十年全表。
BOND_YIELD_HISTORY_DAYS = 365 * 3

#: 统计局腿的取数窗口：十二条官方序列里其余几条都是多年历史，这一腿原先吃
#: :func:`fusion.macro.nbs_api.fetch_series` 的默认 12 期，只有一年、跨年对比断在这里。
NBS_HISTORY_PERIODS = "LAST24"

#: 统计局上游不认宽窗口时的退路：仍是原先那 12 期，短一点好过整条序列丢掉。
NBS_FALLBACK_PERIODS = "LAST12"

#: 换窗口可能换出结果的那几类失败：上游错误与网络错误。适配器自己写错的编程错误不在内——
#: 同一份载荷换个窗口再跑一遍还是同一个错，重试只会把缺陷埋进一次「降级成功」里。
NBS_WINDOW_EXCEPTIONS: Tuple[type, ...] = (FusionError,) + UPSTREAM_EXCEPTIONS

#: 主源序列表：``source`` 决定用哪条官方通道取数。
OFFICIAL_SERIES: Tuple[Dict[str, Any], ...] = (
    {
        "key": "pmi",
        "name": "制造业 PMI",
        "dataset": "pmi",
        "unit": "",
        "transform": TRANSFORM_NONE,
        "indicator": "pmi",
        "source": PROVIDER_NBS,
        "nbs_key": "pmi",
    },
    {
        "key": "non_pmi",
        "name": "非制造业商务活动指数",
        "dataset": "pmi",
        "unit": "",
        "transform": TRANSFORM_NONE,
        "indicator": "",
        "source": PROVIDER_NBS,
        "nbs_key": "non_pmi",
    },
    {
        "key": "cpi_yoy",
        "name": "CPI 当月同比",
        "dataset": "cpi_ppi",
        "unit": "%",
        "transform": TRANSFORM_NONE,
        "indicator": "cpi",
        "source": PROVIDER_NBS,
        "nbs_key": "cpi_yoy",
    },
    {
        "key": "ppi_yoy",
        "name": "PPI 当月同比",
        "dataset": "cpi_ppi",
        "unit": "%",
        "transform": TRANSFORM_NONE,
        "indicator": "ppi",
        "source": PROVIDER_NBS,
        "nbs_key": "ppi_yoy",
    },
    {
        "key": "social_financing",
        "name": "社会融资规模增量",
        "dataset": "social_financing_m2",
        "unit": "万亿",
        "transform": TRANSFORM_YI_TO_WANYI,
        "indicator": "social_financing",
        "source": PROVIDER_PBC,
    },
    {
        "key": "lpr_1y",
        "name": "1 年期 LPR",
        "dataset": "",
        "unit": "%",
        "transform": TRANSFORM_NONE,
        "indicator": "",
        "source": PROVIDER_EASTMONEY,
    },
    {
        "key": "bond_yield_10y",
        "name": "10 年期国债收益率",
        "dataset": "",
        "unit": "%",
        "transform": TRANSFORM_NONE,
        "indicator": "",
        "source": PROVIDER_CHINABOND,
    },
)

#: 序列键 → 规格。
SERIES_MAP: Dict[str, Dict[str, Any]] = {item["key"]: item for item in OFFICIAL_SERIES}

#: 申万口径的处置：行业分类属板块轮动，本期禁改，故主源不取申万数据。
SW_SERIES: Tuple[Dict[str, str], ...] = (
    {
        "key": "sw_industry",
        "name": "申万行业分类",
        "reason": "行业变迁属板块轮动口径（fusion/sector/ 本期禁改），宏观九维里没有对应维度",
    },
)


def sw_gap_records() -> List[Dict[str, str]]:
    """申万那一条不进官方口径的序列，按「逐序列缺口记录」交回上层。

    元素形状与 ``akshare_api.fetch_all`` 的 ``missing`` 一致（``series`` / ``name`` /
    ``reason``）：同一个字段名下两种元素类型，读的人只能按来源分叉，漏掉一支就读出错。
    """
    return [
        {
            "series": str(item.get("key") or ""),
            "name": str(item.get("name") or ""),
            "reason": str(item.get("reason") or ""),
        }
        for item in SW_SERIES
    ]


#: 东财数据中心报表查询入口与 LPR 报表参数。
EASTMONEY_DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
EASTMONEY_LPR_REPORT = "RPTA_WEB_RATE"
EASTMONEY_LPR_PAGE_SIZE = 24

#: LPR 这条序列要覆盖的月数：另外三条官方序列都是多年度月度读数，这条不许只剩两年。
EASTMONEY_LPR_HISTORY_MONTHS = 120

#: 翻页上限：一页 :data:`EASTMONEY_LPR_PAGE_SIZE` 条，够十年月度读数还翻不完就停下并留痕。
EASTMONEY_LPR_MAX_PAGES = 6

#: 社融表的列序（人民银行 xlsx 第 9 行表头后的实际列）。
PBC_COLUMNS: Tuple[str, ...] = (
    "month",
    "afre_total",
    "rmb_loans",
    "fx_loans",
    "entrusted_loans",
    "trust_loans",
    "undiscounted_acceptance",
    "corporate_bonds",
    "government_bonds",
    "equity_financing",
    "abs_by_depository",
    "loans_written_off",
)

#: 社融表里「月份」表头单元格的位置标记。
PBC_MONTH_HEADER = "月份"

#: 月份列与金额列在 :data:`PBC_COLUMNS` 里的位置：取单元格按它算，不写字面下标。
PBC_MONTH_INDEX = PBC_COLUMNS.index("month")
PBC_AMOUNT_INDEX = PBC_COLUMNS.index("afre_total")

#: 金额列的表头词（「社会融资规模增量」）。表头里出现它时，它的列位必须与列序一致。
#:
#: 必须是完整的具体词：「社会融资规模」是「增量」「存量」两张表的共同前缀，拿它做锚词会
#: 命中分组表头里跨列合并的组标签，金额列被指到组标签那一列，随后 :data:`PBC_AMOUNT_INDEX`
#: 那道核对判「整表列位错位」，社融整条腿挂掉——这是假红，不是真错位。
PBC_AMOUNT_HEADER = "社会融资规模增量"

#: 表头最多几行：社融表是两行表头（「月份」一行 + 子列一行），再多就不当表头看了。
PBC_HEADER_ROWS = 3

#: 年页上的专题链接：href 与链接文字一起取，文字用来判「增量 / 存量」。
PBC_TOPIC_LINK = re.compile(r"""href=["']([^"']+)["'][^>]*>(.*?)</a>""", re.S | re.I)

#: 社融专题的锚词，与金额列同一个词（:data:`PBC_AMOUNT_HEADER`）：「社会融资规模」是
#: 「增量」「存量」两张表的共同前缀，只按前缀取会按页面顺序拿到存量表，口径与金额都不同。
PBC_TOPIC_ANCHOR = PBC_AMOUNT_HEADER

#: 早期年页把这条例写成不带「增量」的短名：一条带锚词的都没有时才认这种写法。
PBC_TOPIC_LEGACY_ANCHOR = "社会融资规模"

#: 存量表在链接文字里的标记：整条文字带它的一律不是社融增量专题。
PBC_TOPIC_STOCK_MARK = "存量"

#: 已发布报表的标题块：2026 起专题页把表名放在 ``div.titp20`` 里，链接文字只剩「xls」，
#: 「增量 / 存量」这两张表于是只能按所在区块的标题区分（两张表的附件文件名没有语义）。
TOPIC_TITLE_MARK = 'class="titp20"'

#: 增量表标题里的锚词：社融九维读数要的是增量，不是存量。
PBC_FLOW_MARK = "增量"

#: 附件标题归一后的长度上限：**先认判别词、再从判别词起截**，长度只用来收尾。
#: 盲截长前缀会把「增量 / 存量」推到窗口之外，两张表于是被一起筛掉。
ATTACHMENT_TITLE_LIMIT = 60

#: 两张表的判别词：谁先出现，这块标题就属于哪张表（同页两张表共用「社会融资规模」前缀，
#: 只能按「增量 / 存量」判）。
PBC_MARKS: Tuple[str, ...] = (PBC_FLOW_MARK, PBC_TOPIC_STOCK_MARK)

#: 索引页上的「XXXX年统计数据」链接。
STAT_YEAR_LINK = re.compile(r"""href=["']([^"']+)["'][^>]*>\s*(\d{4})年统计数据\s*</a>""")

#: 社融专题页的附件链接：href 与链接文字一起取，年份一般写在文字里。
TOPIC_ATTACHMENT = re.compile(r"""href=["']([^"']+\.xlsx?)["'][^>]*>(.*?)</a>""", re.S | re.I)

#: 自闭合 / 缺链接文字的附件链接：带文字的那种取不到时按 href 兜底，不因版式差异整腿失败。
TOPIC_ATTACHMENT_HREF = re.compile(r"""href=["']([^"']+\.xlsx?)["']""", re.I)

#: 专题页没挂出时往下找几个年度页：最新年页可能还没挂社融专题（年初那几周），
#: 但每多翻一页就是一次请求，因此封顶。
PBC_YEAR_PAGE_FALLBACKS = 3

#: 链接文字里的数据年份（"2026年社会融资规模增量统计表"），以及任意四位年。
ATTACHMENT_YEAR_TEXT = re.compile(r"((?:19|20)\d{2})\s*年")
ATTACHMENT_YEAR_ANY = re.compile(r"((?:19|20)\d{2})")


def live_enabled() -> bool:
    """实采开关：与统计局直连共用同一对开关，任一为 false 就不联网。"""
    config = get_config()
    return config.enabled("macro") and config.get_bool("FUSION_MACRO_LIVE", False)


# ---------------------------------------------------------------------------
# 口径变换与行构造
# ---------------------------------------------------------------------------

def transform_value(value: Optional[float], transform: str = TRANSFORM_NONE) -> Optional[float]:
    """口径变换：指数→百分点（``-100``），亿元→万亿元（``/10000``）。"""
    if value is None:
        return None
    number = float(value)
    if transform == TRANSFORM_INDEX_MINUS_100:
        return round(number - 100.0, 2)
    if transform == TRANSFORM_YI_TO_WANYI:
        return round(number / 10000.0, 4)
    return number


def _is_numeric_cell(raw: Any) -> bool:
    """这个单元格是不是**数值**而不是文本。

    pandas 读同一列可能给出 ``float`` / ``int`` / ``numpy.float32`` / ``Decimal``：
    只认 ``float`` 会让其余数值单元格走文本分支，尾零丢失的 ``2026.1`` 被读成 1 月。
    ``bool`` 与 ``str`` / ``bytes`` 不算数值（文本单月按字面读，不猜尾零）。
    """
    if isinstance(raw, (bool, str, bytes)):
        return False
    try:
        float(raw)
    except (TypeError, ValueError):
        return False
    return True


def period_code_of(raw: Any) -> str:
    """期间 → ``YYYYMM``；有无补零都认（``2026-9-9`` 与 ``2026-09-09`` 同码）。

    数值单元格里的 ``2026.10`` 会被 Excel 读成 ``2026.1``（1 月是 ``2026.01``，两位小数
    不会丢尾零），故单月数字只在「原始值就是数值」时按 10 月读——数值不限于 ``float``，
    整型列、``numpy`` 标量、``Decimal`` 都在内；文本里的单月没有这个转换，按字面读作 0X 月。
    """
    text = str(raw if raw is not None else "").strip()
    if not text:
        return ""
    groups = re.findall(r"\d+", text)
    if len(groups) >= 2:
        year, month = groups[0], groups[1]
        if len(year) != 4 or len(month) > 2:
            return ""
    elif len(groups) == 1 and len(groups[0]) >= 6:
        return groups[0][:6]
    else:
        return ""
    if len(month) == 1:
        month = month + "0" if _is_numeric_cell(raw) else "0" + month
    number = int(month)
    if not 1 <= number <= 12:
        return ""
    return f"{year}{number:02d}"


def period_label(code: str) -> str:
    """期间码 → ``2026-09``（与统计局直连同一种可读期间）。"""
    return nbs_api.period_label(code)


def _row(
    spec: Mapping[str, Any], code: str, value: Optional[float]
) -> Dict[str, Any]:
    transform = str(spec.get("transform") or TRANSFORM_NONE)
    return {
        "series_code": str(spec.get("key") or ""),
        "nbs_code": str(spec.get("nbs_key") or ""),
        "name": str(spec.get("name") or ""),
        "dataset": str(spec.get("dataset") or ""),
        "indicator": str(spec.get("indicator") or ""),
        "period_code": code,
        "period": period_label(code),
        "value": transform_value(value, transform),
        "unit": str(spec.get("unit") or ""),
        "transform": transform,
    }


# ---------------------------------------------------------------------------
# 人民银行：社融增量
# ---------------------------------------------------------------------------

def _text(response: Any) -> str:
    """响应正文：解码口径只有一份实现（:func:`fusion.adapters.http.response_text`）。"""
    return response_text(response)


def _absolute(base: str, href: str) -> str:
    """按 URL 规则拼绝对地址：``//host/x`` 是协议相对地址，字符串相加会拼成两个主机名。"""
    return urljoin(base, str(href or "").strip())


def stat_year_pages(index_html: str) -> List[Tuple[str, int]]:
    """索引页上的「XXXX年统计数据」链接 → ``[(href, 年份)]``（保持页面顺序）。"""
    return [
        (href, int(year))
        for href, year in STAT_YEAR_LINK.findall(str(index_html or ""))
    ]


def attachment_year(label: str, href: str) -> Optional[int]:
    """附件对应的数据年份：链接文字里的「YYYY年」优先，其次文件名，最后是文字里的四位年。

    链接文字由发布方手写，年份写在里面（"2026年社会融资规模增量统计表"）；文件名是
    ``P020260115xxxxxxxx.xlsx`` 一类，带的是发布日期。发布日与数据年份差不了年份时
    两者同值，差值只出现在年初补发上一年的表，故两种都认、但文字优先。
    """
    found = ATTACHMENT_YEAR_TEXT.search(str(label or ""))
    if found:
        return int(found.group(1))
    found = ATTACHMENT_YEAR_ANY.search(str(href or ""))
    if found:
        return int(found.group(1))
    found = ATTACHMENT_YEAR_ANY.search(str(label or ""))
    return int(found.group(1)) if found else None


def _attachment_titles(topic_html: str) -> Dict[str, str]:
    """附件地址 → 它所在区块的标题文字；没有区块标题时为空表（老版式照旧按年份挑）。

    2026 起专题页把「社会融资规模增量统计表 / 存量统计表」写成两个 ``div.titp20`` 标题，
    下面的附件链接文字统一是「xls」。不认标题就只能按页面顺序挑，而存量表排在增量表后面，
    取最后一份恰好取到存量——单位与口径都不是九维要的那一条。
    """
    text = str(topic_html or "")
    starts = [match.start() for match in re.finditer(re.escape(TOPIC_TITLE_MARK), text)]
    titles: Dict[str, str] = {}
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(text)
        block = text[start:end]
        title = _attachment_title(block)
        for href in TOPIC_ATTACHMENT_HREF.findall(block):
            titles.setdefault(href, title)
    return titles


def _attachment_title(block: str) -> str:
    """一个标题块 → 这张附件所属的表名：**先认判别词，再从判别词起截**。

    先把标签剥掉再认词：标题块开头常有 class 属性、空白、图标标签，按标签原样截会把
    它们算进长度里。「增量 / 存量」是这两张表唯一的判据，而标题前常挂着分类、发布机构、
    「（YYYY年）」这类长前缀——按固定长度盲截时判别词被推到窗口外，标题既不认增量也不认
    存量，同页的两张表就被一起筛掉（``_flow_attachments`` 只能按页面顺序挑，正好挑到存量）。

    一个判别词都没有的块按长度截断：那种块本来就按「认不出」处理，截多长都不改结论。
    """
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", block)).replace("\xa0", " ").strip()
    found = [position for position in (text.find(mark) for mark in PBC_MARKS) if position >= 0]
    if found:
        at = min(found)
        return text[at : at + ATTACHMENT_TITLE_LIMIT]
    return text[:ATTACHMENT_TITLE_LIMIT]


def pick_social_financing_attachment(topic_html: str, year: Optional[int] = None) -> str:
    """专题页 → 当年那份 xls/xlsx 附件地址。

    专题页会同时挂着当年表与历次修订表，页面顺序不保证新的在前：按年份挑最新的一份，
    不按页面顺序拿第一份。同年多份（正表与修订表）取页面靠后的一份。整页都读不出年份时
    仍然取第一份，但要把「无法确认是不是当年报表」写进日志——这一态不许静默。
    """
    text = str(topic_html or "")
    matches = TOPIC_ATTACHMENT.findall(text)
    if not matches:
        # 没有「文字 + </a>」的形态（自闭合标签一类）：只按 href 取，年份退回文件名，
        # 与旧实现找到的是同一批附件，不会因为版式差异把整条腿判成「没有附件」。
        matches = [(href, "") for href in TOPIC_ATTACHMENT_HREF.findall(text)]
        if matches:
            # 这一支的年份只能从文件名里的四位年读，而文件名带的是**发布日期**
            # （``P020260115xxxxxxxx.xlsx``）：年初补发上一年那份表时两者差一年。
            # 兜底照旧，但年份来源必须写进日志——与「整页读不出年份」那一支同一口径，
            # 否则「按发布日期挑表」这件事在读数里一个字都看不到。
            logger.warning(
                "社融专题页的附件只有地址、没有链接文字：%d 份附件的年份只能按文件名"
                "（发布日期）推断，年初补发上一年那份表时会与数据年份差一年",
                len(matches),
            )
    if not matches:
        raise ValueError("社融专题页没有 xls/xlsx 附件")
    matches = _flow_attachments(matches, _attachment_titles(text))
    scored = [
        (attachment_year(label, href), index, href)
        for index, (href, label) in enumerate(matches)
    ]
    known = [item for item in scored if item[0] is not None]
    if not known:
        logger.warning(
            "社融专题页的附件名与链接文字都没有年份，无法确认是否当年报表，取页面第一份（%s）",
            matches[0][0],
        )
        return matches[0][0]
    newest = max(item[0] for item in known)
    chosen = [item for item in known if item[0] == newest][-1]
    if year is not None and newest < int(year):
        logger.warning(
            "社融专题页没有 %s 年的报表，取最新的 %s 年那份（%s）", year, newest, chosen[2]
        )
    return chosen[2]


def _flow_attachments(
    matches: Sequence[Tuple[str, str]], titles: Dict[str, str]
) -> List[Tuple[str, str]]:
    """只留增量表的附件；老版式（没有区块标题）原样交回。

    认得出标题时按标题筛，认不出时一个字都不动——按标题筛是补充，不是替换。
    「认不出」有两种，两种都按「不动」处理：整页一个标题都没有（老版式），以及这一份
    附件自己不在任何标题块里（``titp20`` 区块之外的页级下载、标题块排在附件之后的表）。
    后者此前落成空串，既不算增量也不算存量，于是被「只留增量表」静默丢掉——那与本函数
    「认不出时一个字都不动」的承诺相反：没有标题只能说明「认不出」，说明不了「不是增量表」。
    """
    titled = {item[0]: titles.get(item[0], "") for item in matches}
    if not any(titled.values()):
        return list(matches)
    flow = {item[0] for item in matches if PBC_FLOW_MARK in titled[item[0]]}
    if flow:
        return [item for item in matches if item[0] in flow or not titled[item[0]]]
    without_stock = [
        item for item in matches if PBC_TOPIC_STOCK_MARK not in titled[item[0]]
    ]
    return without_stock or list(matches)


def _social_financing_topics(topic_html: str) -> List[str]:
    """年页上的社融专题链接（按页面顺序）：增量那张表优先，存量那张表不算专题。

    锚词与 :func:`pick_social_financing_attachment` 同一个：同一页上「社会融资规模存量」
    与增量的入口共用前缀，只按前缀匹配会按页面顺序挑到存量表。带锚词的一条都没有时
    仍认早期年页那种短名写法，但整条文字出现「存量」的一律排除。
    """
    anchored: List[str] = []
    legacy: List[str] = []
    for href, label in PBC_TOPIC_LINK.findall(str(topic_html or "")):
        text = re.sub(r"<[^>]*>", "", str(label or "")).replace("\xa0", " ").strip()
        if PBC_TOPIC_ANCHOR in text and PBC_TOPIC_STOCK_MARK not in text:
            anchored.append(href)
        elif PBC_TOPIC_LEGACY_ANCHOR in text and PBC_TOPIC_STOCK_MARK not in text:
            legacy.append(href)
    return anchored or legacy


def find_social_financing_xls(index_html: str, year_page: Any) -> Tuple[str, int]:
    """索引页 + 年度页 → ``(社融专题页地址, 命中的那一年的年页)``（最新年页优先）。

    ``year_page`` 是「取年度页」的可调用对象：索引页与年度页各一次请求，
    拆开注入便于单测只喂 HTML 字符串。

    最新年页上不一定有社融专题（年初那几周专题还没挂出，或者当年那张表本来就该从
    上一年的页里拿）：只在最新一页上找，一次读不到就把整条人民银行腿判失败。这里按
    年份降序往下找，找到就停，最多试 :data:`PBC_YEAR_PAGE_FALLBACKS` 页——每多翻一页
    就是一次请求，回退次数必须封顶。用的是哪一年的页要写进日志。

    年份与地址一起交出去：回退到更早一年的页时，专题页上挂的就是**那一年**的报表。
    只交地址、让调用方仍按最新年判「有没有当年报表」，每一次成功回退都会配一条假告警。
    """
    years = stat_year_pages(index_html)
    if not years:
        raise ValueError("人民银行索引页没有「XXXX年统计数据」链接")
    ordered = sorted(years, key=lambda item: int(item[1]), reverse=True)
    newest = int(ordered[0][1])
    tried: List[int] = []
    for href, year in ordered[:PBC_YEAR_PAGE_FALLBACKS]:
        tried.append(int(year))
        try:
            topic_html = year_page(href, int(year))
        except (FusionError,) + UPSTREAM_EXCEPTIONS as exc:
            # 这一年的年页这次没取到（断连 / 超时一类）：不影响往更早一年找。
            logger.warning(
                "人民银行 %s 年页取不到（%s），往更早一年找社融专题", year, type(exc).__name__
            )
            continue
        topics = _social_financing_topics(str(topic_html or ""))
        if topics:
            if int(year) != newest:
                # 走到这里说明更新的一年页上取不到专题，而这一页有：两件事分开写，
                # 「这一页有专题只是不是最新页」不许写成「这一年页没有专题」。
                logger.warning(
                    "人民银行 %s 年页有「社会融资规模」专题，但不是最新页（最新 %s）："
                    "最新页上取不到专题，这一轮改用 %s 年那一页",
                    year,
                    newest,
                    year,
                )
            return topics[-1], int(year)
        logger.warning("人民银行 %s 年页没有「社会融资规模」专题，往更早一年找", year)
    raise ValueError(
        f"人民银行最近 {len(tried)} 个年度页（{','.join(str(item) for item in tried)}）"
        "都没有「社会融资规模」专题"
    )


def _cell(row: Sequence[Any], index: int) -> Any:
    """按位取单元格：越界返回 ``None``，不拿相邻列顶替。"""
    return row[index] if 0 <= index < len(row) else None


def _amount_column_index(header: Sequence[Any]) -> Optional[int]:
    """表头行里 :data:`PBC_AMOUNT_HEADER` 这个词的列位；这一行没有它就返回 ``None``。

    ``None`` 是「这一行没这个词，金额列无从核对」，不是「金额列就是声明列序那一位」：
    两者混成一个返回值，表头里根本没有这个词时下面那道列位核对就成了永远不触发的死检查。

    整格等于锚词的优先：带着单位后缀的列名（「社会融资规模增量（亿元）」）按包含判，
    而分组标签那种只含前半个词的行不参与——锚词本身是完整具体词，前缀不再命中。
    """
    cells = [str(cell if cell is not None else "").replace("\xa0", "").strip() for cell in (header or ())]
    if PBC_AMOUNT_HEADER in cells:
        return cells.index(PBC_AMOUNT_HEADER)
    for index, cell in enumerate(cells):
        if PBC_AMOUNT_HEADER in cell:
            return index
    return None


#: 表头行的判据：除月份列外还带着中文标签的列名（「人民币贷款」「社会融资规模增量」）。
PBC_HEADER_LABEL = re.compile(r"[\u4e00-\u9fff]")


def _has_column_label(cells: Sequence[Any]) -> bool:
    """这一行除月份列外还有中文列名：它是表头的子列行，不是数据行。

    只看「月份列能不能解析成期间码」会把子列行当成数据：子列行的月份格可能写着
    「2026年8月」这类能被解析的文本，那一行于是被当成一条月份记录写进序列。
    """
    for index, cell in enumerate(cells or ()):
        if index == PBC_MONTH_INDEX:
            continue
        text = str(cell if cell is not None else "").strip()
        if text and PBC_HEADER_LABEL.search(text):
            return True
    return False


def _header_block(rows: Sequence[Sequence[Any]], start: int) -> List[List[Any]]:
    """从「月份」那一行起、到第一条数据行为止的连续表头行（含首行）。

    社融表有两行表头（月份一行、子列一行）：:data:`PBC_AMOUNT_HEADER` 这个词只看第一行时，
    它落在第二行就等于表头里查不到——金额列于是退回声明列序，整表错位也报不出来。

    这里的边界是**唯一一份**：数据行的起点由本函数的返回长度算出（见
    :func:`parse_social_financing`），两边各算一套时子列行会被当成数据。
    """
    block: List[List[Any]] = []
    for offset, row in enumerate(rows[start:]):
        cells = list(row or [])
        if offset >= PBC_HEADER_ROWS:
            break
        if offset and period_code_of(_cell(cells, PBC_MONTH_INDEX)) and not _has_column_label(cells):
            break
        block.append(cells)
    return block


def parse_social_financing(frame: Any) -> List[Dict[str, Any]]:
    """社融 xlsx → ``{YYYYMM: 亿元}`` 的月份序列（未发布月份整行丢弃）。

    列位一律按 :data:`PBC_COLUMNS` 取，不写死 ``row[1]``，并用表头两个锚点核对列位：
    「月份」单元格必须落在 ``PBC_MONTH_INDEX``，:data:`PBC_AMOUNT_HEADER` 表头词（有的话）必须落在
    ``PBC_AMOUNT_INDEX``；两者任一错位就整表报错。错位的表列数照样够、月份照样读得出，
    按位取值会把相邻列当成金额写进 ``social_financing``，且不留任何错误——这正是
    「宁可整表报错」要挡的那一类。
    """
    values: Dict[str, float] = {}
    rows = _frame_rows(frame)
    start = None
    month_column = PBC_MONTH_INDEX
    for index, row in enumerate(rows):
        cells = [str(cell).replace("\xa0", "").strip() for cell in (row or [])]
        if PBC_MONTH_HEADER not in cells:
            continue
        start = index
        month_column = cells.index(PBC_MONTH_HEADER)
        break
    if start is None:
        raise ValueError("社融表没有独立的「月份」表头单元格（2020 及更早版式不支持）")
    if month_column != PBC_MONTH_INDEX:
        raise ValueError(
            f"社融表「月份」列在第 {month_column + 1} 列，"
            f"与列序声明的第 {PBC_MONTH_INDEX + 1} 列不符：整表列位错位"
        )
    # 金额列按**整个表头块**核对，不只看「月份」那一行：两行表头时表头词常写在第二行，
    # 只看第一行等于「表头里没有这个词」→ 退回声明列序，错位就再也报不出来。
    amount_column: Optional[int] = None
    #: 表头块：数据起点也只认它的长度（见下面那个 for），不另算一套边界。
    header: List[List[Any]] = _header_block(rows, start)
    for line in header:
        found = _amount_column_index(line)
        if found is not None:
            amount_column = found
            break
    if amount_column is None:
        # 整个表头块都没有「社会融资规模」这个词（改版或纯数字表头）：金额列无从按表头
        # 核对，只能按声明列序取。这一态不许静默——「核对过、一致」与「没得核对」不同。
        logger.warning(
            "社融表头里没有「%s」这个词，金额列无法按表头核对，按声明列序取第 %d 列",
            PBC_AMOUNT_HEADER,
            PBC_AMOUNT_INDEX + 1,
        )
        amount_column = PBC_AMOUNT_INDEX
    elif amount_column != PBC_AMOUNT_INDEX:
        raise ValueError(
            f"社融表「{PBC_AMOUNT_HEADER}」列在第 {amount_column + 1} 列，"
            f"与列序声明的第 {PBC_AMOUNT_INDEX + 1} 列不符：整表列位错位"
        )
    # 数据从整个表头块之后开始：块内的每一行（含子列行）整行丢弃，不靠「月份解析不出来才跳过」。
    for row in rows[start + len(header) :]:
        if not row:
            continue
        code = period_code_of(_cell(row, PBC_MONTH_INDEX))
        if not code:
            continue
        if len(row) < len(PBC_COLUMNS):
            # 版式变了（多行表头被当成数据、列被截断）：宁可整表报错，也不把错位
            # 单元格当成金额写进序列。列多出来的（尾部空列）照旧接受。
            raise ValueError(f"社融表数据行列数不足：{len(row)} < {len(PBC_COLUMNS)}")
        amount = _finite(_cell(row, amount_column))
        if amount is None:  # 未发布月份是空单元格，必须整行丢掉
            continue
        values[code] = amount
    return [{"period_code": code, "value": values[code]} for code in sorted(values)]


def _finite(raw: Any) -> Optional[float]:
    """取有限数：空值 / 千分位 / NaN / inf 都不算数据。"""
    text = str(raw if raw is not None else "").replace(",", "").strip()
    if not text or text.lower() in ("nan", "none", "nat"):
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _frame_rows(frame: Any) -> List[List[Any]]:
    """把 DataFrame / 二维列表统一成行列表（测试里可以不装 pandas）。"""
    if frame is None:
        return []
    values = getattr(frame, "values", None)
    if values is not None:
        return [list(row) for row in values]
    return [list(row) for row in frame]


def fetch_pbc_social_financing(
    spec: Optional[Mapping[str, Any]] = None,
    *,
    http: Any = None,
    year_page: Any = None,
    reader: Any = None,
) -> List[Dict[str, Any]]:
    """人民银行官方社融：三次跳转拿到 xlsx，逐月转成 ``social_financing`` 行。

    ``spec`` 决定行上的口径字段（``name`` / ``dataset`` / ``unit`` / ``transform``）：
    谁调用谁决定——a-stock-data 那一级传自己的登记项，主源自己不传时用
    :data:`SERIES_MAP` 里那份。两边今天恰好一致，但适配层不许靠「恰好」：换个名字、
    换条 dataset 的适配项会静默拿到主源的口径，行与它登记的规格从此对不上。
    """
    import requests

    client = http or requests
    index_html = _text(client.get(PBC_INDEX_URL, timeout=REQUEST_TIMEOUT_SEC))

    def _year_page(href: str, year: int) -> str:
        return _text(client.get(_absolute("https://www.pbc.gov.cn", href), timeout=REQUEST_TIMEOUT_SEC))

    topic_href, target_year = find_social_financing_xls(index_html, year_page or _year_page)
    topic_html = _text(
        client.get(_absolute("https://www.pbc.gov.cn", topic_href), timeout=REQUEST_TIMEOUT_SEC)
    )
    attachment = pick_social_financing_attachment(topic_html, year=target_year)
    content = client.get(
        _absolute("https://www.pbc.gov.cn", attachment), timeout=REQUEST_TIMEOUT_SEC
    ).content
    frame = (reader or _read_excel)(content)
    row_spec = spec if spec is not None else SERIES_MAP["social_financing"]
    rows = [
        _row(row_spec, item["period_code"], item["value"])
        for item in parse_social_financing(frame)
    ]
    rows.sort(key=lambda item: item["period_code"])
    return rows


def _read_excel(content: Any) -> Any:
    import pandas as pd

    return pd.read_excel(io.BytesIO(content), header=None, sheet_name=0)


# ---------------------------------------------------------------------------
# 中债：10 年期国债收益率
# ---------------------------------------------------------------------------

def parse_yield_table(html: str) -> List[Dict[str, Any]]:
    """中债历史收益率表 → ``[{period_code, value}]``（只取 10 年期国债）。

    列数校验只对国债数据行 fail-closed：表里夹的页脚 / 汇总 / 排版行列数本来就可能与
    表头不同，一行这样的行作废整张表等于把整条收益率腿一起丢掉（跳过多少行要留日志）。
    国债行自己缺列仍然整表报错——按位取值会把相邻列当成 10 年期收益率。
    """
    text = re.sub(r"<!--.*?-->", "", str(html or ""), flags=re.S)
    tables = text.split("<table")
    if len(tables) < 3:
        raise ValueError("中债页面没有数据表")
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", tables[-1], re.S)
    cells = [
        [re.sub(r"<[^>]+>|\s+", "", cell) for cell in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]
        for row in rows
    ]
    if not cells or tuple(cells[0]) != CHINABOND_HEADER:
        raise ValueError("中债收益率表头改变，不能按原列序解析")
    latest: Dict[str, Tuple[str, float]] = {}
    skipped = 0
    treasury_rows = 0
    for record in cells[1:]:
        treasury = bool(record) and record[0].startswith(CHINABOND_TREASURY_CURVE)
        if treasury:
            treasury_rows += 1
            if len(record) != len(CHINABOND_HEADER):
                # 国债数据行缺列：按位取值会把相邻列当成 10 年期收益率，整表报错。
                raise ValueError(f"中债国债收益率行列数不对：{record}")
        elif len(record) != len(CHINABOND_HEADER):
            # 表里夹着页脚 / 汇总 / 排版用的 <tr>，列数与数据行不同是常态：
            # 一行这样的行作废整张表，等于把整条收益率腿一起丢掉。
            skipped += 1
            continue
        if not treasury:
            continue
        code = period_code_of(record[1])
        value = _finite(record[CHINABOND_TENOR_10Y])
        if not code or value is None:
            continue
        # 每月取该月最后一个有数据的交易日，与其它月度序列的口径一致。
        # 日期列不保证补零（``2026-9-9``），按字符串比会把 9 号判成晚于 10 号，故按数值比。
        if code not in latest or _day_key(record[1]) > _day_key(latest[code][0]):
            latest[code] = (record[1], value)
    if skipped:
        logger.warning("中债收益率表有 %d 行列数与表头不同，按非数据行跳过", skipped)
    if cells[1:] and not treasury_rows:
        # 表里有行、却没有一行是国债曲线：曲线名或列序变了。返回空表会让「这个窗口
        # 没数据」与「解析口径失效」同形，整条收益率腿静默消失。
        raise ValueError("中债收益率表没有一行国债数据，曲线名或列序已变")
    if treasury_rows and not latest:
        # 有国债行、却一条都没能落进 ``latest``（日期列解析不出日期，或 10 年期那一位
        # 读不出有限数）：这两种都是列位 / 格式变了，与「一行国债数据都没有」同一种处置。
        # ``treasury_rows`` 只数「这一行以国债曲线名开头」，数得到行不代表读得出数，
        # 只按它判就会放过整表都读不出数的情形——函数返回空表，上层按 ``empty_series``
        # 记成「这个窗口没数据」，口径失效被当成没有数据。
        raise ValueError(
            f"中债收益率表 {treasury_rows} 行国债数据全部读不出日期或 10 年期数值，日期列或 10Y 列已变"
        )
    return [
        {"period_code": code, "value": latest[code][1]} for code in sorted(latest)
    ]


def _day_key(value: Any) -> Tuple[int, int, int]:
    """日期文本 → 可比较的 ``(年, 月, 日)``；缺项补 0，认不出全 0。

    无分隔符的紧凑写法（``20260909`` / ``202609``）必须按位切开：整段当一个数字会读出
    「年 = 20260909」，同一个月里它比任何普通日期都大，「当月最后一个有数据的交易日」
    于是永远停在这条紧凑写法上，后来的 20 号读数进不了结果。``period_code_of`` 认
    紧凑写法（``20260909`` → ``202609``），两条路径对同一种写法必须给出同一个顺序。
    """
    groups = re.findall(r"\d+", str(value or ""))
    if len(groups) == 1 and len(groups[0]) >= 6:
        compact = groups[0]
        parts = [int(compact[:4]), int(compact[4:6])]
        if len(compact) >= 8:
            parts.append(int(compact[6:8]))
    else:
        parts = [int(item) for item in groups[:3]]
    return tuple((parts + [0, 0, 0])[:3]) if parts else (0, 0, 0)


def fetch_bond_yield(*, http: Any = None, start: str = "", end: str = "") -> List[Dict[str, Any]]:
    """中债 10 年期国债收益率：不给区间时取最近 ``BOND_YIELD_HISTORY_DAYS`` 天。

    窗口要覆盖整条月度序列：轮询每天打一次无参取数，窗口太短（原先是 90 天）会让这条
    序列永远只有三个点，与 PMI / CPI 这类长历史序列放在一起没法比。
    """
    import requests

    client = http or requests
    from datetime import date, timedelta

    last = end or date.today().isoformat()
    first = start or (date.today() - timedelta(days=BOND_YIELD_HISTORY_DAYS)).isoformat()
    response = client.get(
        CHINABOND_URL,
        params={"startDate": first, "endDate": last, "gjqx": 0, "qxId": CHINABOND_TREASURY, "locale": "cn_ZH"},
        timeout=REQUEST_TIMEOUT_SEC,
    )
    spec = SERIES_MAP["bond_yield_10y"]
    return [_row(spec, item["period_code"], item["value"]) for item in parse_yield_table(_text(response))]


# ---------------------------------------------------------------------------
# 东财：1 年期 LPR（该源独有数据，走串行限流通道）
# ---------------------------------------------------------------------------

def lpr_data_rows(payload: Any) -> Optional[List[Any]]:
    """报表载荷里的 ``data`` 行；不是列表（含 ``result`` 为 null）时返回 ``None``。

    取数入口与解析函数共用这一处读法：两处各写一遍同一个表达式时，翻页那边到底
    会不会吃到本函数的「没有 data 列表」异常就只能靠人肉对照两个表达式。
    """
    result = payload.get("result") if isinstance(payload, Mapping) else None
    rows = (result or {}).get("data") if isinstance(result, Mapping) else None
    return rows if isinstance(rows, list) else None


def lpr_month_values(payload: Any) -> Dict[str, float]:
    """一份载荷里每个月的最后一次报价：月份 → 值；空字段是旧基准利率行，跳过。

    逐页调用时不需要「有没有 data 列表」这层判断：行由调用方先取好再交给这里，
    翻页那边因此可以先按「没有下一页」收尾，而不是被解析函数的异常打断。
    """
    rows = lpr_data_rows(payload) or []
    latest: Dict[str, Tuple[str, float]] = {}
    for record in rows:
        if not isinstance(record, Mapping):
            continue
        day = str(record.get("TRADE_DATE") or "")[:10]
        code = period_code_of(day)
        value = _finite(record.get("LPR1Y"))
        if not code or value is None:
            continue
        # 该月最后一次报价：日期列不保证补零（``2026-9-9``），按字符串比会把 9 号判成晚于
        # 10 号、让更早那天的读数胜出。与中债收益率那条路径共用同一把数值尺子。
        if code not in latest or _day_key(day) > _day_key(latest[code][0]):
            latest[code] = (day, value)
    return {code: latest[code][1] for code in latest}


def parse_lpr(payload: Any) -> List[Dict[str, Any]]:
    """东财 LPR 报表 → ``[{period_code, value}]``；没有 data 列表按结构错误报出。"""
    if lpr_data_rows(payload) is None:
        raise ValueError("东财 LPR 报表没有 data 列表")
    values = lpr_month_values(payload)
    return [{"period_code": code, "value": values[code]} for code in sorted(values)]


def _lpr_page(client: Any, page: int) -> Any:
    """LPR 报表的某一页：按交易日倒序，一页 ``EASTMONEY_LPR_PAGE_SIZE`` 条。"""
    import json as _json

    response = client.get(
        EASTMONEY_DATACENTER_URL,
        params={
            "reportName": EASTMONEY_LPR_REPORT,
            "columns": "TRADE_DATE,LPR1Y,LPR5Y",
            "pageNumber": str(page),
            "pageSize": str(EASTMONEY_LPR_PAGE_SIZE),
            "sortColumns": "TRADE_DATE",
            "sortTypes": "-1",
            "source": "WEB",
            "client": "WEB",
        },
        timeout=REQUEST_TIMEOUT_SEC,
    )
    try:
        return _json.loads(_text(response))
    except ValueError as exc:
        raise ValueError("东财 LPR 报表不是 JSON") from exc


def fetch_lpr(*, channel: Any = None) -> List[Dict[str, Any]]:
    """1 年期 LPR：只从东财取，且必经串行限流通道。

    报表按月一条、按交易日倒序给，一页只有 ``EASTMONEY_LPR_PAGE_SIZE`` 条。只取第一页
    等于把这条序列截成两年：同比与趋势都读不出来，与另外三条多年度月度序列放在一起
    也没法比。这里按页翻到 ``EASTMONEY_LPR_HISTORY_MONTHS`` 个月为止，最后一页不满就停；
    翻到上限还没凑够时留一条 warning，序列被截断这件事不许无人知道。
    """
    from fusion.adapters.eastmoney import get_channel

    client = channel or get_channel()
    latest: Dict[str, float] = {}
    pages = 0
    for page in range(1, EASTMONEY_LPR_MAX_PAGES + 1):
        pages = page
        payload = _lpr_page(client, page)
        if isinstance(payload, Mapping) and payload.get("success") is False:
            raise ValueError(f"东财 LPR 报表返回失败：{payload.get('message')}")
        # 行在这一层先取好：翻过最后一页时东财给的是空 result，那是「没有下一页」，
        # 不是「版式坏了」——所以这里先判，再决定要不要往下解析。
        rows = lpr_data_rows(payload)
        if rows is None:
            if page == 1:
                raise ValueError("东财 LPR 报表没有 data 列表")
            break
        if not rows:
            if page == 1:
                # 首页一份报价都没有：这不是「翻到末页」，是这份报表这次是空的。
                # 折成「翻页正常结束」等于告诉上层「这条序列已经取全」，而它一条都没有：
                # 序列静默消失，取数回执里连原因都留不下。空页在第二页起才是末页信号。
                raise FusionError(
                    FusionErrorCode.UPSTREAM_ERROR,
                    "东财 LPR 报表首页没有任何报价，这一条序列本次没取到",
                    provider=PROVIDER_EASTMONEY,
                    details={"page": 1, "rows": 0},
                )
            break
        # 一页之内按月取最后一次报价；跨页重复的月份保留先读到的那条（页序是倒序）。
        for code, value in lpr_month_values(payload).items():
            latest.setdefault(code, value)
        if len(latest) >= EASTMONEY_LPR_HISTORY_MONTHS:
            break
        if len(rows) < EASTMONEY_LPR_PAGE_SIZE:
            break
    if not latest:
        # 页里有行却一行都读不出月度报价（日期或 LPR1Y 列变了）：同样不是「已经取全」，
        # 按这一条序列本次没取到报出，别让一页读不动的载荷变成一次成功的空结果。
        raise FusionError(
            FusionErrorCode.UPSTREAM_ERROR,
            "东财 LPR 报表没有一行读得出月度报价，这一条序列本次没取到",
            provider=PROVIDER_EASTMONEY,
            details={"pages": pages},
        )
    # 三种收尾（凑够目标月数、翻到上限、末页不满或没有下一页）都从这里过一遍：
    # 只要没凑够目标月数，序列就是被截断的，别让它静默下发。
    if len(latest) < EASTMONEY_LPR_HISTORY_MONTHS:
        logger.warning(
            "东财 LPR 报表翻到 %d 页只取到 %d 个月，序列可能被截断",
            pages,
            len(latest),
        )
    spec = SERIES_MAP["lpr_1y"]
    return [_row(spec, code, latest[code]) for code in sorted(latest)]


# ---------------------------------------------------------------------------
# 统计局：复用唯一的官方直连实现
# ---------------------------------------------------------------------------

def _fetcher_accepts_window(fetcher: Any) -> bool:
    """注入的取数函数看不看得见取数窗口：能收 ``periods`` 才谈得上换窗口重试。"""
    try:
        signature = inspect.signature(fetcher)
    except (TypeError, ValueError):
        return False
    parameters = signature.parameters
    if "periods" in parameters:
        return True
    return any(item.kind is inspect.Parameter.VAR_KEYWORD for item in parameters.values())


def _window_fallback_applies(fetcher: Any) -> bool:
    """换窗口能不能换出另一份载荷：session 与真实端点都由窗口参数决定，零参取数函数不能。"""
    if fetcher is None or hasattr(fetcher, "post"):
        return True
    return callable(fetcher) and _fetcher_accepts_window(fetcher)


def _nbs_raw_rows(
    nbs_spec: Mapping[str, Any], *, periods: str, fetcher: Any
) -> List[Dict[str, Any]]:
    """统计局那一级的原始行：注入对象按**形状**分两种，不按参数名猜。

    ``nbs_fetcher`` 这个入参在降级段与主源两处同名，两处收的却是不同东西：降级段把它
    当零参取数函数调（``nbs_api.fetch_all`` 一类），主源这条腿原先把它当 ``requests``
    式 session 直接 ``client.post``。函数没有 ``post``，统计局这条腿于是每次都失败，
    注入一份能用的取数函数等于没注入。

    两种形态都认：带 ``post`` 的对象按 session 透传；可调用的按取数函数调用，再按
    统计局指标码从它返回的载荷里挑这一条序列。两种都不是就当场报契约错——把「注入错了」
    静默折成「这条序列这次没取到」，注入错误就永远看不见。

    可调用对象收得下 ``periods`` 就把这一轮的窗口交给它；收不下就按零参调用，
    这时窗口对它是不存在的，换窗口重试由 :func:`fetch_nbs` 统一跳过。

    取数函数在 ``errors`` 里点名这条序列时抛上游错误，不抛 ``ValueError``：那是上游不认
    这次请求，正是换窗口重试要覆盖的那一类；``ValueError`` 归到编程错误里，重试会被掐掉，
    失败还会被记成适配器缺陷。
    """
    if fetcher is None:
        return nbs_api.fetch_series(nbs_spec, periods=periods)
    if hasattr(fetcher, "post"):
        return nbs_api.fetch_series(nbs_spec, periods=periods, session=fetcher)
    if callable(fetcher):
        payload = (
            fetcher(periods=periods) if _fetcher_accepts_window(fetcher) else fetcher()
        ) or {}
        key = str(nbs_spec.get("key") or "")
        for item in payload.get("errors") or []:
            if str(item.get("series") or "") == key:
                detail = str(item.get("error") or "unknown")
                raise FusionError(
                    FusionErrorCode.UPSTREAM_ERROR,
                    f"统计局序列 {key} 拉取失败：{detail}",
                    provider=PROVIDER_NBS,
                    details={"series": key, "error": detail},
                )
        rows = [
            dict(row)
            for row in (payload.get("series") or [])
            if isinstance(row, Mapping) and str(row.get("series_code") or "") == key
        ]
        return rows
    raise ValueError(
        f"统计局的取数注入对象不满足契约（既不是带 post 的 session，也不可调用）："
        f"收到 {type(fetcher).__name__}"
    )


def fetch_nbs(
    spec: Mapping[str, Any],
    *,
    periods: str = NBS_HISTORY_PERIODS,
    fetcher: Any = None,
) -> List[Dict[str, Any]]:
    """统计局腿：调 :mod:`nbs_api` 的同一个官方端点，再把行改成本主源的规格。

    取数窗口按 :data:`NBS_HISTORY_PERIODS` 走：这一腿原先吃的是 ``nbs_api`` 的
    默认 12 期，同一份快照里其余三条官方腿都是多年历史（中债三年、LPR 十年），
    统计局口径的 pmi / cpi_yoy / ppi_yoy 于是只有 12 个点，跨年对比直接断在这里。
    宽窗口上游不认时退回 :data:`NBS_FALLBACK_PERIODS`：宁可短，也不整条丢掉。
    """
    nbs_spec = nbs_api.SERIES_MAP.get(str(spec.get("nbs_key") or ""))
    if nbs_spec is None:
        raise ValueError(f"统计局没有登记 {spec.get('key')} 对应的指标码")
    # 注入的取数函数收不到窗口时，换窗口那一趟拿回的是同一份载荷：重试要跳过，
    # 否则回执里写着「已退回短窗口」，读到的却是同一个窗口的结果。
    windowless = not _window_fallback_applies(fetcher)
    try:
        raw_rows = _nbs_raw_rows(nbs_spec, periods=periods, fetcher=fetcher)
    except Exception as exc:
        # 换窗口重试只对「上游不认这个窗口」有意义：适配器自己写错的编程错误换个窗口
        # 还是同一个错，重试只会把它埋进一次「降级成功」里，所以那类当场抛出去留栈。
        if (
            periods == NBS_FALLBACK_PERIODS
            or not isinstance(exc, NBS_WINDOW_EXCEPTIONS)
            or defect_cause(exc) is not None
        ):
            raise
        if windowless:
            logger.warning(
                "统计局 %s 按 %s 取数失败（%s）；注入的取数函数不接受窗口参数，不按窗口重试",
                spec.get("key"),
                periods,
                type(exc).__name__,
            )
            raise
        logger.warning(
            "统计局 %s 按 %s 取数失败（%s），退回 %s",
            spec.get("key"),
            periods,
            type(exc).__name__,
            NBS_FALLBACK_PERIODS,
        )
        raw_rows = _nbs_raw_rows(nbs_spec, periods=NBS_FALLBACK_PERIODS, fetcher=fetcher)
    if not raw_rows and periods != NBS_FALLBACK_PERIODS:
        # 窗口不被认时上游也可能回一份空表而不是报错：空表同样按「宽窗口不成立」处理。
        if windowless:
            logger.warning(
                "统计局 %s 按 %s 取到空表；注入的取数函数不接受窗口参数，不按窗口重试",
                spec.get("key"),
                periods,
            )
        else:
            logger.warning(
                "统计局 %s 按 %s 取到空表，退回 %s", spec.get("key"), periods, NBS_FALLBACK_PERIODS
            )
            raw_rows = _nbs_raw_rows(nbs_spec, periods=NBS_FALLBACK_PERIODS, fetcher=fetcher)
    # 值已经按统计局的规格变换过（``cpi_yoy`` / ``ppi_yoy`` 是 ``index_minus_100``）：
    # ``transform`` 只能写实际生效的那一个，也就是统计局那一层写在行里的那个。
    # 写成本主源的规格时，库里会同时躺着「已减 100 的值」与「transform=none」，
    # 按 none 再算一次的人就会少 100。行里没带这个键时才按统计局规格补。
    applied_transform = str(nbs_spec.get("transform") or TRANSFORM_NONE)
    rows: List[Dict[str, Any]] = []
    for item in raw_rows:
        rows.append(
            {
                **item,
                "series_code": str(spec.get("key") or ""),
                # 行格式由四个官方通道共用，``nbs_code`` 也就只有一种写法：取官方序列表里的
                # ``nbs_key``。统计局直连那一层写的是它自己的指标码（``A010101`` 一类），
                # 原样透传会让同一条序列在库里带两种码，按码取数的下游对不上。
                "nbs_code": str(spec.get("nbs_key") or ""),
                "dataset": str(spec.get("dataset") or ""),
                "indicator": str(spec.get("indicator") or ""),
                "name": str(spec.get("name") or ""),
                "unit": str(spec.get("unit") or ""),
                "transform": str(item.get("transform") or applied_transform),
            }
        )
    return rows


# ---------------------------------------------------------------------------
# 取数入口
# ---------------------------------------------------------------------------

#: 每条官方腿靠哪个注入对象才不算「打真实端点」：离线复核时按这张表判这条腿能不能跑。
LEG_INJECTION: Dict[str, str] = {
    PROVIDER_NBS: "nbs_fetcher",
    PROVIDER_PBC: "http",
    PROVIDER_CHINABOND: "http",
    PROVIDER_EASTMONEY: "channel",
}


def _injected_client(source: str, *, nbs_fetcher: Any, http: Any, channel: Any) -> Any:
    """某条腿在离线复核时认的注入对象：``LEG_INJECTION`` 写的是它自己的参数名。

    三条腿共用同一个注入对象（PBC 与中债都走 ``http``）：这一处是「哪条腿靠谁出网」的
    唯一真源，腿上的判据不再各抄一份，改映射就是改全部腿。
    """
    return {
        "nbs_fetcher": nbs_fetcher,
        "http": http,
        "channel": channel,
    }.get(LEG_INJECTION.get(source, ""))


def _offline_leg_error(source: str) -> FusionError:
    """离线复核时某条腿没有注入对象：按「本次没取到」报出，理由写清楚。"""
    return FusionError(
        FusionErrorCode.DISABLED,
        f"{source} 这条官方腿没有注入取数对象，本次按离线复核跳过，不发请求",
        provider=source,
        details={"offline": True, "needs": LEG_INJECTION.get(source, "")},
    )


def _checked_source(
    spec: Mapping[str, Any],
    *,
    http: Any = None,
    nbs_fetcher: Any = None,
    channel: Any = None,
    offline: bool = False,
) -> str:
    """按 ``source`` 校验一条序列并返回来源名：来源必须登记，离线复核时它的注入对象必须在。

    这是「哪条腿靠谁出网」的唯一判据，:func:`fetch_series` 与 :func:`fetch_all` 的注入分支
    共用它：离线语义写在两个地方，迟早有一条分支绕过它（``fetch_one`` 那一支就绕过过）。

    ``offline`` 为真时只放行注入了取数对象的那几条腿（见 :data:`LEG_INJECTION`）：PBC 与
    中债靠 ``http``、东财靠 ``channel``、统计局靠 ``nbs_fetcher``，缺哪一个这条腿就当场按
    「没注入、不发请求」报出——定点复核一轮里混进外部读数，比少一条腿更糟。
    """
    source = str(spec.get("source") or "")
    if source not in LEG_INJECTION:
        raise ValueError(f"未登记的官方来源：{source}")
    if offline and _injected_client(
        source, nbs_fetcher=nbs_fetcher, http=http, channel=channel
    ) is None:
        # 这一轮的注入对象里没有它要的那一个：当场按离线跳过，不发请求。
        raise _offline_leg_error(source)
    return source


def _dispatch_series(
    source: str,
    spec: Mapping[str, Any],
    *,
    http: Any = None,
    nbs_fetcher: Any = None,
    pbc_reader: Any = None,
    channel: Any = None,
) -> List[Dict[str, Any]]:
    """把一条已通过校验的序列分派到它那条官方腿上。"""
    if source == PROVIDER_NBS:
        return fetch_nbs(spec, fetcher=nbs_fetcher)
    if source == PROVIDER_PBC:
        return fetch_pbc_social_financing(spec, http=http, reader=pbc_reader)
    if source == PROVIDER_CHINABOND:
        return fetch_bond_yield(http=http)
    return fetch_lpr(channel=channel)


def fetch_series(
    spec: Mapping[str, Any],
    *,
    http: Any = None,
    nbs_fetcher: Any = None,
    pbc_reader: Any = None,
    channel: Any = None,
    offline: bool = False,
) -> List[Dict[str, Any]]:
    """按 ``source`` 分派到四个官方通道之一。

    ``offline`` 的判据在 :func:`_checked_source` 里，与 ``fetch_all`` 的注入分支同一份。
    """
    source = _checked_source(
        spec, http=http, nbs_fetcher=nbs_fetcher, channel=channel, offline=offline
    )
    return _dispatch_series(
        source, spec, http=http, nbs_fetcher=nbs_fetcher, pbc_reader=pbc_reader, channel=channel
    )


def _failure_text(exc: BaseException) -> str:
    """一条序列失败的日志文字：带错误码的用它自己那句话，其余退回类名。"""
    return exc.message if isinstance(exc, FusionError) else type(exc).__name__


def fetch_all(
    series_list: Optional[Iterable[Mapping[str, Any]]] = None,
    *,
    live: Optional[bool] = None,
    fetch_one: Any = None,
    http: Any = None,
    nbs_fetcher: Any = None,
    pbc_reader: Any = None,
    channel: Any = None,
    offline: bool = False,
) -> Dict[str, Any]:
    """拉取全部官方序列：逐条容错，失败只记 ``errors``，不中断整轮。"""
    specs = list(series_list if series_list is not None else OFFICIAL_SERIES)
    is_live = live_enabled() if live is None else bool(live)
    if not is_live:
        return {
            "source": SOURCE,
            "live": False,
            "series": [],
            "errors": [],
            "missing": [],
            "empty_series": [],
            "message": "实采开关未开启",
        }
    rows: List[Dict[str, Any]] = []
    errors: List[Dict[str, str]] = []
    covered: List[str] = []
    #: 取到空列表但没抛异常的序列：这一条腿本轮是成功的，只是它那条口径窗口内没有数据
    #: （窗口内没有交易日的 ``bond_yield_10y``、首次发布之前的 ``lpr_1y``）。与抛异常失败分开记。
    empty_series: List[str] = []
    def _produce(spec: Mapping[str, Any]) -> List[Dict[str, Any]]:
        """一条序列的取数口子：注入的 ``fetch_one`` 优先，否则按 ``source`` 分派。

        两条分支先过同一道 :func:`_checked_source`：注入式取数换的是「谁来取」，
        不是「这一轮能不能出网」。绕开这道校验时，``offline`` 只剩个参数名——
        一次本地复核定点复核会经注入的取数对象打到真实端点上。
        """
        source = _checked_source(
            spec, http=http, nbs_fetcher=nbs_fetcher, channel=channel, offline=offline
        )
        if fetch_one is not None:
            return list(fetch_one(spec))
        return _dispatch_series(
            source,
            spec,
            http=http,
            nbs_fetcher=nbs_fetcher,
            pbc_reader=pbc_reader,
            channel=channel,
        )

    for spec in specs:
        key = str(spec.get("key") or "")
        try:
            produced = _produce(spec)
        except Exception as exc:
            logger.warning("官方序列 %s 取数失败：%s", spec.get("key"), _failure_text(exc))
            entry = {
                "series": key,
                "name": str(spec.get("name") or ""),
                "source": str(spec.get("source") or ""),
                "error": type(exc).__name__,
            }
            if isinstance(exc, FusionError):
                # 错误码带的那句话要留：只写类名，「这条腿本次不发请求」与
                # 「对端这次没给数」在回执里长得一样。
                entry["message"] = exc.message
                if (exc.details or {}).get("offline"):
                    entry["offline"] = True
            errors.append(entry)
            continue
        rows.extend(produced)
        if key:
            # 空表也是「覆盖到了」：「取到空」与「抛异常失败」并成一种时，健康主源会被
            # 报成残缺（进 ``missing_series`` → ``degraded=True``），下游还会为空序列白跑
            # 一轮降级。空表单独留一条可读标记，逐序列的失败仍只走 ``errors``。
            covered.append(key)
            if not produced:
                empty_series.append(key)
    # 只取到一部分 = 主源残缺：缺口逐条点名给上层，由它决定是否用降级源补。
    # 「有序列返回就算主源成功」会把 PBC / 中债两条腿挂掉的情形报成官方口径全绿。
    missing_series = [
        key
        for key in (str(spec.get("key") or "") for spec in specs)
        if key and key not in covered
    ]
    return {
        "source": SOURCE,
        "live": True,
        "series": rows,
        "errors": errors,
        "missing": sw_gap_records(),
        "missing_series": missing_series,
        "empty_series": empty_series,
        "degraded": bool(missing_series),
        "message": "",
    }


__all__ = [
    "CHINABOND_URL",
    "EASTMONEY_DATACENTER_URL",
    "MacroOfficialAdapter",
    "NBS_FALLBACK_PERIODS",
    "NBS_HISTORY_PERIODS",
    "OFFICIAL_SERIES",
    "PBC_INDEX_URL",
    "SOURCE",
    "SW_SERIES",
    "attachment_year",
    "fetch_all",
    "fetch_bond_yield",
    "fetch_lpr",
    "fetch_nbs",
    "fetch_pbc_social_financing",
    "fetch_series",
    "live_enabled",
    "lpr_data_rows",
    "lpr_month_values",
    "parse_lpr",
    "parse_social_financing",
    "parse_yield_table",
    "period_code_of",
    "pick_social_financing_attachment",
    "stat_year_pages",
    "sw_gap_records",
    "transform_value",
]


class MacroOfficialAdapter(FusionAdapter):
    """宏观主源适配器：把官方通道包成链上的一个 provider。

    一条判定：**一条序列都没取到就当作这一级失败**（抛 ``FUSION_UPSTREAM_ERROR``），
    由链降级到 akshare / 统计局；只取到一部分则照常返回，缺口进 ``errors``。
    """

    name = "macro_official"
    module = "macro"

    def __init__(
        self,
        *args: Any,
        http: Any = None,
        nbs_fetcher: Any = None,
        pbc_reader: Any = None,
        channel: Any = None,
        offline: bool = False,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._http = http
        self._nbs_fetcher = nbs_fetcher
        self._pbc_reader = pbc_reader
        #: 东财串行限流通道；不给时 LPR 那条腿回落到进程级共享通道。
        self._channel = channel
        #: 离线复核：未注入的官方腿不发请求，只报「没注入」。
        self._offline = bool(offline)

    def health(self) -> Dict[str, Any]:
        payload = super().health()
        payload.update(
            {
                "source": "pbc_nbs_chinabond",
                "endpoints": ["pbc.gov.cn", "data.stats.gov.cn", "yield.chinabond.com.cn"],
                "series": len(OFFICIAL_SERIES),
            }
        )
        return payload

    def _fetch(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        if not live_enabled():
            # 实采开关是模块级约束，不是 ``fetch_all`` 的可选参数：经降级链调用同样要拦，
            # 否则 FUSION_MACRO_LIVE=false 只对直接调 ``fetch_all(live=None)`` 生效，
            # 链上这一级照样打官方接口。
            raise FusionError(
                FusionErrorCode.DISABLED,
                "实采开关未开启（FUSION_MACRO_LIVE），宏观官方口径不发请求",
                provider=self.name,
            )
        result = fetch_all(
            live=True,
            http=self._http,
            nbs_fetcher=self._nbs_fetcher,
            pbc_reader=self._pbc_reader,
            channel=self._channel,
            offline=self._offline,
        )
        if not result.get("series"):
            raise FusionError(
                FusionErrorCode.UPSTREAM_ERROR,
                f"官方口径一条序列都没取到（{len(result.get('errors') or [])} 条失败）",
                provider=self.name,
                details={"errors": result.get("errors") or []},
            )
        missing = list(result.get("missing_series") or [])
        if missing:
            # 只缺一部分就照常返回，但必须点名：这一级的成败交给上层按缺口判，
            # 不在这里把三条腿都健康的结论替它下掉。
            logger.warning(
                "官方口径只取到部分序列，缺 %s（%s 条失败），缺口由上层决定是否降级补",
                ",".join(missing),
                len(result.get("errors") or []),
            )
        return result
