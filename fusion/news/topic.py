"""话题聚合：分词 → 词频 Top 20 → 热度 → 落库。

分词走 jieba（缺失时退回按中英文字符切分，保证无 jieba 环境也能出词），
再过一层停用词与长度过滤，只留可读的话题词。

热度公式（两条，缺一不可）：
- 基础热度 = 词频占比 × 1000，上限 100；
- 跨平台加成：覆盖 ≥5 个平台 +20，≥3 个平台 +10，其余 +0；
- 最终热度 = min(100, 基础热度 + 加成)，保留一位小数。

按热度降序、词频降序、词面升序排定名次，取前 20 条。
"""

from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set

from fusion import db

from . import score

logger = logging.getLogger(__name__)

TABLE = "fusion_news_topic"
TOP_N = 20
HEAT_SCALE = 1000
HEAT_CAP = 100.0
HEAT_DECIMALS = 1
MIN_TOKEN_LEN = 2

#: 跨平台加成档位，从高到低匹配第一档。
CROSS_PLATFORM_BONUS: Sequence[tuple] = ((5, 20.0), (3, 10.0))

#: 停用词：虚词、新闻套话与行情术语，保留具体行业与主体名词。
STOPWORDS: Set[str] = {
    "今天", "昨日", "今日", "明天", "本周", "上周", "本月", "上月", "今年", "去年",
    "上午", "下午", "早盘", "午盘", "尾盘", "盘中", "收盘", "开盘", "晚间", "凌晨",
    "消息", "报道", "记者", "显示", "认为", "表示", "指出", "称", "据悉", "据了解",
    "方面", "相关", "有关", "目前", "当前", "已经", "正在", "进行", "出现", "成为",
    "可能", "预计", "有望", "或将", "仍然", "继续", "进一", "一步", "同时", "此外",
    "以及", "并且", "但是", "因为", "所以", "如果", "虽然", "由于", "对于", "关于",
    "公司", "企业", "行业", "板块", "市场", "机构", "数据", "情况", "问题", "影响",
    "同比", "环比", "亿元", "万元", "百分", "第一", "第二", "第三", "一个", "两个",
    "什么", "怎么", "如何", "哪些", "这个", "那个", "我们", "你们", "他们", "自己",
    "可以", "需要", "没有", "不是", "就是", "还是", "这样", "那样", "一样", "之间",
    "以上", "以下", "其中", "其他", "整体", "全面", "明显", "显著", "持续", "进一",
    "值得", "关注", "解读", "观察", "盘点", "梳理", "速览", "一览", "全文", "最新",
    "股票", "股市", "投资", "资金", "股价", "个股", "行情", "指数", "净值", "收益",
    "走强", "走弱", "上调", "下调", "回升", "下滑", "增长", "下降", "扩大", "收窄",
    "流入", "流出", "主力", "评级", "指引", "竞争", "加剧", "承压", "提示", "风险",
    "热议", "回调", "性价比", "库存", "去化", "价格", "企稳", "龙头", "产业链",
    "景气", "报告", "公告", "发布", "召开", "会议", "政策", "利好", "利空",
    "涨停", "跌停", "毛利率", "业绩", "预期", "估值", "增持", "减持", "获批",
    "全年", "半年", "之后", "之前", "此前", "后续", "目标", "方向", "重点", "结构",
    "空间", "区间", "总量", "规模", "增速", "幅度", "水平", "高位", "低位", "部分",
    "有关", "初步", "大幅", "小幅", "集中", "逐步", "相继", "分别", "合计", "超过",
    "不足", "接近", "达到", "保持", "维持", "推动", "促进", "加快", "实施", "打造",
    "布局", "发力", "提升", "改善", "优化", "拓展", "覆盖", "支撑", "拉动", "带动",
    "助力", "情况", "其中", "以上", "以下", "同时", "此外", "进而", "从而",
    "净流入", "净流出", "北向", "外资", "融资", "融券", "换手", "成交额", "成交量",
    "市值", "股价", "涨幅", "跌幅", "市值", "两融", "龙虎榜", "板块指数",
}

#: ``rank`` 是 MySQL 8.0 的保留字：建表列定义与读写语句里的列名都算，裸写就是 1064，
#: 所以该列名一律经 :func:`db.quote_ident` 生成。
RANK = db.quote_ident("rank")

