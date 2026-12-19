"""盯盘告警：事件落库、四通道推送、冷却节流、持仓联动与自动执行判定。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from fusion.monitor import alert, condition


class _Router:
    """记录推送次数的假通知路由：通道开关由 ``channels`` 决定。"""

    def __init__(self, channels=("email",), result=True):
        self.calls = []
        self._channels = list(channels)
        self._result = result

    @property
    def enabled_channels(self):
        return list(self._channels)

    def send(self, title, content, channels=None, recipient=None):
        self.calls.append({"title": title, "content": content, "recipient": recipient})
        return {name: self._result for name in self._channels}


def _users_table(engine, rows):
    """在事件库同一台引擎上建一张最小的 ``users`` 表：邮件收件人取自 ``email`` 这一列。"""
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, email VARCHAR(255))"))
        for user_id, email in rows:
            conn.execute(
                text("INSERT INTO users (id, email) VALUES (:id, :email)"),
                {"id": user_id, "email": email},
            )


@pytest.fixture(autouse=True)
def alert_users(monitor_engine):
    """每个用例都备好 ``users``：``u1`` 填了邮箱，``u-blank`` 填的是空串（等同于没填）。"""
    _users_table(monitor_engine, [("u1", "trader@example.com"), ("u-blank", "")])


def _watch(**overrides):
    item = {
        "id": 7,
        "user_id": "u1",
        "symbol": "600519",
        "entry_low": 1880.0,
        "entry_high": 1920.0,
        "take_profit": 2080.0,
        "stop_loss": 1860.0,
        "auto_execute": 0,
        "conditions": condition.default_conditions(),
        "last_notified_at": None,
    }
    item.update(overrides)
    return item


def _quote(price=1932.0, change_pct=1.68, volume_ratio=1.9):
    return {
        "price": price,
        "change_pct": change_pct,
        "volume_ratio": volume_ratio,
        "turnover_rate": 3.42,
        "high": 1946.0,
        "low": 1898.0,
    }


def _hits(price=1932.0, change_pct=1.68, volume_ratio=1.9):
    return condition.evaluate(_watch(), _quote(price, change_pct, volume_ratio)).hits


def test_custom_price_labels_registered():
    assert alert.TRIGGER_LABEL["custom_price_1"] == "自定义价格1 触及"
    assert alert.TRIGGER_LABEL["custom_price_2"] == "自定义价格2 触及"
    assert alert.TRIGGER_LABEL["custom_price_3"] == "自定义价格3 触及"


def test_record_events_writes_custom_price_event_with_its_label(monitor_engine):
    settings = condition.default_conditions()
    settings["custom_price_1"] = 1900.0
    watch = _watch(conditions=settings)
    quote = _quote(price=1900.0, change_pct=0.4)
    hits = [
        hit
        for hit in condition.evaluate(watch, quote, last_price=1890.0).hits
        if hit.code == "custom_price_1"
    ]
    assert hits
    outcome = alert.record_events("u1", watch, hits, quote, router=_Router(()), engine=monitor_engine)
    assert outcome["events"][0]["trigger_type"] == "custom_price_1"
    assert outcome["events"][0]["trigger_type_label"] == "自定义价格1 触及"
    assert outcome["events"][0]["level"] == "warning"
    stored = alert.list_events("u1", engine=monitor_engine)[0]
    assert stored["trigger_type_label"] == "自定义价格1 触及"
    assert stored["level"] == "warning"


def test_record_events_writes_rows_and_pushes_once(monitor_engine):
    router = _Router()
    outcome = alert.record_events("u1", _watch(), _hits(), _quote(), router=router, engine=monitor_engine)
    assert len(outcome["events"]) == len(outcome["event_ids"])
    assert outcome["notified"] is True
    assert router.calls and "600519" in router.calls[0]["title"]
    rows = alert.list_events("u1", engine=monitor_engine)
    assert rows and rows[0]["notified"] is True
    assert rows[0]["channels"] == ["email"]
    assert "仅供研究参考" in rows[0]["ai_note"]


def test_push_recipient_is_the_users_own_email(monitor_engine):
    """有邮箱的用户：收件人就是他自己的邮箱，不是运营端配置里的默认收件人列表。"""
    router = _Router()
    alert.record_events("u1", _watch(), _hits(), _quote(), router=router, engine=monitor_engine)
    assert [call["recipient"] for call in router.calls] == ["trader@example.com"]


def test_user_without_email_gets_no_email_push(monitor_engine):
    """开了邮件通知但没填邮箱：邮件通道不进气，一轮 tick 0 次发信（不落运营全局收件箱）。

    两种「没填」都验：库里这一列是空串，以及这个用户在库里根本没有行。
    """
    for user_id in ("u-blank", "u-missing"):
        router = _Router(("email",))
        outcome = alert.record_events(
            user_id, _watch(), _hits(), _quote(), router=router, engine=monitor_engine
        )
        assert router.calls == [], user_id
        assert outcome["channels"] == {}, user_id
        assert outcome["notified"] is False, user_id


def test_no_channel_configured_sends_nothing(monitor_engine):
    router = _Router(channels=())
    outcome = alert.record_events("u1", _watch(), _hits(), _quote(), router=router, engine=monitor_engine)
    assert router.calls == []
    assert outcome["notified"] is False
    assert outcome["channels"] == {}
    assert alert.list_events("u1", engine=monitor_engine)[0]["channels"] == []


def test_cooldown_suppresses_second_push(monitor_engine):
    router = _Router()
    now = datetime(2026, 10, 22, 2, 0, tzinfo=timezone.utc)
    first = alert.record_events("u1", _watch(), _hits(), _quote(), router=router, now=now, engine=monitor_engine)
    assert first["throttled"] is False
    warm = _watch(last_notified_at=now.isoformat())
    second = alert.record_events(
        "u1", warm, _hits(), _quote(), router=router, now=now + timedelta(minutes=5), engine=monitor_engine
    )
    assert second["throttled"] is True
    assert len(router.calls) == 1
    later = alert.record_events(
        "u1", warm, _hits(), _quote(), router=router, now=now + timedelta(minutes=31), engine=monitor_engine
    )
    assert later["throttled"] is False
    assert len(router.calls) == 2


def test_cooldown_zero_never_throttles():
    stamp = datetime(2026, 10, 22, 2, 0, tzinfo=timezone.utc).isoformat()
    settings = condition.default_conditions()
    settings["cooldown_minutes"] = 0
    assert alert.cooldown_remaining(_watch(last_notified_at=stamp, conditions=settings)) == 0.0


def test_position_ref_links_base_holdings(monitor_engine, monkeypatch):
    monkeypatch.setattr(
        alert,
        "base_positions",
        lambda user_id, engine=None: [
            {"symbol": "600519.SH", "security_name": "贵州茅台", "current_position": 100, "average_cost": 1800.0}
        ],
    )
    outcome = alert.record_events("u1", _watch(), _hits(), _quote(), router=_Router(()), engine=monitor_engine)
    event_id = outcome["event_ids"][0]
    stored = [row for row in alert.list_events("u1", engine=monitor_engine) if row["id"] == event_id][0]
    assert stored["position_ref"]["symbol"] == "600519"
    assert stored["position_ref"]["page"] == "/portfolio"


def test_position_ref_none_when_not_held(monitor_engine, monkeypatch):
    monkeypatch.setattr(alert, "base_positions", lambda user_id, engine=None: [])
    outcome = alert.record_events("u1", _watch(), _hits(), _quote(), router=_Router(()), engine=monitor_engine)
    assert outcome["events"]
    assert alert.position_ref("u1", "600519") is None


def test_auto_execute_stays_off_by_default(monitor_engine):
    outcome = alert.record_events("u1", _watch(), _hits(), _quote(), router=_Router(()), engine=monitor_engine)
    row = alert.list_events("u1", engine=monitor_engine)[0]
    assert row["auto_execute"] is False
    # B3c 口径反转（Boss 2026-10-24 定：用户可见文案不得含后端环境变量名）。
    # 本用例由『断言变量名存在』反转为『断言原因语义存在 + 变量名不存在』，强度不低于原断言。
    assert "自动执行" in row["auto_note"] and "未开启" in row["auto_note"]
    assert "FUSION_" not in row["auto_note"]
    assert outcome["events"]


def test_auto_execute_gate_needs_both_switches(monitor_engine):
    watch = _watch(auto_execute=1)
    single = alert.gate_decision(watch, auto_execute_enabled=False)
    assert single["allowed"] is False
    both = alert.gate_decision(watch, auto_execute_enabled=True)
    assert both["allowed"] is True
    assert "实盘通道" in both["reason"]


def test_rule_note_reports_facts_only():
    hit = _hits(price=1932.0, change_pct=3.6)[0]
    note = alert.rule_note(hit, _quote(price=1932.0, change_pct=3.6))
    assert "当日涨跌 +3.60%" in note
    assert "分位" in note
    assert "不构成投资建议" in note


def test_list_events_filters_and_limits(monitor_engine):
    for symbol in ("600519", "300750"):
        alert.record_events(
            "u1",
            _watch(symbol=symbol),
            _hits(),
            _quote(),
            router=_Router(()),
            now=datetime(2026, 10, 22, 2, 0, tzinfo=timezone.utc),
            engine=monitor_engine,
        )
    assert len(alert.list_events("u1", engine=monitor_engine)) == 2
    only = alert.list_events("u1", symbol="300750", engine=monitor_engine)
    assert [row["symbol"] for row in only] == ["300750"]
    assert len(alert.list_events("u1", limit=1, engine=monitor_engine)) == 1


def test_purge_old_removes_stale_rows(monitor_engine):
    alert.record_events(
        "u1",
        _watch(),
        _hits(),
        _quote(),
        router=_Router(()),
        now=datetime(2026, 1, 1, tzinfo=timezone.utc),
        engine=monitor_engine,
    )
    assert alert.purge_old(days=90, engine=monitor_engine, now=datetime(2026, 10, 22, tzinfo=timezone.utc)) == 1
    assert alert.list_events("u1", engine=monitor_engine) == []


def test_parse_time_handles_iso_and_garbage():
    assert alert.parse_time("2026-10-22T02:00:00+00:00").year == 2026
    assert alert.parse_time("2026-10-22T02:00:00Z").tzinfo is not None
    assert alert.parse_time("not-a-time") is None
    assert alert.parse_time(None) is None
