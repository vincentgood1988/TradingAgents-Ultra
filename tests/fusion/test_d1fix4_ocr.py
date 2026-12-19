"""D1-FIX4：4 条 OCR 意见逐条定性的回归用例。

每条用例钉一条意见：判为真问题的那几条，用例在修好之前的代码上跑必须红；
判为误报的那条，用例钉住「两条路径本来就该各走各的」这个契约，防止后人再把它们
改成一个样子。
"""

from __future__ import annotations

import importlib
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

health_router = importlib.import_module("api.fusion.router")

from api.fusion import news_flow  # noqa: E402


# ---------------------------------------------------------------------------
# 公共替身
# ---------------------------------------------------------------------------

class _OnePlatformReader:
    """新闻原文读端替身：只给一个平台的行，与「启用中的平台表」刻意不同。"""

    def __init__(self, platform: str = "cls", count: int = 3) -> None:
        self.platform = platform
        self.count = count

    def load_rows(self, limit: int, engine: Any = None) -> List[Dict[str, Any]]:
        return [
            {
                "platform": self.platform,
                "title": f"主力净流入第 {index} 条，板块上涨",
                "hot_value": 900 - index,
                "fetched_at": "2026-11-07T09:00:00",
            }
            for index in range(self.count)
        ]

    def latest_fetched_at(self, engine: Any = None) -> str:
        return "2026-11-07T09:00:00"


class _FixedLoader:
    """注入的取数替身：返回固定读数，并记下有没有被调用。"""

    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.calls = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        return self.payload


# ---------------------------------------------------------------------------
# 条目 1：抬头口径按样本行算，不按启用中的平台定义算
# ---------------------------------------------------------------------------

def test_item_01_endpoint_header_counts_the_platforms_in_the_sample(monkeypatch):
    """只存了一个平台的原文：抬头必须写「1 平台」，不能写启用表里的家数。"""
    from fusion.news import platforms as news_platforms
    from fusion.news import sentiment as sentiment_mod

    enabled = len(news_platforms.enabled_keys())
    assert enabled > 1, "启用表只有一个平台时两边读数相等，这条用例分不出两种口径"
    # 现场路径会先用默认取数口子拼一份市场块；这里只验抬头口径，那一段换成占位。
    monkeypatch.setattr(
        sentiment_mod,
        "market_sentiment",
        lambda enabled=None, **kwargs: {"status": "unavailable", "reason": "placeholder"},
    )

    service = news_flow.NewsFlowService(reader=_OnePlatformReader())
    payload = service.sentiment()

    assert payload["computed_live"] is True, "没有快照时必须走现场计算"
    assert payload["analyst_input"].startswith("## 1 平台新闻舆情摘要（样本 3 条）")
    assert payload["analyst_input"].splitlines()[0] != f"## {enabled} 平台新闻舆情摘要（样本 3 条）"


def test_item_01_demo_header_agrees_with_the_demo_sample():
    """样例路径：抬头家数与样例行里的平台数一致（两边同源，不许各算一套）。"""
    service = news_flow.NewsFlowService()
    payload = service.sentiment(demo=True)

    sample_keys = {str(row.get("platform") or "") for row in service.rows(demo=True)} - {""}
    assert payload["analyst_input"].startswith(f"## {len(sample_keys)} 平台新闻舆情摘要")


# ---------------------------------------------------------------------------
# 条目 2：记账与请求分属两把锁，串行不变
# ---------------------------------------------------------------------------

class _LockProbeHttp:
    """在请求内部探两把锁：串行锁此刻应被占着，记账锁此刻应是空的。"""

    def __init__(self, holder: List[Any]) -> None:
        self._holder = holder
        self.pace_locked_inside = None
        self.book_lock_free_inside = None
        self.calls_seen_inside = None

    def get(self, url: str, params=None, headers=None, timeout=None, **kwargs):
        channel = self._holder[0]
        self.pace_locked_inside = channel._pace_lock.locked()
        acquired = channel._book_lock.acquire(blocking=False)
        if acquired:
            channel._book_lock.release()
        self.book_lock_free_inside = acquired
        self.calls_seen_inside = channel.stats()["calls"]
        return SimpleNamespace(status_code=200, text="{}")


