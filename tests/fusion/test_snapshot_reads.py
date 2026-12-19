"""快照读路径：两个接口优先读预计算结果，没有快照才现场算。

四条口径：
1. 有快照直接读，``computed_live=false``，且不再调用现场计算的函数；
2. 无快照现场算一次，``computed_live=true``；
3. 计算失败或结果为空都不写快照，空结果不进快照；
4. 宏观任务键改名后，注册表与派发表只认新键，间隔 1800 秒。
"""

from __future__ import annotations

import inspect
import json
import logging

import pytest

import scheduler as base_scheduler
from api.fusion import deps as fusion_deps
from api.fusion import news_flow
from api.fusion.macro import MacroService
from fusion.macro import nbs_api
from fusion.macro import scheduler as macro_scheduler
from fusion.macro import snapshot as macro_snapshot
from fusion.news import collector as news_collector
from fusion.news import scheduler as news_scheduler
from fusion.news import sentiment as news_sentiment
from scheduler import fusion_dispatch

#: 固定采集时刻，便于断言业务日期。
STAMP = "2026-03-06T09:30:00+00:00"

#: 三条不同平台的原文，覆盖四个类目里的两类。
SEED_ROWS = (
    {
        "platform": "weibo",
        "category": "social",
        "title": "半导体设备订单回暖 龙头厂商上调全年出货",
        "url": "https://example.invalid/news/1",
        "hot_value": 9600,
        "fetched_at": STAMP,
    },
    {
        "platform": "toutiao",
        "category": "news",
        "title": "半导体设备订单回暖带动上游材料涨价",
        "url": "https://example.invalid/news/2",
        "hot_value": 7400,
        "fetched_at": STAMP,
    },
    {
        "platform": "zhihu",
        "category": "social",
        "title": "半导体设备国产化提速 机构调研密集",
        "url": "https://example.invalid/news/3",
        "hot_value": 6100,
        "fetched_at": STAMP,
    },
)


class _MarketStub:
    """市场情绪替身：只回占位并记调用次数，不发任何外部请求。"""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, enabled=None, service=None):
        self.calls += 1
        return {
            "status": "unavailable",
            "reason": "market_live_disabled",
            "fear_greed": None,
        }


class _CollectorStub:
    """采集器替身：只回结果字典，不碰网络也不写库。"""

    def __init__(self, stored: int = 0) -> None:
        self.stored = stored

    def collect(self, demo=False, keys=None):
        return {
            "status": "ok",
            "requested": 1,
            "fetched": self.stored,
            "stored": self.stored,
            "duplicates": 0,
            "platforms": [],
        }


def _seed_news_rows() -> None:
    """把三条原文写进临时库，供情绪计算与快照读取复用。"""
    worker = news_collector.NewsCollector(interval_sec=0)
    worker.store(news_collector.prepare_rows(SEED_ROWS)["rows"])


def _row_count(table: str, engine=None, ensure=None) -> int:
    """某张表的行数（只读）；先幂等建表，空库也能数出 0。"""
    from sqlalchemy import text

    from fusion import db as fusion_db

    if ensure is not None:
        ensure(engine=engine)
    target = engine if engine is not None else fusion_db.get_engine()
    with target.begin() as conn:
        return int(conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar() or 0)


def _run_macro_task(engine):
    """跑一轮宏观任务：注入演示序列，取数与落库都落在给定引擎。"""
    return macro_scheduler.run_daily(
        live=True,
        fetcher=lambda: {"series": nbs_api.demo_series(), "errors": []},
        engine=engine,
    )


# ---------------------------------------------------------------------------
# 一、有快照：读快照，computed_live=false
# ---------------------------------------------------------------------------

def test_news_endpoint_reads_snapshot_without_recomputing(isolated_news_engine, monkeypatch):
    stub = _MarketStub()
    monkeypatch.setattr(news_sentiment, "market_sentiment", stub)
    _seed_news_rows()
    body = news_scheduler.sentiment_body(
        news_scheduler.platform_rows(),
        as_of=news_scheduler.latest_stamp(),
        stream_limit=news_scheduler.STREAM_LIMIT,
    )
    stored_row = news_scheduler.record_sentiment_snapshot(body)
    assert stored_row is not None and stub.calls == 1

    payload = news_flow.NewsFlowService().sentiment()
    assert payload["computed_live"] is False
    assert payload["computed_at"] == stored_row["computed_at"]
    assert payload["total_items"] == stored_row["total_items"] == len(SEED_ROWS)
    assert payload["as_of"] == STAMP
    assert len(payload["items"]) == len(SEED_ROWS)
    assert stub.calls == 1, "读快照时不得再算一遍市场情绪"


def test_macro_endpoint_reads_snapshot_without_rendering(macro_engine, monkeypatch):
    result = _run_macro_task(macro_engine)
    assert result["status"] == "success"
    assert result["stat_snapshot"]

    def _boom(row):
        raise AssertionError("读快照时不得现场渲染")

    monkeypatch.setattr(macro_scheduler, "stat_body", _boom)
    body = MacroService(engine=macro_engine).stat()
    assert body["computed_live"] is False
    assert body["computed_at"] == result["stat_snapshot"]
    assert body["snapshot_date"] == result["snapshot_date"]
    assert body["total_rows"] > 0


def test_news_snapshot_read_honours_the_stream_limit(isolated_news_engine, monkeypatch):
    monkeypatch.setattr(news_sentiment, "market_sentiment", _MarketStub())
    _seed_news_rows()
    body = news_scheduler.sentiment_body(
        news_scheduler.platform_rows(), as_of=STAMP, stream_limit=news_scheduler.STREAM_LIMIT
    )
    news_scheduler.record_sentiment_snapshot(body)

    payload = news_flow.NewsFlowService().sentiment(stream_limit=2)
    assert payload["computed_live"] is False
    assert len(payload["items"]) == 2
    assert payload["total_items"] == len(SEED_ROWS)


def test_snapshot_rows_are_appended_not_overwritten(isolated_news_engine, monkeypatch):
    monkeypatch.setattr(news_sentiment, "market_sentiment", _MarketStub())
    _seed_news_rows()
    body = news_scheduler.sentiment_body(
        news_scheduler.platform_rows(), as_of=STAMP, stream_limit=news_scheduler.STREAM_LIMIT
    )
    first = news_scheduler.record_sentiment_snapshot(body)
    second = news_scheduler.record_sentiment_snapshot(body)
    assert _row_count(news_scheduler.SENTIMENT_TABLE, ensure=news_scheduler.ensure_sentiment_schema) == 2
    latest = news_scheduler.load_sentiment_snapshot()
    assert latest["computed_at"] == second["computed_at"]
    assert latest["payload"]["total_items"] == first["total_items"]


