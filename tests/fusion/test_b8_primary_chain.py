"""B8 主源/降级分层验收（一）：链运行时、降级实测、反向用例与前端零提示。

覆盖原卡判据 2（降级实测：返回体 ``degraded`` / ``source_used`` + 健康检查三字段）、
判据 5（每个主源各一条「取数失败 → 降级」，且异常不抛到调用方）与
「前端不做任何降级提示」这条口子。

本文件禁网：三个主源都注入「必然失败」的假实现，降级段用假 fetcher，
``time.sleep`` 被钉成异常，跑完远小于 2 秒。
"""

from __future__ import annotations

import json
import time

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import importlib

from admin_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    auth_headers,
    billing_engine,
    client,
    super_account,
)

health_router = importlib.import_module("api.fusion.router")
from fusion.adapters import (
    DEFAULT_CHAINS,
    ChainOutcome,
    FusionAdapter,
    FusionAdapterRegistry,
    FusionError,
    FusionErrorCode,
    SourceChain,
    build_chain,
    chain_health,
    module_state,
    run_chain,
    split_names,
)
from fusion.config import FusionConfig

DAY = "2025-06-10"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    """禁网禁睡：主源失败后不许靠真睡等待，任何真睡直接判失败。"""

    def _boom(*args, **kwargs):
        raise AssertionError("测试里不允许 sleep")

    monkeypatch.setattr(time, "sleep", _boom)


def _config(module: str = "longhubang", enabled: bool = True) -> FusionConfig:
    return FusionConfig({f"FUSION_ENABLE_{module.upper()}": "true" if enabled else "false"})


class _Stub(FusionAdapter):
    """可控桩：返回预置载荷或抛预置异常，并记录调用次数。"""

    def __init__(self, name: str, payload=None, *, module: str = "longhubang", error=None) -> None:
        super().__init__(_config(module), backoff_base=0.0, max_retries=0)
        self.name = name
        self.module = module
        self.payload = payload
        self.error = error
        self.calls = 0

    def _fetch(self, *args, **kwargs):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.payload


def _registry(*adapters) -> FusionAdapterRegistry:
    registry = FusionAdapterRegistry()
    for adapter in adapters:
        registry.register(adapter)
    return registry


def _chain(primary: str = "a", fallbacks=("b", "c"), module: str = "longhubang") -> SourceChain:
    return SourceChain(module=module, primary=primary, fallbacks=tuple(fallbacks))


# ---------------------------------------------------------------------------
# 判据 1：链声明与 Boss 定稿口径一致（A --> B：A 主源、B 降级）
# ---------------------------------------------------------------------------

def test_default_chains_keep_existing_sources_as_fallback():
    assert DEFAULT_CHAINS["longhubang"] == {
        "primary": "lhb_exchange",
        "fallbacks": ("lhb_akshare", "lhb_tushare"),
    }
    assert DEFAULT_CHAINS["macro"] == {
        "primary": "macro_official",
        "fallbacks": ("akshare", "nbs"),
    }
    assert DEFAULT_CHAINS["monitor"] == {
        "primary": "monitor_tencent",
        "fallbacks": ("tdx", "cn_akshare"),
    }
    # 板块轮动与选股中心不在主/降级分层里（本期禁改），链声明里不许出现。
    assert "sector" not in DEFAULT_CHAINS
    assert "picker" not in DEFAULT_CHAINS


def test_chain_describe_marks_roles_and_config_keys():
    described = _chain().describe()
    assert described["chain"] == ["a", "b", "c"]
    assert described["roles"] == {"a": "primary", "b": "fallback", "c": "fallback"}
    assert described["keys"] == {
        "primary": "FUSION_LONGHUBANG_PRIMARY",
        "fallbacks": "FUSION_LONGHUBANG_FALLBACKS",
    }


def test_split_names_strips_blanks_and_duplicates():
    assert split_names(" a, b ,,a , c ") == ("a", "b", "c")
    assert split_names(None) == ()


