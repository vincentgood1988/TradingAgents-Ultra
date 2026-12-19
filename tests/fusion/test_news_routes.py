"""新闻流量端点验收：三个路径、只读语义与响应体结构。"""

from __future__ import annotations

from api.fusion import news_flow

EXPECTED = [
    (["GET"], "/news/hot"),
    (["GET"], "/news/sentiment"),
    (["GET"], "/news/alerts"),
]


def _routes(module):
    return [
        (sorted(route.methods), route.path)
        for route in module.router.routes
        if getattr(route, "methods", None)
    ]


def test_router_exposes_exactly_three_readonly_endpoints():
    assert _routes(news_flow) == EXPECTED


def test_openapi_paths_are_namespaced_under_fusion_prefix():
    from api.main import app

    schema = app.openapi()
    for path in (
        "/v1/fusion/news/hot",
        "/v1/fusion/news/sentiment",
        "/v1/fusion/news/alerts",
    ):
        assert path in schema["paths"]
        assert list(schema["paths"][path]) == ["get"]


def test_hot_demo_payload_covers_topics_and_platform_table():
    service = news_flow.NewsFlowService()
    payload = service.hot(demo=True)
    assert payload["status"] == "ok"
    assert payload["platform_total"] == 5
    assert payload["platform_online"] == 5
    assert len(payload["platforms"]) == 5
    assert len(payload["platform_groups"]) == 4
    assert 0 < len(payload["topics"]) <= 20
    assert payload["heat_formula"]["scale"] == 1000
    assert payload["heat_formula"]["cap"] == 100
    assert payload["heat_formula"]["bonus"] == [
        {"platforms": 5, "bonus": 20.0},
        {"platforms": 3, "bonus": 10.0},
    ]
    topic = payload["topics"][0]
    assert {"topic", "heat", "freq", "platform_count"} <= set(topic)
    assert 0 <= topic["heat"] <= 100


def test_sentiment_demo_payload_matches_page_cards():
    service = news_flow.NewsFlowService()
    payload = service.sentiment(demo=True)
    news = payload["news"]
    assert payload["status"] == "ok"
    assert {"score", "bullish", "bearish", "top_platform", "abnormal_platform"} <= set(news)
    assert news["top_platform"]["caption"]
    assert news["abnormal_platform"]["surge_pct"] > 0
    market = payload["market_sentiment"]
    assert market["status"] == "unavailable"
    assert market["fear_greed"] is None
    assert payload["items"]
    first = payload["items"][0]
    assert {"platform_name", "title", "stance_label", "fetched_at"} <= set(first)
    assert len(payload["categories"]) == 4


def test_alerts_demo_payload_lists_seven_rule_names():
    service = news_flow.NewsFlowService()
    payload = service.alerts(demo=True)
    assert set(payload["types"]) == {
        "heat_surge",
        "rank_change",
        "sentiment_extreme",
        "flow_peak",
        "flow_decline",
        "viral_spread",
        "news_stance",
    }
    assert payload["confidence_gate"] == 0.6
    assert payload["levels"] == {"info": "提示", "warning": "警告", "danger": "危险"}
    for item in payload["alerts"]:
        assert item["confidence"] >= 0.6
        assert item["level_label"] in ("提示", "警告", "危险")
        assert item["channels"]


def test_read_endpoints_serve_demo_data_without_touching_the_network(monkeypatch):
    """登录校验换成固定用户后，三个读端点在 demo 模式下不发任何外部请求。"""
    from conftest import authed_fusion_client

    from fusion.news import collector

    def _no_network(*args, **kwargs):
        raise AssertionError("demo 模式不得访问外部数据源")

    monkeypatch.setattr(collector.HotListAdapter, "_fetch", _no_network)
    monkeypatch.setattr(collector, "build_adapters", _no_network)
    client = authed_fusion_client()
    for path in ("/v1/fusion/news/hot?demo=true", "/v1/fusion/news/sentiment?demo=true", "/v1/fusion/news/alerts?demo=true"):
        response = client.get(path)
        assert response.status_code == 200


def test_hot_topics_never_use_payload_field_names(isolated_news_engine):
    """上游把标题埋进结构体时，话题榜不得把 content/author/title 当话题。"""
    from conftest import authed_fusion_client

    from fusion.news import collector

    raw_payloads = (
        {"data": {"cards": [{"content": [{"isTop": True, "word": "外交部回应姆巴佩发表不当言论"}]}]}},
        {"data": [{"content_id": "769", "author_id": "465", "title": "继PHP之后，Java也爆出了重大安全漏洞！"}]},
        {"data": [{"content": "<p>明晟公司MSCI北欧国家指数涨0.6%，报399.37点。</p>"}]},
    )
    worker = collector.NewsCollector(interval_sec=0)
    for payload in raw_payloads:
        rows = [
            {"platform": "weibo", "title": item["title"], "url": item["url"], "hot_value": item["hot_value"]}
            for item in collector.parse_hot_list(payload)
        ]
        worker.store(collector.prepare_rows(rows)["rows"])

    body = authed_fusion_client().get("/v1/fusion/news/hot").json()
    assert body["status"] == "ok"
    assert body["topics"], "话题榜不能为空"
    topics = {entry["topic"] for entry in body["topics"]}
    assert not ({"content", "author", "title"} & topics)
    for item in collector.load_rows():
        for bad in ("{", "}", "'content'", "'author'", "<", ">"):
            assert bad not in item["title"]


def test_reading_an_empty_store_returns_empty_status():
    service = news_flow.NewsFlowService()
    payload = service.hot(demo=False)
    assert payload["status"] == "empty"
    assert payload["topics"] == []
    assert payload["platform_total"] == 5


def test_collector_stats_is_module_level_readonly_entry():
    from fusion.news import collector

    assert callable(collector.stats)
    payload = collector.stats()
    assert {"platforms", "total", "online", "items"} <= set(payload)
    assert payload["total"] == 23
    assert payload["items"] >= 0
    assert hasattr(news_flow.NewsFlowService().reader, "stats")


def test_hot_payload_lists_only_enabled_platforms():
    """接口只下发启用中的平台：5 家，且停用的 18 家一个都不出现。"""
    from conftest import authed_fusion_client

    from fusion.news import platforms

    body = authed_fusion_client().get("/v1/fusion/news/hot?demo=true").json()
    assert len(body["platforms"]) == 5
    assert body["platform_total"] == 5
    keys = [row["key"] for row in body["platforms"]]
    assert keys == platforms.enabled_keys()
    disabled = {item["key"] for item in platforms.PLATFORMS if not item["enabled"]}
    assert not (set(keys) & disabled)
    assert sum(group["count"] for group in body["platform_groups"]) == 5
    assert {"cctv", "cls"} <= set(keys)
