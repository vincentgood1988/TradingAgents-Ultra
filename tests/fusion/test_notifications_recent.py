"""站内通知中心读端点：``GET /v1/fusion/notifications/recent``。

验收要点（逐条对应用例）：

- 未登录 → 401；
- 只返回本人的事件（另一个用户的事件一条都看不到）；
- 只读：连读两次，库里行数一行不变；
- 倒序 + 条数上限，条数与 ``count`` 一致（前端抽屉的条目数就照这个数）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.fusion import notifications
from api.fusion.router import router as fusion_router
from fusion import db as fusion_db
from fusion.monitor import alert

#: 盯盘命中的最小样本：现价 1932 上穿了进场区间上沿（1920），至少产出两条命中。
WATCH = {
    "id": 11,
    "user_id": "user-a",
    "symbol": "600519",
    "entry_low": 1880.0,
    "entry_high": 1920.0,
    "take_profit": 2080.0,
    "stop_loss": 1860.0,
    "auto_execute": 0,
    "conditions": None,
    "last_notified_at": None,
}

QUOTE = {"price": 1932.0, "change_pct": 3.6, "volume_ratio": 2.1, "high": 1946.0, "low": 1898.0}


class _RecordingRouter:
    """假通知路由：只记调用，不发任何请求（本用例只关心落库与读回）。"""

    def __init__(self):
        self.calls = []

    @property
    def enabled_channels(self):
        return []

    def send(self, title, content, channels=None, recipient=None):
        self.calls.append({"title": title})
        return {}


def _hits():
    from fusion.monitor import condition

    return condition.evaluate(dict(WATCH), dict(QUOTE)).hits


def _record(user_id: str, watch_id: int = WATCH["id"]) -> None:
    """走真实写入路径落一轮事件：读端要读的就是它落下来的那些行。"""
    alert.record_events(
        user_id,
        dict(WATCH, id=watch_id, user_id=user_id),
        _hits(),
        dict(QUOTE),
        router=_RecordingRouter(),
    )


def _client(user_id: str = "user-a", with_user: bool = True) -> TestClient:
    app = FastAPI()
    app.include_router(fusion_router)
    if with_user:
        app.dependency_overrides[notifications.require_web_user] = lambda: SimpleNamespace(
            id=user_id, email="a@example.com"
        )
    return TestClient(app)


def _rows() -> int:
    rows = fusion_db.fetch_all("SELECT id FROM fusion_monitor_event")
    return len(rows)


@pytest.fixture(autouse=True)
def clean_events():
    """每条用例前后清空事件表，避免条数从别的用例带过来。"""
    alert.ensure_schema()
    fusion_db.execute("DELETE FROM fusion_monitor_event")
    yield
    fusion_db.execute("DELETE FROM fusion_monitor_event")


def test_unauthenticated_read_is_401():
    assert _client(with_user=False).get("/v1/fusion/notifications/recent").status_code == 401


def test_only_the_callers_own_events_are_returned():
    """两个用户各自落事件，读到的只有自己那份。"""
    _record("user-a", watch_id=11)
    _record("user-b", watch_id=22)

    body = _client("user-a").get("/v1/fusion/notifications/recent").json()
    assert body["count"] == len(body["events"]) > 0
    assert {item["id"] for item in body["events"]} <= {
        row["id"] for row in fusion_db.fetch_all("SELECT id FROM fusion_monitor_event WHERE user_id = 'user-a'")
    }
    # 另一个人那一条不在结果里
    other = _client("user-b").get("/v1/fusion/notifications/recent").json()
    assert {item["id"] for item in other["events"]}.isdisjoint({item["id"] for item in body["events"]})


def test_entries_carry_a_readable_title_body_and_level():
    _record("user-a")
    events = _client("user-a").get("/v1/fusion/notifications/recent").json()["events"]
    assert events
    for item in events:
        assert set(item) == {"id", "title", "body", "level", "at"}
        assert item["title"], "标题不能是空串"
        assert "600519" in item["title"]
        assert item["level"] in notifications.LEVELS


def test_limit_caps_the_list_and_count_matches():
    _record("user-a", watch_id=11)
    _record("user-a", watch_id=22)
    body = _client("user-a").get("/v1/fusion/notifications/recent?limit=1").json()
    assert body["count"] == 1 == len(body["events"])
    # 上限之外的取值由 FastAPI 自身的约束挡下（1..50）
    assert _client("user-a").get("/v1/fusion/notifications/recent?limit=0").status_code == 422
    assert _client("user-a").get("/v1/fusion/notifications/recent?limit=51").status_code == 422


def test_newest_event_comes_first():
    _record("user-a", watch_id=11)
    _record("user-a", watch_id=22)
    events = _client("user-a").get("/v1/fusion/notifications/recent").json()["events"]
    stamps = [item["at"] for item in events]
    assert stamps == sorted(stamps, reverse=True)


def test_reading_is_read_only():
    """连读两次：事件行一行不多、一行不少，返回体也不变。"""
    _record("user-a")
    before = _rows()
    client = _client("user-a")
    first = client.get("/v1/fusion/notifications/recent").json()
    second = client.get("/v1/fusion/notifications/recent").json()
    assert _rows() == before
    assert first == second