DDL: Sequence[str] = (
    f"""
    CREATE TABLE IF NOT EXISTS fusion_news_topic (
        id              INTEGER NOT NULL AUTO_INCREMENT,
        topic           VARCHAR(191) NOT NULL,
        keywords_json   TEXT,
        weighted_heat   REAL,
        heat            REAL,
        freq            INTEGER,
        platform_count  INTEGER,
        sentiment       REAL,
        {RANK}          INTEGER,
        created_at      VARCHAR(191) NOT NULL,
        UNIQUE(topic, created_at),
        PRIMARY KEY (id)
    )
    """,
    """
    CREATE INDEX idx_fusion_news_topic_created
        ON fusion_news_topic(created_at)
    """,
)

TOKEN_COLUMNS: Sequence[str] = (
    "topic",
    "keywords_json",
    "weighted_heat",
    "heat",
    "freq",
    "platform_count",
    "sentiment",
    "rank",
    "created_at",
)

_jieba_ready = False


def set_engine(engine: Any) -> None:
    db.set_engine(engine)


def get_engine() -> Any:
    return db.get_engine()


def ensure_schema(engine: Any = None) -> Any:
    return db.ensure_schema(DDL, engine)


def _tokenizer() -> Any:
    """惰性加载 jieba；不可用时返回 ``None`` 由调用方走字符切分。"""
    global _jieba_ready
    try:
        import jieba

        if not _jieba_ready:
            jieba.setLogLevel(logging.ERROR)
            _jieba_ready = True
        return jieba
    except ImportError:
        logger.warning("jieba 未安装，话题分词退回字符切分")
        return None


def _fallback_tokens(text: str) -> List[str]:
    """无 jieba 时的退化分词：按非中文数字边界切分，保留 2 字以上片段。"""
    tokens: List[str] = []
    buffer: List[str] = []
    for char in text:
        if "\u4e00" <= char <= "\u9fff" or char.isalnum():
            buffer.append(char)
            continue
        if buffer:
            tokens.append("".join(buffer))
            buffer = []
    if buffer:
        tokens.append("".join(buffer))
    return tokens


def tokenize(text: Any) -> List[str]:
    """分词并过滤：去停用词、去纯数字与单字、统一小写去重保序。"""
    raw = str(text or "").strip()
    if not raw:
        return []
    jieba = _tokenizer()
    words = jieba.lcut(raw) if jieba is not None else _fallback_tokens(raw)
    tokens: List[str] = []
    for word in words:
        token = str(word).strip().lower()
        if len(token) < MIN_TOKEN_LEN:
            continue
        if token in STOPWORDS:
            continue
        if token.isdigit() or not any(char.isalpha() or "\u4e00" <= char <= "\u9fff" for char in token):
            continue
        if token not in tokens:
            tokens.append(token)
    return tokens


def cross_platform_bonus(platform_count: int) -> float:
    """跨平台加成：≥5 平台 +20，≥3 平台 +10，其余不加。"""
    for threshold, bonus in CROSS_PLATFORM_BONUS:
        if platform_count >= threshold:
            return bonus
    return 0.0


def heat_of(freq: int, total: int, platform_count: int) -> float:
    """热度 = min(100, 词频占比 × 1000 + 跨平台加成)。"""
    if total <= 0 or freq <= 0:
        return 0.0
    base = min(HEAT_CAP, freq / total * HEAT_SCALE)
    return round(min(HEAT_CAP, base + cross_platform_bonus(platform_count)), HEAT_DECIMALS)


def build_topics(
    rows: Optional[Iterable[Mapping[str, Any]]] = None,
    demo: bool = False,
    limit: int = TOP_N,
) -> List[Dict[str, Any]]:
    """按热度生成话题榜；``demo`` 为真时用内置样例数据，不发请求不落库。"""
    items = list(rows or [])
    if demo and not items:
        from .collector import demo_rows

        items = demo_rows()
    scored = score.scored_rows(items)
    frequencies: Counter = Counter()
    platforms_of: Dict[str, Set[str]] = defaultdict(set)
    weights_of: Dict[str, float] = defaultdict(float)
    stance_of: Dict[str, float] = defaultdict(float)
    for item in scored:
        tokens = tokenize(item.get("title"))
        if not tokens:
            continue
        platform = str(item.get("platform") or "")
        weight = float(item.get("score") or 0.0)
        stance = float(item.get("stance") or 0.0)
        for token in tokens:
            frequencies[token] += 1
            platforms_of[token].add(platform)
            weights_of[token] += weight
            stance_of[token] += stance * weight
    total = sum(frequencies.values())
    topics: List[Dict[str, Any]] = []
    for token, freq in frequencies.items():
        platform_count = len(platforms_of[token])
        weighted = weights_of[token]
        topics.append(
            {
                "topic": token,
                "heat": heat_of(freq, total, platform_count),
                "freq": int(freq),
                "platform_count": platform_count,
                "weighted_heat": round(weighted, 4),
                "sentiment": round(stance_of[token] / weighted, 4) if weighted else 0.0,
                "keywords": [token],
            }
        )
    topics.sort(key=lambda entry: (-entry["heat"], -entry["freq"], entry["topic"]))
    selected = topics[: max(1, int(limit))]
    for index, entry in enumerate(selected, start=1):
        entry["rank"] = index
        entry["sentiment_label"] = score.stance_label(entry["sentiment"])
    return selected