# ---------------------------------------------------------------------------
# 二、无快照：现场算，computed_live=true
# ---------------------------------------------------------------------------

def test_news_endpoint_computes_live_without_snapshot(isolated_news_engine, monkeypatch):
    stub = _MarketStub()
    monkeypatch.setattr(news_sentiment, "market_sentiment", stub)
    _seed_news_rows()
    assert news_scheduler.load_sentiment_snapshot() is None

    payload = news_flow.NewsFlowService().sentiment()
    assert payload["computed_live"] is True
    assert payload["computed_at"]
    assert payload["total_items"] == len(SEED_ROWS)
    assert stub.calls == 1
    assert news_scheduler.load_sentiment_snapshot() is None, "读端点不写快照"


def test_macro_endpoint_renders_live_without_snapshot(macro_engine):
    macro_snapshot.record(
        macro_snapshot.compose(series=nbs_api.demo_series(), demo=True), engine=macro_engine
    )
    body = MacroService(engine=macro_engine).stat()
    assert body["computed_live"] is True
    assert body["computed_at"]
    assert body["status"] == "ok"
    assert macro_scheduler.load_stat_snapshot(engine=macro_engine) is None


def test_macro_endpoint_marks_live_on_empty_store(macro_engine):
    body = MacroService(engine=macro_engine).stat()
    assert body["computed_live"] is True
    assert body["status"] == "empty"
    assert body["series"] == []


def test_demo_paths_keep_the_field_and_stay_live(isolated_news_engine, macro_engine):
    from fusion.news import collector as _collector

    news = news_flow.NewsFlowService().sentiment(demo=True)
    assert news["computed_live"] is True
    assert news["demo"] is True
    assert news["total_items"] == len(_collector.demo_rows())

    stat = MacroService(engine=macro_engine).stat(demo=True)
    assert stat["computed_live"] is True
    assert stat["demo"] is True
    assert stat["total_rows"] > 0


# ---------------------------------------------------------------------------
# 三、空结果与失败都不写快照
# ---------------------------------------------------------------------------

def test_news_task_writes_no_snapshot_for_empty_store(isolated_news_engine):
    result = news_scheduler.run_daily(collector=_CollectorStub(stored=0))
    assert result["status"] == "ok"
    assert result["sentiment_snapshot"] == {"written": False, "reason": "empty"}
    assert _row_count(news_scheduler.SENTIMENT_TABLE, ensure=news_scheduler.ensure_sentiment_schema) == 0


def test_news_task_writes_no_snapshot_when_math_raises(isolated_news_engine, monkeypatch):
    _seed_news_rows()

    def _boom(*args, **kwargs):
        raise RuntimeError("情绪计算异常")

    monkeypatch.setattr(news_scheduler, "sentiment_body", _boom)
    result = news_scheduler.run_daily(collector=_CollectorStub(stored=len(SEED_ROWS)))
    assert result["status"] == "ok", "快照失败不得影响采集结果回传"
    assert result["sentiment_snapshot"]["written"] is False
    assert result["sentiment_snapshot"]["reason"] == "RuntimeError"
    assert news_scheduler.load_sentiment_snapshot() is None


def test_news_collect_failure_writes_no_snapshot(isolated_news_engine):
    class _Broken:
        def collect(self, demo=False, keys=None):
            raise RuntimeError("平台接口异常")

    result = news_scheduler.run_daily(collector=_Broken())
    assert result["status"] == "failed"
    assert result["sentiment_snapshot"] == {"written": False, "reason": "collect_failed"}
    assert _row_count(news_scheduler.SENTIMENT_TABLE, ensure=news_scheduler.ensure_sentiment_schema) == 0


def test_news_demo_run_writes_no_snapshot(isolated_news_engine):
    result = news_scheduler.run_daily(demo=True, keys=["weibo"])
    assert result["sentiment_snapshot"] == {"written": False, "reason": "demo"}
    assert _row_count(news_scheduler.SENTIMENT_TABLE, ensure=news_scheduler.ensure_sentiment_schema) == 0


def test_news_task_records_snapshot_after_collection(isolated_news_engine, monkeypatch):
    monkeypatch.setattr(news_sentiment, "market_sentiment", _MarketStub())
    _seed_news_rows()
    result = news_scheduler.run_daily(collector=_CollectorStub(stored=len(SEED_ROWS)))
    recorded = result["sentiment_snapshot"]
    assert recorded["written"] is True
    assert recorded["total_items"] == len(SEED_ROWS)
    assert recorded["trade_date"] == "2026-03-06"

    stored = news_scheduler.load_sentiment_snapshot()
    assert stored["payload"]["total_items"] == len(SEED_ROWS)
    assert stored["payload"]["market_sentiment"]["status"] == "unavailable"
    assert news_flow.NewsFlowService().sentiment()["computed_live"] is False


def test_macro_task_writes_no_stat_snapshot_without_series(macro_engine):
    result = macro_scheduler.run_daily(
        live=True,
        fetcher=lambda: {"series": [], "errors": [{"series": "gdp", "error": "Timeout"}]},
        engine=macro_engine,
    )
    assert result["status"] == "empty"
    assert result["stat_snapshot"] is None
    assert macro_scheduler.load_stat_snapshot(engine=macro_engine) is None
    assert _row_count(macro_scheduler.STAT_TABLE, engine=macro_engine, ensure=macro_scheduler.ensure_stat_schema) == 0


def test_macro_task_keeps_snapshot_schema_of_both_tables(macro_engine):
    result = _run_macro_task(macro_engine)
    assert _row_count(macro_snapshot.TABLE, engine=macro_engine) == 1
    assert _row_count(macro_scheduler.STAT_TABLE, engine=macro_engine, ensure=macro_scheduler.ensure_stat_schema) == 1
    stored = macro_scheduler.load_stat_snapshot(engine=macro_engine)
    assert stored["trade_date"] == result["data_date"]
    assert stored["total_rows"] == len(nbs_api.demo_series())


# ---------------------------------------------------------------------------
# 四、任务键改名与建表口径
# ---------------------------------------------------------------------------