def test_build_chain_reads_configured_chain(monkeypatch):
    """配置可改的只有链本身：主源位置与降级顺序都从配置键读。"""
    from fusion.config import get_config

    config = get_config()
    real_override = config.override
    # 主源与降级链读的是「显式覆盖值」（空串要能表达「不用主源 / 不跑降级段」），
    # 所以这一层打在 override 上而不是 get / get_str：后两者把出厂默认值也算成已配置。
    monkeypatch.setattr(
        config,
        "override",
        lambda key: {
            "FUSION_MONITOR_PRIMARY": "tdx",
            "FUSION_MONITOR_FALLBACKS": "cn_akshare,monitor_tencent",
        }.get(key, real_override(key)),
    )
    chain = build_chain("monitor")
    assert chain.primary == "tdx"
    assert chain.names() == ("tdx", "cn_akshare", "monitor_tencent")
    assert chain.role_of("monitor_tencent") == "fallback"


# ---------------------------------------------------------------------------
# 判据 2：链运行时（主源命中 / 主源失败降级 / 全链失败）
# ---------------------------------------------------------------------------

def test_primary_hit_is_not_degraded():
    outcome = run_chain(_registry(_Stub("a", {"source": "primary_payload", "rows": [1]})), _chain())
    assert isinstance(outcome, ChainOutcome)
    assert outcome.provider_used == "a"
    assert outcome.source_used == "primary_payload"
    assert outcome.degraded is False
    assert outcome.attempts == []
    state = module_state("longhubang")
    assert state["primary_ok"] is True
    assert state["fallback_in_use"] is False
    assert state["last_source"] == "primary_payload"


def test_primary_failure_degrades_to_first_fallback():
    primary = _Stub("a", error=FusionError(FusionErrorCode.UPSTREAM_ERROR, "主源 502"))
    fallback = _Stub("b", {"source": "lhb_akshare", "rows": [1]})
    outcome = run_chain(_registry(primary, fallback), _chain())
    assert outcome.provider_used == "b"
    assert outcome.source_used == "lhb_akshare"
    assert outcome.degraded is True
    assert outcome.attempts == [
        {"provider": "a", "role": "primary", "code": "FUSION_UPSTREAM_ERROR", "message": "主源 502"}
    ]
    state = module_state("longhubang")
    assert state["primary_ok"] is False
    assert state["fallback_in_use"] is True
    assert state["last_source"] == "lhb_akshare"


def test_first_fallback_failure_moves_to_second_fallback():
    """降级段也是链：一级降级源失败要能继续往下走，attempts 逐级留痕。"""
    registry = _registry(
        _Stub("a", error=FusionError(FusionErrorCode.TIMEOUT, "超时")),
        _Stub("b", error=FusionError(FusionErrorCode.NOT_CONFIGURED, "缺 token")),
        _Stub("c", {"source": "lhb_tushare"}),
    )
    outcome = run_chain(registry, _chain())
    assert outcome.provider_used == "c"
    assert outcome.degraded is True
    assert [item["provider"] for item in outcome.attempts] == ["a", "b"]
    assert [item["role"] for item in outcome.attempts] == ["primary", "fallback"]


def test_all_sources_failing_raises_with_every_attempt():
    registry = _registry(
        _Stub("a", error=FusionError(FusionErrorCode.UPSTREAM_ERROR, "主源失败")),
        _Stub("b", error=RuntimeError("boom")),
    )
    with pytest.raises(FusionError) as caught:
        run_chain(registry, _chain(fallbacks=("b",)))
    assert caught.value.code == "FUSION_PROVIDER_UNAVAILABLE"
    assert [item["provider"] for item in caught.value.details["attempts"]] == ["a", "b"]
    state = module_state("longhubang")
    assert state["primary_ok"] is False
    assert state["fallback_in_use"] is False
    assert state["last_source"] == ""


def test_unregistered_provider_is_skipped_not_fatal():
    outcome = run_chain(_registry(_Stub("b", {"source": "lhb_akshare"})), _chain())
    assert outcome.provider_used == "b"
    assert outcome.attempts[0]["code"] == "FUSION_PROVIDER_NOT_REGISTERED"
    assert outcome.attempts[0]["role"] == "primary"


def test_empty_chain_is_invalid_param():
    with pytest.raises(FusionError) as caught:
        run_chain(_registry(), SourceChain(module="macro"))
    assert caught.value.code == "FUSION_INVALID_PARAM"


def test_chain_health_reports_unknown_before_any_fetch():
    health = chain_health(["longhubang"])
    entry = health["longhubang"]
    assert entry["primary"] == "lhb_exchange"
    assert entry["primary_ok"] is None  # 没取过数就是未知，不假报健康
    assert entry["fallback_in_use"] is False
    assert entry["last_source"] == ""


