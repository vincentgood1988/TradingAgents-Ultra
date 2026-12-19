"""高置信告警验收：7 类规则、置信度门控、等级映射与「只落站内、不外发」。"""

from __future__ import annotations

from fusion.news import alert

EXPECTED_TYPES = {
    "heat_surge",
    "rank_change",
    "sentiment_extreme",
    "flow_peak",
    "flow_decline",
    "viral_spread",
    "news_stance",
}


class FakeRouter:
    """假通知路由：记录投递次数，不发出任何网络请求。"""

    def __init__(self, enabled_channels=()):
        self._enabled = list(enabled_channels)
        self.sent = []

    @property
    def enabled_channels(self):
        return list(self._enabled)

    def send(self, title, content, channels=None):
        self.sent.append((title, content))
        return {name: True for name in self._enabled}


def _topic(name, heat=50.0, rank=1, platforms=2, sentiment=0.0):
    return {
        "topic": name,
        "heat": heat,
        "rank": rank,
        "freq": 10,
        "platform_count": platforms,
        "sentiment": sentiment,
        "weighted_heat": 10.0,
    }


def test_alert_types_are_exactly_the_seven_rules():
    assert set(alert.ALERT_TYPES) == EXPECTED_TYPES
    assert len(alert.ALERT_TYPES) == 7


def test_level_mapping_and_gate_constant():
    assert alert.level_of(0.60) == "info"
    assert alert.level_of(0.75) == "warning"
    assert alert.level_of(0.90) == "danger"
    assert alert.CONFIDENCE_GATE == 0.6


def test_heat_surge_and_flow_decline_compare_with_previous_snapshot():
    current = [_topic("消费", heat=85.0, rank=1, platforms=6, sentiment=0.1)]
    previous = [_topic("消费", heat=40.0, rank=6, platforms=2, sentiment=0.1)]
    alerts = alert.build_alerts(current, previous, created_at="2026-01-02T00:00:00+00:00")
    kinds = {item["alert_type"] for item in alerts}
    assert {"heat_surge", "rank_change"} <= kinds
    surge = next(item for item in alerts if item["alert_type"] == "heat_surge")
    assert surge["label"] == "热度飙升"
    assert surge["level"] in ("warning", "danger")
    assert surge["created_at"] == "2026-01-02T00:00:00+00:00"

    declined = alert.build_alerts(
        [_topic("光伏", heat=20.0)],
        [_topic("光伏", heat=80.0)],
    )
    assert {item["alert_type"] for item in declined} == {"flow_decline"}


def test_each_of_the_seven_rules_can_fire():
    cases = {
        "heat_surge": ([_topic("消费", heat=85.0, rank=1)], [_topic("消费", heat=40.0, rank=1)]),
        "rank_change": ([_topic("半导体", heat=85.0, rank=1)], [_topic("半导体", heat=85.0, rank=8)]),
        "sentiment_extreme": ([_topic("新能源", heat=20.0, sentiment=0.95, platforms=2)], []),
        "flow_peak": ([_topic("白酒", heat=90.0, platforms=6)], []),
        "flow_decline": ([_topic("光伏", heat=20.0)], [_topic("光伏", heat=80.0)]),
        "viral_spread": ([_topic("人工智能", heat=60.0, platforms=6)], [_topic("人工智能", heat=40.0, platforms=2)]),
        "news_stance": ([_topic("医药", heat=20.0, sentiment=0.65, platforms=2)], []),
    }
    assert set(cases) == EXPECTED_TYPES
    for expected, (current, previous) in cases.items():
        alerts = alert.build_alerts(current, previous)
        assert expected in {item["alert_type"] for item in alerts}, expected


def test_viral_spread_and_flow_peak_use_platform_coverage():
    alerts = alert.build_alerts(
        [_topic("人工智能", heat=85.0, platforms=8, sentiment=0.0)],
        [_topic("人工智能", heat=60.0, platforms=3, sentiment=0.0)],
    )
    kinds = {item["alert_type"] for item in alerts}
    assert {"flow_peak", "viral_spread"} <= kinds


def test_sentiment_rules_need_extreme_values():
    alerts = alert.build_alerts([_topic("新能源", sentiment=0.9, platforms=3)])
    kinds = {item["alert_type"] for item in alerts}
    assert {"sentiment_extreme", "news_stance"} <= kinds
    calm = alert.build_alerts([_topic("新能源", sentiment=0.3, platforms=3)])
    assert "sentiment_extreme" not in {item["alert_type"] for item in calm}


def test_confidence_gate_drops_weak_hits():
    weak = alert.build_alerts([_topic("银行", sentiment=0.8, platforms=2)], gate=0.99)
    assert weak == []


def test_alerts_are_sorted_by_confidence_desc():
    alerts = alert.build_alerts(
        [_topic("半导体", heat=90.0, platforms=9, sentiment=0.95), _topic("汽车", sentiment=0.75, platforms=2)],
        [_topic("半导体", heat=30.0, platforms=2, sentiment=0.95), _topic("汽车", sentiment=0.75, platforms=2)],
    )
    confidences = [item["confidence"] for item in alerts]
    assert confidences == sorted(confidences, reverse=True)
    assert all(0.6 <= value <= alert.CONFIDENCE_CEILING for value in confidences)


def test_store_and_load_alerts_roundtrip():
    alerts = alert.build_alerts([_topic("医药", sentiment=0.9, platforms=3)], created_at="2026-01-02T00:00:00+00:00")
    assert alert.store_alerts(alerts) == len(alerts)
    loaded = alert.load_alerts()
    assert len(loaded) == len(alerts)
    assert loaded[0]["label"] == alert.ALERT_TYPES[loaded[0]["alert_type"]]
    assert loaded[0]["channels"] == [alert.INAPP_LABEL]


def test_push_without_enabled_channels_sends_nothing():
    router = FakeRouter()
    alerts = alert.build_alerts([_topic("军工", sentiment=0.9, platforms=3)], created_at="2026-01-02T00:00:00+00:00")
    result = alert.push_alerts(alerts, router=router)
    assert router.sent == []
    assert result["channels"] == [alert.INAPP_LABEL]
    assert result["pushed"] == 0
    assert all(item["pushed_at"] is None for item in result["alerts"])


def test_push_never_sends_even_when_channels_are_enabled():
    """新闻只落站内：通道全开着也不发信（裁定第 6 行：仅监控私发）。

    甲口径「三类都私发」已按裁定改成「仅监控私发」——新闻是系统级触发、没有 ``user_id``，
    没有「发给谁」的答案。这条用例因此由「只发这四个通道」改为「一个通道都不发」，
    并要求事件照常落库（只关推送不等于不落库）。
    """
    router = FakeRouter(enabled_channels=["wecom", "feishu"])
    alerts = alert.build_alerts([_topic("军工", sentiment=0.9, platforms=3)], created_at="2026-01-02T00:00:00+00:00")
    result = alert.push_alerts(alerts, router=router)
    assert router.sent == []
    assert result["channels"] == [alert.INAPP_LABEL]
    assert result["pushed"] == 0
    assert all(item["pushed_at"] is None for item in result["alerts"])
    assert all(item["channels"] == [] for item in result["alerts"])
    stored = alert.load_alerts(created_at="2026-01-02T00:00:00+00:00")
    assert len(stored) == len(alerts)


def test_channel_labels_fall_back_to_inapp():
    assert alert.channel_labels([]) == [alert.INAPP_LABEL]
    assert alert.channel_labels(["unknown"]) == [alert.INAPP_LABEL]
    assert alert.channel_labels(["email"]) == ["邮件"]
