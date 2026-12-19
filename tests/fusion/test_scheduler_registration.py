"""融合任务类型登记：全部任务类型在真实导入链上登记，且登记幂等、可分发。"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import temporary_mysql_database
import scheduler as base_scheduler

REPO_ROOT = Path(__file__).resolve().parents[2]
FUSION_DIR = REPO_ROOT / "fusion"

EXPECTED_TASK_TYPES = {
    "fusion_activity_daily",
    "fusion_longhubang_daily",
    "fusion_market_daily_backfill",
    "fusion_macro_poll",
    "fusion_monitor_tick",
    "fusion_news_poll",
    "fusion_picker_daily",
    "fusion_picker_pool_cleanup",
    "fusion_portfolio_daily",
    "fusion_review_daily",
    "fusion_sector_daily",
    "picker_snapshot_sync",
}

#: 同一模块登记多个任务类型时，除 ``run_daily`` 之外的额外登记项。
EXTRA_REGISTRATIONS = {
    "fusion.picker.scheduler": (("fusion_picker_pool_cleanup", "run_cleanup"),),
}

SCHEDULER_MODULES = {
    "fusion_activity_daily": "fusion.activity.scheduler",
    "fusion_market_daily_backfill": "fusion.market.backfill_scheduler",
    "fusion_longhubang_daily": "fusion.longhubang.scheduler",
    "fusion_macro_poll": "fusion.macro.scheduler",
    "fusion_news_poll": "fusion.news.scheduler",
    "fusion_picker_daily": "fusion.picker.scheduler",
    "fusion_review_daily": "fusion.review.scheduler",
    "picker_snapshot_sync": "fusion.market.picker_snapshot_backfill",
}

NEW_SCHEDULER_FILES = (
    "activity/scheduler.py",
    "longhubang/scheduler.py",
    "market/backfill_scheduler.py",
    "market/picker_snapshot_backfill.py",
    "macro/scheduler.py",
    "news/scheduler.py",
    "picker/scheduler.py",
    "review/scheduler.py",
)


class _RecordingRegistry:
    """只记录登记动作的注册表替身。"""

    def __init__(self) -> None:
        self.calls = []

    def register_task_handler(self, task_type, handler):
        self.calls.append((task_type, handler))
        return handler


class _LhbService:
    def __init__(self) -> None:
        self.calls = []

    def fetch(self, trade_date=None, top_n=None, include_seats=True):
        self.calls.append((trade_date, top_n, include_seats))
        return {"trade_date": "2026-03-03", "status": "success", "count": 3}


class _Collector:
    def __init__(self) -> None:
        self.calls = []

    def collect(self, demo=False, keys=None):
        self.calls.append((demo, list(keys or [])))
        return {"status": "ok", "requested": 2, "fetched": 5, "stored": 5, "duplicates": 0, "platforms": []}


class _PickerService:
    def __init__(self, count: int = 7) -> None:
        self.count = count
        self.calls = []

    async def run_all(self, strategy_ids=None, top_n=None, persist=True):
        self.calls.append((strategy_ids, top_n, persist))
        return (
            {"main_force": {"strategy_id": "main_force", "status": "success", "count": self.count}},
            {},
        )


class _Config:
    def __init__(self, on: bool = True) -> None:
        self.on = on

    def enabled(self, module: str) -> bool:
        return self.on


def _review_runner(user_id, start=None, end=None, scope="all", engine=None):
    return {"status": "success", "snapshot_id": 11, "period_start": "2026-02-01", "period_end": "2026-03-03"}


def _load(module_name: str):
    return importlib.import_module(module_name)


@pytest.fixture
def macro_db():
    """宏观快照的临时真库：任务体自己建表，用完删库。"""
    with temporary_mysql_database("sched-macro", install_schema=False) as engine:
        yield engine


@pytest.fixture
def trades_db():
    """一张空的成交审计表的临时真库：用例自己建它要的那张最小表。"""
    with temporary_mysql_database("sched-trades", install_schema=False) as engine:
        yield engine


def test_router_import_registers_all_expected_task_types():
    importlib.import_module("api.fusion.router")
    registered = set(base_scheduler.registered_task_types())
    assert registered == EXPECTED_TASK_TYPES


@pytest.mark.parametrize("task_type", sorted(EXPECTED_TASK_TYPES))
def test_every_registered_handler_is_callable(task_type):
    importlib.import_module("api.fusion.router")
    assert callable(base_scheduler.get_task_handler(task_type))


def test_unknown_task_type_returns_none():
    assert base_scheduler.run_task("fusion_not_registered") is None


@pytest.mark.parametrize("expected, module_name", sorted(SCHEDULER_MODULES.items()))
def test_module_task_type_matches_expected(expected, module_name):
    module = _load(module_name)
    assert module.TASK_TYPE == expected
    assert base_scheduler.get_task_handler(expected) is module.run_daily


def _expected_calls(module_name, module, expected):
    """模块登记后应产生的（任务类型, 处理函数）序列：``run_daily`` 在前。"""
    calls = [(expected, module.run_daily)]
    for task_type, handler_name in EXTRA_REGISTRATIONS.get(module_name, ()):
        calls.append((task_type, getattr(module, handler_name)))
    return calls


@pytest.mark.parametrize("expected, module_name", sorted(SCHEDULER_MODULES.items()))
def test_register_uses_module_task_type(expected, module_name):
    module = _load(module_name)
    registry = _RecordingRegistry()
    module.register(registry)
    assert registry.calls == _expected_calls(module_name, module, expected)


@pytest.mark.parametrize("expected, module_name", sorted(SCHEDULER_MODULES.items()))
def test_repeated_register_keeps_single_entry(expected, module_name):
    module = _load(module_name)
    module.register()
    module.register()
    _load(module_name)
    for task_type, _handler in _expected_calls(module_name, module, expected):
        assert base_scheduler.registered_task_types().count(task_type) == 1


@pytest.mark.parametrize("expected, module_name", sorted(SCHEDULER_MODULES.items()))
def test_handler_parameters_all_have_defaults(expected, module_name):
    module = _load(module_name)
    signature = inspect.signature(module.run_daily)
    missing = [
        name
        for name, parameter in signature.parameters.items()
        if parameter.default is inspect.Parameter.empty
        and parameter.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    ]
    assert missing == []


def test_longhubang_task_delegates_to_service():
    module = _load("fusion.longhubang.scheduler")
    service = _LhbService()
    result = base_scheduler.run_task(module.TASK_TYPE, "2026-03-03", 5, False, service=service)
    assert result["status"] == "success"
    assert service.calls == [("2026-03-03", 5, False)]


def test_longhubang_task_degrades_on_failure():
    module = _load("fusion.longhubang.scheduler")

    class _Broken:
        def fetch(self, *args, **kwargs):
            raise RuntimeError("取数通道异常")

    result = module.run_daily(service=_Broken())
    assert result["status"] == "degraded"
    assert result["count"] == 0


def test_news_task_delegates_to_collector():
    module = _load("fusion.news.scheduler")
    collector = _Collector()
    result = module.run_daily(demo=True, keys=["weibo"], collector=collector)
    assert result["task_type"] == module.TASK_TYPE
    assert result["stored"] == 5
    assert collector.calls == [(True, ["weibo"])]


def test_picker_task_wraps_async_entry():
    module = _load("fusion.picker.scheduler")
    service = _PickerService()
    result = module.run_daily(service=service, config=_Config(True))
    assert result["status"] == "success"
    assert result["count"] == 7
    assert service.calls == [(None, None, True)]


def test_picker_task_runs_inside_running_event_loop():
    module = _load("fusion.picker.scheduler")
    service = _PickerService(count=4)

    async def _scenario():
        return module.run_daily(service=service, config=_Config(True))

    result = asyncio.run(_scenario())
    assert result["status"] == "success"
    assert result["count"] == 4


def test_picker_task_returns_disabled_when_module_off():
    module = _load("fusion.picker.scheduler")
    service = _PickerService()
    result = module.run_daily(service=service, config=_Config(False))
    assert result["status"] == "disabled"
    assert service.calls == []


def test_macro_task_skips_when_live_switch_off():
    module = _load("fusion.macro.scheduler")
    result = module.run_daily(live=False)
    assert result["status"] == "disabled"
    assert result["series"] == 0


def test_macro_task_records_snapshot_of_fetched_series(macro_db):
    from fusion.macro import nbs_api

    module = _load("fusion.macro.scheduler")
    engine = macro_db
    result = module.run_daily(live=True, fetcher=lambda: {"series": nbs_api.demo_series(), "errors": []}, engine=engine)
    assert result["status"] == "success"
    assert result["series"] > 0
    assert result["snapshot_date"]


def test_review_task_skips_without_targets():
    module = _load("fusion.review.scheduler")
    result = module.run_daily(runner=_review_runner)
    assert result["status"] == "skipped"
    assert result["results"] == []


def test_review_task_runs_given_user():
    module = _load("fusion.review.scheduler")
    result = module.run_daily(user_id="7", runner=_review_runner)
    assert result["status"] == "success"
    assert result["results"][0]["user_id"] == "7"
    assert result["results"][0]["snapshot_id"] == 11


def test_review_task_isolates_user_failure():
    module = _load("fusion.review.scheduler")

    def _broken(user_id, start=None, end=None, scope="all", engine=None):
        raise RuntimeError("复盘失败")

    result = module.run_daily(user_id="7", runner=_broken)
    assert result["status"] == "partial"
    assert result["results"][0]["status"] == "failed"


def test_news_task_degrades_on_collector_failure():
    module = _load("fusion.news.scheduler")

    class _Broken:
        def collect(self, demo=False, keys=None):
            raise RuntimeError("平台接口异常")

    result = module.run_daily(collector=_Broken())
    assert result["status"] == "failed"
    assert result["stored"] == 0


def test_picker_task_degrades_when_strategy_raises():
    module = _load("fusion.picker.scheduler")

    class _Broken:
        async def run_all(self, strategy_ids=None, top_n=None, persist=True):
            raise RuntimeError("策略执行异常")

    result = module.run_daily(service=_Broken(), config=_Config(True))
    assert result["status"] == "failed"
    assert result["count"] == 0


def test_picker_task_degrades_inside_event_loop():
    module = _load("fusion.picker.scheduler")

    class _Broken:
        async def run_all(self, strategy_ids=None, top_n=None, persist=True):
            raise RuntimeError("策略执行异常")

    async def _scenario():
        return module.run_daily(service=_Broken(), config=_Config(True))

    result = asyncio.run(_scenario())
    assert result["status"] == "failed"


def test_picker_task_records_partial_failures():
    module = _load("fusion.picker.scheduler")

    class _Partial:
        async def run_all(self, strategy_ids=None, top_n=None, persist=True):
            return ({"main_force": {"strategy_id": "main_force", "status": "success", "count": 3}}, {"nlp": "RuntimeError"})

    result = module.run_daily(service=_Partial(), config=_Config(True))
    assert result["status"] == "partial"
    assert result["failures"] == {"nlp": "RuntimeError"}
    assert result["count"] == 3


def test_macro_task_degrades_when_fetch_raises():
    module = _load("fusion.macro.scheduler")

    def _broken():
        raise RuntimeError("统计局接口不可用")

    result = module.run_daily(live=True, fetcher=_broken)
    assert result["status"] == "degraded"
    assert result["errors"] == 1


def test_macro_task_writes_no_snapshot_without_series(macro_db):
    from sqlalchemy import text

    from fusion.macro import snapshot as macro_snapshot

    module = _load("fusion.macro.scheduler")
    engine = macro_db
    result = module.run_daily(
        live=True,
        fetcher=lambda: {"series": [], "errors": [{"series": "gdp", "error": "Timeout"}]},
        engine=engine,
    )
    assert result["status"] == "empty"
    assert result["snapshot_date"] is None
    macro_snapshot.ensure_schema(engine=engine)
    with engine.begin() as conn:
        rows = conn.execute(text(f"SELECT COUNT(*) FROM {macro_snapshot.TABLE}")).scalar()
    assert rows == 0


def test_review_task_covers_every_user_with_trades(trades_db):
    from sqlalchemy import text

    module = _load("fusion.review.scheduler")
    engine = trades_db
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE fusion_trade_log ("
            "id INTEGER NOT NULL AUTO_INCREMENT PRIMARY KEY, user_id VARCHAR(191))"
        ))
        conn.execute(text("INSERT INTO fusion_trade_log (user_id) VALUES ('7'), ('9'), ('7')"))
    seen = []

    def _runner(user_id, start=None, end=None, scope="all", engine=None):
        seen.append(user_id)
        return {"status": "success", "snapshot_id": len(seen)}

    result = module.run_daily(engine=engine, runner=_runner)
    assert result["status"] == "success"
    assert result["users"] == 2
    assert sorted(seen) == ["7", "9"]


class _ActivityService:
    """资金活跃度任务体的替身：只记录入参，回一份端点形状的响应体。"""

    def __init__(self, body=None, error=None) -> None:
        self.calls = []
        self.error = error
        self.body = body if body is not None else {
            "status": "ok",
            "stale": False,
            "partial": False,
            "trade_date": "2026-11-06",
            "limit_up": {"count": 42, "lianban_dist": {"1": 30}},
            "limit_down": {"count": 6},
            "margin": {"balance": 1.7e12, "short_balance": 8.2e10, "change_pct": 0.31},
            "turnover": {"current": 2.05, "ma5": 1.98, "source": "tencent"},
            "errors": [],
            "message": "",
            "sync": {"requested": True, "live": True, "fetched": 3, "errors": 0},
        }

    def sync(self, trade_date=None):
        self.calls.append(trade_date)
        if self.error is not None:
            raise self.error
        return dict(self.body)


def test_activity_task_delegates_to_the_service_sync_entry():
    module = _load("fusion.activity.scheduler")
    service = _ActivityService()
    result = module.run_daily(trade_date="2026-11-06", live=True, service=service)
    assert result["task_type"] == module.TASK_TYPE
    assert result["status"] == module.STATUS_SUCCESS
    assert result["count"] == 42
    assert result["stored"] == 1
    assert result["fetched"] == 3
    assert service.calls == ["2026-11-06"]


def test_activity_task_honours_the_live_switch():
    module = _load("fusion.activity.scheduler")
    service = _ActivityService()
    result = module.run_daily(live=False, service=service)
    assert result["status"] == module.STATUS_DISABLED
    assert result["stored"] == 0
    assert service.calls == [], "开关关着时不许调取数入口"


def test_activity_task_skips_a_non_trading_day(monkeypatch):
    module = _load("fusion.activity.scheduler")
    monkeypatch.setattr(module, "is_trade_day", lambda value: False)
    service = _ActivityService()
    result = module.run_daily(live=True, service=service)
    assert result["status"] == module.STATUS_SKIPPED
    assert service.calls == []


def test_activity_task_runs_a_pinned_day_even_on_a_rest_day(monkeypatch):
    """钉了业务日就是补录/复现：交易日历不再挡它。"""
    module = _load("fusion.activity.scheduler")
    monkeypatch.setattr(module, "is_trade_day", lambda value: False)
    service = _ActivityService()
    result = module.run_daily(trade_date="2026-11-07", live=True, service=service)
    assert result["status"] == module.STATUS_SUCCESS
    assert service.calls == ["2026-11-07"]


def test_activity_task_reports_degraded_when_replaying_the_previous_snapshot():
    module = _load("fusion.activity.scheduler")
    body = _ActivityService().body
    body.update({"stale": True, "trade_date": "2026-11-05", "message": "资金数据源不可用"})
    result = module.run_daily(trade_date="2026-11-06", live=True, service=_ActivityService(body))
    assert result["status"] == module.STATUS_DEGRADED
    assert result["stale"] is True
    assert result["stored"] == 0
    assert result["trade_date"] == "2026-11-05"
    assert result["message"] == "资金数据源不可用"


def test_activity_task_reports_partial_and_empty(monkeypatch):
    module = _load("fusion.activity.scheduler")
    # 交易日闸门钉成开市：本用例问的是「回执怎么判状态」，不是「今天开不开市」。
    # 不钉就跟着真时钟走，非交易日先被 skipped 早退挡掉，取数入口一次都不会被碰。
    monkeypatch.setattr(module, "is_trade_day", lambda value: True)
    partial = _ActivityService().body
    partial.update({"partial": True, "message": "部分指标取数失败"})
    assert module.run_daily(live=True, service=_ActivityService(partial))["status"] == module.STATUS_PARTIAL
    empty = _ActivityService().body
    empty.update({"status": "empty", "stale": True, "limit_up": {"count": None}})
    receipt = module.run_daily(live=True, service=_ActivityService(empty))
    assert receipt["status"] == module.STATUS_EMPTY
    assert receipt["count"] is None


def test_activity_task_degrades_on_a_service_failure(monkeypatch):
    module = _load("fusion.activity.scheduler")
    # 同上：不钉闸门的话，非交易日会先回 skipped，取数异常根本走不到降级分支。
    monkeypatch.setattr(module, "is_trade_day", lambda value: True)
    result = module.run_daily(live=True, service=_ActivityService(error=RuntimeError("取数通道异常")))
    assert result["status"] == module.STATUS_ERROR
    assert "取数通道异常" in result["message"]


PACKAGE_TO_TASKS = {
    "fusion.longhubang": ("fusion_longhubang_daily",),
    "fusion.macro": ("fusion_macro_poll",),
    "fusion.monitor": ("fusion_monitor_tick",),
    "fusion.news": ("fusion_news_poll",),
    "fusion.picker": ("fusion_picker_daily", "fusion_picker_pool_cleanup"),
    "fusion.review": ("fusion_review_daily",),
}


@pytest.mark.parametrize("package, task_types", sorted(PACKAGE_TO_TASKS.items()))
def test_package_import_alone_registers_only_its_task(package, task_types):
    """单独导入某个包即完成登记；不依赖 api 层，也不牵连其它模块。"""
    code = f"import {package}\nimport scheduler\nprint(','.join(scheduler.registered_task_types()))"
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))
    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert done.returncode == 0, done.stderr
    assert sorted(done.stdout.strip().split(",")) == sorted(task_types)


def test_news_task_runs_real_demo_collection_into_temp_db():
    """真实采集器走 demo 分支：去重与落库都在既有实现里，任务体只带回结果。"""
    from fusion.news import collector as news_collector

    module = _load("fusion.news.scheduler")
    result = module.run_daily(demo=True, keys=["jinritoutiao"])
    assert result["status"] == news_collector.STATUS_DEMO
    assert result["stored"] > 0
    assert news_collector.latest_fetched_at()


def test_review_task_runs_real_snapshot_for_seeded_user(review_engine):
    """真实复盘入口：种子成交写好后，任务体直接调既有 run 落快照。"""
    import review_data

    review_data.seed_script(review_engine)
    module = _load("fusion.review.scheduler")
    result = module.run_daily(user_id="u1", start="2026-09-01", end="2026-09-30", engine=review_engine)
    assert result["status"] == "success"
    assert result["results"][0]["trade_count"] == 5
    assert result["results"][0]["snapshot_id"]


def test_review_task_discovers_seeded_user_from_trade_log(review_engine):
    """未传 user_id 时按成交审计表去重找用户，再逐个跑真实复盘。"""
    import review_data

    review_data.seed_script(review_engine)
    module = _load("fusion.review.scheduler")
    result = module.run_daily(start="2026-09-01", end="2026-09-30", engine=review_engine)
    assert result["users"] == 1
    assert result["status"] == "success"
    assert result["results"][0]["user_id"] == "u1"


def test_longhubang_task_runs_real_service(monkeypatch):
    """真实龙虎榜入口：适配器给一份载荷，任务体负责取数、落库、打分全链。"""
    from fusion.adapters import FusionAdapter, FusionAdapterRegistry
    from fusion.config import FusionConfig
    from fusion.longhubang import fetch as lhb_fetch
    from fusion.longhubang import score as lhb_score

    day = "2025-06-10"

    class _Adapter(FusionAdapter):
        module = "longhubang"
        name = "lhb_exchange"

        def __init__(self) -> None:
            super().__init__(FusionConfig({"FUSION_ENABLE_LONGHUBANG": "true"}), backoff_base=0.0)

        def _fetch(self, *args, **kwargs):
            return {
                "source": "stub",
                "stocks": [
                    {
                        "trade_date": day,
                        "symbol": "600519",
                        "name": "贵州茅台",
                        "reason": "日涨幅偏离值达7%的前5只证券",
                        "pct_chg": 1.68,
                        "turnover": 1.25,
                        "buy_amt": 410_000_000.0,
                        "sell_amt": 120_000_000.0,
                        "net_amt": 290_000_000.0,
                    }
                ],
                "records": [
                    {
                        "trade_date": day,
                        "symbol": "600519",
                        "name": "贵州茅台",
                        "seat": "中信证券股份有限公司上海溧阳路证券营业部",
                        "buy_amt": 186_000_000.0,
                        "sell_amt": 0.0,
                        "net_amt": 186_000_000.0,
                        "reason": "日涨幅偏离值达7%的前5只证券",
                    },
                    {
                        "trade_date": day,
                        "symbol": "600519",
                        "name": "贵州茅台",
                        "seat": "机构专用",
                        "buy_amt": 120_000_000.0,
                        "sell_amt": 30_000_000.0,
                        "net_amt": 90_000_000.0,
                        "reason": "日涨幅偏离值达7%的前5只证券",
                    },
                ],
            }

    registry = FusionAdapterRegistry()
    registry.register(_Adapter())
    monkeypatch.setattr(lhb_fetch, "is_trade_day", lambda value: True)
    service = lhb_fetch.LonghubangService(registry=registry, chain="lhb_exchange")
    module = _load("fusion.longhubang.scheduler")
    result = module.run_daily(day, 5, True, service=service)
    assert result["status"] == "success"
    assert result["count"] == 1
    assert result["seat_rows"] == 2
    assert lhb_score.load_scores(day)[0]["symbol"] == "600519"


def test_scheduler_files_build_no_timer_of_their_own():
    banned = ("APScheduler", "BackgroundScheduler", "while True", "schedule.every", "threading.Timer")
    for relative in NEW_SCHEDULER_FILES:
        source = (FUSION_DIR / relative).read_text(encoding="utf-8")
        for token in banned:
            assert token not in source, f"{relative} 出现自建调度痕迹：{token}"


def test_scheduler_files_do_not_touch_base_scheduling_tables():
    forbidden = ("scheduled_analyses", "ScheduledAnalysisDB", "scheduler.main")
    for relative in NEW_SCHEDULER_FILES:
        source = (FUSION_DIR / relative).read_text(encoding="utf-8")
        for token in forbidden:
            assert token not in source, f"{relative} 不得改写底座调度表/核心：{token}"
