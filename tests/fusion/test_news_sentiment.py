"""新闻情绪增强与市场情绪三指标：三因子、五档、ARBR、恐慌贪婪与降级口径。"""

from __future__ import annotations

import pytest

from fusion.config import reload_config
from fusion.news import sentiment

BARS = [
    {"date": "2026-09-01", "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0},
    {"date": "2026-09-02", "open": 10.0, "high": 12.0, "low": 9.0, "close": 11.0},
    {"date": "2026-09-03", "open": 11.0, "high": 13.0, "low": 10.0, "close": 12.0},
]

SNAPSHOT = {
    "index_code": "000001",
    "index_name": "上证指数",
    "index_value": 3120.456,
    "index_pct": 0.876,
    "up_count": 3000,
    "down_count": 1000,
    "flat_count": 200,
    "total_count": 4200,
    "distribution": {"up_gt_5": 150, "up_2_to_5": 700, "flat": 2500, "down_2_to_5": 780, "down_gt_5": 70},
}


def _rows():
    return [
        {"platform": "eastmoney", "title": "政策落地，主力净流入，营收预增", "hot_value": 900},
        {"platform": "cls", "title": "北向资金加仓，板块上涨", "hot_value": 700},
        {"platform": "weibo", "title": "某公司违规被立案，业绩亏损", "hot_value": 500},
        {"platform": "zhihu", "title": "网友讨论今日大盘", "hot_value": 200},
    ]


def test_three_factor_weights_default_to_forty_thirty_thirty():
    weights = sentiment.config_weights()
    assert weights == {"flow": 40, "platform": 30, "keyword": 30}
    index = sentiment.calculate_sentiment_index(_rows())
    expected = sum(index["factors"][key]["score"] * weights[key] for key in weights) / 100
    assert index["index"] == round(expected, 2)
    assert index["sample"] == 4
    assert index["status"] == "ok"


def test_flow_factor_bands_follow_sample_size():
    assert sentiment.flow_factor(600)["score"] == 90
    assert sentiment.flow_factor(500)["score"] == 90
    assert sentiment.flow_factor(300)["score"] == 70
    assert sentiment.flow_factor(150)["score"] == 50
    assert sentiment.flow_factor(50)["score"] == 30
    assert sentiment.flow_factor(3)["score"] == sentiment.FLOW_FLOOR


def test_platform_factor_counts_finance_share_and_caps_at_hundred():
    rows = [{"platform": "eastmoney"}, {"platform": "cls"}, {"platform": "weibo"}, {"platform": "zhihu"}]
    result = sentiment.platform_factor(rows)
    assert result["finance_items"] == 2
    assert result["ratio"] == 0.5
    assert result["score"] == 100
    assert sentiment.platform_factor([])["score"] == 0


def test_keyword_factor_reports_four_groups():
    result = sentiment.keyword_factor(_rows())
    assert set(result["coverage"]) == {"政策", "资金", "业绩", "风险"}
    assert result["coverage"]["政策"]["hits"] == 1
    assert 0 <= result["score"] <= 100


def test_sentiment_index_bands_cover_five_levels():
    cases = {10: "极度悲观", 30: "悲观", 50: "中性", 70: "乐观", 95: "极度乐观"}
    for value, label in cases.items():
        assert sentiment.classify_sentiment(value) == label
    assert sentiment.classify_sentiment(-5) == "极度悲观"
    assert sentiment.classify_sentiment(120) == "极度乐观"
    assert sentiment.classify_sentiment(None) == "中性"


def test_empty_sample_is_marked_empty_instead_of_fake_number():
    """零样本：不报指数、不落档，与「算出来是低分」区分开。"""
    result = sentiment.calculate_sentiment_index([])
    assert result["status"] == "empty"
    assert result["sample"] == 0
    assert result["index"] is None
    assert result["label"] == "样本不足"
    assert result["factors"] == {}
    assert result["weights"] == {"flow": 40, "platform": 30, "keyword": 30}
    # 下限分只服务「有样本但条数少」的降级，零样本改由空值承担，故常量保持原值。
    assert sentiment.flow_factor(0)["score"] == sentiment.FLOW_FLOOR


def test_sentiment_index_keeps_number_and_band_when_sample_present():
    """有样本：指数仍是数字、仍按五档落档，空值分支不得把有数据的情况一起堵死。"""
    result = sentiment.calculate_sentiment_index(_rows())
    assert isinstance(result["index"], float)
    assert 0 <= result["index"] <= 100
    assert result["label"] == sentiment.classify_sentiment(result["index"])
    assert result["label"] in {label for _, label in sentiment.SENTIMENT_BANDS}
    assert set(result["factors"]) == {"flow", "platform", "keyword"}
    assert result["sample"] == 4


def test_news_sentiment_carries_stance_and_dominant_category():
    result = sentiment.news_sentiment(_rows())
    assert {"index", "label", "factors", "weights", "stance", "dominant_category"} <= set(result)
    assert result["stance"]["bullish"] >= 1
    assert result["dominant_category"]["label"]


def test_analyst_input_summarises_platform_rows_without_touching_agent():
    text = sentiment.as_analyst_input(_rows(), symbol="600519", limit=2)
    from fusion.news import platforms as news_platforms

    # B8-FIX3 条目 8：抬头按这批行实际来自的平台算（_rows() 来自 4 家），
    # 不按启用中的平台定义（5 家）——启用家数与样本来源本来就是两件事。
    assert text.startswith(f"## {len({row['platform'] for row in _rows()})} 平台新闻舆情摘要")
    assert len({row["platform"] for row in _rows()}) != len(news_platforms.enabled_keys())
    assert "600519" in text
    assert "情绪指数" in text and "三因子得分" in text
    assert text.count("\n  - [") == 2


def test_analyst_input_states_missing_index_on_empty_sample():
    """零样本的摘要文本同样不给数字：文字版也不能把 4.00 分与「极度悲观」写进去。"""
    text = sentiment.as_analyst_input([])
    assert "情绪指数：样本不足（empty）" in text
    assert "三因子得分" not in text
    assert "极度悲观" not in text


def test_news_sentiment_body_survives_empty_sample():
    """空库上拼响应体不抛异常，指数位为 None，快照与接口共用这条路径。"""
    from fusion.news import scheduler

    body = scheduler.sentiment_body([], demo=True)
    assert body["status"] == "empty"
    assert body["sentiment_index"]["index"] is None
    assert body["sentiment_index"]["label"] == "样本不足"
    assert "样本不足" in body["analyst_input"]


def test_arbr_matches_manual_formula():
    result = sentiment._calculate_arbr(BARS, 3)
    assert result["status"] == "ok"
    assert result["ar"] == pytest.approx(166.67, abs=0.01)
    assert result["br"] == pytest.approx(200.0, abs=0.01)
    assert result["samples"] == 3


def test_arbr_needs_two_bars():
    assert sentiment._calculate_arbr(BARS[:1], 3)["status"] == "insufficient"
    assert sentiment._calculate_arbr([], 26)["ar"] is None


def test_arbr_interpretation_uses_design_thresholds():
    assert sentiment._interpret_arbr(190, 420)["ar_zone"] == "极度超买"
    assert sentiment._interpret_arbr(190, 420)["br_zone"] == "极度超买"
    assert sentiment._interpret_arbr(160, 200)["ar_zone"] == "超买"
    assert sentiment._interpret_arbr(50, 200)["ar_zone"] == "超卖"
    assert sentiment._interpret_arbr(30, 200)["ar_zone"] == "极度超卖"
    assert sentiment._interpret_arbr(100, 200)["verdict"] == "情绪相对平稳"
    assert sentiment._interpret_arbr(None, None)["verdict"] is None


def test_arbr_signals_never_return_empty_list():
    signals = sentiment._generate_arbr_signals("超买", "超买")
    assert len(signals) == 3
    assert signals[-1]["level"] == "danger"
    assert sentiment._generate_arbr_signals("正常", "正常")[0]["level"] == "info"


def test_market_index_sentiment_reports_breadth_and_distribution():
    result = sentiment._get_market_index_sentiment(SNAPSHOT)
    assert result["status"] == "ok"
    assert result["index_name"] == "上证指数"
    assert result["index_value"] == 3120.46
    assert result["index_pct"] == 0.88
    assert result["advancers"] == 3000 and result["decliners"] == 1000
    assert result["advance_ratio"] == 0.75
    assert result["breadth_label"] == "普涨"
    assert result["distribution"]["up_gt_5"] == 150
    missing = sentiment._get_market_index_sentiment(None)
    assert missing["status"] == "unavailable"
    assert missing["advancers"] is None
    assert missing["breadth_label"] is None


def test_fear_greed_blends_breadth_distribution_and_arbr():
    index_sentiment = sentiment._get_market_index_sentiment(SNAPSHOT)
    arbr = sentiment._calculate_arbr(BARS, 3)
    result = sentiment._get_fear_greed_index(index_sentiment, arbr)
    assert result["status"] == "ok"
    assert 0 <= result["value"] <= 100
    assert result["label"] == sentiment.fear_greed_label(result["value"])
    assert set(result["factors"]) == {"advance_ratio", "distribution_bias", "arbr_position"}
    empty = sentiment._get_fear_greed_index({"advance_ratio": None, "distribution": {}}, {})
    assert empty["value"] is None


def test_market_sentiment_returns_placeholder_when_switch_off():
    payload = sentiment.market_sentiment(enabled=False)
    for key in sentiment.MARKET_KEYS:
        assert payload[key] is None
    assert payload["status"] == "unavailable"
    assert payload["reason"] == "market_live_disabled"


def test_service_reads_injected_loaders_and_composes_payload():
    service = sentiment.MarketSentimentService(
        bar_loader=lambda symbol, period: BARS,
        index_loader=lambda symbol: SNAPSHOT,
    )
    payload = service.snapshot(enabled=True)
    assert payload["status"] == "ok"
    assert payload["ar"] == pytest.approx(166.67, abs=0.01)
    assert payload["arbr_verdict"] == "人气偏热"
    assert payload["fear_greed"] is not None
    assert payload["advancers"] == 3000
    assert payload["index_name"] == "上证指数"
    assert payload["index_pct"] == 0.88
    assert payload["arbr"]["symbol"]
    assert payload["index_sentiment"]["status"] == "ok"


def test_service_degrades_to_placeholder_when_loader_raises():
    def boom(*args, **kwargs):
        raise RuntimeError("provider down")

    service = sentiment.MarketSentimentService(bar_loader=boom, index_loader=boom)
    payload = service.snapshot(enabled=True)
    assert payload["status"] == "unavailable"
    assert payload["ar"] is None
    assert payload["reason"] == "RuntimeError"


def test_market_switch_defaults_on_in_config():
    # 实采开关默认开启；开关键只认数据库覆盖层，故关掉时要走 save_overrides（环境变量无效）。
    from fusion.config import registry

    reload_config()
    try:
        service = sentiment.MarketSentimentService(
            bar_loader=lambda *a: BARS, index_loader=lambda *a: SNAPSHOT
        )
        assert service.enabled() is True
        registry.save_overrides({"FUSION_MARKET_LIVE": "false"})
        reload_config()
        off = sentiment.MarketSentimentService(
            bar_loader=lambda *a: BARS, index_loader=lambda *a: SNAPSHOT
        )
        assert off.enabled() is False
        assert off.snapshot()["reason"] == "market_live_disabled"
    finally:
        registry.clear_overrides()
        reload_config()


def test_market_switch_needs_both_module_and_live_flags():
    # B19 配置分层：开关键只认数据库覆盖层，不再读环境变量，故改用 save_overrides 喂值。
    from fusion.config import registry

    registry.save_overrides({"FUSION_MARKET_LIVE": "true", "FUSION_ENABLE_NEWSFLOW": "true"})
    reload_config()
    try:
        assert sentiment.MarketSentimentService().enabled() is True
    finally:
        registry.clear_overrides()
        reload_config()


def test_parse_bars_text_skips_comment_header():
    text = "# Stock data for 600519\n# Total records: 2\n\nDate,Open,High,Low,Close,Volume\n2026-09-01,10,11,9,10.5,100\n2026-09-02,10.5,12,10,11.5,120\n"
    bars = sentiment.parse_bars_text(text)
    assert [bar["date"] for bar in bars] == ["2026-09-01", "2026-09-02"]
    assert bars[-1]["close"] == 11.5
    assert sentiment.parse_bars_text("") == []


def test_sentiment_endpoint_exposes_analyst_input_and_placeholder_market():
    """样例路径的抬头按**样例里的平台**算，不按启用中的平台定义算。

    头一句说的就是「这份材料覆盖了哪些源」。样例数据逐平台各取若干条，两边的读数今天
    恰好相等，但门槛必须落在样本上：按启用家数断言，抬头口径一变（换成任意一批行）
    这个断言还会照样通过，等于没钉住任何东西。
    """
    from api.fusion import news_flow

    service = news_flow.NewsFlowService()
    payload = service.sentiment(demo=True)

    sample_keys = {str(row.get("platform") or "") for row in service.rows(demo=True)} - {""}
    assert payload["analyst_input"].startswith(f"## {len(sample_keys)} 平台新闻舆情摘要")
    assert "情绪指数" in payload["analyst_input"]
    assert payload["sentiment_index"]["status"] == "ok"
    assert payload["market_sentiment"]["status"] == "unavailable"
    assert payload["market_sentiment"]["fear_greed"] is None