def test_item_02_the_bookkeeping_lock_is_free_while_the_request_is_in_flight():
    """请求在途时串行锁被占着、记账锁必须是空的：记账不许跨网络。"""
    from fusion.adapters.eastmoney import EastmoneyChannel

    holder: List[Any] = []
    http = _LockProbeHttp(holder)
    channel = EastmoneyChannel(http=http, interval=0.0, jitter=0.0)
    holder.append(channel)

    channel.get("https://datacenter-web.eastmoney.com/api/data/v1/get")

    assert http.pace_locked_inside is True, "串行锁必须在整段请求期间占着"
    assert http.book_lock_free_inside is True, "记账锁被网络请求占着，记账与请求没拆开"
    assert http.calls_seen_inside == 1, "这一笔要在发请求之前就记进快照"


def test_item_02_concurrent_calls_still_have_one_request_in_flight():
    """串行是设计契约：拆锁不许让两个请求同时在途。"""

    class _SlowHttp:
        def __init__(self) -> None:
            self.inflight = 0
            self.peak = 0
            self._guard = threading.Lock()

        def get(self, url: str, **kwargs):
            with self._guard:
                self.inflight += 1
                self.peak = max(self.peak, self.inflight)
            time.sleep(0.01)
            with self._guard:
                self.inflight -= 1
            return SimpleNamespace(status_code=200, text="{}")

    from fusion.adapters.eastmoney import EastmoneyChannel

    http = _SlowHttp()
    channel = EastmoneyChannel(http=http, interval=0.02, jitter=0.0)
    workers = [
        threading.Thread(target=channel.get, args=("https://example.invalid/x",))
        for _ in range(4)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    assert http.peak == 1
    assert channel.stats()["calls"] == 4


def test_item_02_wait_and_stats_read_the_same_published_snapshot():
    """读侧一致：等待间隔与读数都按同一份快照的最后一次起点算。"""
    from fusion.adapters.eastmoney import EastmoneyChannel

    clock = [1000.0]
    channel = EastmoneyChannel(
        http=SimpleNamespace(get=lambda *a, **k: SimpleNamespace(status_code=200, text="{}")),
        interval=2.0,
        jitter=0.0,
        sleep=lambda seconds: None,
        clock=lambda: clock[0],
    )
    channel.get("https://example.invalid/1")
    clock[0] += 0.5

    published = channel._view
    assert published[0] == 1 and published[1] == (1000.0,), "快照没跟上这一笔"
    assert channel.stats()["calls"] == 1
    assert channel.wait_seconds() == pytest.approx(1.5)


# ---------------------------------------------------------------------------
# 条目 3：链事实必须属于当前主源，读取面与写入面同一集合
# ---------------------------------------------------------------------------

from fusion.adapters import DEFAULT_CHAINS, SourceChain, build_chain, remember_degraded  # noqa: E402
from fusion.config import get_config  # noqa: E402


class _HealthyProbe:
    """健康检查用的探针：只报 enabled，绝不取数。"""

    def __init__(self, name: str) -> None:
        self.name = name

    def health(self) -> Dict[str, Any]:
        return {"enabled": True}


class _StubRegistry:
    def __init__(self, mapping: Dict[str, List[Any]]) -> None:
        self._mapping = mapping

    def list_for_module(self, module: str) -> List[Any]:
        return list(self._mapping.get(module, []))

    def list_names(self) -> List[str]:
        return sorted(item.name for items in self._mapping.values() for item in items)


def _health_body(monkeypatch) -> Dict[str, Any]:
    """跑一次 /health：适配器全绿、W1 数据源一个都没配，判定只看链事实。"""
    from tradingagents.dataflows.providers.registry import set_credential_reader

    set_credential_reader(None)
    for key in ("FUSION_TDX_ENDPOINT", "FUSION_TUSHARE_TOKEN", "FUSION_WENCAI_COOKIE"):
        monkeypatch.delenv(key, raising=False)
    mapping = {
        module: [_HealthyProbe(f"{module}_probe")] for module in get_config().module_states()
    }
    monkeypatch.setattr(health_router, "get_default_registry", lambda: _StubRegistry(mapping))
    app = FastAPI()
    app.include_router(health_router.router)
    return TestClient(app).get("/v1/fusion/health").json()


def test_item_03_a_fact_from_another_primary_is_not_reported_as_health(monkeypatch):
    """旧主源留下的降级事实不许算到当前链头上：报未知，不报降级。"""
    stale = SourceChain(module="longhubang", primary="lhb_tushare", fallbacks=("lhb_akshare",))
    assert build_chain("longhubang").primary != stale.primary, "两条主源必须不同才分得出口径"
    remember_degraded(stale, source_used="lhb_akshare")

    body = _health_body(monkeypatch)

    entry = body["modules"]["longhubang"]
    assert entry["primary_ok"] is None, "另一个主源的事实不能算成当前链的读数"
    assert entry["fallback_in_use"] is False
    assert entry["last_source"] == ""
    assert body["status"] == "ok"


def test_item_03_a_fact_from_the_current_primary_is_reported(monkeypatch):
    """对照组：主源对得上时照旧报降级，判定不因上一条而失灵。"""
    current = build_chain("longhubang")
    remember_degraded(current, source_used="lhb_akshare")

    body = _health_body(monkeypatch)

    entry = body["modules"]["longhubang"]
    assert entry["primary_ok"] is False
    assert entry["fallback_in_use"] is True
    assert body["status"] == "degraded"


def test_item_03_modules_outside_the_chain_table_carry_no_chain_facts(monkeypatch):
    """读取面限定在写入面之内：没有链的模块条目里不出现这几项。"""
    current = build_chain("longhubang")
    remember_degraded(current, source_used="lhb_akshare")

    body = _health_body(monkeypatch)

    for module, entry in body["modules"].items():
        if module in DEFAULT_CHAINS:
            continue
        assert "primary_ok" not in entry, f"{module} 没有链，却带了链事实"
        assert "source_chain" not in entry, f"{module} 没有链，却带了链描述"


# ---------------------------------------------------------------------------
# 条目 4：快照路径逐字回放、现场路径才走注入
# ---------------------------------------------------------------------------

def _stored_body(market_block: Dict[str, Any]) -> Dict[str, Any]:
    rows = _OnePlatformReader(count=2).load_rows(0)
    return {
        "as_of": "2026-11-07T09:00:00",
        "status": "ok",
        "demo": False,
        "news": {"score": 0.0, "label": "中性", "bullish": 0, "bearish": 0, "neutral": 2},
        "sentiment_index": {"index": 50.0, "label": "中性", "status": "ok"},
        "analyst_input": "## 1 平台新闻舆情摘要（样本 2 条）",
        "market_sentiment": market_block,
        "categories": [],
        "items": rows,
        "total_items": len(rows),
    }


def test_item_04_the_snapshot_path_replays_the_stored_market_block(
    isolated_news_engine, blocked_network_calls
):
    """有快照时整份回放：市场块用存下来的那一份，注入的取数函数一次都不许被调。"""
    from fusion.news import scheduler as news_scheduler

    stored_block = {"status": "ok", "reason": "stored", "fear_greed": 61, "ar": 120.0}
    assert news_scheduler.record_sentiment_snapshot(_stored_body(stored_block)) is not None

    index = _FixedLoader({"status": "ok", "reason": "injected", "fear_greed": 7})
    bars = _FixedLoader([])
    payload = news_flow.NewsFlowService(index_loader=index, bar_loader=bars).sentiment()

    assert payload["computed_live"] is False
    assert payload["market_sentiment"] == stored_block, "快照路径重算了市场块"
    assert index.calls == 0 and bars.calls == 0, "读快照回头去问了行情源"
    assert blocked_network_calls == [], "读快照不该发任何外部请求"


def test_item_04_the_live_path_takes_the_market_block_from_the_injected_loader(
    isolated_news_engine, blocked_network_calls, monkeypatch
):
    """没有快照时走注入：市场块来自注入的那份，不是默认实采。"""
    from fusion.news import sentiment as sentiment_mod

    # 现场路径会先用默认取数口子拼一份市场块，再被注入的这份覆盖。默认那一段在这里
    # 换成占位，用例只验「注入覆盖生效」，不去碰真实行情源。
    monkeypatch.setattr(
        sentiment_mod,
        "market_sentiment",
        lambda enabled=None, **kwargs: {"status": "unavailable", "reason": "placeholder"},
    )
    index = _FixedLoader(
        {
            "index_code": "000001",
            "index_name": "上证指数",
            "index_value": 3200.0,
            "index_pct": 0.8,
            "advancers": 3000,
            "decliners": 2000,
            "unchanged": 100,
            "total": 5100,
            "advance_ratio": 0.5882,
            "breadth_label": "涨多跌少",
        }
    )
    bars = _FixedLoader([])
    service = news_flow.NewsFlowService(
        reader=_OnePlatformReader(), index_loader=index, bar_loader=bars
    )

    payload = service.sentiment()

    assert payload["computed_live"] is True
    assert payload["market_sentiment"]["status"] == "ok"
    assert payload["market_sentiment"]["index_name"] == "上证指数"
    assert index.calls > 0, "现场计算没走注入的取数口子"
    assert blocked_network_calls == [], "注入之后不该再有外部请求"