def test_macro_task_key_is_poll_and_the_old_key_is_gone():
    assert base_scheduler.get_task_handler("fusion_macro_poll") is macro_scheduler.run_daily
    assert "fusion_macro_poll" in base_scheduler.registered_task_types()
    assert fusion_dispatch.DISPATCH_TABLE["fusion_macro_poll"] == (1800, None)
    # 旧键名按片段拼接，让 .py 里的字面量保持零残留，同时钉死「不得回退」。
    legacy = "fusion_macro" + "_daily"
    assert legacy not in base_scheduler.registered_task_types()
    assert legacy not in fusion_dispatch.DISPATCH_TABLE
    source = open(macro_scheduler.__file__, encoding="utf-8").read()
    assert legacy not in source
    assert legacy not in open(fusion_dispatch.__file__, encoding="utf-8").read()


def test_snapshot_tables_keep_no_foreign_key_and_required_columns():
    ddl = "\n".join(list(news_scheduler.SENTIMENT_DDL) + list(macro_scheduler.STAT_DDL))
    assert "FOREIGN KEY" not in ddl.upper()
    for table in (news_scheduler.SENTIMENT_TABLE, macro_scheduler.STAT_TABLE):
        assert table.startswith("fusion_")
        assert f"CREATE TABLE IF NOT EXISTS {table}" in ddl
    for column in ("trade_date", "computed_at", "payload_json"):
        assert f"{column} " in ddl

# ---------------------------------------------------------------------------
# 五、快照缺陷回归：损坏留痕、新鲜度不冻结、提示语分状态、业务日用北京时间、条数一致
# ---------------------------------------------------------------------------

#: 北京时间 00:30 那一刻，对应 UTC 前一天 16:30：取 UTC 日期会整日错一天。
BEIJING_EARLY_STAMP = "2026-10-28T16:30:00+00:00"


def _insert_raw_snapshot(table, columns, row, engine=None) -> None:
    """按声明列插一行原始快照（只 INSERT，不改历史行），供构造损坏正文用。"""
    from fusion import db as fusion_db

    fusion_db.insert_row(table, row, columns, engine=engine)


def _broken_news_snapshot(payload_json='{"news": [1, 2', trade_date="2026-10-29") -> None:
    """写一行正文解不出来的情绪快照。"""
    news_scheduler.ensure_sentiment_schema()
    _insert_raw_snapshot(
        news_scheduler.SENTIMENT_TABLE,
        news_scheduler.SENTIMENT_COLUMNS,
        {
            "trade_date": trade_date,
            "computed_at": "2026-10-29T01:00:00+00:00",
            "total_items": 3,
            "payload_json": payload_json,
        },
    )


def _macro_row(data_date, snapshot_date="2026-10-28", series=None):
    """构造一份宏观快照行（形状与 ``snapshot.load_latest`` 一致），不落库。"""
    return {
        "snapshot_date": snapshot_date,
        "data_date": data_date,
        "demo": False,
        "source": "nbs",
        "stale": False,
        "updated_at": "2026-10-28T12:00:00+00:00",
        "cycle": {},
        "kondratiev": {},
        "policy": {},
        "indicators": [],
        "industry_map": [],
        "series": list(series if series is not None else nbs_api.demo_series()),
        "datasets": nbs_api.dataset_counts(nbs_api.demo_series(), demo=False),
        "errors": [],
        "raw": {},
    }


def test_broken_news_snapshot_warns_and_falls_back_to_live(isolated_news_engine, caplog, monkeypatch):
    """真1：正文坏掉必须留 WARNING 并说清是坏行，不能与「没有快照」同值又无声。"""
    import logging as _logging

    monkeypatch.setattr(news_sentiment, "market_sentiment", _MarketStub())
    _seed_news_rows()
    _broken_news_snapshot()

    with caplog.at_level(_logging.WARNING, logger=news_scheduler.__name__):
        assert news_scheduler.load_sentiment_snapshot() is None, "损坏快照仍要降级返回 None"

    warnings = [record.getMessage() for record in caplog.records if record.levelno >= _logging.WARNING]
    assert any("解码失败" in text for text in warnings), warnings
    assert any("JSONDecodeError" in text for text in warnings), warnings
    assert any("2026-10-29" in text for text in warnings), "WARNING 里要带快照标识"

    body = news_flow.NewsFlowService().sentiment()
    assert body["computed_live"] is True, "坏快照要降级成现场算，而不是回空"
    assert body["total_items"] == len(SEED_ROWS)


def test_missing_news_snapshot_logs_nothing(isolated_news_engine, caplog):
    """真1 另一面：没有快照是正常的首次状态，不得打 WARNING，两种 None 要分得清。"""
    import logging as _logging

    _seed_news_rows()
    with caplog.at_level(_logging.WARNING, logger=news_scheduler.__name__):
        assert news_scheduler.load_sentiment_snapshot() is None

    assert [record.getMessage() for record in caplog.records if record.levelno >= _logging.WARNING] == []


def test_broken_macro_snapshot_warns_and_falls_back_to_live(macro_engine, caplog):
    """真1 同类：宏观统计快照正文坏掉同样要留 WARNING，不许静默。"""
    import logging as _logging

    macro_scheduler.ensure_stat_schema(engine=macro_engine)
    _insert_raw_snapshot(
        macro_scheduler.STAT_TABLE,
        macro_scheduler.STAT_COLUMNS,
        {
            "trade_date": "2026-10-28",
            "computed_at": "2026-10-28T12:00:00+00:00",
            "source": "nbs",
            "total_rows": 48,
            "payload_json": "{not-json",
        },
        engine=macro_engine,
    )
    with caplog.at_level(_logging.WARNING, logger=macro_scheduler.__name__):
        assert macro_scheduler.load_stat_snapshot(engine=macro_engine) is None

    warnings = [record.getMessage() for record in caplog.records if record.levelno >= _logging.WARNING]
    assert any("解码失败" in text and "JSONDecodeError" in text for text in warnings), warnings

    body = MacroService(engine=macro_engine).stat()
    assert body["computed_live"] is True
    assert body["status"] == "empty", "坏快照 + 空库：不给数字"