def test_chain_health_reflects_last_real_fetch():
    run_chain(
        _registry(
            _Stub("lhb_exchange", error=FusionError(FusionErrorCode.UPSTREAM_ERROR, "封了")),
            _Stub("lhb_akshare", {"source": "lhb_akshare"}),
        ),
        SourceChain(module="longhubang", primary="lhb_exchange", fallbacks=("lhb_akshare",)),
    )
    entry = chain_health(["longhubang"])["longhubang"]
    assert entry["primary_ok"] is False
    assert entry["fallback_in_use"] is True
    assert entry["last_source"] == "lhb_akshare"


# ---------------------------------------------------------------------------
# 判据 2 / 5：三个主源各一条「取数失败 → 降级」，且异常不进前端
# ---------------------------------------------------------------------------

class _BrokenHttp:
    """必然失败的 HTTP 客户端：任何请求都断连。"""

    def __init__(self) -> None:
        self.calls = 0

    def get(self, *args, **kwargs):
        self.calls += 1
        raise RuntimeError("connection reset by peer")


class _FakeAkshare:
    """假 akshare：只实现龙虎榜榜单函数，返回一张真实列名的表。"""

    def __init__(self) -> None:
        self.calls = 0

    def stock_lhb_detail_em(self, start_date=None, end_date=None):
        self.calls += 1
        return pd.DataFrame(
            [
                {
                    "代码": "600519",
                    "名称": "贵州茅台",
                    "上榜日": DAY,
                    "上榜原因": "日涨幅偏离值达7%的前5只证券",
                    "换手率": 1.25,
                    "收盘价": 1688.0,
                    "涨跌幅": 7.31,
                    "龙虎榜买入额": 410_000_000.0,
                    "龙虎榜卖出额": 120_000_000.0,
                    "龙虎榜净买额": 290_000_000.0,
                }
            ]
        )


def _no_retry(registry: FusionAdapterRegistry, *names: str) -> None:
    """测试内让主源只试一次：这里验的是「失败就降级」，不是退避重试本身。"""
    for name in names:
        adapter = registry.get(name)
        assert adapter is not None
        adapter.max_retries = 0


def test_longhubang_primary_exchange_failure_degrades_to_akshare(monkeypatch):
    """龙虎榜主源（交易所官方）失败 → 降级 akshare，返回体标 degraded 且不抛异常。"""
    from fusion.longhubang import fetch as lhb_fetch

    monkeypatch.setattr(lhb_fetch, "is_trade_day", lambda day: True)
    broken = _BrokenHttp()
    fake_ak = _FakeAkshare()
    registry = lhb_fetch.build_registry(loader=fake_ak, exchange_http=broken)
    _no_retry(registry, "lhb_exchange")

    service = lhb_fetch.LonghubangService(registry=registry, chain="")
    result = service.fetch(DAY, top_n=5, include_seats=False)

    assert result["status"] == "success"
    assert result["degraded"] is True
    assert result["source_used"] == "lhb_akshare"
    assert result["source"] == "lhb_akshare"
    assert result["sources"] == ["lhb_akshare"]
    assert [item["provider"] for item in result["attempts"]] == ["lhb_exchange"]
    assert result["attempts"][0]["role"] == "primary"
    assert "降级" in result["message"]
    assert broken.calls >= 1 and fake_ak.calls == 1
    state = module_state("longhubang")
    assert state["primary_ok"] is False and state["fallback_in_use"] is True


def test_monitor_primary_tencent_failure_degrades_to_fallback_quote_source():
    """盯盘主源（腾讯分钟线）失败 → 落到行情链，前端拿到的仍是一份行情。"""
    from fusion.monitor import quotes
    from fusion.monitor.tick import ChainedQuoteSource

    class _FallbackSource:
        def __init__(self) -> None:
            self.calls = 0

        def fetch(self, symbols):
            self.calls += 1
            return {"600519": {"price": 1688.0, "source": "tdx"}}

    registry = quotes.build_registry(http=_BrokenHttp())
    _no_retry(registry, "monitor_tencent")
    fallback = _FallbackSource()
    source = ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="monitor_tencent", fallbacks=("tdx",)),
        registry=registry,
        fallback=fallback,
    )

    quotes_payload = source.fetch(["600519"])

    assert quotes_payload == {"600519": {"price": 1688.0, "source": "tdx"}}
    assert fallback.calls == 1
    assert source.last_degraded is True
    assert source.last_source == "tdx"
    state = module_state("monitor")
    assert state["primary_ok"] is False and state["fallback_in_use"] is True
    assert state["last_source"] == "tdx"


