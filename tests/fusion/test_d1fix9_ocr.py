"""D1 门禁第十九轮 8 条复核意见的判别性用例：每条一个 ``test_item_NN_`` 前缀。

每条用例钉住一处「两种状态被压成同一种读数」的分界：坏正文被读成入参错误、降级段自己
少给的标的从读数里消失、别的链留下的旧事实被当成当前链的、汇总行被当成一个席位、
缺失的净额与真 0 同形、取整后的比率越过阈值、注入引擎时一半页面来自默认库。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence

import pytest

from fusion.adapters import FusionAdapter, FusionError, FusionErrorCode
from fusion.config import FusionConfig

#: 沪深两家共用的交易日：解析层用例直接调函数，日期只参与回填。
DAY = "2025-06-10"

#: 知名的溧阳路营业部（席位库里别名 ``章盟主``）。
YOUZI_SEAT = "中信证券股份有限公司上海溧阳路证券营业部"

# ---------------------------------------------------------------------------
# 条目 1：对端正文坏了，链上不许读成「调用方参数不对」
# ---------------------------------------------------------------------------

def test_item_01_a_bad_json_body_is_an_upstream_error_not_a_param_error():
    """``json.JSONDecodeError`` 是 ``ValueError`` 的子类：归成 400 就等于把上游的坏正文记在调用方头上。"""
    from fusion.adapters import FusionAdapter, FusionAdapterRegistry
    from fusion.adapters.chain import SourceChain, reset_state, run_chain
    from fusion.config import FusionConfig

    class _BadBody(FusionAdapter):
        name = "monitor_tencent"
        module = "monitor"

        def __init__(self) -> None:
            super().__init__(
                FusionConfig({"FUSION_ENABLE_MONITOR": "true"}),
                max_retries=0,
                backoff_base=0.0,
            )

        def _fetch(self, *_args: Any, **_kwargs: Any) -> Any:
            # 上游给了一份坏正文：自己解析正文的适配器就是这样炸的。
            return json.loads('{"data": ')

    registry = FusionAdapterRegistry()
    registry.register(_BadBody())
    reset_state()

    with pytest.raises(FusionError) as caught:
        run_chain(
            registry,
            SourceChain(module="monitor", primary="monitor_tencent", fallbacks=()),
            ["600519"],
        )

    attempts = (caught.value.details or {}).get("attempts") or []
    assert attempts, "一级失败要留下尝试记录"
    assert attempts[0]["code"] == FusionErrorCode.UPSTREAM_ERROR.code


def test_item_01_a_real_param_error_stays_a_param_error():
    """口径锁：真正的入参错误（字符串转不成数）仍是 ``INVALID_PARAM``。"""
    error = FusionError.wrap(ValueError("整串不是六位代码"))

    assert error.code == FusionErrorCode.INVALID_PARAM.code


def test_item_01_an_undecodable_body_is_also_an_upstream_error():
    """口径锁：解不出字节（``UnicodeDecodeError`` 同样是 ``ValueError`` 的子类）也归上游。"""
    error = FusionError.wrap(UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"))

    assert error.code == FusionErrorCode.UPSTREAM_ERROR.code
# ---------------------------------------------------------------------------
# 条目 2：只跑降级链时，缺口不许因为「没有主源」就一条都不记
# ---------------------------------------------------------------------------

class _HalfFallback:
    """降级段替身：只给它想给的那几只，其余照旧缺着。"""

    def __init__(self, quotes: Dict[str, Any]) -> None:
        self._quotes = dict(quotes)
        self.asked: List[List[str]] = []

    def fetch(self, symbols: Sequence[Any]) -> Dict[str, Any]:
        self.asked.append([str(item) for item in symbols])
        return dict(self._quotes)


def _primaryless_source(fallback: Any) -> Any:
    from fusion.adapters import SourceChain
    from fusion.monitor.tick import ChainedQuoteSource

    return ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="", fallbacks=("tdx",)),
        registry=SimpleNamespace(get=lambda _name: None),
        fallback=fallback,
    )


def test_item_02_a_primaryless_chain_names_the_gaps_its_own_fallback_left():
    """``primary=""``、降级段只给一半：没拿到行情的那只必须在读数里点名。"""
    fallback = _HalfFallback({"000001": {"price": 9.9, "source": "tdx"}})
    source = _primaryless_source(fallback)

    payload = source.fetch(["000001", "000002"])

    assert set(payload) == {"000001"}
    assert fallback.asked == [["000001", "000002"]], "只跑降级链就是整轮交给它"
    assert source.last_degraded is False, "没有主源可失手，这不是降级"
    assert source.last_missing == ["000002"]


def test_item_02_a_primaryless_chain_that_gets_everything_names_no_gap():
    """口径锁：降级段一只不缺时缺口清单空着，不因此变成「每只都缺」。"""
    fallback = _HalfFallback(
        {"000001": {"price": 9.9, "source": "tdx"}, "000002": {"price": 8.8, "source": "tdx"}}
    )
    source = _primaryless_source(fallback)

    assert set(source.fetch(["000001", "000002"])) == {"000001", "000002"}
    assert source.last_missing == []
class _DownProvider(FusionAdapter):
    """主源替身：整轮取空，并在异常明细里点名拿不到的标的。"""

    module = "monitor"

    def __init__(self, details: Dict[str, Any]) -> None:
        super().__init__(
            FusionConfig({"FUSION_ENABLE_MONITOR": "true"}), max_retries=0, backoff_base=0.0
        )
        self.name = "monitor_tencent"
        self._details = dict(details)

    def _fetch(self, symbols: Sequence[Any], **_kwargs: Any) -> Any:
        raise FusionError(
            FusionErrorCode.UPSTREAM_ERROR, "腾讯分钟线一只都没取到", details=self._details
        )


def test_item_02_an_unregistered_primary_still_lets_the_fallback_name_its_gaps():
    """主源没注册时 ``run_chain`` 只记一条 ``FUSION_PROVIDER_NOT_REGISTERED`` 就抛，
    降级段照样被问了整轮：它没给的那几只同样要进缺口清单。"""
    from fusion.adapters import FusionAdapterRegistry
    from fusion.adapters.chain import SourceChain
    from fusion.monitor import quotes as quotes_mod
    from fusion.monitor.tick import ChainedQuoteSource

    fallback = _HalfFallback({"600519": {"price": 1688.0, "source": "tdx"}})
    source = ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary=quotes_mod.NAME, fallbacks=("tdx",)),
        registry=FusionAdapterRegistry(),
        fallback=fallback,
    )

    payload = source.fetch(["600519", "000001"])

    assert fallback.asked == [["600519", "000001"]], "主源没注册，整轮由降级段兜"
    assert set(payload) == {"600519"}
    assert source.last_missing == ["000001"]


def test_item_02_a_named_gap_is_never_a_symbol_the_caller_received():
    """缺口清单与交付出去的行情不相交：已交付的标的不许被算成缺。

    复验意见担心「整轮兜底那一支用降级段的结果反推缺口，会把主源已交付的标的也算成缺」。
    三种形状各跑一遍把这条不变量钉住：主源交付一只并点名缺另一只、主源整轮取空、
    只跑降级链——返回体里有的标的，缺口清单里一只都不许出现。
    """
    from fusion.adapters import FusionAdapterRegistry
    from fusion.adapters.chain import SourceChain
    from fusion.monitor import quotes as quotes_mod
    from fusion.monitor.tick import ChainedQuoteSource, _canonical

    def _guard(payload: Dict[str, Any], missing: Sequence[str]) -> None:
        delivered = {_canonical(key) for key, value in payload.items() if key != quotes_mod.MISSING_KEY}
        assert not (delivered & {_canonical(item) for item in missing}), (
            f"交付出去的行情里有这只，缺口清单里也在：{sorted(delivered)} / {list(missing)}"
        )

    registry = FusionAdapterRegistry()
    registry.register(_DownProvider({"missing": ["sh600519", "sz000001"], "unreadable": []}))
    delivering = ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary=quotes_mod.NAME, fallbacks=("tdx",)),
        registry={
            quotes_mod.NAME: SimpleNamespace(
                fetch=lambda _codes: {
                    "600519": {"price": 1688.0, "source": quotes_mod.NAME},
                    quotes_mod.MISSING_KEY: ["000002"],
                }
            )
        },
        fallback=_HalfFallback({}),
    )
    partial_primary = delivering.fetch(["600519", "000002"])
    _guard(partial_primary, delivering.last_missing)
    assert delivering.last_missing == ["000002"]

    whole_round_down = ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary=quotes_mod.NAME, fallbacks=("tdx",)),
        registry=registry,
        fallback=_HalfFallback({"600519": {"price": 1688.0, "source": "tdx"}}),
    )
    filled = whole_round_down.fetch(["600519", "000001"])
    _guard(filled, whole_round_down.last_missing)
    assert whole_round_down.last_missing == ["000001"]

    primaryless = ChainedQuoteSource(
        chain=SourceChain(module="monitor", primary="", fallbacks=("tdx",)),
        registry=SimpleNamespace(get=lambda _name: None),
        fallback=_HalfFallback({"600519": {"price": 1688.0, "source": "tdx"}}),
    )
    only_fallback = primaryless.fetch(["600519", "000001"])
    _guard(only_fallback, primaryless.last_missing)
    assert primaryless.last_missing == ["000001"]


# ---------------------------------------------------------------------------
# 条目 3：链身份不止主源一项，降级清单也要参与核对
# ---------------------------------------------------------------------------

class _HitProvider(FusionAdapter):
    """取数替身：给一只行情，来源写自己。"""

    module = "monitor"

    def __init__(self, name: str) -> None:
        super().__init__(
            FusionConfig({"FUSION_ENABLE_MONITOR": "true"}), max_retries=0, backoff_base=0.0
        )
        self.name = name

    def _fetch(self, symbols: Sequence[Any], **_kwargs: Any) -> Dict[str, Any]:
        return {"600519": {"price": 1688.0, "source": self.name}}


def test_item_03_facts_of_a_different_fallback_list_are_not_taken_as_the_current_chain():
    """两条降级清单不同的链先后跑：旧事实不属于当前链，读侧必须报未知。"""
    import importlib

    from fusion.adapters import FusionAdapterRegistry
    from fusion.adapters.chain import SourceChain, reset_state, run_chain

    router_mod = importlib.import_module("api.fusion.router")

    def _registry(name: str) -> Any:
        registry = FusionAdapterRegistry()
        registry.register(_HitProvider(name))
        return registry

    reset_state()
    run_chain(
        _registry("tdx"),
        SourceChain(module="probe_d1fix9", primary="", fallbacks=("tdx",)),
        ["600519"],
    )

    current = SourceChain(module="probe_d1fix9", primary="", fallbacks=("cn_akshare",))
    facts = router_mod.chain_facts(current)

    assert facts == router_mod.UNKNOWN_CHAIN_FACTS


def test_item_03_facts_of_the_same_chain_are_still_reported():
    """口径锁：主源与降级清单都对得上时照旧读得到事实。"""
    import importlib

    from fusion.adapters import FusionAdapterRegistry
    from fusion.adapters.chain import SourceChain, reset_state, run_chain

    router_mod = importlib.import_module("api.fusion.router")
    registry = FusionAdapterRegistry()
    registry.register(_HitProvider("tdx"))
    reset_state()
    chain = SourceChain(module="probe_d1fix9b", primary="", fallbacks=("tdx",))
    run_chain(registry, chain, ["600519"])

    facts = router_mod.chain_facts(chain)

    assert facts["last_source"] == "tdx"
    assert facts["fallback_in_use"] is False
def test_item_03_a_level_removed_from_the_chain_makes_the_old_facts_unknown():
    """口径锁：记下的某条降级源已不在当前链上，那份事实就是另一条链的，报未知。"""
    import importlib

    from fusion.adapters import FusionAdapterRegistry
    from fusion.adapters.chain import SourceChain, reset_state, run_chain

    router_mod = importlib.import_module("api.fusion.router")
    registry = FusionAdapterRegistry()
    registry.register(_HitProvider("tdx"))
    reset_state()
    run_chain(
        registry,
        SourceChain(module="probe_d1fix9c", primary="", fallbacks=("tdx", "cn_akshare")),
        ["600519"],
    )

    narrowed = SourceChain(module="probe_d1fix9c", primary="", fallbacks=("tdx",))

    assert router_mod.chain_facts(narrowed) == router_mod.UNKNOWN_CHAIN_FACTS


# ---------------------------------------------------------------------------
# 条目 4：三个席位维度用同一张席位清单，bonus 不许自己另走一套
# ---------------------------------------------------------------------------

def test_item_04_the_bonus_dimension_skips_aggregate_rows(monkeypatch):
    """只有标的级汇总行（``seat`` 为空）时，不该有任何一个席位被送去分类。"""
    from fusion.longhubang import score as score_mod
    from fusion.longhubang import seat as seat_mod

    seen: List[str] = []
    real_classify = seat_mod.classify_seat

    def _spy(name: Any) -> Any:
        seen.append(str(name or ""))
        return real_classify(name)

    monkeypatch.setattr(seat_mod, "classify_seat", _spy)
    seats = [{"seat": "", "buy_amt": 1.0e8, "sell_amt": 0.0, "net_amt": 1.0e8, "reason": ""}]

    bonus = score_mod._bonus("", seats, 0.0)

    assert bonus["youzi_aliases"] == []
    assert seen == [], "汇总行不是席位，不该被当成一个席位送去分类"


def test_item_04_a_real_youzi_seat_still_earns_the_bonus():
    """口径锁：真有知名游资席位时加分照旧。"""
    from fusion.longhubang import score as score_mod

    bonus = score_mod._bonus("", [{"seat": YOUZI_SEAT}], 0.0)

    assert bonus["youzi_aliases"] == ["章盟主"]
    assert "知名游资现身" in bonus["hits"]
# ---------------------------------------------------------------------------
# 条目 5：上游明确给 0 的净额不是「缺失」，不许被买卖差额顶掉
# ---------------------------------------------------------------------------

def test_item_05_an_explicit_zero_net_amount_is_not_rewritten_as_buy_minus_sell():
    """上游报净额为 0、买卖不等：读数照上游，不许改写成 60。"""
    from fusion.longhubang import score as score_mod

    result = score_mod.score_stock(
        DAY, "600519", [], {"buy_amt": 100.0, "sell_amt": 40.0, "net_amt": 0.0}
    )

    assert result.detail["net_amt"] == 0.0
    assert result.detail["dims"]["net_inflow"]["net_amt"] == 0.0
    assert result.detail["dims"]["net_inflow"]["net_ratio"] == 0.0


def test_item_05_a_missing_net_amount_still_falls_back_to_buy_minus_sell():
    """口径锁：净额真缺失（没这一格 / 读不成数）时照旧按买卖差额兜底。"""
    from fusion.longhubang import score as score_mod

    absent = score_mod.score_stock(DAY, "600519", [], {"buy_amt": 100.0, "sell_amt": 40.0})
    junk = score_mod.score_stock(
        DAY, "600519", [], {"buy_amt": 100.0, "sell_amt": 40.0, "net_amt": "--"}
    )

    assert absent.detail["net_amt"] == 60.0
    assert junk.detail["net_amt"] == 60.0
# ---------------------------------------------------------------------------
# 条目 6：净额维度只算一次，阈值比的是未取整的原始比率
# ---------------------------------------------------------------------------

def test_item_06_the_bonus_threshold_reads_the_unrounded_ratio():
    """原始比率 0.04996 取整成 0.05 就越过阈值白送一分：判据不许被自己的取整改口径。"""
    from fusion.longhubang import score as score_mod

    result = score_mod.score_stock(
        DAY, "600519", [], {"buy_amt": 1000.0, "sell_amt": 0.0, "net_amt": 49.96}
    )
    dims = result.detail["dims"]

    assert dims["net_inflow"]["net_ratio"] == 0.05, "展示口径仍是四位小数"
    assert "净买额占比达标" not in dims["bonus"]["hits"]


def test_item_06_the_net_inflow_dimension_is_computed_once(monkeypatch):
    """同一只票的净额维度算两次：第二次只为拿比率，两处都可能各算一套。"""
    from fusion.longhubang import score as score_mod

    calls: List[Any] = []
    real_inflow = score_mod._net_inflow

    def _spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        return real_inflow(*args, **kwargs)

    monkeypatch.setattr(score_mod, "_net_inflow", _spy)
    score_mod.score_stock(
        DAY, "600519", [], {"buy_amt": 100.0, "sell_amt": 40.0, "net_amt": 60.0}
    )

    assert len(calls) == 1


def test_item_06_a_ratio_at_the_threshold_still_earns_the_bonus():
    """口径锁：原始比率正好 0.05 时照旧加分。"""
    from fusion.longhubang import score as score_mod

    result = score_mod.score_stock(
        DAY, "600519", [], {"buy_amt": 1000.0, "sell_amt": 0.0, "net_amt": 50.0}
    )

    assert "净买额占比达标" in result.detail["dims"]["bonus"]["hits"]
# ---------------------------------------------------------------------------
# 条目 7：注入引擎时话题榜也只读那个库
# ---------------------------------------------------------------------------

def _raw_row(platform: str, title: str, fetched_at: str = "2026-11-08T09:30:00") -> Dict[str, Any]:
    from fusion.news import collector

    return {
        "platform": platform,
        "category": "finance",
        "title": title,
        "url": f"https://example.test/{platform}/1",
        "hot_value": 900.0,
        "weight": 8.0,
        "stance": 0.0,
        "content_hash": f"{platform}-{title}",
        "fetched_at": fetched_at,
    }


def _store_into(engine: Any, rows: Sequence[Dict[str, Any]]) -> None:
    """把原文行写进指定库：``NewsCollector.store`` 只认模块级引擎，这里显式落到给的那个库。"""
    from fusion import db as fusion_db
    from fusion.news import collector

    collector.ensure_schema(engine)
    statement = fusion_db.insert_ignore_sql("fusion_news_raw", collector.RAW_COLUMNS)
    with engine.begin() as conn:
        for row in rows:
            conn.execute(fusion_db.text(statement), dict(row))


def _two_stores(mysql_scratch, name: str) -> Any:
    """两个库：显式注入的那个，和模块级（默认）那个。返回 (默认库, 注入库)。"""
    from fusion import db as fusion_db

    default = mysql_scratch(f"{name}-default")
    injected = mysql_scratch(f"{name}-injected")
    fusion_db.set_engine(default)
    return default, injected


def test_item_07_topics_read_the_injected_engine(mysql_scratch):
    """默认库里有话题快照、注入库没有：注入引擎时不许把默认库的话题端上来。"""
    from api.fusion import news_flow
    from fusion.news import topic as topic_mod

    default, injected = _two_stores(mysql_scratch, "d1fix9-topics")
    _store_into(default, [_raw_row("cls", "白酒板块走强，主力资金净流入扩大")])
    _store_into(injected, [_raw_row("cctv", "新能源汽车产销数据超预期")])
    topic_mod.store_topics(
        [
            {
                "topic": "默认库快照话题",
                "keywords": ["默认库快照话题"],
                "weighted_heat": 12.0,
                "heat": 90.0,
                "freq": 3,
                "platform_count": 2,
                "sentiment": 0.5,
                "rank": 1,
            }
        ],
        created_at="2026-11-08T09:30:00",
    )

    body = news_flow.NewsFlowService(engine=injected).hot(demo=False)

    topics = [item["topic"] for item in body["topics"]]
    assert topics, "注入库里有一行原文，话题榜不该是空的"
    assert "默认库快照话题" not in topics
# ---------------------------------------------------------------------------
# 条目 8：平台计数与 rows 用同一个库来源
# ---------------------------------------------------------------------------

def test_item_08_platform_counts_come_from_the_injected_engine(mysql_scratch):
    """注入引擎时 rows 走注入库、计数走默认库：半张页面的数字来自另一个库。"""
    from api.fusion import news_flow

    default, injected = _two_stores(mysql_scratch, "d1fix9-counts")
    _store_into(
        default,
        [_raw_row("cctv", f"默认库第 {index} 条新闻") for index in range(2)],
    )
    _store_into(injected, [_raw_row("cls", "注入库唯一的新闻")])

    body = news_flow.NewsFlowService(engine=injected).hot(demo=False)

    assert body["total_items"] == 1, "默认库的两条不许算进注入库的计数"
    assert body["platform_online"] == 1
    online = {item["key"]: item["online"] for item in body["platforms"]}
    assert online["cls"] is True
    assert online["cctv"] is False
# ---------------------------------------------------------------------------
# 条目 8：平台计数与 rows 用同一个库来源
# ---------------------------------------------------------------------------

def test_item_08_platform_counts_come_from_the_injected_engine(mysql_scratch):
    """注入引擎时 rows 走注入库、计数走默认库：半张页面的数字来自另一个库。"""
    from api.fusion import news_flow

    default, injected = _two_stores(mysql_scratch, "d1fix9-counts")
    _store_into(
        default,
        [_raw_row("cctv", f"默认库第 {index} 条新闻") for index in range(2)],
    )
    _store_into(injected, [_raw_row("cls", "注入库唯一的新闻")])

    body = news_flow.NewsFlowService(engine=injected).hot(demo=False)

    assert body["total_items"] == 1, "默认库的两条不许算进注入库的计数"
    assert body["platform_online"] == 1
    online = {item["key"]: item["online"] for item in body["platforms"]}
    assert online["cls"] is True
    assert online["cctv"] is False
