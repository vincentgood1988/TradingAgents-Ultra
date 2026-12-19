"""D6 需求 7：免费期每日配额（分析 5 次/日、选股 5 次/日，各算各的）。

读数口径就是定稿口径本身：

- 免费期内、没配自有 Key 的用户：第 5 次 200，第 6 次 429 且文案是原文；
- 配了自有 Key 的用户：第 50 次仍 200，且 ``fusion_usage_daily`` 不新增行（不计次）；
- 过了免费期（``registered_at`` 前移）不再受配额限制；
- 次日 00:00 归零：把 ``usage_date`` 改成昨天后再请求就又是 200；
- 超限后查询类端点（报告列表/详情、候选池、批次进度）全部 200；
- 两个额度与天数都由运营端配置，改一次配置读数跟着变；
- 单股口径不变（批次 3B 返修四）：直接调 ``/v1/analyze`` 5 次就是 5 次；请求体里塞未知字段
  （``skip_quota`` / ``no_charge`` 之类）不改变扣费——对外模型上没有这个口子。

小时桶（T2-9）不在本文件的读数里：这里钉的是日桶口径，凡「同一小时连打多次」的用例都用
``hourly_off`` 把小时桶抬到触不到顶——默认 1 会让第 2 次就被小时闸拦下，那不是这些用例要测的
东西。小时桶自己的一组读数是 ``test_quota_hourly.py``。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from importlib import import_module
from types import SimpleNamespace
from typing import Any, Dict, Optional
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

import api.main as api_main
from _quota_helpers import hourly_off, used_of
from api import database as auth_database
from api.database import Base, ReportDB, UserDB
from api.fusion import deps
from api.fusion.router import router as fusion_router
from api.services import auth_service
from admin import quota_store
from fusion import db as fusion_db
from fusion.config import get_config, registry, reload_config

#: 包属性 ``router`` 被 APIRouter 占用，选股模块要按模块名取真正的模块对象（取依赖函数）。
picker_module = import_module("api.fusion.stock_picker")

ANALYSIS_TEXT = "今日分析次数已用完（5/5），明日 00:00 重置；配置自己的模型 Key 可解除限制"
PICKER_TEXT = "今日选股次数已用完（5/5），明日 00:00 重置；配置自己的模型 Key 可解除限制"

USER_DDL = (
    "CREATE TABLE IF NOT EXISTS users (id VARCHAR(36) PRIMARY KEY, email VARCHAR(255), "
    "created_at DATETIME, registered_at TEXT)"
)
LLM_DDL = (
    "CREATE TABLE IF NOT EXISTS user_llm_configs (user_id VARCHAR(36) PRIMARY KEY, "
    "api_key_encrypted TEXT)"
)


@pytest.fixture
def quota_engine():
    """配额表 + 判定要用的两张底座表都落在 conftest 的临时库上，不碰开发库。"""
    engine = fusion_db.get_engine()
    quota_store.reset_ready()
    quota_store.ensure(engine)
    with engine.begin() as conn:
        conn.execute(text(USER_DDL))
        conn.execute(text(LLM_DDL))
        conn.execute(text(f"DELETE FROM {quota_store.TABLE}"))
        conn.execute(text("DELETE FROM users"))
        conn.execute(text("DELETE FROM user_llm_configs"))
    yield engine
    with engine.begin() as conn:
        conn.execute(text(f"DELETE FROM {quota_store.TABLE}"))
        conn.execute(text("DELETE FROM users"))
        conn.execute(text("DELETE FROM user_llm_configs"))


@pytest.fixture(autouse=True)
def clean_overrides():
    """配置覆盖层是全局单例：每条用例前后都清掉，读数不互相污染。"""
    registry.clear_overrides()
    reload_config()
    yield
    registry.clear_overrides()
    reload_config()


@pytest.fixture(name="hourly_off")
def _hourly_off_fixture():
    """只留日桶：本文件的用例讲的是日口径，两条轴不放在同一处测。

    小时桶的默认值是 1，「连打 5 次」会在第 2 次就被小时闸拦下；把这个桶抬开，
    日桶的读数才是它自己的行为。落库走覆盖层（与运营端保存同一条路），收尾清干净。
    """
    hourly_off()
    yield
    registry.clear_overrides()
    reload_config()


def seed_user(
    user_id: str,
    *,
    days_ago: float = 0.0,
    own_key: bool = False,
    engine: Any = None,
    registered: Optional[str] = None,
) -> str:
    """在临时库里造一个用户（可指定注册时间与是否自带模型 Key）。"""
    target = engine if engine is not None else fusion_db.get_engine()
    stamp = registered or (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    with target.begin() as conn:
        conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
        conn.execute(
            text("INSERT INTO users (id, email, created_at, registered_at) VALUES (:id, :email, :now, :stamp)"),
            {"id": user_id, "email": f"{user_id}@example.com", "now": stamp, "stamp": stamp},
        )
        conn.execute(text("DELETE FROM user_llm_configs WHERE user_id = :id"), {"id": user_id})
        if own_key:
            conn.execute(
                text("INSERT INTO user_llm_configs (user_id, api_key_encrypted) VALUES (:id, :key)"),
                {"id": user_id, "key": "encrypted-key"},
            )
    return user_id


class _StubPickerService:
    """选股服务替身：不发任何外部请求，只回一份最小结果。"""

    async def run(self, **_kwargs: Any) -> Dict[str, Any]:
        return {"items": [], "count": 0, "source": "stub", "parsed": {"badges": []}}


def fusion_client(user_id: str, *, email: str = "user@example.com") -> TestClient:
    app = FastAPI()
    app.include_router(fusion_router)
    app.dependency_overrides[deps.require_user] = lambda: SimpleNamespace(
        id=user_id, email=email, is_active=True
    )
    app.dependency_overrides[picker_module.get_picker_service] = lambda: _StubPickerService()
    return TestClient(app)


@pytest.fixture
def no_background_analysis(monkeypatch):
    """批量分析的子作业换成立即返回的桩：只验提交前的配额判定，不真跑分析。"""

    async def _submit(symbol: str, trade_date: Optional[str], current_user: Any) -> str:
        return f"job-{symbol}"

    monkeypatch.setattr("api.fusion.batch._submit_symbol", _submit)


def submit_analysis(client: TestClient):
    return client.post("/v1/fusion/batch/analyze", json={"symbols": ["600519"]})


def submit_picker(client: TestClient):
    return client.post("/v1/fusion/picker/run", json={"strategy_id": "main"})


def quota_rows(engine: Any = None) -> list:
    target = engine if engine is not None else fusion_db.get_engine()
    with target.begin() as conn:
        rows = conn.execute(
            text(
                f"SELECT user_id, usage_date, kind, used FROM {quota_store.TABLE} "
                "ORDER BY kind, usage_date"
            )
        ).all()
    return [tuple(row) for row in rows]


# ── 判据 1：第 5 次 200、第 6 次 429 + 原文 ─────────────────────


def test_fifth_analysis_passes_and_sixth_is_refused_with_the_fixed_text(
    quota_engine, no_background_analysis, hourly_off
):
    user_id = seed_user("u-d6-analysis")
    client = fusion_client(user_id)

    statuses = [submit_analysis(client).status_code for _ in range(5)]
    refused = submit_analysis(client)

    assert statuses == [200] * 5
    assert refused.status_code == 429
    assert refused.json()["detail"] == ANALYSIS_TEXT
    assert quota_rows() == [(user_id, quota_store.usage_date(), quota_store.KIND_ANALYSIS, 5)]


def test_the_two_quotas_do_not_share_a_counter(quota_engine, no_background_analysis, hourly_off):
    """分析与选股各算各的：把分析用满不影响选股。"""
    user_id = seed_user("u-d6-both")
    client = fusion_client(user_id)

    for _ in range(5):
        assert submit_analysis(client).status_code == 200
    assert submit_analysis(client).status_code == 429

    assert submit_picker(client).status_code == 200
    assert submit_picker(client).status_code == 200
    for _ in range(3):
        submit_picker(client)
    refused = submit_picker(client)
    assert refused.status_code == 429
    assert refused.json()["detail"] == PICKER_TEXT


# ── 判据 2：自带 Key 的用户不受限、且不计次 ──────────────────────


def test_own_key_user_runs_fifty_times_and_adds_no_rows(quota_engine, no_background_analysis):
    user_id = seed_user("u-d6-own-key", own_key=True)
    client = fusion_client(user_id)

    statuses = [submit_analysis(client).status_code for _ in range(50)]

    assert statuses == [200] * 50
    assert quota_rows() == []


# ── 判据 3：第 N+1 天起不再受配额限制 ───────────────────────────


def test_past_the_trial_window_is_not_limited(quota_engine, no_background_analysis):
    user_id = seed_user("u-d6-expired", days_ago=quota_store.DEFAULT_TRIAL_DAYS + 1)
    client = fusion_client(user_id)

    statuses = [submit_analysis(client).status_code for _ in range(8)]

    assert statuses == [200] * 8
    assert quota_rows() == []


def test_the_last_day_of_the_trial_is_still_limited(quota_engine, no_background_analysis, hourly_off):
    """免费期边界：第 N 天的最后一刻仍限次（前移 N 天整仍算在内）。"""
    user_id = seed_user(
        "u-d6-last-day",
        registered=(datetime.now(timezone.utc) - timedelta(days=7) + timedelta(minutes=5)).isoformat(),
    )
    client = fusion_client(user_id)

    assert [submit_analysis(client).status_code for _ in range(5)] == [200] * 5
    assert submit_analysis(client).status_code == 429


# ── 判据 4：次日 00:00 计数归零 ────────────────────────────────


def test_counter_resets_when_the_day_changes(quota_engine, no_background_analysis, hourly_off):
    user_id = seed_user("u-d6-next-day")
    client = fusion_client(user_id)
    for _ in range(5):
        submit_analysis(client)
    assert submit_analysis(client).status_code == 429

    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    with quota_engine.begin() as conn:
        conn.execute(
            text(f"UPDATE {quota_store.TABLE} SET usage_date = :day WHERE user_id = :user_id"),
            {"day": yesterday, "user_id": user_id},
        )
    assert quota_rows() == [(user_id, yesterday, quota_store.KIND_ANALYSIS, 5)]

    assert submit_analysis(client).status_code == 200
    assert quota_rows() == [
        (user_id, yesterday, quota_store.KIND_ANALYSIS, 5),
        (user_id, quota_store.usage_date(), quota_store.KIND_ANALYSIS, 1),
    ]


def test_the_day_key_is_beijing_time(quota_engine):
    """北京 00:00 就是换日点：UTC 15:59 仍是当天，UTC 16:00 已经是次日。"""
    assert quota_store.usage_date(datetime(2026, 11, 7, 15, 59, tzinfo=timezone.utc)) == "2026-11-07"
    assert quota_store.usage_date(datetime(2026, 11, 7, 16, 0, tzinfo=timezone.utc)) == "2026-11-08"


# ── 判据 5：超限后查询类端点全部 200 ───────────────────────────


def base_user_app(
    monkeypatch: Any,
    engine: Any,
    user_id: str,
    *,
    report: bool = False,
) -> tuple:
    """底座真应用 + 真令牌 + 临时库：底座端点要走底座鉴权与真库，不能只测融合路由。

    返回 ``(客户端, 鉴权头, 报告 ID)``；``report=False`` 时第三项是 ``None``——只有要读
    ``/v1/reports/{id}`` 的用例需要那一行。``get_db`` 的依赖覆盖由调用方在收尾时撤，
    这一层不替调用方决定收尾时机。``engine`` 由调用方的 ``mysql_scratch`` 夹具提供并保活。
    """
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine)
    now = datetime.now(timezone.utc)
    report_id = str(uuid4()) if report else None
    with factory() as db:
        db.add(
            UserDB(
                id=user_id,
                email=f"{user_id}@example.com",
                is_active=True,
                created_at=now,
                updated_at=now,
                registered_at=now.isoformat(),
            )
        )
        if report_id is not None:
            db.add(
                ReportDB(
                    id=report_id,
                    user_id=user_id,
                    symbol="600519",
                    trade_date="2026-11-07",
                    status="completed",
                )
            )
        db.commit()
        user = db.query(UserDB).filter(UserDB.id == user_id).one()
        token = auth_service.create_access_token(user)

    @contextmanager
    def _session():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    def _db_dependency():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(api_main, "get_db_ctx", _session)
    monkeypatch.setattr(auth_database, "get_db_ctx", _session, raising=False)
    api_main.app.dependency_overrides[api_main.get_db] = _db_dependency
    return TestClient(api_main.app), {"Authorization": f"Bearer {token}"}, report_id


@contextmanager
def analysis_app_stub(monkeypatch, mysql_scratch, *, label: str, user_id: str):
    """底座真应用 + 真令牌，只把真跑分析换成空实现。"""
    engine = mysql_scratch(label)
    api_client, headers, _report_id = base_user_app(monkeypatch, engine, user_id)

    async def _no_run(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(api_main, "_run_job", _no_run)
    try:
        yield api_client, headers, user_id
    finally:
        api_main.app.dependency_overrides.pop(api_main.get_db, None)


@pytest.fixture
def real_user_app(quota_engine, monkeypatch, mysql_scratch):
    """底座真应用 + 真令牌：报告列表/详情要走底座鉴权与真库，不能只测融合路由。"""
    user_id = seed_user("u-d6-reads")
    engine = mysql_scratch("d6-quota-real")
    client, headers, report_id = base_user_app(monkeypatch, engine, user_id, report=True)
    try:
        yield client, headers, report_id, user_id
    finally:
        api_main.app.dependency_overrides.pop(api_main.get_db, None)


def test_read_endpoints_stay_200_after_the_limit_is_hit(
    quota_engine, no_background_analysis, real_user_app, hourly_off
):
    client, headers, report_id, user_id = real_user_app
    quota_client = fusion_client(user_id)
    accepted = [submit_analysis(quota_client) for _ in range(5)]
    batch_job_id = accepted[-1].json()["batch_job_id"]
    assert submit_analysis(quota_client).status_code == 429

    statuses = {
        "报告列表": client.get("/v1/reports", headers=headers).status_code,
        "报告详情": client.get(f"/v1/reports/{report_id}", headers=headers).status_code,
        "候选池": client.get("/v1/fusion/picker/pool", headers=headers).status_code,
        "批次进度": client.get(f"/v1/fusion/batch/{batch_job_id}", headers=headers).status_code,
    }
    assert statuses == {"报告列表": 200, "报告详情": 200, "候选池": 200, "批次进度": 200}


# ── 判据 2/5（批次 3B 返修四）：单股口径不变、请求体开不出免单口子 ──────


@pytest.fixture
def single_analysis_app(quota_engine, monkeypatch, mysql_scratch):
    """底座真应用 + 真令牌：单股分析走对外端点，只把真跑分析换成空实现。

    鉴权、用户落库与计次都走真链路：本组用例讲的正是「一次请求扣几次额度」。
    """
    user_id = seed_user("u-b3b-fix4-single")
    with analysis_app_stub(
        monkeypatch, mysql_scratch, label="d6-quota-single", user_id=user_id
    ) as app:
        yield app


def test_five_single_analysis_calls_cost_five(single_analysis_app, quota_engine, hourly_off):
    """判据 2：直接调单股接口 5 次，额度减 5——拆出内层不许把单股口径一起改小。"""
    api_client, headers, user_id = single_analysis_app
    payload = {"symbol": "600519.SH", "trade_date": "2026-11-16", "dry_run": True}

    before = used_of(quota_engine, user_id, quota_store.KIND_ANALYSIS)
    statuses = [
        api_client.post("/v1/analyze", headers=headers, json=payload).status_code
        for _ in range(5)
    ]
    after = used_of(quota_engine, user_id, quota_store.KIND_ANALYSIS)

    assert statuses == [200] * 5
    assert (before, after) == (0, 5)


def test_unknown_fields_in_the_body_cannot_skip_the_charge(
    single_analysis_app, quota_engine, hourly_off
):
    """判据 5：请求体里塞 skip_quota / no_charge / 任意未知字段，一律照常扣费。"""
    api_client, headers, user_id = single_analysis_app
    payload = {
        "symbol": "600519.SH",
        "trade_date": "2026-11-16",
        "dry_run": True,
        "skip_quota": True,
        "no_charge": True,
        "bypass": "yes",
    }

    before = used_of(quota_engine, user_id, quota_store.KIND_ANALYSIS)
    response = api_client.post("/v1/analyze", headers=headers, json=payload)
    after = used_of(quota_engine, user_id, quota_store.KIND_ANALYSIS)

    assert response.status_code == 200, response.text
    assert (before, after) == (0, 1)


# ── 判据 6：两个额度与天数都由运营端配置生效 ────────────────────


def test_operator_lowering_the_daily_limit_takes_effect_immediately(
    quota_engine, no_background_analysis, hourly_off
):
    user_id = seed_user("u-d6-config-limit")
    quota_client = fusion_client(user_id)

    assert registry.resolve()["FUSION_FREE_ANALYSIS_DAILY"] == 5
    assert submit_analysis(quota_client).status_code == 200

    # 运营端改配置走覆盖层（与 ``admin/api/config`` 同一条通道），保存即生效。
    registry.save_overrides({"FUSION_FREE_ANALYSIS_DAILY": "2"})
    reload_config()
    assert get_config().get_int("FUSION_FREE_ANALYSIS_DAILY") == 2

    # 已经计过 1 次，配额降到 2 后还剩 1 次，第 3 次起 429，文案写的是新配额
    assert submit_analysis(quota_client).status_code == 200
    refused = submit_analysis(quota_client)
    assert refused.status_code == 429
    assert refused.json()["detail"] == quota_store.quota_message(
        quota_store.KIND_ANALYSIS, 2
    )
    assert "（2/2）" in refused.json()["detail"]


def test_operator_changing_the_trial_days_takes_effect_immediately(
    quota_engine, no_background_analysis, hourly_off
):
    user_id = seed_user("u-d6-config-days", days_ago=2)
    quota_client = fusion_client(user_id)

    # 默认 7 天：两天前注册仍在免费期，第 6 次就 429
    assert [submit_analysis(quota_client).status_code for _ in range(5)] == [200] * 5
    assert submit_analysis(quota_client).status_code == 429

    registry.save_overrides({"FUSION_FREE_TRIAL_DAYS": "1"})
    reload_config()
    assert get_config().get_int("FUSION_FREE_TRIAL_DAYS") == 1

    # 免费期改成 1 天后，两天前注册的用户已过免费期：直接从「限次」变成「不限次」
    assert submit_analysis(quota_client).status_code == 200
    assert submit_analysis(quota_client).status_code == 200


def test_picker_daily_limit_is_configured_separately(quota_engine, hourly_off):
    user_id = seed_user("u-d6-config-picker")
    quota_client = fusion_client(user_id)

    registry.save_overrides({"FUSION_FREE_PICKER_DAILY": "1"})
    reload_config()
    assert submit_picker(quota_client).status_code == 200
    refused = submit_picker(quota_client)
    assert refused.status_code == 429
    assert refused.json()["detail"] == quota_store.quota_message(quota_store.KIND_PICKER, 1)
    # 分析额度没被这次改动影响
    assert quota_store.limit_of(quota_store.KIND_ANALYSIS) == 5


# ── 运行时建表语句与 sql/ 里的建表语句必须同构 ──────────────


def test_runtime_ddl_and_the_sql_file_declare_the_same_table():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    statement = (root / "sql" / "fusion_usage_daily.sql").read_text(encoding="utf-8")
    runtime = quota_store.DDL[0]

    def columns(sql_text: str) -> Dict[str, str]:
        from admin import sqlfile

        statements = [
            item for item in sqlfile.split_statements(sql_text)
            if item.upper().lstrip().startswith("CREATE TABLE")
        ]
        tables, _indexes = sqlfile.parse(statements)
        assert list(tables) == [quota_store.TABLE]
        return {
            name: " ".join(definition.split()).lstrip("`").upper()
            for name, definition in tables[quota_store.TABLE]
        }

    assert columns(statement) == columns(runtime)
    assert "UNIQUE KEY `uk_usage` (`user_id`, `usage_date`, `kind`)" in statement
    assert "CONSTRAINT uk_usage UNIQUE (user_id, usage_date, kind)" in runtime

# ── 真 MySQL 8.4：两种建表形态同构，计次语义一致 ─────────────────


def test_mysql_84_builds_the_same_table_from_both_forms(mysql_engine):
    """真库上核对：``sql/`` 里的建表语句与运行时翻译出的语句建出同一张表。

    两条路都必须自己站得住：静态脚本是 DBA / 建库流程读的那份，运行时建表是应用第一次
    用到配额时下发的语句。只测文件库会把「翻译后与脚本不一致」这整类问题留给生产。
    """
    from pathlib import Path

    from sqlalchemy import inspect

    from admin import sqlfile

    root = Path(__file__).resolve().parents[2]
    statement_file = root / "sql" / "fusion_usage_daily.sql"

    def structure() -> Dict[str, Any]:
        inspector = inspect(mysql_engine)
        return {
            "columns": [
                (column["name"], str(column["type"]).upper(), bool(column["nullable"]))
                for column in inspector.get_columns(quota_store.TABLE)
            ],
            "unique": sorted(
                (index["name"], tuple(index["column_names"]))
                for index in inspector.get_indexes(quota_store.TABLE)
                if index.get("unique")
            ),
        }

    with mysql_engine.begin() as conn:
        for item in sqlfile.split_statements(statement_file.read_text(encoding="utf-8")):
            conn.execute(text(item))
    from_sql = structure()

    with mysql_engine.begin() as conn:
        conn.execute(text(f"DROP TABLE {quota_store.TABLE}"))
    quota_store.reset_ready()
    quota_store.ensure(mysql_engine)
    from_runtime = structure()

    assert from_sql == from_runtime
    assert from_sql["columns"] == [
        ("user_id", "VARCHAR(36)", False),
        ("usage_date", "VARCHAR(10)", False),
        ("kind", "VARCHAR(16)", False),
        ("used", "INTEGER", False),
    ]
    assert from_sql["unique"] == [("uk_usage", ("user_id", "usage_date", "kind"))]


def test_mysql_84_counts_five_then_refuses(mysql_engine):
    """真库上的计次语义：第 5 次记上，第 6 次被挡且不再加数。"""
    user_id = "u-d6-mysql"
    with mysql_engine.begin() as conn:
        conn.execute(text(f"DELETE FROM {quota_store.TABLE}"))

    granted = [quota_store.consume(user_id, quota_store.KIND_ANALYSIS, 5, engine=mysql_engine) for _ in range(5)]
    refused = quota_store.consume(user_id, quota_store.KIND_ANALYSIS, 5, engine=mysql_engine)

    assert granted == [True] * 5
    assert refused is False
    assert quota_store.used_today(user_id, quota_store.KIND_ANALYSIS, engine=mysql_engine) == 5

def test_trial_days_zero_means_no_free_period_at_all(quota_engine, no_background_analysis):
    """运营端把免费期天数配成 0 就是关掉：注册时间落在未来也不该被限次。"""
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    user_id = seed_user("u-d6-zero-days", registered=future)
    registry.save_overrides({quota_store.TRIAL_DAYS_KEY: "0"})
    reload_config()
    client = fusion_client(user_id)

    assert [submit_analysis(client).status_code for _ in range(6)] == [200] * 6
    assert [row for row in quota_rows() if row[0] == user_id] == []

def test_the_trial_window_is_a_duration_not_a_day_index(quota_engine):
    """免费期是注册起 N * 24 小时：注册时间带 +08:00 也按同一段时长算，不按自然日编号。

    边界钉在整 7 天：早一分钟仍在免费期，正好 7 天整就不在。
    """
    now = datetime(2026, 11, 12, 4, 0, tzinfo=timezone.utc)
    assert quota_store.in_trial(
        seed_user("u-d6-dur-in", registered="2026-11-05T12:01:00+08:00"), now=now
    ) is True
    assert quota_store.in_trial(
        seed_user("u-d6-dur-edge", registered="2026-11-05T12:00:00+08:00"), now=now
    ) is False
    assert quota_store.in_trial(
        seed_user("u-d6-dur-out", registered="2026-11-04T12:00:00+08:00"), now=now
    ) is False