def test_monitor_primary_hit_does_not_touch_fallback():
    """主源拿到行情时降级段一次都不许调（降级只在前一级失败时发生）。"""
    from fusion.monitor.tick import ChainedQuoteSource

    hit = _Stub("monitor_tencent", {"600519": {"price": 1688.0, "source": "monitor_tencent"}},
                module="monitor")

    class _FallbackSource:
        calls = 0

        def fetch(self, symbols):
            _FallbackSource.calls += 1
            return {}

    source = ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="monitor_tencent", fallbacks=("tdx",)),
        registry=_registry(hit),
        fallback=_FallbackSource(),
    )
    assert source.fetch(["600519"])["600519"]["price"] == 1688.0
    assert source.last_degraded is False
    assert _FallbackSource.calls == 0


def test_macro_primary_official_failure_degrades_to_akshare(mysql_scratch):
    """宏观主源（官方口径）失败 → 统计局一级取空 → akshare 兜底，回执带 source_used 与 degraded。"""
    from fusion.macro import scheduler as macro_scheduler

    engine = mysql_scratch("b8-macro")

    def _boom():
        raise RuntimeError("官方口径 502")

    def _ak():
        return {
            "source": "akshare",
            "live": True,
            "series": [
                {
                    "series_code": "pmi",
                    "nbs_code": "",
                    "name": "制造业 PMI",
                    "dataset": "pmi",
                    "indicator": "pmi",
                    "period_code": "202609",
                    "period": "2026年9月",
                    "value": 50.1,
                    "unit": "",
                    "transform": "none",
                }
            ],
            "errors": [],
            "missing": [],
            "message": "",
        }

    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=_boom,
        ak_fetcher=_ak,
        # 一级（统计局）这一轮取空：链按数据集往下走，akshare 在三级兜住 PMI。
        nbs_fetcher=lambda: {"source": "nbs", "live": True, "series": [], "errors": []},
        engine=engine,
    )

    assert result["status"] == "success"
    assert result["degraded"] is True
    assert result["source_used"] == "akshare"
    assert result["attempts"][0]["provider"] == "macro_official"
    assert result["attempts"][0]["code"] == "FUSION_UPSTREAM_ERROR"
    state = module_state("macro")
    assert state["primary_ok"] is False and state["fallback_in_use"] is True


def test_macro_fallbacks_from_config_reach_the_chain(monkeypatch):
    """``FUSION_MACRO_FALLBACKS`` 不再被 ``collect_official`` 清空。

    第一级失败后链要走到配置里的第二级（宏观 provider 注册表只登记主源，这一级读到
    「未注册」也算走到了：真实降级仍由数据集级链完成）；配成空串时一级都不加。
    """
    from fusion.config import get_config
    from fusion.macro import scheduler as macro_scheduler

    config = get_config()
    real_override = config.override

    def _use(fallbacks: str) -> None:
        values = {
            "FUSION_MACRO_PRIMARY": "macro_official",
            "FUSION_MACRO_FALLBACKS": fallbacks,
        }
        monkeypatch.setattr(config, "override", lambda key: values.get(key, real_override(key)))

    def _boom() -> None:
        raise RuntimeError("官方口径 502")

    _use("a,b")
    assert build_chain("macro").fallbacks == ("a", "b")
    result = macro_scheduler.collect_official(_boom)
    assert result["ok"] is False
    assert [item["provider"] for item in result["attempts"]] == ["macro_official", "a", "b"]

    _use("")
    assert build_chain("macro").fallbacks == ()
    result = macro_scheduler.collect_official(_boom)
    assert [item["provider"] for item in result["attempts"]] == ["macro_official"]


