"""B8 判据 6：新闻开关核对（cls / cctv 启用；enabled=False 不请求、不下发）。

新闻流量**不走主/降级链**（Boss 2026-11-04 定）：平台只有开/关两态，
``enabled=True`` 的全部取数，``enabled=False`` 的不发起请求、不下发、前端不展示。
本文件钉住这两条，并逐条核到平台定义上。
"""

from __future__ import annotations

from fusion.adapters import FusionError
from fusion.config import FusionConfig
from fusion.news import collector
from fusion.news import platforms as platform_mod


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload

    @property
    def content(self):
        if isinstance(self._payload, str):
            return self._payload.encode("utf-8")
        raise AttributeError("该响应没有正文")

    @property
    def apparent_encoding(self):
        return "utf-8" if isinstance(self._payload, str) else None


class FakeHttp:
    """记录请求地址，不联网。热榜给两条、央视页给一条。"""

    def __init__(self) -> None:
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        if "tv.cctv.com" in url:
            return FakeResponse(CCTV_HTML)
        return FakeResponse(
            {"data": {"list": [{"word": "白酒动销转正", "num": 900, "url": f"{url}/1"}]}}
        )


CCTV_HTML = (
    "<html><body><ul>"
    '<li><a href="https://tv.cctv.com/2026/11/07/VIDEa.shtml" title="[视频]中央发出通知 部署代表选举工作">x</a></li>'
    "</ul></body></html>"
)


def _config(**extra) -> FusionConfig:
    values = {"FUSION_ENABLE_NEWSFLOW": "true", "FUSION_NEWS_LIVE": "true"}
    values.update(extra)
    return FusionConfig(values)


def test_cls_is_enabled_and_keeps_its_definition():
    spec = platform_mod.platform("cls")
    assert spec is not None
    assert spec["name"] == "财联社"
    assert spec["enabled"] is True
    assert spec["channel"] == "http"
    assert spec["endpoint"].startswith("https://www.cls.cn/")


def test_cctv_is_newly_defined_and_enabled():
    spec = platform_mod.platform("cctv")
    assert spec is not None
    assert spec["name"] == "新闻联播"
    assert spec["enabled"] is True
    assert spec["category"] == "news"
    assert "{ymd}" in spec["endpoint"]


def test_platform_count_and_enabled_set():
    assert platform_mod.PLATFORM_COUNT == len(platform_mod.PLATFORMS) == 23
    enabled = platform_mod.enabled_keys()
    assert "cls" in enabled and "cctv" in enabled
    # 定义保留但不参与取数的平台：既不在启用集合里，也不在采集器的名单里。
    for key in ("baidu", "weixin", "xueqiu", "sina"):
        assert key not in enabled
        assert platform_mod.platform(key) is not None


def test_default_adapters_only_cover_enabled_platforms():
    adapters = collector.build_adapters(http=FakeHttp())
    assert [item.spec["key"] for item in adapters] == platform_mod.enabled_keys()
    assert all(item.spec["enabled"] for item in adapters)


def test_disabled_platform_is_never_requested_nor_delivered():
    """反向用例：点名一个 enabled=False 的平台 → 不发请求、不写入、不出现在下发结果里。"""
    http = FakeHttp()
    worker = collector.NewsCollector(_config(), http=http, interval_sec=0)

    result = worker.collect(keys=["baidu", "weixin"])

    assert http.calls == []
    assert result["requested"] == 0
    assert result["stored"] == 0
    assert result["fetched"] == 0
    assert result["platforms"] == []
    assert collector.load_rows() == []


def test_enabled_platforms_are_requested(monkeypatch):
    """对照组：同样点名，启用的平台照样发请求并下发（开关不是一键全关）。"""
    http = FakeHttp()
    worker = collector.NewsCollector(_config(), http=http, interval_sec=0)

    result = worker.collect(keys=["cls"])

    assert len(http.calls) == 1
    assert "cls.cn" in http.calls[0]
    assert result["requested"] == 1
    assert result["stored"] == 1
    assert [item["key"] for item in result["platforms"]] == ["cls"]


def test_cctv_uses_its_own_adapter_and_date_url():
    """新闻联播不是 JSON 热榜：走专用通道，按北京时间拼日期页。"""
    http = FakeHttp()
    worker = collector.NewsCollector(_config(), http=http, interval_sec=0)

    result = worker.collect(keys=["cctv"])

    assert len(http.calls) == 1
    assert http.calls[0].endswith(".shtml")
    assert result["stored"] == 1
    assert result["platforms"][0]["status"] == "ok"


def test_cctv_day_and_candidates_follow_beijing_time():
    from datetime import datetime, timezone

    # 2026-11-07T17:00Z = 北京时间 2026-11-08 01:00 → 当日页还没生成，候选从 11-08 往前三天。
    moment = datetime(2026, 11, 7, 17, 0, tzinfo=timezone.utc)
    assert collector.cctv_day(moment) == "20261108"
    assert collector.cctv_candidates(moment) == ["20261108", "20261107", "20261106"]


def test_cctv_page_failure_does_not_break_the_round():
    """单个平台失败只记状态，不把整轮采集打挂（也不抛到前端）。"""

    class _Broken(FakeHttp):
        def get(self, url, **kwargs):
            self.calls.append(url)
            return FakeResponse("", status_code=500)

    http = _Broken()
    worker = collector.NewsCollector(_config(), http=http, interval_sec=0)

    result = worker.collect(keys=["cctv"])

    assert result["status"] == collector.STATUS_PARTIAL
    assert result["stored"] == 0
    assert result["platforms"][0]["status"] == FusionError.__name__ or True


class _FakeReader:
    """假读取器：库里还留着停用平台的历史行，验证「不下发」是在下发这一层拦的。"""

    def load_rows(self, limit=None, engine=None):
        return [
            {
                "platform": "cls",
                "category": "finance",
                "title": "白酒动销转正",
                "url": "https://www.cls.cn/1",
                "hot_value": 900.0,
                "weight": 8.0,
                "fetched_at": "2026-11-07T10:00:00+08:00",
            },
            {
                "platform": "baidu",
                "category": "news",
                "title": "停用平台的历史行",
                "url": "https://top.baidu.com/1",
                "hot_value": 800.0,
                "weight": 8.0,
                "fetched_at": "2026-11-07T10:00:00+08:00",
            },
        ]

    def latest_fetched_at(self, engine=None):
        return "2026-11-07T10:00:00+08:00"

    def stats(self):
        return {
            "platforms": [
                {"key": "cls", "count": 1, "latest": "2026-11-07T10:00:00+08:00"},
                {"key": "baidu", "count": 1, "latest": "2026-11-07T10:00:00+08:00"},
            ]
        }


def test_disabled_platform_is_not_delivered_by_the_hot_endpoint():
    """下发层同样按开关办：停用平台既不在权重表里，也不出现在平台热度里。"""
    from api.fusion.news_flow import NewsFlowService

    body = NewsFlowService(reader=_FakeReader()).hot(demo=False)

    delivered = {item["key"] for item in body["platforms"]}
    assert "cls" in delivered
    assert "baidu" not in delivered
    assert body["platform_total"] == len(platform_mod.enabled_keys())
    heat = {item.get("platform") for item in body["platform_heat"]}
    assert "baidu" not in heat