def test_macro_snapshot_read_recomputes_staleness(macro_engine):
    """真2：读快照不得沿用写入时刻的 stale/lag/message，必须按当下重算。"""
    frozen = macro_snapshot.compose(series=nbs_api.demo_series(), source="nbs")
    frozen["data_date"] = "2025-01"
    # 写入那一刻的判定被冻结成「新鲜」；把持久化正文原样回放就会长期报新鲜。
    frozen.update(
        {
            "stale": False,
            "stale_state": macro_snapshot.STALE_FRESH,
            "data_lag_months": 0,
            "data_lag_label": "",
            "message": "",
        }
    )
    assert macro_scheduler.record_stat_snapshot(frozen, engine=macro_engine) is not None

    body = MacroService(engine=macro_engine).stat()
    assert body["computed_live"] is False, "取数正文仍来自快照"
    assert body["stale"] is True, "越放越旧的快照不得继续报新鲜"
    assert body["stale_state"] == macro_snapshot.STALE_EXPIRED
    assert body["total_rows"] > 0, "统计不该被重算丢掉"
    assert body["series"] == [], "序列正文不再随响应下发"
    # 正文没被重算丢掉，只是不再下发：落库那份仍是全量，读路径照旧能取到。
    stored_payload = macro_scheduler.load_stat_snapshot(engine=macro_engine)["payload"]
    assert len(stored_payload["series"]) == len(nbs_api.demo_series())
    expected_lag = macro_snapshot.data_lag_months({"data_date": "2025-01"})
    assert body["data_lag_months"] == expected_lag > 0
    assert body["data_lag_months"] != frozen["data_lag_months"], "滞后月数不得沿用旧值"
    assert body["data_lag_label"] == f"数据滞后 {expected_lag} 个月"
    assert "标注 stale=true" in body["message"]


def test_macro_snapshot_read_keeps_fresh_snapshot_fresh(macro_engine):
    """真2 另一面：重算不等于一律判过期，当下所属期新的快照仍回 stale=false。"""
    from datetime import date as _date

    fresh = macro_snapshot.compose(series=nbs_api.demo_series(), source="nbs")
    fresh["data_date"] = _date.today().isoformat()[:7]
    macro_scheduler.record_stat_snapshot(fresh, engine=macro_engine)

    body = MacroService(engine=macro_engine).stat()
    assert body["computed_live"] is False
    assert body["stale"] is False
    assert body["stale_state"] == macro_snapshot.STALE_FRESH
    assert body["message"] == ""


def test_stat_message_separates_unknown_from_expired():
    """真3：unknown 与 expired 的提示语必须不同，且各自点明原因。"""
    unknown = macro_scheduler.stat_body(_macro_row(""))
    expired = macro_scheduler.stat_body(_macro_row("2025-01"))

    assert unknown["stale"] is True and expired["stale"] is True
    assert unknown["stale_state"] == macro_snapshot.STALE_UNKNOWN
    assert expired["stale_state"] == macro_snapshot.STALE_EXPIRED
    assert unknown["message"] != expired["message"]
    assert "数据所属期未知" in unknown["message"]
    assert "滞后" in expired["message"] and "个月" in expired["message"]


def test_stat_body_message_matches_stat_view():
    """真3：stat_body 的提示语与 stat_view 同一口径，两条路径不许各拼一句。"""
    for data_date in ("", "2025-01"):
        row = _macro_row(data_date)
        assert macro_scheduler.stat_body(row)["message"] == macro_snapshot.stat_view(row)["message"]
        assert macro_scheduler.stat_body(row)["stale_state"] == macro_snapshot.stat_view(row)["stale_state"]


def test_live_and_snapshot_stat_messages_agree(macro_engine):
    """真3 端到端：同一份宏观快照，现场渲染与读快照给出的提示语一致。"""
    stale_row = _macro_row("2025-01")
    macro_snapshot.record(stale_row, engine=macro_engine)
    live = MacroService(engine=macro_engine).stat()
    assert live["computed_live"] is True
    snapshot_view = MacroService(engine=macro_engine)._stored_stat(
        {"payload": live, "computed_at": "2026-10-29T00:00:00+00:00"}
    )
    assert snapshot_view["message"] == live["message"]
    assert snapshot_view["stale_state"] == live["stale_state"]
    assert set(snapshot_view) == set(live), "两条路径的字段集必须一致，读快照不得少字段"


def test_business_date_uses_beijing_time_not_utc():
    """真4 防伪点：UTC 前一天 16:30 = 北京时间当天 00:30，业务日必须是当天。"""
    assert news_scheduler.business_date("2026-10-29T00:30:00+08:00") == "2026-10-29"
    assert news_scheduler.business_date(BEIJING_EARLY_STAMP) == "2026-10-29"
    assert news_scheduler.business_date(BEIJING_EARLY_STAMP) != "2026-10-28"
    # Z 后缀在 3.10 的 fromisoformat 里会抛错，必须同样换算到北京时间当天。
    assert news_scheduler.business_date("2026-10-28T16:30:00Z") == "2026-10-29"


def test_business_date_missing_stamp_is_quiet(caplog):
    """没给时刻用北京时间当天是对的，一个 WARNING 都不许打。"""
    from datetime import datetime as _datetime
    from zoneinfo import ZoneInfo

    today = _datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    with caplog.at_level(logging.WARNING, logger=news_scheduler.logger.name):
        for stamp in (None, "", "   "):
            assert news_scheduler.business_date(stamp) == today
    assert [r for r in caplog.records if r.levelname == "WARNING"] == []


def test_business_date_unparsable_stamp_warns_with_raw_value(caplog):
    """给了时刻却解析不出来：仍降级到北京时间当天，但必须留 WARNING 且带上原始值。"""
    from datetime import datetime as _datetime
    from zoneinfo import ZoneInfo

    today = _datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    with caplog.at_level(logging.WARNING, logger=news_scheduler.logger.name):
        assert news_scheduler.business_date("这不是时间戳") == today
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    message = warnings[0].message
    assert "这不是时间戳" in message
    assert "str" in message
    assert "ISO 8601" in message


def test_beijing_moment_rewrites_only_the_trailing_z(monkeypatch):
    """夹带杂散 Z 的时刻只改尾部那一个 Z，串中的 Z 原样留着，解析仍应失败。

    两种实现都返回 ``None``，断言返回值分不出新旧；这里用桩捕获真正交给
    ``fromisoformat`` 的字符串，证明被改写的只有尾部那一个 ``Z``。
    """
    seen = []

    class _ParseSpy:
        @staticmethod
        def fromisoformat(text):
            seen.append(text)
            raise ValueError(text)

    monkeypatch.setattr(news_scheduler, "datetime", _ParseSpy)
    assert news_scheduler._beijing_moment("2026-10-29T08:00:00ZZ") is None
    assert seen == ["2026-10-29T08:00:00Z+00:00"]
    monkeypatch.undo()
    assert news_scheduler.business_date("2026-10-29T08:00:00Z") == "2026-10-29"


