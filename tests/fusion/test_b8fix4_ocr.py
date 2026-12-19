"""B8-FIX4：第四轮 OCR 6 条意见的逐条回归用例。

每条用例对应一条意见，名字带条目号。真问题那条在修好之前的代码上会红
（读数逐条写在 ``docs/B8-FIX4-OCR定性表.md``）；误报那条是口径锁，
pin 住登记文案写明的行为，防止「顺手换个读法」把既定口径改掉。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Mapping

import pytest
import requests

import fusion.config as config_module
from fusion.adapters import (
    ROLE_FALLBACK,
    ROLE_PRIMARY,
    FusionAdapter,
    FusionAdapterRegistry,
    FusionError,
    FusionErrorCode,
    SourceChain,
    module_state,
    run_chain,
)
from fusion.config import FusionConfig
from fusion.longhubang import fetch as lhb_fetch
from fusion.macro import official_api, scheduler as macro_scheduler
from fusion.news import collector
from fusion.news import platforms as platform_mod


def _patch_config(monkeypatch, **values: str) -> FusionConfig:
    """把进程级配置换成这份快照：非凭据键只认覆盖层，这里直接给快照更省事。"""
    config = FusionConfig(values)
    monkeypatch.setattr(config_module, "get_config", lambda *args, **kwargs: config)
    return config


class _StubAdapter(FusionAdapter):
    """可控桩：返回预置载荷，名字由用例指定。"""

    module = "longhubang"
    name = "stub"

    def __init__(self, name: str, payload: Any = None, module: str = "longhubang") -> None:
        super().__init__(FusionConfig({}), backoff_base=0.0)
        self.name = name
        self.module = module
        self.payload = payload
        self.calls = 0

    def _fetch(self, *args: Any, **kwargs: Any) -> Any:
        self.calls += 1
        if isinstance(self.payload, BaseException):
            raise self.payload
        return self.payload


def _registry(*adapters: FusionAdapter) -> FusionAdapterRegistry:
    registry = FusionAdapterRegistry()
    for adapter in adapters:
        registry.register(adapter)
    return registry


# ---------------------------------------------------------------------------
# 条目 1：宏观主源的东财通道必须能注入
# ---------------------------------------------------------------------------

LPR_BODY = json.dumps(
    {
        "success": True,
        "result": {"data": [{"TRADE_DATE": "2026-10-20", "LPR1Y": 3.0, "LPR5Y": 3.6}]},
    }
)


class _FakeResponse:
    def __init__(self, body: str, status_code: int = 200) -> None:
        self.content = body.encode("utf-8")
        self.status_code = status_code
        self.encoding = "utf-8"


class _FakeChannel:
    """东财串行限流通道的替身：只记调用，不联网、不排队。"""

    def __init__(self, body: str = LPR_BODY) -> None:
        self.body = body
        self.calls: List[Dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"url": url, "params": kwargs.get("params") or {}})
        return _FakeResponse(self.body)


class _FakeHttp:
    """宏观另外三条官方通道的替身：一律返回空正文（用例只要 LPR 那一行）。"""

    def __init__(self) -> None:
        self.calls: List[str] = []

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append(url)
        return _FakeResponse("<html></html>")


def _isolate_official_legs(monkeypatch) -> None:
    """把统计局 / 人行 / 中债三条腿钉成空结果：用例只验东财那条腿走哪个通道。"""
    monkeypatch.setattr(official_api, "fetch_nbs", lambda spec, fetcher=None: [])
    monkeypatch.setattr(
        official_api, "fetch_pbc_social_financing", lambda spec=None, http=None, reader=None: []
    )
    monkeypatch.setattr(official_api, "fetch_bond_yield", lambda http=None: [])


def test_item_01_collect_official_sends_the_lpr_leg_through_the_injected_channel(monkeypatch):
    """旧实现没有 ``channel`` 入参：注入的通道到不了 LPR 那条腿，只能吃进程级共享通道。"""
    _patch_config(monkeypatch, FUSION_ENABLE_MACRO="true", FUSION_MACRO_LIVE="true")
    _isolate_official_legs(monkeypatch)
    channel = _FakeChannel()

    def _no_global_channel():
        raise AssertionError("LPR 那条腿不该落到进程级共享通道")

    monkeypatch.setattr("fusion.adapters.eastmoney.get_channel", _no_global_channel)

    result = macro_scheduler.collect_official(None, http=_FakeHttp(), channel=channel)

    assert result["ok"] is True
    assert [row["series_code"] for row in result["series"]] == ["lpr_1y"]
    assert len(channel.calls) == 1
    assert channel.calls[0]["params"]["reportName"] == official_api.EASTMONEY_LPR_REPORT


def test_item_01_run_daily_threads_the_channel_to_the_primary_leg(monkeypatch):
    """任务体也得能收到这个通道：否则生产路径上永远只有进程级通道一种可能。"""
    seen: Dict[str, Any] = {}

    def _collect(
        official_fetcher=None,
        *,
        http=None,
        pbc_reader=None,
        channel=None,
        nbs_fetcher=None,
        official_nbs_fetcher=None,
        offline=False,
    ):
        seen["channel"] = channel
        seen["nbs_fetcher"] = nbs_fetcher
        seen["offline"] = offline
        return {"ok": False, "skipped": False, "reason": "桩：主源未取到", "attempts": []}

    monkeypatch.setattr(macro_scheduler, "collect_official", _collect)
    monkeypatch.setattr(
        macro_scheduler,
        "collect_chain",
        lambda **kwargs: {"attempts": [], "message": "", "series": [], "errors": [], "source": ""},
    )
    channel = object()

    payload = macro_scheduler.run_daily(live=True, official_channel=channel)

    assert seen["channel"] is channel
    assert payload["status"] == macro_scheduler.STATUS_EMPTY


# ---------------------------------------------------------------------------
# 条目 2：龙虎榜整条链被清空时的口径（登记文案：留空 = 按主源 + 降级链的默认口径）
# ---------------------------------------------------------------------------


def _chain_names(monkeypatch, **values: str) -> List[str]:
    _patch_config(monkeypatch, **values)
    return list(lhb_fetch.load_source_chain().describe()["chain"])


def test_item_02_cleared_chain_key_returns_to_the_default_caliber(monkeypatch):
    """显式留空与「没配过」都按主源 + 降级链的默认口径，二者不分叉。"""
    cleared = _chain_names(monkeypatch, FUSION_LONGHUBANG_CHAIN="")
    unset = _chain_names(monkeypatch)

    assert cleared == ["lhb_exchange", "lhb_akshare", "lhb_tushare"]
    assert cleared == unset


def test_item_02_explicit_chain_defines_the_whole_chain(monkeypatch):
    """填了就是整条链：第一条即主源，其余标降级。"""
    assert _chain_names(monkeypatch, FUSION_LONGHUBANG_CHAIN="lhb_akshare,lhb_tushare") == [
        "lhb_akshare",
        "lhb_tushare",
    ]


def test_item_02_empty_chain_text_does_not_break_the_chain_builder(monkeypatch):
    """空串交给 :func:`chain_from_csv` 也不炸：它按模块回落到同一条默认口径。"""
    from fusion.adapters import chain_from_csv

    _patch_config(monkeypatch, FUSION_LONGHUBANG_CHAIN="")

    assert list(chain_from_csv("longhubang", "").names()) == [
        "lhb_exchange",
        "lhb_akshare",
        "lhb_tushare",
    ]


# ---------------------------------------------------------------------------
# 条目 4：新闻联播的请求没有兜住，一天的网络抖动会作废整条通道
# ---------------------------------------------------------------------------

CCTV_HTML = (
    "<html><body><ul>"
    '<li><a href="https://tv.cctv.com/2026/11/07/VIDEa.shtml" '
    'title="[视频]中央发出通知 部署代表选举工作">x</a></li>'
    "</ul></body></html>"
)


class _FlakyHttp:
    """前 ``fail_times`` 次请求抛网络异常，之后正常返回页面。"""

    def __init__(self, fail_times: int = 1, status_code: int = 200) -> None:
        self.fail_times = fail_times
        self.status_code = status_code
        self.calls: List[str] = []

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append(url)
        if len(self.calls) <= self.fail_times:
            raise requests.exceptions.ConnectionError("连接被重置")
        return _FakeResponse(CCTV_HTML, status_code=self.status_code)


def _cctv_adapter(http: Any, spec: Mapping[str, Any] = None) -> collector.CctvAdapter:
    config = FusionConfig({"FUSION_ENABLE_NEWSFLOW": "true", "FUSION_NEWS_LIVE": "true"})
    return collector.CctvAdapter(
        spec if spec is not None else platform_mod.platform("cctv"),
        http=http,
        interval_sec=0.0,
        config=config,
    )


def test_item_04_request_failure_falls_back_to_the_earlier_day_page():
    """旧实现让异常直穿：第一天断连，后面两天连试都不试。"""
    http = _FlakyHttp(fail_times=1)
    adapter = _cctv_adapter(http)
    # 关掉基类整轮重试：否则「重试整轮」会把「按天回退」这两件事混在一起，看不出是哪一层在工作
    adapter.max_retries = 0

    items = adapter.fetch(10)

    assert len(http.calls) == 2
    # 解析层会去掉「[视频]」前缀，只留标题正文
    assert [item["title"] for item in items] == ["中央发出通知 部署代表选举工作"]


def test_item_04_bad_endpoint_template_is_reported_as_a_config_error():
    """端点模板用错占位符是配置问题：当场报 NOT_CONFIGURED，不拿三天去试同一个错。"""
    spec = dict(platform_mod.platform("cctv"))
    spec["endpoint"] = "https://tv.cctv.com/lm/xwlb/{year}{month}.html"
    http = _FlakyHttp(fail_times=0)

    with pytest.raises(FusionError) as excinfo:
        _cctv_adapter(http, spec).fetch(10)

    assert excinfo.value.code == FusionErrorCode.NOT_CONFIGURED.code
    assert http.calls == []


# ---------------------------------------------------------------------------
# 条目 5：一次 _fetch 里的每个请求都要各占一个令牌
# ---------------------------------------------------------------------------


class _CountingLimiter:
    def __init__(self) -> None:
        self.calls = 0

    def acquire(self, tokens: float = 1.0) -> float:
        self.calls += 1
        return 0.0


def test_item_05_every_cctv_request_takes_its_own_token():
    """旧实现三天三请求只占一个令牌：三个请求挤在同一个间隔窗口里连发出去。"""
    http = _FlakyHttp(fail_times=3, status_code=404)
    adapter = _cctv_adapter(http)
    # 只数「一次 _fetch 里发了几个请求」，不被基类的整轮重试放大成两倍
    adapter.max_retries = 0
    limiter = _CountingLimiter()
    adapter.limiter = limiter

    with pytest.raises(FusionError):
        adapter.fetch(10)

    assert len(http.calls) == collector.CCTV_LOOKBACK_DAYS
    assert limiter.calls == collector.CCTV_LOOKBACK_DAYS


# ---------------------------------------------------------------------------
# 条目 6：角色只算一次，运行态与返回体读同一个事实
# ---------------------------------------------------------------------------


DAY = "2025-06-10"


def test_item_06_outcome_carries_the_role_the_run_used():
    """旧实现没有这个事实：run_chain 算一次、remember 再按 provider 反查一次。"""
    adapter = _StubAdapter("lhb_exchange", {"source": "lhb_exchange"})
    chain = SourceChain(
        module="longhubang", primary="lhb_exchange", fallbacks=("lhb_exchange", "lhb_akshare")
    )

    outcome = run_chain(_registry(adapter), chain, DAY, 20, True)

    assert outcome.provider_used == "lhb_exchange"
    assert outcome.role == ROLE_PRIMARY
    assert outcome.role == chain.role_of(outcome.provider_used)
    state = module_state("longhubang")
    assert state["last_role"] == outcome.role
    assert state["primary_ok"] is True


def test_item_06_provider_outside_the_chain_is_recorded_as_fallback():
    """链上没这个位置时按降级记：角色解析只有一处，避免两处各猜一个答案。"""
    from fusion.adapters import role_from_chain

    chain = SourceChain(module="monitor", primary="monitor_tencent", fallbacks=())

    assert role_from_chain(chain, "tdx") == ROLE_FALLBACK
    assert role_from_chain(chain, "monitor_tencent") == ROLE_PRIMARY