def store_topics(
    topics: Sequence[Mapping[str, Any]],
    created_at: str,
    engine: Any = None,
) -> int:
    """落一批话题快照；同一时间戳重跑会覆盖同名行。"""
    ensure_schema(engine)
    if not topics:
        return 0
    target = engine if engine is not None else get_engine()
    statement = db.upsert_sql("fusion_news_topic", TOKEN_COLUMNS)
    payloads = []
    for entry in topics:
        payloads.append(
            {
                "topic": entry.get("topic"),
                "keywords_json": db.dump_json(entry.get("keywords") or []),
                "weighted_heat": entry.get("weighted_heat"),
                "heat": entry.get("heat"),
                "freq": entry.get("freq"),
                "platform_count": entry.get("platform_count"),
                "sentiment": entry.get("sentiment"),
                "rank": entry.get("rank"),
                "created_at": created_at,
            }
        )
    with target.begin() as conn:
        for payload in payloads:
            conn.execute(db.text(statement), payload)
    return len(payloads)


def load_topics(created_at: Optional[str] = None, limit: int = TOP_N, engine: Any = None) -> List[Dict[str, Any]]:
    """读话题榜；不给时间戳取最近一次快照。"""
    ensure_schema(engine)
    target = engine if engine is not None else get_engine()
    stamp = created_at or latest_snapshot(engine)
    if not stamp:
        return []
    statement = db.text(
        f"SELECT topic, keywords_json, weighted_heat, heat, freq, platform_count, sentiment, {RANK}"
        f" FROM fusion_news_topic WHERE created_at = :created_at ORDER BY {RANK} ASC LIMIT :limit"
    )
    with target.begin() as conn:
        rows = conn.execute(statement, {"created_at": stamp, "limit": int(limit)}).fetchall()
    return [_topic_row(row) for row in rows]


def previous_snapshot(engine: Any = None) -> List[Dict[str, Any]]:
    """上一次快照（用于对比热度与名次变化）；没有更早快照时返回空表。"""
    stamps = snapshot_stamps(engine)
    if len(stamps) < 2:
        return []
    return load_topics(created_at=stamps[1], engine=engine)


def snapshot_stamps(engine: Any = None) -> List[str]:
    """全部快照时间戳，按时间倒序。"""
    ensure_schema(engine)
    target = engine if engine is not None else get_engine()
    with target.begin() as conn:
        rows = conn.execute(
            db.text("SELECT DISTINCT created_at FROM fusion_news_topic ORDER BY created_at DESC")
        ).fetchall()
    return [str(row[0]) for row in rows if row and row[0]]


def latest_snapshot(engine: Any = None) -> Optional[str]:
    stamps = snapshot_stamps(engine)
    return stamps[0] if stamps else None


def _topic_row(row: Any) -> Dict[str, Any]:
    sentiment = row[6]
    return {
        "topic": row[0],
        "keywords": _keywords(row[1]),
        "weighted_heat": row[2],
        "heat": row[3],
        "freq": row[4],
        "platform_count": row[5],
        "sentiment": sentiment,
        "sentiment_label": score.stance_label(sentiment),
        "rank": row[7],
    }


def _keywords(raw: Any) -> List[str]:
    """关键词列是 JSON 数组，解析失败按空表处理。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [str(item) for item in data] if isinstance(data, list) else []


__all__ = [
    "CROSS_PLATFORM_BONUS",
    "DDL",
    "HEAT_CAP",
    "HEAT_SCALE",
    "STOPWORDS",
    "TABLE",
    "TOP_N",
    "build_topics",
    "cross_platform_bonus",
    "ensure_schema",
    "heat_of",
    "latest_snapshot",
    "load_topics",
    "previous_snapshot",
    "set_engine",
    "snapshot_stamps",
    "store_topics",
    "tokenize",
]