def test_macro_primary_hit_is_not_degraded(mysql_scratch):

    from fusion.macro import scheduler as macro_scheduler

    engine = mysql_scratch("b8-macro-hit")
    row = {
        "series_code": "cpi_yoy",
        "nbs_code": "cpi_yoy",
        "name": "CPI 当月同比",
        "dataset": "cpi_ppi",
        "indicator": "cpi",
        "period_code": "202609",
        "period": "2026年9月",
        "value": 0.4,
        "unit": "%",
        "transform": "none",
    }
    result = macro_scheduler.run_daily(
        live=True,
        official_fetcher=lambda: {"source": "macro_official", "series": [row], "errors": []},
        ak_fetcher=lambda: pytest.fail("主源成功就不该打 akshare"),
        nbs_fetcher=lambda: pytest.fail("主源成功就不该打统计局"),
        engine=engine,
    )
    assert result["status"] == "success"
    assert result["degraded"] is False
    assert result["source_used"] == "macro_official"
    state = module_state("macro")
    assert state["primary_ok"] is True and state["fallback_in_use"] is False


# ---------------------------------------------------------------------------
# 判据 2：健康检查三字段 + 前端零提示
# ---------------------------------------------------------------------------

class _Healthy(FusionAdapter):
    """健康检查用的健康适配器：只回答 health()，不取数。"""

    def __init__(self, name: str, module: str) -> None:
        super().__init__(_config(module))
        self.name = name
        self.module = module

    def _fetch(self, *args, **kwargs):  # pragma: no cover - 健康检查不取数
        raise AssertionError("健康检查不允许取数")

    def health(self):
        payload = super().health()
        payload["enabled"] = True
        return payload


class _StubRegistry:
    def __init__(self, mapping):
        self._mapping = mapping

    def list_for_module(self, module):
        return list(self._mapping.get(module, []))

    def list_names(self):
        return sorted(name for adapters in self._mapping.values() for name in ())


def _fusion_app() -> FastAPI:
    app = FastAPI()
    app.include_router(health_router.router)
    return app


def test_health_reports_primary_ok_false_and_fallback_in_use(monkeypatch):
    """降级实测：主源失败后 /v1/fusion/health 必须看得见，且顶层判降级。"""
    from fusion.config import get_config

    run_chain(
        _registry(
            _Stub("lhb_exchange", error=FusionError(FusionErrorCode.UPSTREAM_ERROR, "封了")),
            _Stub("lhb_akshare", {"source": "lhb_akshare"}),
        ),
        SourceChain(module="longhubang", primary="lhb_exchange", fallbacks=("lhb_akshare",)),
    )
    mapping = {
        module: [_Healthy(f"{module}_probe", module)] for module in get_config().module_states()
    }
    monkeypatch.setattr(health_router, "get_default_registry", lambda: _StubRegistry(mapping))

    response = TestClient(_fusion_app()).get("/v1/fusion/health")

    assert response.status_code == 200
    body = response.json()
    entry = body["modules"]["longhubang"]
    assert entry["primary_ok"] is False
    assert entry["fallback_in_use"] is True
    assert entry["last_source"] == "lhb_akshare"
    assert entry["source_chain"]["primary"] == "lhb_exchange"
    assert entry["source_chain"]["fallbacks"] == ["lhb_akshare", "lhb_tushare"]
    assert body["status"] == "degraded"
    rendered = json.dumps(body, ensure_ascii=False)
    assert "lhb_tushare" in rendered  # 链描述对外可见，降级只在后端看得见


def test_health_reports_unknown_primary_ok_before_any_fetch(monkeypatch):
    """没取过数的模块不许假报健康：primary_ok 为 null，fallback_in_use 为 false。"""
    from fusion.config import get_config

    mapping = {
        module: [_Healthy(f"{module}_probe", module)] for module in get_config().module_states()
    }
    monkeypatch.setattr(health_router, "get_default_registry", lambda: _StubRegistry(mapping))
    body = TestClient(_fusion_app()).get("/v1/fusion/health").json()
    for module in ("longhubang", "macro", "monitor"):
        assert body["modules"][module]["primary_ok"] is None
        assert body["modules"][module]["fallback_in_use"] is False
        assert body["modules"][module]["last_source"] == ""


FRONTEND_PAGES = ("Longhubang.tsx", "Macro.tsx", "Monitor.tsx")


@pytest.mark.parametrize("page", FRONTEND_PAGES)
def test_frontend_pages_show_no_degradation_hint(page):
    """Boss 口径：降级只在后端与健康检查里看得见，前端不弹条、不标红、不加角标。"""
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "frontend" / "src" / "pages" / "fusion" / page
    text = path.read_text(encoding="utf-8")
    for token in ("degraded", "source_used", "primary_ok", "fallback_in_use", "降级"):
        assert token not in text, f"{page} 不应出现降级提示字段：{token}"
