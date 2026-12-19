"""两条定时分析路径的去重与配额口径。

- 同一 (用户, 标的, 交易日) 一张认领记录：先到先跑，后来者记「已被覆盖」；
- 上一次 failed 允许另一条路径接管，失败不吞任务；
- fusion 路径走底座内层建作业，不经过对外 ``analyze()`` 的配额闸。
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from admin import quota_store
from api.database import ScheduledAnalysisDB
from api.services import portfolio_run_claim as claims
from api.services import scheduled_service
from fusion.portfolio import job


def _utc(hour=7, minute=30, day=22):
    return datetime(2026, 10, day, hour, minute, tzinfo=timezone.utc)


def _submitter():
    calls = []

    def _run(user_id, symbols, trade_date=None):
        calls.append({"user_id": user_id, "symbols": list(symbols), "trade_date": trade_date})
        return {
            symbol: {"job_id": f"job-{symbol}", "status": "submitted"}
            for symbol in symbols
        }

    _run.calls = calls
    return _run


def test_claim_is_unique_per_user_symbol_and_trade_date(portfolio_engine):
    first = claims.claim(
        portfolio_engine,
        user_id="u1",
        symbol="600519",
        trade_date="2026-10-22",
        source=claims.SOURCE_SCHEDULED,
    )
    assert first["claimed"] is True
    claims.finish(
        portfolio_engine,
        user_id="u1",
        symbol="600519",
        trade_date="2026-10-22",
        source=claims.SOURCE_SCHEDULED,
        status=claims.STATUS_SUCCESS,
        job_id="rep-scheduled",
    )

    second = claims.claim(
        portfolio_engine,
        user_id="u1",
        symbol="600519",
        trade_date="2026-10-22",
        source=claims.SOURCE_FUSION,
    )
    assert second["claimed"] is False
    assert second["source"] == claims.SOURCE_SCHEDULED
    assert second["job_id"] == "rep-scheduled"
    assert "底座定时任务" in claims.describe(second)

    other_day = claims.claim(
        portfolio_engine,
        user_id="u1",
        symbol="600519",
        trade_date="2026-10-23",
        source=claims.SOURCE_FUSION,
    )
    assert other_day["claimed"] is True


def test_failed_claim_can_be_taken_over_by_the_other_path(portfolio_engine):
    assert claims.claim(
        portfolio_engine,
        user_id="u1",
        symbol="600519",
        trade_date="2026-10-22",
        source=claims.SOURCE_SCHEDULED,
    )["claimed"]
    claims.finish(
        portfolio_engine,
        user_id="u1",
        symbol="600519",
        trade_date="2026-10-22",
        source=claims.SOURCE_SCHEDULED,
        status=claims.STATUS_FAILED,
    )

    taken = claims.claim(
        portfolio_engine,
        user_id="u1",
        symbol="600519",
        trade_date="2026-10-22",
        source=claims.SOURCE_FUSION,
    )
    assert taken["claimed"] is True
    row = claims.get(portfolio_engine, user_id="u1", symbol="600519", trade_date="2026-10-22")
    assert row["source"] == claims.SOURCE_FUSION
    assert row["status"] == claims.STATUS_CLAIMED


def test_run_job_dedup_skips_symbols_already_claimed(portfolio_engine, monkeypatch):
    created = job.create_job("u1", job.DEFAULT_CRON, enabled=True, engine=portfolio_engine)
    monkeypatch.setattr(
        job, "holdings", lambda user_id, engine=None: [{"symbol": "600519.SH"}, {"symbol": "300750"}]
    )
    assert claims.claim(
        portfolio_engine,
        user_id="u1",
        symbol="600519",
        trade_date="2026-10-22",
        source=claims.SOURCE_SCHEDULED,
    )["claimed"]
    claims.finish(
        portfolio_engine,
        user_id="u1",
        symbol="600519",
        trade_date="2026-10-22",
        source=claims.SOURCE_SCHEDULED,
        status=claims.STATUS_SUCCESS,
        job_id="rep-600519",
    )
    submitter = _submitter()
    outcome = job.run_job(
        "u1",
        created["id"],
        submitter=submitter,
        engine=portfolio_engine,
        now=_utc(),
        dedup=True,
    )

    assert submitter.calls[0]["symbols"] == ["300750"]
    assert outcome["status"] == "partial"
    deduped = outcome["submitted"]["600519"]
    assert deduped["status"] == "deduped"
    assert deduped["covered_by"] == claims.SOURCE_SCHEDULED
    assert deduped["job_id"] == "rep-600519"
    assert "底座定时任务" in deduped["message"]
    assert "600519" in outcome["message"]
    stored = job.get_job("u1", created["id"], engine=portfolio_engine)
    assert stored["last_status"] == "partial"
    assert "已被" in stored["last_message"]
    assert claims.get(portfolio_engine, user_id="u1", symbol="300750", trade_date="2026-10-22")["status"] == claims.STATUS_SUBMITTED


def test_run_job_all_symbols_covered_is_skipped_with_message(portfolio_engine, monkeypatch):
    created = job.create_job("u1", job.DEFAULT_CRON, enabled=True, engine=portfolio_engine)
    monkeypatch.setattr(job, "holdings", lambda user_id, engine=None: [{"symbol": "600519"}])
    claims.claim(
        portfolio_engine,
        user_id="u1",
        symbol="600519",
        trade_date="2026-10-22",
        source=claims.SOURCE_SCHEDULED,
    )
    claims.finish(
        portfolio_engine,
        user_id="u1",
        symbol="600519",
        trade_date="2026-10-22",
        source=claims.SOURCE_SCHEDULED,
        status=claims.STATUS_SUCCESS,
        job_id="rep-600519",
    )

    def _must_not_run(*args, **kwargs):
        raise AssertionError("已被覆盖的标的仍被提交")

    outcome = job.run_job(
        "u1",
        created["id"],
        submitter=_must_not_run,
        engine=portfolio_engine,
        now=_utc(),
        dedup=True,
    )
    assert outcome["status"] == "skipped"
    assert outcome["message"]
    stored = job.get_job("u1", created["id"], engine=portfolio_engine)
    assert stored["last_status"] == "skipped"
    assert stored["last_message"] == outcome["message"]


def test_manual_run_without_dedup_still_submits_every_symbol(portfolio_engine, monkeypatch):
    created = job.create_job("u1", job.DEFAULT_CRON, enabled=True, engine=portfolio_engine)
    monkeypatch.setattr(job, "holdings", lambda user_id, engine=None: [{"symbol": "600519"}])
    claims.claim(
        portfolio_engine,
        user_id="u1",
        symbol="600519",
        trade_date="2026-10-22",
        source=claims.SOURCE_SCHEDULED,
    )
    submitter = _submitter()
    outcome = job.run_job(
        "u1",
        created["id"],
        submitter=submitter,
        engine=portfolio_engine,
        now=_utc(),
        dedup=False,
    )
    assert submitter.calls[0]["symbols"] == ["600519"]
    assert outcome["status"] == "success"
    row = claims.get(portfolio_engine, user_id="u1", symbol="600519", trade_date="2026-10-22")
    assert row["source"] == claims.SOURCE_SCHEDULED


def test_fusion_auto_run_makes_the_base_task_covered(mysql_engine, monkeypatch):
    """端到端判据：fusion 先跑同一持仓，底座任务认领失败并留下「已被覆盖」与报告号。"""
    job.create_job("u1", job.DEFAULT_CRON, enabled=True, engine=mysql_engine)
    monkeypatch.setattr(job, "holdings", lambda user_id, engine=None: [{"symbol": "600519"}])
    submitter = _submitter()
    result = job.run_daily(moment=_utc(), submitter=submitter, engine=mysql_engine)
    assert result["status"] == "success"
    assert submitter.calls[0]["symbols"] == ["600519"]

    claim_date = job.analysis_trade_date(None, _utc())
    with Session(mysql_engine) as db:
        task = ScheduledAnalysisDB(
            id="task-base-1",
            user_id="u1",
            symbol="600519",
            horizon="short",
            trigger_time="20:00",
        )
        db.add(task)
        db.commit()
        outcome = scheduled_service.claim_due_run(
            db, task, run_date="2026-10-22", claim_date=claim_date
        )
        db.commit()
        assert outcome["claimed"] is False
        assert task.last_run_status == scheduled_service.STATUS_COVERED
        assert task.last_report_id == "job-600519"
        assert submitter.calls[0]["trade_date"] == claim_date


def test_base_run_first_makes_fusion_skip_with_message(mysql_engine, monkeypatch):
    """反向顺序：底座路径先跑完，fusion 自动执行读到覆盖说明，一次都不提交。

    ``mysql_engine`` 是模块级夹具（同一模块复用同一个库），这里换一个用户，
    不用另一条用例已经认领过的 (u1, 600519, 交易日)。
    """
    created = job.create_job("u2", job.DEFAULT_CRON, enabled=True, engine=mysql_engine)
    monkeypatch.setattr(job, "holdings", lambda user_id, engine=None: [{"symbol": "600519"}])
    claim_date = job.analysis_trade_date(None, _utc())
    assert claims.claim(
        mysql_engine,
        user_id="u2",
        symbol="600519",
        trade_date=claim_date,
        source=claims.SOURCE_SCHEDULED,
    )["claimed"]
    claims.finish(
        mysql_engine,
        user_id="u2",
        symbol="600519",
        trade_date=claim_date,
        source=claims.SOURCE_SCHEDULED,
        status=claims.STATUS_SUCCESS,
        job_id="rep-base-600519",
    )

    def _must_not_run(*args, **kwargs):
        raise AssertionError("底座已覆盖的标的仍被 fusion 提交")

    result = job.run_daily(moment=_utc(), submitter=_must_not_run, engine=mysql_engine)
    assert result["status"] == "skipped"
    stored = job.get_job("u2", created["id"], engine=mysql_engine)
    assert stored["last_status"] == "skipped"
    assert "底座定时任务" in stored["last_message"]
    assert "600519" in stored["last_message"]


def test_submit_symbols_uses_inner_job_and_never_touches_quota(monkeypatch):
    """fusion 提交改走 ``_create_analysis_job``：不经过 ``analyze()``，配额闸一次都不进。"""
    import api.database as api_database
    import api.main as api_main

    calls = []

    class _FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def query(self, *args, **kwargs):
            return self

        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return "user-exists"

    async def _fake_create(request, user):
        calls.append((request.symbol, request.trade_date, user.id))
        return SimpleNamespace(job_id=f"job-{request.symbol}")

    def _quota_must_not_run(*args, **kwargs):
        raise AssertionError("fusion 定时分析不应进入配额闸")

    monkeypatch.setattr(api_database, "SessionLocal", lambda: _FakeSession())
    monkeypatch.setattr(api_main, "_create_analysis_job", _fake_create)
    monkeypatch.setattr(quota_store, "ensure_quota", _quota_must_not_run)

    submitted = job.submit_symbols("u1", ["600519", "300750"], "2026-10-22")
    assert submitted == {
        "600519": {"job_id": "job-600519", "status": "submitted"},
        "300750": {"job_id": "job-300750", "status": "submitted"},
    }
    assert [item[0] for item in calls] == ["600519", "300750"]
    assert all(item[1] == "2026-10-22" for item in calls)
