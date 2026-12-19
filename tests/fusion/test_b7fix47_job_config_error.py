"""后台任务里的配置类错误：失败原因要透根因原文，不许降级成泛化失败。

钉两件事：
① 系统 Key 解不开 → job 的失败原因里是「解密失败」的原文，不是 ``HTTPException: 400: ...``；
② 透原文只对配置类错误开口：别的异常照旧带类型名，排查线索不许丢。
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager

from fastapi import HTTPException
from sqlalchemy.orm import Session

from admin import store
from admin_billing_fixture import billing_engine  # noqa: F401 - 夹具在同名模块里复用
from fusion import db as fusion_db
from fusion.config import registry

KEY_ROW = registry.MODEL_KEY_ROW


def _session_over(engine):
    @contextmanager
    def _ctx():
        db = Session(engine)
        try:
            yield db
        finally:
            db.close()

    return _ctx


def _run_job(job_id: str) -> dict:
    from api import main as api_main

    request = api_main.AnalyzeRequest(symbol="600519.SH", trade_date="2026-11-07")
    asyncio.run(api_main._run_job(job_id, request, save_report=False))
    return api_main._get_job(job_id)


def test_job_failure_reason_carries_the_unreadable_ciphertext_cause(billing_engine, monkeypatch):
    """系统 Key 解不开 → job 的失败原因里是根因原文，不是一句 ``HTTPException: 400:``。"""
    from api import database as api_database
    from api import main as api_main

    fusion_db.set_engine(billing_engine)
    fusion_db.ensure_schema(registry.DDL, billing_engine)
    try:
        monkeypatch.setattr(api_main, "get_db_ctx", _session_over(billing_engine))
        monkeypatch.setattr(api_database, "get_db_ctx", _session_over(billing_engine), raising=False)
        store.config_set(KEY_ROW, "not-a-fernet-token", secret=True, engine=billing_engine)

        job = _run_job("job-b7fix47-decrypt")

        assert job["status"] == "failed", job
        # 原文一字不差：不套前缀、不换成泛化文案（旧口径是 "ModelConfigUnavailable: 400: ..."）
        assert job["error"] == registry.KEY_DECRYPT_FAILED, job["error"]
    finally:
        fusion_db.set_engine(None)


def test_other_failures_still_carry_their_exception_type():
    """别的异常照旧带类型名：透原文只对配置类错误开口，别的失败不许丢排查线索。"""
    from api import main as api_main

    assert api_main._job_failed_reason(RuntimeError("模型超时")) == "RuntimeError: 模型超时"
    assert api_main._job_failed_reason(HTTPException(status_code=400, detail="别的 400")) != "别的 400"
    # 配置类错误只透原文，不套 HTTPException / 400 那两层
    assert api_main._job_failed_reason(api_main.ModelConfigUnavailable("系统模型 Key 解密失败：坏密文")) == (
        "系统模型 Key 解密失败：坏密文"
    )