def test_news_task_trade_date_follows_beijing_day(isolated_news_engine, monkeypatch):
    """真4 端到端：原文采集时刻是 UTC 前一天 16:30，快照 trade_date 必须是北京时间当天。"""
    monkeypatch.setattr(news_sentiment, "market_sentiment", _MarketStub())
    rows = [dict(row, fetched_at=BEIJING_EARLY_STAMP) for row in SEED_ROWS]
    news_collector.NewsCollector(interval_sec=0).store(news_collector.prepare_rows(rows)["rows"])

    result = news_scheduler.run_daily(collector=_CollectorStub(stored=len(rows)))
    recorded = result["sentiment_snapshot"]
    assert recorded["written"] is True
    assert recorded["trade_date"] == "2026-10-29"
    assert recorded["trade_date"] != BEIJING_EARLY_STAMP[:10]
    assert news_scheduler.load_sentiment_snapshot()["trade_date"] == "2026-10-29"


def test_macro_trade_date_is_not_invented_when_the_data_has_no_period(macro_engine, caplog):
    """D3-FIX18：所属期与快照日都没有时不写这一行，不拿北京时间当天顶替。

    ``trade_date`` 说的是「这批数据属于哪一天」；一批没有所属期的数据没有这一天，
    写成当天会让按业务日回放的读取把这条行当成今天的数据。写入时刻另有 ``computed_at``。
    """
    import logging

    body = macro_snapshot.compose(series=nbs_api.demo_series(), source="nbs")
    body.pop("data_date", None)
    body.pop("snapshot_date", None)
    with caplog.at_level(logging.WARNING, logger="fusion.macro.scheduler"):
        row = macro_scheduler.record_stat_snapshot(body, engine=macro_engine)
    assert row is None
    assert macro_scheduler.load_stat_snapshot(engine=macro_engine) is None
    assert any("业务日没有事实来源" in item.getMessage() for item in caplog.records)


def test_macro_trade_date_keeps_replayed_snapshot_day(macro_engine):
    """回放旧响应时保留原业务日：有所属期用所属期；只有快照日时**不写这一行**（D3-FIX24 条目 1）。

    ``snapshot_date`` 是写入日，不是这批数据的业务日：它不再兜底，任务路径与直写入口
    （``record_stat_snapshot``）因此只有一个判据 ``_stat_business_day``。
    """
    replayed = macro_snapshot.compose(series=nbs_api.demo_series(), source="nbs")
    replayed["data_date"] = ""
    replayed["snapshot_date"] = "2026-08-15"
    assert macro_scheduler.record_stat_snapshot(replayed, engine=macro_engine) is None

    with_period = dict(replayed, data_date="2026-06")
    assert macro_scheduler.record_stat_snapshot(with_period, engine=macro_engine)["trade_date"] == "2026-06"


def _seed_many_news_rows(count: int, stamp: str = STAMP) -> None:
    """灌 ``count`` 条互不重复的原文，用于验证快照路径与现场路径的条数上限一致。"""
    rows = [
        {
            "platform": ("weibo", "toutiao", "zhihu", "baidu")[index % 4],
            "category": "social" if index % 3 else "news",
            "title": f"半导体设备订单回暖 第 {index} 批机构调研纪要",
            "url": f"https://example.invalid/bulk/{index}",
            "hot_value": 1000 + index,
            "fetched_at": stamp,
        }
        for index in range(count)
    ]
    news_collector.NewsCollector(interval_sec=0).store(news_collector.prepare_rows(rows)["rows"])


def test_stream_limit_paths_agree_when_limit_exceeds_snapshot_share(isolated_news_engine, monkeypatch):
    """真5：请求 limit=200 时，有快照与无快照两条路径返回条数必须一致。"""
    monkeypatch.setattr(news_sentiment, "market_sentiment", _MarketStub())
    _seed_many_news_rows(news_scheduler.STREAM_MAX + 10)

    live = news_flow.NewsFlowService().sentiment(stream_limit=news_scheduler.STREAM_MAX)
    assert live["computed_live"] is True
    assert len(live["items"]) == news_scheduler.STREAM_MAX

    result = news_scheduler.run_daily(collector=_CollectorStub(stored=news_scheduler.STREAM_MAX + 10))
    assert result["sentiment_snapshot"]["written"] is True

    stored = news_flow.NewsFlowService().sentiment(stream_limit=news_scheduler.STREAM_MAX)
    assert stored["computed_live"] is False
    assert len(stored["items"]) == len(live["items"]) == news_scheduler.STREAM_MAX

    mid = news_flow.NewsFlowService().sentiment(stream_limit=news_scheduler.STREAM_LIMIT + 1)
    assert len(mid["items"]) == news_scheduler.STREAM_LIMIT + 1
    assert mid["total_items"] == live["total_items"]


