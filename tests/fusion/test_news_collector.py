"""采集器验收：开关口径、串行限流、内容去重与平台概况。"""

from __future__ import annotations

import logging
import time

from fusion.config import FusionConfig
from fusion.news import collector


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload

    @property
    def content(self):
        """热榜平台走 ``json()``；央视页是 UTF-8 的 HTML，取数实现读 ``content``。"""
        if isinstance(self._payload, str):
            return self._payload.encode("utf-8")
        raise AttributeError("该响应没有正文")

    @property
    def apparent_encoding(self):
        return "utf-8" if isinstance(self._payload, str) else None


class FakeHttp:
    """假 HTTP 客户端：记录调用时间与地址，不联网。"""

    def __init__(self, payload=None, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.calls = []

    def _default_payload(self, url):
        if "tv.cctv.com" in url:
            return CCTV_HTML
        return {
            "data": {
                "list": [
                    {"word": "白酒动销转正", "num": 900, "url": f"{url}/1"},
                    {"word": "光伏排产回升", "num": 800, "url": f"{url}/2"},
                ]
            }
        }

    def get(self, url, **kwargs):
        self.calls.append((time.monotonic(), url))
        payload = self.payload if self.payload is not None else self._default_payload(url)
        return FakeResponse(payload, self.status_code)


#: 央视《新闻联播》条目页的最小结构：整期节目 + 两条单条新闻。
CCTV_HTML = (
    "<html><body><ul>"
    '<li><a href="https://tv.cctv.com/2026/11/07/VIDEwhole.shtml" title="《新闻联播》 20261107 19:00">x</a></li>'
    '<li><a href="https://tv.cctv.com/2026/11/07/VIDEa.shtml" title="[视频]中央发出通知 部署代表选举工作">x</a></li>'
    '<li><a href="https://tv.cctv.com/2026/11/07/VIDEb.shtml" title="世界媒体峰会在北京举办">x</a></li>'
    "</ul></body></html>"
)


def _enabled_config(**extra):
    values = {"FUSION_ENABLE_NEWSFLOW": "true", "FUSION_NEWS_LIVE": "true"}
    values.update(extra)
    return FusionConfig(values)


def test_collect_is_disabled_when_live_switch_is_off_and_calls_nothing():
    http = FakeHttp()
    worker = collector.NewsCollector(
        FusionConfig({"FUSION_ENABLE_NEWSFLOW": "true", "FUSION_NEWS_LIVE": "false"}),
        http=http,
        interval_sec=0,
    )
    result = worker.collect()
    assert result["status"] == collector.STATUS_DISABLED
    assert result["stored"] == 0
    assert http.calls == []


def test_collect_requires_both_switches():
    http = FakeHttp()
    # 两个开关各自单独缺一都必须拦下（显式写值，不依赖「未配置」的默认）
    module_only = collector.NewsCollector(
        FusionConfig({"FUSION_ENABLE_NEWSFLOW": "true", "FUSION_NEWS_LIVE": "false"}),
        http=http,
        interval_sec=0,
    )
    assert module_only.collect()["status"] == collector.STATUS_DISABLED
    live_only = collector.NewsCollector(
        FusionConfig({"FUSION_ENABLE_NEWSFLOW": "false", "FUSION_NEWS_LIVE": "true"}),
        http=http,
        interval_sec=0,
    )
    assert live_only.collect()["status"] == collector.STATUS_DISABLED
    # 零配置：模块开关与实采开关都默认开启 → 直接采集，但仍只走注入的假 HTTP（不联网）
    zero_config = collector.NewsCollector(FusionConfig(), http=http, interval_sec=0)
    zero_result = zero_config.collect(keys=["jinritoutiao"])
    assert zero_result["status"] in (collector.STATUS_OK, collector.STATUS_PARTIAL)
    assert len(http.calls) == 1


def test_live_collect_hits_each_http_platform_once():
    http = FakeHttp()
    worker = collector.NewsCollector(_enabled_config(), http=http, interval_sec=0)
    result = worker.collect(keys=["jinritoutiao", "wallstreetcn", "juejin"])
    assert result["status"] in (collector.STATUS_OK, collector.STATUS_PARTIAL)
    assert len(http.calls) == 3
    assert result["stored"] == 6
    assert collector.load_rows()
    stats = worker.stats()
    assert stats["total"] == 23
    # 在线数按「本轮实际抓过的平台」算：只点名 3 家就是 3，跟启用总数无关。
    assert stats["online"] == 3


def test_browser_only_platform_is_skipped_without_request(monkeypatch):
    from fusion.news import platforms as news_platforms

    http = FakeHttp()
    specs = tuple(dict(item, enabled=item["key"] == "weixin") for item in news_platforms.PLATFORMS)
    monkeypatch.setattr(news_platforms, "PLATFORMS", specs)
    worker = collector.NewsCollector(_enabled_config(), http=http, interval_sec=0)
    result = worker.collect(keys=["weixin"])
    assert http.calls == []
    assert result["platforms"][0]["status"] == "no_endpoint"


def test_collect_is_serial_and_paced():
    http = FakeHttp()
    worker = collector.NewsCollector(_enabled_config(), http=http, interval_sec=0.05)
    started = time.monotonic()
    worker.collect(keys=["jinritoutiao", "wallstreetcn", "juejin"])
    elapsed = time.monotonic() - started
    assert len(http.calls) == 3
    assert elapsed >= 0.09
    gaps = [b[0] - a[0] for a, b in zip(http.calls, http.calls[1:])]
    assert all(gap >= 0.04 for gap in gaps)


def test_same_content_is_stored_once():
    payload = {"data": [{"title": "白酒动销转正", "url": "https://a.example.com/1"}]}
    http = FakeHttp(payload)
    worker = collector.NewsCollector(_enabled_config(), http=http, interval_sec=0)
    first = worker.collect(keys=["jinritoutiao"])
    second = worker.collect(keys=["jinritoutiao"])
    assert first["stored"] == 1
    assert second["stored"] == 0
    assert second["duplicates"] >= 1
    assert len(collector.load_rows()) == 1


def test_demo_collect_stores_sample_rows_without_request():
    http = FakeHttp()
    worker = collector.NewsCollector(FusionConfig(), http=http, interval_sec=0)
    result = worker.collect(demo=True)
    assert result["status"] == collector.STATUS_DEMO
    assert http.calls == []
    assert result["stored"] == len(collector.demo_rows())
    assert worker.stats()["online"] == 5


#: 三种真实上游形态：baidu 把标题埋进 content 列表、juejin 给的是带 title 的字典、
#: wallstreetcn 的标题包着 ``<p>`` 标签。
RAW_BAIDU = {"data": {"cards": [{"content": [{"isTop": True, "url": "https://m.baidu.com/s?word=x", "word": "外交部回应姆巴佩发表不当言论"}]}]}}
RAW_JUEJIN = {"data": [{"content_id": "7699886793819504640", "author_id": "465848661970824", "title": "继PHP之后，Java也爆出了重大安全漏洞！", "brief": ""}]}
RAW_WALLSTREETCN = {"data": [{"content": "<p>明晟公司MSCI北欧国家指数涨0.6%，报399.37点。</p>\n\n<p>在十个板块中，北欧金融板块涨幅最大。</p>"}]}


def test_plain_string_title_passes_through():
    payload = {"data": [{"title": "  白酒  动销转正 ", "url": "https://a.example.com/1"}]}
    assert collector.parse_hot_list(payload) == [
        {"title": "白酒 动销转正", "url": "https://a.example.com/1", "hot_value": 0.0}
    ]


def test_nested_object_never_becomes_a_title():
    for payload in (RAW_BAIDU, RAW_JUEJIN):
        titles = [item["title"] for item in collector.parse_hot_list(payload)]
        assert titles, "合法标题必须解析出来"
        for title in titles:
            for bad in ("{", "}", "'content'", "'author'", "<", ">"):
                assert bad not in title
    assert collector.parse_hot_list(RAW_BAIDU)[0]["title"] == "外交部回应姆巴佩发表不当言论"
    assert collector.parse_hot_list(RAW_JUEJIN)[0]["title"] == "继PHP之后，Java也爆出了重大安全漏洞！"


def test_html_tags_are_stripped_from_titles():
    title = collector.parse_hot_list(RAW_WALLSTREETCN)[0]["title"]
    assert title.startswith("明晟公司MSCI北欧国家指数涨0.6%")
    assert "在十个板块中，北欧金融板块涨幅最大。" in title
    assert "<" not in title and ">" not in title


def test_entries_without_legal_title_are_dropped():
    payload = {
        "data": [
            {"title": {"author": "nobody", "content": {"author": "nobody"}}},
            {"title": "   "},
            {"name": None},
            {"title": "{'content': 'x'}"},
            {"url": "https://a.example.com/only-url"},
            {"title": "这条是合法标题"},
        ]
    }
    items = collector.parse_hot_list(payload)
    assert [item["title"] for item in items] == ["这条是合法标题"]


def test_parsed_titles_do_not_leak_field_names_into_topics(isolated_news_engine):
    from fusion.news import topic

    worker = collector.NewsCollector(FusionConfig(), interval_sec=0)
    for payload in (RAW_BAIDU, RAW_JUEJIN, RAW_WALLSTREETCN):
        rows = [
            {"platform": "weibo", "title": item["title"], "url": item["url"], "hot_value": item["hot_value"]}
            for item in collector.parse_hot_list(payload)
        ]
        worker.store(collector.prepare_rows(rows)["rows"])
    tokens = {entry["topic"] for entry in topic.build_topics(collector.load_rows(), limit=50)}
    assert tokens
    assert not ({"content", "author", "title"} & tokens)


def test_parse_hot_list_finds_nested_titles():
    payload = {"result": {"boards": [{"items": [{"name": "半导体设备订单", "hot": "12345"}]}]}}
    items = collector.parse_hot_list(payload)
    assert items == [{"title": "半导体设备订单", "url": "", "hot_value": 12345.0}]
    assert collector.parse_hot_list({"data": []}) == []


def test_platform_limit_caps_items_per_platform():
    worker = collector.NewsCollector(FusionConfig(), items_per_platform=10000)
    assert worker.items_per_platform == collector.MAX_ITEMS_PER_PLATFORM
    worker = collector.NewsCollector(FusionConfig(), items_per_platform=0)
    assert worker.items_per_platform == 1


def test_upstream_error_is_reported_per_platform():
    http = FakeHttp(status_code=503)
    worker = collector.NewsCollector(_enabled_config(), http=http, interval_sec=0)
    result = worker.collect(keys=["jinritoutiao"])
    assert result["status"] == collector.STATUS_PARTIAL
    assert result["stored"] == 0


def test_disabled_platforms_are_never_requested(monkeypatch):
    """把 23 家全点名要一遍：停用的 18 家一个请求都不发。"""
    from fusion.news import platforms as news_platforms

    http = FakeHttp()
    urls = []
    original = http.get

    def _counting_get(url, **kwargs):
        urls.append(url)
        return original(url, **kwargs)

    monkeypatch.setattr(http, "get", _counting_get)
    worker = collector.NewsCollector(_enabled_config(), http=http, interval_sec=0)
    result = worker.collect(keys=news_platforms.platform_keys())
    assert len(urls) == len(news_platforms.enabled_keys()) == 5
    assert {item["key"] for item in result["platforms"]} == {
        "jinritoutiao",
        "cctv",
        "cls",
        "wallstreetcn",
        "juejin",
    }
    assert result["requested"] == 5


def test_round_log_reports_enabled_skipped_success_and_failed(caplog):
    http = FakeHttp()
    worker = collector.NewsCollector(_enabled_config(), http=http, interval_sec=0)
    with caplog.at_level(logging.INFO, logger="fusion.news.collector"):
        worker.collect()
    lines = [record.getMessage() for record in caplog.records if record.getMessage().startswith("新闻采集：")]
    assert lines, "采集结束必须留痕"
    # 「跳过」按启用表算：5 家启用、5 家实跑 → 0 家跳过（旧实现按定义表算，报 18 家）。
    assert lines[-1] == "新闻采集：本轮实跑 5 家 / 跳过 0 家 / 成功 5 家 / 失败 0 家 / 本轮未点名 0 家"


def test_round_log_counts_failures_from_the_real_outcome(caplog):
    http = FakeHttp(status_code=503)
    worker = collector.NewsCollector(_enabled_config(), http=http, interval_sec=0)
    with caplog.at_level(logging.INFO, logger="fusion.news.collector"):
        worker.collect()
    lines = [record.getMessage() for record in caplog.records if record.getMessage().startswith("新闻采集：")]
    assert lines[-1] == "新闻采集：本轮实跑 5 家 / 跳过 0 家 / 成功 0 家 / 失败 5 家 / 本轮未点名 0 家"
