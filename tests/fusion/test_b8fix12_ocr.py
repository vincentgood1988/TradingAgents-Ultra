"""B8-FIX12 定性用例：``fusion/macro/scheduler.py`` 单文件全量扫描的六条意见。

每条意见一节的用例钉住「修前不成立、修后成立」的那个事实。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Mapping, Sequence

from macro_data import series_row


def _leg(source: str, *, rows: Sequence[Mapping[str, Any]] = (), errors: Sequence[Mapping[str, Any]] = ()) -> Dict[str, Any]:
    """一级降级源的返回体：与真实 ``fetch_all`` 同形状。"""
    return {
        "source": source,
        "series": [dict(row) for row in rows],
        "errors": [dict(item) for item in errors],
        "missing": [],
    }


# ---------------------------------------------------------------------------
# 条目 1：off-gap 的行不许被说成「返回空表」；缺口集合不按行重建
# ---------------------------------------------------------------------------

def test_item_01_rows_off_the_gap_caliber_get_their_own_reason():
    """akshare 只返回别的口径：旧实现记「返回空表，无逐条失败」，把有数说成没数。"""
    from fusion.macro import scheduler as macro_scheduler

    filled = macro_scheduler._fill_missing_series(
        ["pmi"],
        # 一级（统计局）只回别的口径的行：缺口在三级 akshare 才补上。
        nbs_fetcher=lambda: _leg("nbs", rows=[series_row("cpi_mom", "cpi_ppi")]),
        ak_fetcher=lambda: _leg("akshare", rows=[series_row("pmi", "pmi", 49.6)]),
        live_fallback=False,
    )

    assert filled["provider"] == "akshare"
    assert [row["series_code"] for row in filled["rows"]] == ["pmi"]
    assert filled["attempts"][0]["reason"] == "返回 1 条，均不在缺口口径内"
    assert filled["attempts"][0]["series"] == 0  # 供上的条数仍是 0，不许把 off-gap 行算进来


def test_item_01_a_leg_that_really_returned_nothing_keeps_the_empty_wording():
    """口径锁：整级真返回空表时，措辞与既有口径一致（不分叉出第三句话）。"""
    from fusion.macro import scheduler as macro_scheduler

    filled = macro_scheduler._fill_missing_series(
        ["pmi"],
        nbs_fetcher=lambda: _leg("nbs"),
        ak_fetcher=lambda: _leg("akshare", rows=[series_row("pmi", "pmi", 49.6)]),
        live_fallback=False,
    )

    assert filled["attempts"][0]["reason"] == "返回空表，无逐条失败"


def test_item_01_off_gap_rows_with_series_failures_report_both():
    """off-gap 与逐条失败同时发生时，两个事实都要在原因里，不许二选一。"""
    from fusion.macro import scheduler as macro_scheduler

    filled = macro_scheduler._fill_missing_series(
        ["pmi"],
        nbs_fetcher=lambda: _leg(
            "nbs",
            rows=[series_row("cpi_mom", "cpi_ppi")],
            errors=[{"series": "pmi", "error": "Timeout"}],
        ),
        ak_fetcher=lambda: _leg("akshare", rows=[series_row("pmi", "pmi", 49.6)]),
        live_fallback=False,
    )

    assert filled["attempts"][0]["reason"] == "返回 1 条，均不在缺口口径内，1 条取数失败"


# ---------------------------------------------------------------------------
# 条目 2：顶层 errors 逐腿累积，不许被后一级的赋值顶掉
# ---------------------------------------------------------------------------

def test_item_02_empty_round_counts_every_legs_series_failures():
    """akshare 挂两条、统计局挂一条：旧实现只报 1，少报了两条证据。"""
    from fusion.macro import scheduler as macro_scheduler

    chain = macro_scheduler.collect_chain(
        ak_fetcher=lambda: _leg(
            "akshare",
            errors=[{"series": "cpi_yoy", "error": "RateLimited"}, {"series": "pmi", "error": "RateLimited"}],
        ),
        nbs_fetcher=lambda: _leg("nbs", errors=[{"series": "social_financing", "error": "Timeout"}]),
        live_fallback=False,
    )

    assert chain["series"] == []
    assert len(chain["errors"]) == 3
    # 级序是统计局 → akshare → a-stock-data：nbs 那条排在最前，akshare 那两条跟着。
    assert [(item["provider"], item["series"]) for item in chain["errors"]] == [
        ("nbs", "social_financing"),
        ("akshare", "cpi_yoy"),
        ("akshare", "pmi"),
    ]
    # 按 provider 分开的那份明细照旧保留，两条读法不互相顶掉。
    assert [item["series"] for item in chain["errors_by_provider"]["akshare"]] == ["cpi_yoy", "pmi"]
    # 顶层列表与按 provider 那份是两个 list 对象：某处就地 append 不会串到另一处。
    assert chain["errors"] is not chain["errors_by_provider"]["akshare"]
    assert [item["series"] for item in chain["errors_by_provider"]["nbs"]] == ["social_financing"]


def test_item_02_empty_receipt_reports_the_accumulated_count(mysql_scratch):
    """回执里的 ``errors`` 是整轮的逐条失败条数，不是最后一级那一条。"""
    from fusion.macro import scheduler as macro_scheduler

    result = macro_scheduler.run_daily(
        live=True,
        ak_fetcher=lambda: _leg(
            "akshare",
            errors=[{"series": "cpi_yoy", "error": "RateLimited"}, {"series": "pmi", "error": "RateLimited"}],
        ),
        nbs_fetcher=lambda: _leg("nbs", errors=[{"series": "social_financing", "error": "Timeout"}]),
        engine=mysql_scratch("item02-empty"),
    )

    assert result["status"] == "empty"
    assert result["errors"] == 3
    # 逐级的逐条失败条数照旧按 provider 分开报：按数据集记之后同一级会出现多条，
    # 取「这一级一共挂了几条」要看同 provider 那几条的和，不是某一条。
    totals: Dict[str, int] = {}
    for item in result["attempts"]:
        totals.setdefault(item["provider"], item["errors"])
    assert totals["nbs"] == 1 and totals["akshare"] == 2


def test_item_02_success_round_keeps_the_failed_legs_detail():
    """统计局给了行：akshare 那两条失败仍是本轮事实，不许因为后来居上而消失。"""
    from fusion.macro import scheduler as macro_scheduler

    chain = macro_scheduler.collect_chain(
        ak_fetcher=lambda: _leg(
            "akshare", errors=[{"series": "cpi_yoy", "error": "RateLimited"}]
        ),
        nbs_fetcher=lambda: _leg(
            "nbs",
            rows=[series_row("pmi", "pmi", 49.5)],
            errors=[{"series": "social_financing", "error": "Timeout"}],
        ),
        live_fallback=False,
    )

    assert chain["provider"] == "nbs"
    assert len(chain["errors"]) == 2
    assert {item["provider"] for item in chain["errors"]} == {"akshare", "nbs"}
    assert chain["errors_by_provider"]["akshare"][0]["series"] == "cpi_yoy"


# ---------------------------------------------------------------------------
# 条目 3：任务路径的 trade_date 不许被空白所属期顶掉，回落要留痕
# ---------------------------------------------------------------------------

def test_item_03_whitespace_data_date_never_becomes_the_trade_date(caplog, mysql_scratch):
    """空白所属期在 ``or`` 上是真值：旧实现把它原样写成 trade_date，等于写了个空日期。

    D3-FIX18 起再进一步：空白所属期既不许写成空日期，也不许回落成「今天」——
    统计快照这一行干脆不写，读取走现场渲染。
    """
    from fusion.macro import nbs_api
    from fusion.macro import scheduler as macro_scheduler
    from fusion.macro import snapshot as macro_snapshot

    engine = mysql_scratch("item03-blank")
    stored = macro_snapshot.compose(series=nbs_api.demo_series(), source="nbs")
    stored["data_date"] = "   "

    with caplog.at_level(logging.WARNING, logger="fusion.macro.scheduler"):
        assert macro_scheduler._store_stat_snapshot(stored, engine=engine) is None

    assert macro_scheduler.load_stat_snapshot(engine=engine) is None
    # 不写这一行不是静默的：日志里能看见原来的 data_date 与「不写」的理由。
    assert any("data_date" in item.getMessage() for item in caplog.records)


def test_item_03_the_normal_task_path_never_hits_the_fallback(caplog, mysql_scratch):
    """口径锁：任务路径上 `data_date` 由 compose 的 `_data_date` 产出（所属期标签或 `YYYY-MM`），
    永远不会是空白；回落分支只作防御，不许在正常一轮里刷日志。"""
    from fusion.macro import nbs_api
    from fusion.macro import scheduler as macro_scheduler
    from fusion.macro import snapshot as macro_snapshot

    engine = mysql_scratch("item03-normal")
    stored = macro_snapshot.compose(series=nbs_api.demo_series(), source="nbs")
    assert stored["data_date"].strip() == stored["data_date"] and stored["data_date"]

    with caplog.at_level(logging.WARNING, logger="fusion.macro.scheduler"):
        assert macro_scheduler._store_stat_snapshot(stored, engine=engine) is not None

    assert not [item for item in caplog.records if "所属期" in item.getMessage()]
    assert macro_scheduler.load_stat_snapshot(engine=engine)["trade_date"] == stored["data_date"]


def test_item_03_a_real_period_is_kept_verbatim(mysql_scratch):
    """口径锁：有所属期就原样用所属期，不因为加了 strip 处理就改口径。"""
    from fusion.macro import nbs_api
    from fusion.macro import scheduler as macro_scheduler
    from fusion.macro import snapshot as macro_snapshot

    engine = mysql_scratch("item03-period")
    stored = macro_snapshot.compose(series=nbs_api.demo_series(), source="nbs")
    stored["data_date"] = " 2026-06 "

    assert macro_scheduler._store_stat_snapshot(stored, engine=engine) is not None
    assert macro_scheduler.load_stat_snapshot(engine=engine)["trade_date"] == "2026-06"


# ---------------------------------------------------------------------------
# 条目 4：被降级吞掉的快照写入失败必须留全量证据
# ---------------------------------------------------------------------------

def test_item_04_swallowed_stat_snapshot_failure_logs_the_reason(monkeypatch, caplog):
    """只打异常类名 = 把「Data too long for column」这条唯一线索扔掉。"""
    from fusion.macro import scheduler as macro_scheduler

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise ValueError("payload_json 落库失败：Data too long for column 'payload_json'")

    monkeypatch.setattr(macro_scheduler, "record_stat_snapshot", _boom)
    monkeypatch.setattr(macro_scheduler, "stat_body", lambda _stored: {"series": [{"a": 1}]})

    with caplog.at_level(logging.WARNING, logger="fusion.macro.scheduler"):
        assert macro_scheduler._store_stat_snapshot({"data_date": "2026-06"}) is None

    records = [item for item in caplog.records if "宏观统计快照写入失败" in item.getMessage()]
    assert records, "降级路径必须留一条日志"
    message = records[0].getMessage()
    assert "Data too long for column" in message  # 原始消息，不只是类名
    assert records[0].exc_info is not None  # 调用栈也留下，才追得到是哪次 dump/DDL
    assert records[0].exc_info[0] is ValueError


# ---------------------------------------------------------------------------
# 条目 5：单级取数失败同样要把原始消息与调用栈留下
# ---------------------------------------------------------------------------

def test_item_05_single_fetcher_failure_logs_the_message_and_traceback(caplog):
    """单级路径没有下一级可退：日志只剩类名时，现场就彻底没了。"""
    from fusion.macro import nbs_api
    from fusion.macro import scheduler as macro_scheduler
    from fusion.macro import snapshot as macro_snapshot

    def _boom() -> Any:
        raise RuntimeError("统计局接口不可用：easyquery.htm 返回 502")

    with caplog.at_level(logging.WARNING, logger="fusion.macro.scheduler"):
        result = macro_scheduler._run_single(
            _boom, engine=None, nbs_api=nbs_api, snapshot=macro_snapshot
        )

    assert result["status"] == "degraded"
    assert result["errors"] == 1
    records = [item for item in caplog.records if "宏观取数异常" in item.getMessage()]
    assert records
    assert "easyquery.htm 返回 502" in records[0].getMessage()
    assert records[0].exc_info is not None
    assert records[0].exc_info[0] is RuntimeError


# ---------------------------------------------------------------------------
# 条目 6：注入适配器的健康读数要能表达「关着」
# ---------------------------------------------------------------------------

def test_item_06_injected_adapter_can_report_a_disabled_health_state():
    """写死 ``enabled: True`` 时，注入路径无法表达关闭态，与基类口径不一致。"""
    from fusion.macro import scheduler as macro_scheduler

    adapter = macro_scheduler._InjectedOfficialAdapter(lambda: {"series": []}, enabled=False)
    assert adapter.enabled() is False
    assert adapter.health() == {
        "provider": macro_scheduler.PROVIDER_OFFICIAL,
        "module": "macro",
        "enabled": False,
    }


def test_item_06_injected_adapter_defaults_to_enabled_and_keeps_the_fetch_path():
    """口径锁：不传 ``enabled`` 时仍是「开着」，注入的 fetch 不受开关影响。"""
    from fusion.macro import scheduler as macro_scheduler

    adapter = macro_scheduler._InjectedOfficialAdapter(lambda: {"series": [{"a": 1}]})
    assert adapter.health()["enabled"] is True
    assert adapter.fetch() == {"series": [{"a": 1}]}


def test_item_06_registry_health_reflects_the_injected_state():
    """注册表聚合健康信息时读的是同一份 ``enabled``，不是写死的 True。"""
    from fusion.macro import scheduler as macro_scheduler

    registry = macro_scheduler.build_registry(lambda: {"series": []})
    assert registry.health()["adapters"][macro_scheduler.PROVIDER_OFFICIAL]["enabled"] is True

    disabled = macro_scheduler._InjectedOfficialAdapter(lambda: {"series": []}, enabled=False)
    registry_off = macro_scheduler.FusionAdapterRegistry()
    registry_off.register(disabled)
    assert registry_off.health()["adapters"][macro_scheduler.PROVIDER_OFFICIAL]["enabled"] is False


# ---------------------------------------------------------------------------
# 条目 2 的消费端：/macro/stat 实采回执的 sync.errors 也报整轮条数
# ---------------------------------------------------------------------------

def test_item_02_the_stat_receipt_reports_the_accumulated_error_count(macro_engine, monkeypatch):
    """运维读的是 `/macro/stat` 的 `sync.errors`：它也得是整轮条数，不是最后一级那一条。"""
    from conftest import authed_fusion_client

    from api.fusion.macro import MacroService, get_macro_service
    from fusion.macro import nbs_api
    from fusion.macro import scheduler as macro_scheduler

    real_chain = macro_scheduler.collect_chain
    monkeypatch.setattr(nbs_api, "live_enabled", lambda: True)
    # 注入两级离线取数器跑**真实**的 collect_chain：口径改动要落在同一条实现上才算数。
    monkeypatch.setattr(
        macro_scheduler,
        "collect_chain",
        lambda: real_chain(
            ak_fetcher=lambda: _leg(
                "akshare",
                errors=[
                    {"series": "cpi_yoy", "error": "RateLimited"},
                    {"series": "pmi", "error": "RateLimited"},
                ],
            ),
            nbs_fetcher=lambda: _leg(
                "nbs", errors=[{"series": "social_financing", "error": "Timeout"}]
            ),
            live_fallback=False,
        ),
    )
    service = MacroService(engine=macro_engine, fetcher=None)
    client = authed_fusion_client({get_macro_service: lambda: service})

    body = client.get("/v1/fusion/macro/stat", params={"sync": True}).json()

    assert body["sync"]["requested"] is True
    assert body["sync"]["live"] is True
    assert body["sync"]["fetched"] == 0
    assert body["sync"]["errors"] == 3