def test_news_sentiment_route_accepts_the_documented_limit(isolated_news_engine, monkeypatch):
    """真5：接口文档里的上限就是快照上限，201 条直接拒，200 条放行。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.fusion.news_flow import get_news_service
    from api.fusion.router import router as fusion_router

    monkeypatch.setattr(news_sentiment, "market_sentiment", _MarketStub())
    _seed_many_news_rows(news_scheduler.STREAM_MAX + 10)
    app = FastAPI()
    app.include_router(fusion_router)
    app.dependency_overrides[fusion_deps.require_user] = lambda: object()
    app.dependency_overrides[get_news_service] = lambda: news_flow.NewsFlowService()

    client = TestClient(app)
    assert news_flow.STREAM_MAX == news_scheduler.STREAM_MAX == 200
    ok = client.get("/v1/fusion/news/sentiment", params={"limit": news_flow.STREAM_MAX})
    assert ok.status_code == 200
    assert len(ok.json()["items"]) == news_scheduler.STREAM_MAX
    assert client.get("/v1/fusion/news/sentiment", params={"limit": news_flow.STREAM_MAX + 1}).status_code == 422


# ---------------------------------------------------------------------------
# 六、响应体瘦身：接口不下发 series 正文，落快照仍存全量
# ---------------------------------------------------------------------------

#: 生产快照的序列量级：list 2706 条，约占响应 584897 bytes 里的 581489 bytes。
PROD_SERIES_ROWS = 2706


def _wide_stat_row(count: int = PROD_SERIES_ROWS):
    """造一份与生产同量级的宏观快照行：``count`` 条序列，清单由序列重算。"""
    base = nbs_api.demo_series()
    series = []
    for index in range(count):
        item = dict(base[index % len(base)])
        item["period"] = f"{2000 + index // 12:04d}-{index % 12 + 1:02d}"
        item["period_code"] = item["period"].replace("-", "")
        series.append(item)
    row = _macro_row("2026-10", series=series)
    row.pop("datasets", None)  # 不带清单，逼 stat_view 用序列重算，才算真·同量级
    row["indicators"] = list(macro_snapshot.compose(series=base, demo=True)["indicators"])
    return row


def test_stat_body_keeps_the_series_body_for_the_snapshot_path():
    """防伪点：落快照那条路必须留全量序列，接口瘦身不许连带把它清空。"""
    row = _macro_row("2026-10")

    body = macro_scheduler.stat_body(row)
    assert len(body["series"]) == len(nbs_api.demo_series())
    assert body["total_rows"] > 0
    # 默认值即落快照口径：不传参就是全量，改动没把默认翻过去。
    assert macro_snapshot.stat_view(row)["series"] == body["series"]
    # 同量级也一样：默认路径吐全量 2706 条，瘦身只发生在传参的那几个接口点。
    assert len(macro_snapshot.stat_view(_wide_stat_row())["series"]) == PROD_SERIES_ROWS


def test_macro_endpoint_drops_series_body_but_keeps_the_counts(macro_engine):
    """读快照路径：``series`` 空，但清单、条数、九维一个都不许少。"""
    result = _run_macro_task(macro_engine)
    assert result["stat_snapshot"]

    body = MacroService(engine=macro_engine).stat()
    assert body["computed_live"] is False
    assert body["series"] == [], "响应体不再下发序列正文"
    assert body["datasets"] and body["indicators"] and body["total_rows"] > 0
    stored = macro_scheduler.load_stat_snapshot(engine=macro_engine)
    assert body["total_rows"] == len(stored["payload"]["series"]), "清的是传输，不是统计"


def test_macro_endpoint_demo_path_drops_series_body(macro_engine):
    """演示路径：同样不下发正文，统计照常有值。"""
    body = MacroService(engine=macro_engine).stat(demo=True)
    assert body["computed_live"] is True and body["status"] == "ok"
    assert body["series"] == []
    assert body["datasets"] and body["indicators"] and body["total_rows"] > 0


def test_macro_endpoint_live_path_drops_series_body(macro_engine):
    """现场渲染路径：有快照但没统计快照时走这条，正文同样不下发。"""
    macro_snapshot.record(
        macro_snapshot.compose(series=nbs_api.demo_series(), demo=True), engine=macro_engine
    )
    assert macro_scheduler.load_stat_snapshot(engine=macro_engine) is None

    body = MacroService(engine=macro_engine).stat()
    assert body["computed_live"] is True and body["status"] == "ok"
    assert body["series"] == []
    assert body["datasets"] and body["indicators"] and body["total_rows"] > 0
    assert body["sync"] == {"requested": False, "live": False, "fetched": 0, "errors": 0}


def test_macro_endpoint_body_drops_below_ten_kilobytes():
    """体积对照：同量级快照，完整响应 → 接口响应的字节数对照。"""
    row = _wide_stat_row()
    full = macro_snapshot.stat_view(row)
    lean = MacroService()._stored_stat({"payload": row, "computed_at": STAMP})

    full_bytes = len(json.dumps(full, ensure_ascii=False).encode("utf-8"))
    lean_bytes = len(json.dumps(lean, ensure_ascii=False).encode("utf-8"))
    print(f"\nseries {len(row['series'])} 条：完整 {full_bytes} bytes → 接口 {lean_bytes} bytes")

    assert full_bytes > 500000, full_bytes
    assert lean_bytes < 10000, lean_bytes
    assert lean_bytes * 50 < full_bytes, (lean_bytes, full_bytes)
    assert lean["series"] == []
    assert lean["total_rows"] == full["total_rows"] == len(row["series"])
    assert lean["indicators"] and lean["datasets"]


# ---------------------------------------------------------------------------
# 七、sync 两条出口同样瘦身：成功回落都不下发正文，落快照仍存全量
# ---------------------------------------------------------------------------


def _bytes_of(body) -> int:
    """响应体的实际传输字节数（与体积对照同口径）。"""
    return len(json.dumps(body, ensure_ascii=False).encode("utf-8"))


def test_sync_success_exit_drops_series_body(macro_engine, monkeypatch):
    """出口一（实采成功）：``series`` 空，但 ``sync.live`` 为真、统计照常、快照仍全量。"""
    monkeypatch.setattr(nbs_api, "live_enabled", lambda: True)
    body = MacroService(
        engine=macro_engine,
        fetcher=lambda: {"series": nbs_api.demo_series(), "errors": []},
    ).stat(sync=True)

    stored = macro_snapshot.load_latest(engine=macro_engine)
    full_bytes = _bytes_of(macro_snapshot.stat_view(stored))
    lean_bytes = _bytes_of(body)
    print(
        f"\nsync 成功出口：series {len(stored['series'])} 条 | "
        f"完整 {full_bytes} bytes → 接口 {lean_bytes} bytes"
    )

    assert body["sync"]["live"] is True and body["sync"]["fetched"] > 0
    assert body["series"] == [], "sync 成功出口不再下发序列正文"
    assert body["status"] == "ok"
    assert body["datasets"] and body["indicators"] and body["total_rows"] > 0
    # 落快照没被误伤：库里那条快照仍是全量序列。
    assert len(stored["series"]) == len(nbs_api.demo_series())
    assert lean_bytes < 10000, lean_bytes
    assert lean_bytes < full_bytes, (lean_bytes, full_bytes)


def test_sync_fallback_exit_drops_series_body(macro_engine, monkeypatch):
    """出口二（回落）：实采关 / 源全挂两条真实分支，正文都不下发。"""
    macro_snapshot.record(
        macro_snapshot.compose(series=nbs_api.demo_series(), demo=True), engine=macro_engine
    )

    # 分支一：实采开关关闭（LIVE_OFF）。
    monkeypatch.setattr(nbs_api, "live_enabled", lambda: False)
    live_off = MacroService(engine=macro_engine, fetcher=lambda: {"series": [], "errors": []}).stat(
        sync=True
    )
    assert live_off["sync"]["live"] is False
    assert live_off["series"] == [], "LIVE_OFF 出口不再下发序列正文"
    assert live_off["datasets"] and live_off["indicators"] and live_off["total_rows"] > 0
    assert "实采开关未开启" in live_off["message"]

    # 分支二：开关打开但一轮取数颗粒无收（SOURCE_DOWN），回落到上一快照。
    monkeypatch.setattr(nbs_api, "live_enabled", lambda: True)
    source_down = MacroService(
        engine=macro_engine,
        fetcher=lambda: {"series": [], "errors": [{"series": "pmi", "error": "Timeout"}]},
    ).stat(sync=True)
    print(
        f"\nsync 回落出口：LIVE_OFF series={len(live_off['series'])} 条 "
        f"({_bytes_of(live_off)} bytes) | SOURCE_DOWN series={len(source_down['series'])} 条 "
        f"({_bytes_of(source_down)} bytes)"
    )
    assert source_down["sync"]["live"] is True and source_down["sync"]["errors"] == 1
    assert source_down["stale"] is True and "上一快照" in source_down["message"]
    assert source_down["series"] == [], "SOURCE_DOWN 出口不再下发序列正文"
    assert source_down["datasets"] and source_down["indicators"]
    assert source_down["total_rows"] > 0


def test_stat_body_switch_keeps_default_full_and_can_be_turned_off():
    """开关本身：默认（落快照口径）全量，显式传 False 才清传输，其它字段两态一致。"""
    row = _wide_stat_row()

    full = macro_scheduler.stat_body(row)
    lean = macro_scheduler.stat_body(row, include_series=False)
    print(
        f"\nstat_body：默认 series {len(full['series'])} 条（{_bytes_of(full)} bytes）| "
        f"include_series=False series {len(lean['series'])} 条（{_bytes_of(lean)} bytes）"
    )

    assert len(full["series"]) == PROD_SERIES_ROWS, "默认必须全量，落快照靠它"
    assert lean["series"] == []
    for key in ("status", "datasets", "total_rows", "indicators", "snapshot_date", "source"):
        assert full[key] == lean[key], key


# ---------------------------------------------------------------------------
# 八、读路径不下发放宽 DDL（另外两个归属入口：新闻情绪快照、宏观统计快照）
# ---------------------------------------------------------------------------

def _widen_spy(monkeypatch, large_text):
    """把 ``large_text.widen`` 换成记账替身：记下每次调用的（表, 列），原样交给真实现。"""
    calls = []
    real_widen = large_text.widen

    def spy(target, table, columns, **kwargs):
        calls.append((table, tuple(columns)))
        return real_widen(target, table, columns, **kwargs)

    monkeypatch.setattr(large_text, "widen", spy)
    return calls


def _widen_refusal(monkeypatch, large_text, detail):
    """把 ``large_text.widen`` 换成必然停手的替身：模拟列类型不在三档文本里。"""

    def refuse(target, table, columns, **kwargs):
        raise large_text.LargeTextError(detail)

    monkeypatch.setattr(large_text, "widen", refuse)


def test_news_sentiment_read_does_not_widen_while_the_write_path_does(
    isolated_news_engine, monkeypatch, market_live_off, blocked_network_calls
):
    """``load_sentiment_snapshot`` 不下发放宽 DDL；写入口与建表入口照旧放宽（缺省 True）。"""
    from admin import large_text

    calls = _widen_spy(monkeypatch, large_text)
    assert inspect.signature(news_scheduler.ensure_sentiment_schema).parameters["widen"].default is True

    loader = _IndexLoader()
    service = news_flow.NewsFlowService(index_loader=loader)
    _seed_news_rows()
    body = news_scheduler.sentiment_body(
        news_scheduler.platform_rows(), as_of=STAMP, stream_limit=news_scheduler.STREAM_LIMIT
    )
    assert news_scheduler.record_sentiment_snapshot(body) is not None
    assert calls == [(news_scheduler.SENTIMENT_TABLE, tuple(news_scheduler.LARGE_TEXT_COLUMNS))]
    after_write = len(calls)

    loaded = news_scheduler.load_sentiment_snapshot()
    assert loaded["total_items"] == len(SEED_ROWS)
    assert len(calls) == after_write, "读路径跑到放宽那一段去了"

    news_scheduler.ensure_sentiment_schema()
    assert len(calls) == after_write + 1, "不传 widen 就是放宽：其它调用点行为不许变"

    payload = service.sentiment()
    assert payload["computed_live"] is False and payload["total_items"] == len(SEED_ROWS)
    assert loader.symbols == [], "读快照不得回头问行情源"
    assert blocked_network_calls == [], "这条用例不该发任何外部请求"


def test_news_sentiment_read_survives_a_widen_refusal(
    isolated_news_engine, monkeypatch, market_live_off, blocked_network_calls
):
    """``payload_json`` 不是文本档时：读接口照常返回快照，写入口照旧 fail-closed。"""
    from admin import large_text

    loader = _IndexLoader()
    service = news_flow.NewsFlowService(index_loader=loader)
    _seed_news_rows()
    body = news_scheduler.sentiment_body(
        news_scheduler.platform_rows(), as_of=STAMP, stream_limit=news_scheduler.STREAM_LIMIT
    )
    assert news_scheduler.record_sentiment_snapshot(body) is not None

    _widen_refusal(
        monkeypatch,
        large_text,
        f"{news_scheduler.SENTIMENT_TABLE}.payload_json 现在的类型是 varchar，不是有上限的文本列",
    )

    loaded = news_scheduler.load_sentiment_snapshot()
    assert loaded is not None and loaded["total_items"] == len(SEED_ROWS)
    payload = service.sentiment()
    assert payload["computed_live"] is False
    assert payload["total_items"] == len(SEED_ROWS)
    assert loader.symbols == [], "读快照不得回头问行情源"
    assert blocked_network_calls == [], "这条用例不该发任何外部请求"

    with pytest.raises(large_text.LargeTextError) as caught:
        news_scheduler.record_sentiment_snapshot(body)
    assert "varchar" in str(caught.value)


def test_stat_read_does_not_widen_while_the_write_path_does(macro_engine, monkeypatch):
    """``load_stat_snapshot`` 不下发放宽 DDL；写入口与建表入口照旧放宽（缺省 True）。"""
    from admin import large_text

    calls = _widen_spy(monkeypatch, large_text)
    assert inspect.signature(macro_scheduler.ensure_stat_schema).parameters["widen"].default is True

    body = {"trade_date": "2026-03-06", "total_rows": 2, "series": [{"indicator": "M4"}], "indicators": []}
    assert macro_scheduler.record_stat_snapshot(body, engine=macro_engine) is not None
    assert calls == [(macro_scheduler.STAT_TABLE, tuple(macro_scheduler.LARGE_TEXT_COLUMNS))]
    after_write = len(calls)

    loaded = macro_scheduler.load_stat_snapshot(engine=macro_engine)
    assert loaded["payload"]["total_rows"] == 2
    assert len(calls) == after_write, "读路径跑到放宽那一段去了"

    macro_scheduler.ensure_stat_schema(engine=macro_engine)
    assert len(calls) == after_write + 1, "不传 widen 就是放宽：其它调用点行为不许变"


def test_stat_read_survives_a_widen_refusal(macro_engine, monkeypatch):
    """``payload_json`` 不是文本档时：读接口照常返回统计快照，写入口照旧 fail-closed。"""
    from admin import large_text

    body = {"trade_date": "2026-03-06", "total_rows": 2, "series": [{"indicator": "M4"}], "indicators": []}
    assert macro_scheduler.record_stat_snapshot(body, engine=macro_engine) is not None

    _widen_refusal(
        monkeypatch,
        large_text,
        f"{macro_scheduler.STAT_TABLE}.payload_json 现在的类型是 varchar，不是有上限的文本列",
    )

    loaded = macro_scheduler.load_stat_snapshot(engine=macro_engine)
    assert loaded is not None and loaded["total_rows"] == 2
    rendered = MacroService(engine=macro_engine).stat()
    assert rendered["computed_live"] is False
    assert rendered["computed_at"] == loaded["computed_at"]

    with pytest.raises(large_text.LargeTextError) as caught:
        macro_scheduler.record_stat_snapshot(body, engine=macro_engine)
    assert "varchar" in str(caught.value)


# ---------------------------------------------------------------------------
# 九、市场情绪取数口子：注入的取数函数生效，取数失败只回空结构
# ---------------------------------------------------------------------------

#: 行情快照替身：涨 3000 / 跌 2000 / 平 100，指数点位与涨跌幅固定。
INDEX_SNAPSHOT = {
    "index_code": "000001",
    "index_name": "上证指数",
    "index_value": 3200.5,
    "index_pct": 0.88,
    "up_count": 3000,
    "down_count": 2000,
    "flat_count": 100,
    "total_count": 5100,
    "distribution": {"up_gt_5": 120, "up_2_to_5": 300, "flat": 100, "down_2_to_5": 200, "down_gt_5": 80},
}


class _IndexLoader:
    """行情快照替身：记下被问到的标的，回固定快照，不发任何外部请求。"""

    def __init__(self) -> None:
        self.symbols = []

    def __call__(self, symbol):
        self.symbols.append(symbol)
        return dict(INDEX_SNAPSHOT)


@pytest.fixture
def market_live_off():
    """市场情绪实采关掉：``sentiment_body`` 里那份市场情绪只回占位，不去连行情源。

    市场情绪服务本身没有「取数函数都不给就跳过」的口子，这条用例也不想验证它的实采
    正文，所以按运营端关开关的办法把它按到占位；开关只认数据库覆盖层，用完即清。
    """
    from fusion.config import registry, reload_config

    reload_config()
    try:
        registry.save_overrides({"FUSION_MARKET_LIVE": "false"})
        reload_config()
        yield
    finally:
        registry.clear_overrides()
        reload_config()


def test_news_flow_service_hands_the_index_loader_to_the_sentiment_service():
    """注入的取数函数原样到达市场情绪服务：拿它算大盘块，不问默认行情源。"""
    loader = _IndexLoader()
    service = news_flow.NewsFlowService(index_loader=loader)

    block = service._market_service().index_sentiment()
    assert loader.symbols == ["000001"], "注入的取数函数没被用上"
    assert block["status"] == "ok"
    assert block["advancers"] == 3000 and block["decliners"] == 2000 and block["unchanged"] == 100
    assert block["index_name"] == "上证指数"


def test_news_flow_service_keeps_the_placeholder_without_touching_the_loader():
    """样例路径只回占位：注入的取数函数一次都不该被调用。"""
    loader = _IndexLoader()
    payload = news_flow.NewsFlowService(index_loader=loader).market_sentiment(demo=True)
    assert payload["status"] == "unavailable"
    assert payload["reason"] == "market_live_disabled"
    assert loader.symbols == []


def test_live_sentiment_takes_the_market_block_from_the_injected_loader(
    isolated_news_engine, market_live_off, blocked_network_calls
):
    """注入了取数函数，现场计算的市场情绪块以注入的那份为准，不是默认口径那份。"""
    service = news_flow.NewsFlowService(index_loader=_IndexLoader())
    seen = []

    def market(demo):
        seen.append(demo)
        return {"status": "unavailable", "reason": "injected", "fear_greed": None}

    # 只换这一条用例上的实例方法，不碰模块级函数。
    service.market_sentiment = market
    _seed_news_rows()

    body = service.sentiment()
    assert body["computed_live"] is True
    assert body["market_sentiment"]["reason"] == "injected", "现场计算没走注入的取数口子"
    assert seen == [False]
    assert blocked_network_calls == [], "这条用例不该发任何外部请求"


def test_index_sentiment_returns_an_empty_structure_when_the_loader_raises():
    """取数抛异常被吞成空结构：这是被测行为，键位固定、原因留类型名，不是隐形副作用。"""

    def boom(symbol):
        raise RuntimeError("行情接口超时")

    payload = news_sentiment.MarketSentimentService(index_loader=boom).index_sentiment()
    assert payload["status"] == "unavailable"
    assert payload["reason"] == "RuntimeError"
    assert payload["distribution"] == {}
    for key in news_sentiment.INDEX_KEYS:
        assert payload[key] is None, key
