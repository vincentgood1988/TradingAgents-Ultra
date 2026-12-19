"""23 个新闻平台的定义表与四类目权重。

单条新闻的基础权重是「平台权重 × 类目权重」，热度、情绪与话题聚合都以此为权重基础。
平台按类目分组、组内按权重降序排列；前端平台权重表按同一顺序渲染，
页头徽章只显示总数与在线数，所以顺序只在本文件维护一处。

``enabled`` 为假的平台保留全部定义，但不参与取数、不发起请求、不下发、前端不展示。
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Tuple

#: 平台总数（含未启用的定义；新增平台时只改这一处与 ``PLATFORMS``）。
PLATFORM_COUNT = 23

#: 四类目权重（四档，不得增删档位）。
CATEGORY_WEIGHT: Dict[str, float] = {
    "social": 1.2,
    "news": 1.0,
    "finance": 1.5,
    "tech": 0.8,
}

#: 类目中文名，用于权重表与告警文案。
CATEGORY_LABEL: Dict[str, str] = {
    "social": "社交",
    "news": "新闻",
    "finance": "财经",
    "tech": "科技",
}

#: 类目在页面上的展示顺序。
CATEGORY_ORDER: Tuple[str, ...] = ("social", "news", "finance", "tech")

#: `channel` 为 `http` 的平台有公开热榜接口，可直接限流抓取；
#: 为 `browser` 的平台只提供网页版，无公开接口，未接入浏览器通道前不发起任何请求。
#: 只有 `enabled` 为真的平台才真正取数，其余只留定义备查。
PLATFORMS: Tuple[Dict[str, Any], ...] = (
    {
        "key": "weibo",
        "name": "微博",
        "category": "social",
        "weight": 10,
        "channel": "http",
        "endpoint": "https://weibo.com/ajax/side/hotSearch",
        "enabled": False,
    },
    {
        "key": "douyin",
        "name": "抖音",
        "category": "social",
        "weight": 9,
        "channel": "http",
        "endpoint": "https://www.douyin.com/aweme/v1/web/hot/search/list/",
        "enabled": False,
    },
    {
        "key": "weixin",
        "name": "微信热点",
        "category": "social",
        "weight": 8,
        "channel": "browser",
        "endpoint": "",
        "enabled": False,
    },
    {
        "key": "zhihu",
        "name": "知乎",
        "category": "social",
        "weight": 7,
        "channel": "http",
        "endpoint": "https://www.zhihu.com/api/v3/feed/topstory/hot-lists/total?limit=50",
        "enabled": False,
    },
    {
        "key": "xiaohongshu",
        "name": "小红书",
        "category": "social",
        "weight": 7,
        "channel": "browser",
        "endpoint": "",
        "enabled": False,
    },
    {
        "key": "bilibili",
        "name": "哔哩哔哩",
        "category": "social",
        "weight": 6,
        "channel": "http",
        "endpoint": "https://api.bilibili.com/x/web-interface/ranking/v2?rid=0&type=all",
        "enabled": False,
    },
    {
        "key": "kuaishou",
        "name": "快手",
        "category": "social",
        "weight": 6,
        "channel": "browser",
        "endpoint": "",
        "enabled": False,
    },
    {
        "key": "tieba",
        "name": "百度贴吧",
        "category": "social",
        "weight": 5,
        "channel": "browser",
        "endpoint": "",
        "enabled": False,
    },
    {
        "key": "baidu",
        "name": "百度热搜",
        "category": "news",
        "weight": 8,
        "channel": "http",
        "endpoint": "https://top.baidu.com/api/board?platform=wise&tab=realtime",
        "enabled": False,
    },
    {
        "key": "jinritoutiao",
        "name": "今日头条",
        "category": "news",
        "weight": 7,
        "channel": "http",
        "endpoint": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc",
        "enabled": True,
    },
    {
        # 央视网每日《新闻联播》条目页；``{ymd}`` 由取数实现按北京时间当日填入。
        "key": "cctv",
        "name": "新闻联播",
        "category": "news",
        "weight": 7,
        "channel": "http",
        "endpoint": "https://tv.cctv.com/lm/xwlb/day/{ymd}.shtml",
        "enabled": True,
    },
    {
        "key": "tenxunwang",
        "name": "腾讯网",
        "category": "news",
        "weight": 6,
        "channel": "browser",
        "endpoint": "",
        "enabled": False,
    },
    {
        "key": "netease",
        "name": "网易",
        "category": "news",
        "weight": 6,
        "channel": "browser",
        "endpoint": "",
        "enabled": False,
    },
    {
        "key": "sina",
        "name": "新浪",
        "category": "news",
        "weight": 6,
        "channel": "browser",
        "endpoint": "",
        "enabled": False,
    },
    {
        "key": "ifeng",
        "name": "凤凰网",
        "category": "news",
        "weight": 5,
        "channel": "browser",
        "endpoint": "",
        "enabled": False,
    },
    {
        "key": "sina_finance",
        "name": "新浪财经",
        "category": "finance",
        "weight": 9,
        "channel": "http",
        "endpoint": "https://feed.mix.sina.com.cn/api/roll/get?pageid=153&lids=1686&num=50",
        "enabled": False,
    },
    {
        "key": "eastmoney",
        "name": "东方财富",
        "category": "finance",
        "weight": 9,
        "channel": "http",
        "endpoint": "https://np-listapi.eastmoney.com/comm/web/getFastNewsList",
        "enabled": False,
    },
    {
        "key": "xueqiu",
        "name": "雪球",
        "category": "finance",
        "weight": 8,
        "channel": "http",
        "endpoint": "https://xueqiu.com/statuses/hot/listV2.json",
        "enabled": False,
    },
    {
        "key": "cls",
        "name": "财联社",
        "category": "finance",
        "weight": 8,
        "channel": "http",
        "endpoint": "https://www.cls.cn/nodeapi/telegraphList",
        "enabled": True,
    },
    {
        "key": "wallstreetcn",
        "name": "华尔街见闻",
        "category": "finance",
        "weight": 7,
        "channel": "http",
        "endpoint": "https://api-one.wallstcn.com/apiv1/content/lives?channel=global-channel&limit=50",
        "enabled": True,
    },
    {
        "key": "tskr",
        "name": "36氪",
        "category": "tech",
        "weight": 6,
        "channel": "http",
        "endpoint": "https://gateway.36kr.com/api/mis/nav/home/nav/rank/hot",
        "enabled": False,
    },
    {
        "key": "sspai",
        "name": "少数派",
        "category": "tech",
        "weight": 5,
        "channel": "browser",
        "endpoint": "",
        "enabled": False,
    },
    {
        "key": "juejin",
        "name": "掘金",
        "category": "tech",
        "weight": 5,
        "channel": "http",
        "endpoint": "https://api.juejin.cn/content_api/v1/content/article_rank?category_id=1&type=hot",
        "enabled": True,
    },
)

#: 平台标识 → 定义（只读视图）。
PLATFORM_MAP: Dict[str, Dict[str, Any]] = {item["key"]: item for item in PLATFORMS}

#: 渠道中文名，用于权重表状态列。
CHANNEL_LABEL: Dict[str, str] = {"http": "公开接口", "browser": "网页版"}


def platform(key: str) -> Optional[Dict[str, Any]]:
    """按标识取平台定义；未登记返回 ``None``。"""
    return PLATFORM_MAP.get(str(key or "").strip())


def platform_keys() -> List[str]:
    return [item["key"] for item in PLATFORMS]


def category_weight(category: str) -> float:
    """类目权重；未登记类目按最低档处理。"""
    return CATEGORY_WEIGHT.get(str(category or "").strip(), min(CATEGORY_WEIGHT.values()))


def base_weight(key: str) -> float:
    """单条新闻的基础权重 = 平台权重 × 类目权重。"""
    item = platform(key)
    if item is None:
        return 0.0
    return float(item["weight"]) * category_weight(item["category"])


def platforms_in(category: str) -> List[Dict[str, Any]]:
    return [item for item in PLATFORMS if item["category"] == category]


def is_enabled(key: str) -> bool:
    """平台开关：``enabled`` 为真的平台才参与取数与下发。"""
    item = platform(key)
    return bool(item and item.get("enabled"))


def enabled_platforms() -> List[Dict[str, Any]]:
    """启用中的平台定义，顺序与 ``PLATFORMS`` 一致。"""
    return [item for item in PLATFORMS if item.get("enabled")]


def enabled_keys() -> List[str]:
    """启用中的平台标识。"""
    return [item["key"] for item in enabled_platforms()]


def grouped_platforms(
    online: Optional[Mapping[str, bool]] = None, include_disabled: bool = False
) -> List[Dict[str, Any]]:
    """按类目分组的权重表数据；``online`` 缺省视为全部在线。"""
    groups: List[Dict[str, Any]] = []
    for category in CATEGORY_ORDER:
        items = platforms_in(category)
        if not include_disabled:
            items = [item for item in items if item.get("enabled")]
        rows = [
            {
                "key": item["key"],
                "name": item["name"],
                "category": item["category"],
                "category_label": CATEGORY_LABEL[category],
                "weight": item["weight"],
                "category_weight": CATEGORY_WEIGHT[category],
                "channel": item["channel"],
                "channel_label": CHANNEL_LABEL.get(item["channel"], item["channel"]),
                "online": bool(online.get(item["key"], True)) if online else True,
            }
            for item in items
        ]
        groups.append(
            {
                "category": category,
                "label": CATEGORY_LABEL[category],
                "category_weight": CATEGORY_WEIGHT[category],
                "count": len(rows),
                "platforms": rows,
            }
        )
    return groups


def weight_table(
    online: Optional[Mapping[str, bool]] = None, include_disabled: bool = False
) -> List[Dict[str, Any]]:
    """扁平权重表：默认只列启用中的平台，行号与页面序号一致。"""
    rows: List[Dict[str, Any]] = []
    for group in grouped_platforms(online, include_disabled=include_disabled):
        for row in group["platforms"]:
            entry = dict(row)
            entry["index"] = len(rows) + 1
            entry["group_label"] = group["label"]
            rows.append(entry)
    return rows


def weight_bounds() -> Tuple[int, int]:
    """平台权重的取值区间（用于前端进度条按最大值归一）。"""
    values = [int(item["weight"]) for item in PLATFORMS]
    return min(values), max(values)


def validate() -> None:
    """定义自检：23 个平台、标识与名称唯一、类目与权重合法。"""
    if len(PLATFORMS) != PLATFORM_COUNT:
        raise ValueError(f"平台数量必须为 {PLATFORM_COUNT}，实际 {len(PLATFORMS)}")
    keys = [item["key"] for item in PLATFORMS]
    names = [item["name"] for item in PLATFORMS]
    if len(set(keys)) != PLATFORM_COUNT:
        raise ValueError("平台标识存在重复")
    if len(set(names)) != PLATFORM_COUNT:
        raise ValueError("平台名称存在重复")
    if sorted(CATEGORY_WEIGHT.values()) != [0.8, 1.0, 1.2, 1.5]:
        raise ValueError("类目权重必须为 0.8 / 1.0 / 1.2 / 1.5 四档")
    allowed = set(CATEGORY_WEIGHT)
    for item in PLATFORMS:
        if item["category"] not in allowed:
            raise ValueError(f"平台 {item['key']} 的类目未登记：{item['category']}")
        if not 1 <= int(item["weight"]) <= 10:
            raise ValueError(f"平台 {item['key']} 的权重超出 1-10")
        if item["channel"] not in CHANNEL_LABEL:
            raise ValueError(f"平台 {item['key']} 的渠道未登记：{item['channel']}")
        if not isinstance(item.get("enabled"), bool):
            raise ValueError(f"平台 {item['key']} 缺少布尔开关 enabled")


validate()

__all__ = [
    "CATEGORY_LABEL",
    "CATEGORY_ORDER",
    "CATEGORY_WEIGHT",
    "CHANNEL_LABEL",
    "PLATFORMS",
    "PLATFORM_COUNT",
    "PLATFORM_MAP",
    "base_weight",
    "category_weight",
    "enabled_keys",
    "enabled_platforms",
    "grouped_platforms",
    "is_enabled",
    "platform",
    "platform_keys",
    "platforms_in",
    "validate",
    "weight_bounds",
    "weight_table",
]
