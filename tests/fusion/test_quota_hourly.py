"""T2-9：未订阅用户的小时配额（小时桶与日桶并存，任一触顶即拦）。

读数口径：

- 小时桶默认 1 次：免费期内、未订阅、没配自有 Key 的用户，第 1 次 200，同一小时第 2 次 429
  且文案含「本小时」；小时键换行（跨到下一个整点）后又可以跑一次；
- 日桶仍优先：当日已用满 5 次且小时桶是空的 → 429 且文案是「今日已用完」，
  并且被日桶挡下的这一次不许吃掉本小时的额度（小时表那一行退回到 0）；
- 两个新纳入配额的端点各被限：``POST /v1/analyze`` 与 ``POST /v1/chat/completions``
  各连打 2 次，第 2 次 429；
- 已订阅用户不受限：10 次全 200，且两张计数表都不新增行；
- 运营端 ``GET /admin/api/config/quota`` 的键序固定：免费期天数 → 两个每小时 → 两个每日。

本文件只跑临时库：配额判定、接口与断言读同一台临时库，不碰开发库与真 MySQL。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from importlib import import_module
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4

import pytest
from sqlalchemy import text

import api.main as api_main
from admin import billing_store, quota_store
from fusion import db as fusion_db
from fusion.config import registry, reload_config

from admin_billing_fixture import (  # noqa: F401 - 运营端客户端与令牌夹具在同名模块里复用
    auth_headers,
    billing_engine,
    client,
    super_account,
)

# 种子用户、一次性客户端与「底座应用 + 真令牌」的唯一一份实现在 test_d6_quota 里：
# 小时桶与日桶读同一批口径，两处各写一份就会在两处漂。夹具（``quota_engine``）一并导入。
from _quota_helpers import PICKER_URL, hourly_off, picker_client
from fusion.picker.base import PickerUnavailable, StrategyError
from test_d6_quota import (
    base_user_app,
    fusion_client,
    quota_engine,  # noqa: F401 - 临时库夹具复用同一份
    seed_user,
    submit_picker,
)

HOURLY_TEXT = "本小时选股次数已用完（1/1），下个整点重置；配置自己的模型 Key 可解除限制"
KEY_ORDER = [
    "FUSION_FREE_TRIAL_DAYS",
    "FUSION_FREE_ANALYSIS_HOURLY",
    "FUSION_FREE_PICKER_HOURLY",
    "FUSION_FREE_ANALYSIS_DAILY",
    "FUSION_FREE_PICKER_DAILY",
]

@pytest.fixture(autouse=True)
def _reset_quota_overrides():
    """覆盖层落在库里、全程只有一份：每条用例收尾清干净，本文件抬开的小时桶不泄给后面的文件。

    这里的四条退款用例要在用例体里 ``hourly_off()``（顺序确定，不靠夹具先后），
    所以清理放在 teardown：只在用例跑完之后动手，不会把用例刚开始抬开的轴先清掉。
    """
    yield
    registry.clear_overrides()
    reload_config()


def hourly_rows(engine: Any = None) -> List[Tuple[Any, ...]]:
    """小时表全量读数：顺序固定，断言直接比整份清单。"""
    target = engine if engine is not None else fusion_db.get_engine()
    with target.begin() as conn:
        rows = conn.execute(
            text(
                f"SELECT user_id, usage_hour, kind, used FROM {quota_store.TABLE_HOURLY} "
                "ORDER BY kind, usage_hour"
            )
        ).all()
    return [tuple(row) for row in rows]


def daily_rows(engine: Any = None) -> List[Tuple[Any, ...]]:
    target = engine if engine is not None else fusion_db.get_engine()
    with target.begin() as conn:
        rows = conn.execute(
            text(
                f"SELECT user_id, usage_date, kind, used FROM {quota_store.TABLE} "
                "ORDER BY kind, usage_date"
            )
        ).all()
    return [tuple(row) for row in rows]


def last_hour() -> str:
    """上一个整点的小时键：把行挪到这里等于「已经跨过一个整点」。"""
    return quota_store.usage_hour(datetime.now(timezone.utc) - timedelta(hours=1))


def seed_daily_used(user_id: str, kind: str, used: int, engine: Any = None) -> None:
    """直接写一行当日计数：模拟「今天已经用满」，比真打 5 次更快也更准。"""
    target = engine if engine is not None else fusion_db.get_engine()
    with target.begin() as conn:
        conn.execute(
            text(
                f"DELETE FROM {quota_store.TABLE}"
                " WHERE user_id = :user_id AND usage_date = :usage_date AND kind = :kind"
            ),
            {"user_id": user_id, "usage_date": quota_store.usage_date(), "kind": str(kind)},
        )
        conn.execute(
            text(
                f"INSERT INTO {quota_store.TABLE} (user_id, usage_date, kind, used) "
                "VALUES (:user_id, :usage_date, :kind, :used)"
            ),
            {
                "user_id": user_id,
                "usage_date": quota_store.usage_date(),
                "kind": str(kind),
                "used": int(used),
            },
        )


def insert_active_subscription(user_id: str, engine: Any = None) -> None:
    """给用户造一条生效中的订阅：到期时间在未来，状态 active。

    建表走 ``billing_store.ensure``（订阅三张表的唯一一份迁移），不在这里另抄一份建表语句。
    """
    target = engine if engine is not None else fusion_db.get_engine()
    billing_store.ensure(target)
    now = datetime.now(timezone.utc)
    with target.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO user_subscription "
                "(id, user_id, plan_id, status, source, started_at, expires_at, revoked_at, created_at) "
                "VALUES (:id, :user_id, :plan_id, 'active', 'paid', :started_at, :expires_at, NULL, :created_at)"
            ),
            {
                "id": f"SUB-{uuid4().hex[:8].upper()}",
                "user_id": user_id,
                "plan_id": "PLAN-HOURLY",
                "started_at": (now - timedelta(days=1)).isoformat(),
                "expires_at": (now + timedelta(days=29)).isoformat(),
                "created_at": now.isoformat(),
            },
        )


# ── 判据 1：同一小时第 2 次 429，文案是本小时那一句 ─────────────


def test_second_picker_call_in_the_same_hour_is_refused_with_the_hourly_text(quota_engine):
    user_id = seed_user("u-hour-picker")
    quota_client = fusion_client(user_id)

    assert submit_picker(quota_client).status_code == 200
    refused = submit_picker(quota_client)

    assert refused.status_code == 429
    assert refused.json()["detail"] == HOURLY_TEXT
    assert refused.json()["detail"] == quota_store.hourly_message(quota_store.KIND_PICKER, 1)
    assert "本小时" in refused.json()["detail"]
    # 被拦下的那一次不加数：两个桶各停在 1。
    assert hourly_rows() == [(user_id, quota_store.usage_hour(), quota_store.KIND_PICKER, 1)]
    assert daily_rows() == [(user_id, quota_store.usage_date(), quota_store.KIND_PICKER, 1)]


def test_the_next_hour_starts_from_zero(quota_engine):
    """小时键换行就是归零：把这一行挪到上一个整点，下一次请求又记到新的一行上。"""
    user_id = seed_user("u-hour-next")
    quota_client = fusion_client(user_id)

    assert submit_picker(quota_client).status_code == 200
    assert submit_picker(quota_client).status_code == 429

    with quota_engine.begin() as conn:
        conn.execute(
            text(f"UPDATE {quota_store.TABLE_HOURLY} SET usage_hour = :hour WHERE user_id = :user_id"),
            {"hour": last_hour(), "user_id": user_id},
        )
    assert submit_picker(quota_client).status_code == 200
    assert hourly_rows() == [
        (user_id, last_hour(), quota_store.KIND_PICKER, 1),
        (user_id, quota_store.usage_hour(), quota_store.KIND_PICKER, 1),
    ]


def test_the_hour_key_is_beijing_time_on_the_integral_hour(quota_engine):
    """北京时间的整点切分：UTC 00:59 与 UTC 01:00 是两个小时键，分钟不参与。"""
    assert quota_store.usage_hour(datetime(2026, 11, 14, 0, 59, tzinfo=timezone.utc)) == "2026-11-14T08"
    assert quota_store.usage_hour(datetime(2026, 11, 14, 1, 0, tzinfo=timezone.utc)) == "2026-11-14T09"
    assert quota_store.usage_hour(datetime(2026, 11, 14, 16, 0, tzinfo=timezone.utc)) == "2026-11-15T00"


def test_the_hour_key_fits_the_column_the_table_declares(quota_engine):
    """小时键是 ``YYYY-MM-DDTHH`` 共 13 个字符，列宽必须容得下它。

    派单卡把列宽写成 ``VARCHAR(11)``，11 位装不下 13 个字符——MySQL 8 严格模式下这一行
    会直接报 Data too long。这里按小时键的真实长度钉住列宽：运行时建表与 ``sql/init.sql``
    生成的那一份同宽，不允许两处各写一个宽度。
    """
    from sqlalchemy import inspect

    key = quota_store.usage_hour()
    assert len(key) == 13
    runtime = " ".join(quota_store.DDL[1].split())
    assert "usage_hour VARCHAR(13) NOT NULL" in runtime
    columns = {column["name"]: column for column in inspect(quota_engine).get_columns(quota_store.TABLE_HOURLY)}
    assert columns["usage_hour"]["type"].length == 13


# ── 判据 2：日桶优先，且被日桶挡下不吃掉本小时的额度 ─────────


def test_the_daily_bucket_speaks_first_and_the_hour_is_not_burned(quota_engine):
    user_id = seed_user("u-hour-daily-first")
    quota_client = fusion_client(user_id)
    seed_daily_used(user_id, quota_store.KIND_PICKER, quota_store.limit_of(quota_store.KIND_PICKER))

    refused = submit_picker(quota_client)

    assert refused.status_code == 429
    assert refused.json()["detail"] == quota_store.quota_message(
        quota_store.KIND_PICKER, quota_store.limit_of(quota_store.KIND_PICKER)
    )
    assert refused.json()["detail"].startswith("今日选股次数已用完")
    assert "本小时" not in refused.json()["detail"]
    # 被日桶挡下的这一次没有留在小时桶里：那一行退回到 0。
    assert quota_store.used_in_hour(user_id, quota_store.KIND_PICKER) == 0

    # 日桶刚腾出一次额度 → 同一小时里立刻还能跑：证明刚才那一次没有白吃本小时的额度。
    seed_daily_used(user_id, quota_store.KIND_PICKER, quota_store.limit_of(quota_store.KIND_PICKER) - 1)
    assert submit_picker(quota_client).status_code == 200
    assert quota_store.used_in_hour(user_id, quota_store.KIND_PICKER) == 1


def test_the_two_buckets_are_independent_per_kind(quota_engine):
    """分析与选股各有一个小时桶：把选股用满不影响分析。"""
    user_id = seed_user("u-hour-both")
    quota_client = fusion_client(user_id)

    assert submit_picker(quota_client).status_code == 200
    assert submit_picker(quota_client).status_code == 429
    assert quota_store.consume_hour(
        user_id, quota_store.KIND_ANALYSIS, quota_store.hourly_limit_of(quota_store.KIND_ANALYSIS)
    ) is True
    assert quota_store.used_in_hour(user_id, quota_store.KIND_ANALYSIS) == 1
    assert quota_store.used_in_hour(user_id, quota_store.KIND_PICKER) == 1


# ── 判据 3：两个新端点各被限 ─────────────────────────────────


@pytest.fixture
def base_app(quota_engine, monkeypatch, mysql_scratch):
    """底座真应用 + 真令牌 + 模型配置桩：只验配额闸与端点位置，不真跑分析。

    ``_build_runtime_config`` 与（对话端点的）标的提取换成桩：那两步要真模型与真取数，
    与「第 2 次是不是 429」无关；换成桩之后第一次请求才真能走到 200。
    底座应用与令牌只造一次，与 ``test_d6_quota`` 的读端点用例共用同一份。
    """
    user_id = seed_user("u-hour-endpoints")
    engine = mysql_scratch("quota-hourly-base")
    api_client, headers, _report_id = base_user_app(monkeypatch, engine, user_id)
    # 桩里带上两个模型名：对话端点发起处会先校验模型名（2026-11-27 口径 B），
    # 这条文件要测的是配额闸，不该被「未配置模型名」先挡下。
    monkeypatch.setattr(
        api_main,
        "_build_runtime_config",
        lambda *_a, **_k: {"llm_provider": "stub", "quick_think_llm": "stub-quick", "deep_think_llm": "stub-deep"},
    )
    try:
        yield api_client, headers, user_id
    finally:
        api_main.app.dependency_overrides.pop(api_main.get_db, None)


def test_analyze_endpoint_is_limited_in_the_same_hour(base_app):
    api_client, headers, user_id = base_app
    payload = {"symbol": "600519.SH", "trade_date": "2026-11-14", "dry_run": True}

    first = api_client.post("/v1/analyze", headers=headers, json=payload)
    assert first.status_code == 200, first.text
    refused = api_client.post("/v1/analyze", headers=headers, json=payload)

    assert refused.status_code == 429
    assert "本小时" in refused.json()["detail"]
    assert refused.json()["detail"] == quota_store.hourly_message(quota_store.KIND_ANALYSIS, 1)
    assert quota_store.used_in_hour(user_id, quota_store.KIND_ANALYSIS) == 1


def test_chat_completions_endpoint_is_limited_in_the_same_hour(base_app, monkeypatch):
    api_client, headers, user_id = base_app

    def _extract(_text: str, _config: Dict[str, Any]):
        return "600519.SH", "2026-11-14", ["short"], [], [], {}

    monkeypatch.setattr(api_main, "_ai_extract_symbol_and_date", _extract)
    payload = {
        "model": "stub",
        "messages": [{"role": "user", "content": "看看贵州茅台"}],
        "stream": False,
        "dry_run": True,
    }

    first = api_client.post("/v1/chat/completions", headers=headers, json=payload)
    assert first.status_code == 200, first.text
    refused = api_client.post("/v1/chat/completions", headers=headers, json=payload)

    assert refused.status_code == 429
    assert "本小时" in refused.json()["detail"]
    assert refused.json()["detail"] == quota_store.hourly_message(quota_store.KIND_ANALYSIS, 1)
    assert quota_store.used_in_hour(user_id, quota_store.KIND_ANALYSIS) == 1


def test_chat_refunds_the_analysis_quota_when_no_symbol_is_recognised(base_app, monkeypatch):
    """没认出标的属于请求没成立：这一次额度退回去，别让识别失败白吃一次分析额度。"""
    api_client, headers, user_id = base_app

    def _extract(_text: str, _config: Dict[str, Any]):
        return None, None, ["short"], [], [], {}

    monkeypatch.setattr(api_main, "_ai_extract_symbol_and_date", _extract)
    payload = {
        "model": "stub",
        "messages": [{"role": "user", "content": "随便聊两句"}],
        "stream": False,
        "dry_run": True,
    }

    refused = api_client.post("/v1/chat/completions", headers=headers, json=payload)

    assert refused.status_code == 400
    assert "识别出股票标的" in refused.json()["detail"]
    assert quota_store.used_in_hour(user_id, quota_store.KIND_ANALYSIS) == 0
    assert quota_store.used_today(user_id, quota_store.KIND_ANALYSIS) == 0


def test_the_streaming_branch_refunds_the_same_way(base_app, monkeypatch):
    """流式那一支没认出标的同样退款：两条分支共用一个退款函数，读数也必须一样。"""
    api_client, headers, user_id = base_app

    async def _extract(*_args: Any, **_kwargs: Any):
        return None, None, ["short"], [], [], {}

    monkeypatch.setattr(api_main, "_ai_extract_symbol_and_date_streaming", _extract)
    payload = {"model": "stub", "messages": [{"role": "user", "content": "随便聊两句"}], "stream": True}

    streamed = api_client.post("/v1/chat/completions", headers=headers, json=payload)

    assert streamed.status_code == 200
    assert "job.failed" in streamed.text
    assert quota_store.used_in_hour(user_id, quota_store.KIND_ANALYSIS) == 0
    assert quota_store.used_today(user_id, quota_store.KIND_ANALYSIS) == 0


# ── 判据 4：已订阅用户不受限，两表都不新增行 ──────────────────


def test_a_subscribed_user_runs_ten_times_and_adds_no_rows(quota_engine):
    user_id = seed_user("u-hour-subscribed")
    insert_active_subscription(user_id, quota_engine)
    quota_client = fusion_client(user_id)

    statuses = [submit_picker(quota_client).status_code for _ in range(10)]

    assert statuses == [200] * 10
    assert hourly_rows() == []
    assert daily_rows() == []


def test_an_expired_subscription_still_counts_against_the_hour(quota_engine):
    """已到期不是已订阅：限频口径是「免费期内且未订阅」，到期的订阅回到限频里。"""
    user_id = seed_user("u-hour-expired-sub")
    insert_active_subscription(user_id, quota_engine)
    with quota_engine.begin() as conn:
        conn.execute(
            text("UPDATE user_subscription SET expires_at = :expires_at WHERE user_id = :user_id"),
            {
                "expires_at": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
                "user_id": user_id,
            },
        )
    quota_client = fusion_client(user_id)

    assert quota_store.subscribed(user_id) is False
    assert submit_picker(quota_client).status_code == 200
    assert submit_picker(quota_client).status_code == 429


def test_an_unreadable_subscription_state_does_not_gate_the_request(quota_engine, monkeypatch):
    """订阅读不到 = 不判配额，与自带 Key / 免费期两处同一取舍。

    反过来的口径（读不到就当未订阅）会让一次读库抖动给付费用户发 429——配额不是付费闸门，
    这里钉住「读不到就放行」，并且放行时两张表都不记次。
    """
    user_id = seed_user("u-hour-sub-unreadable")
    quota_client = fusion_client(user_id)

    def _boom(*_args: Any, **_kwargs: Any):
        raise RuntimeError("订阅行读不出来（替身）")

    from api.fusion import subscription_gate

    monkeypatch.setattr(subscription_gate, "subscription_summary", _boom)

    assert quota_store.subscribed(user_id) is None
    assert [submit_picker(quota_client).status_code for _ in range(3)] == [200] * 3
    assert hourly_rows() == []
    assert daily_rows() == []


# ── 判据 5：运营端 quota 组的键序 ───────────────────────────


def test_admin_config_quota_group_key_order(client, auth_headers, super_account):
    body = client.get("/admin/api/config/quota", headers=auth_headers).json()["group"]

    assert [item["key"] for item in body["items"]] == KEY_ORDER
    assert [item["value"] for item in body["items"]] == [7, 1, 1, 5, 5]


def test_both_hourly_keys_read_the_registry_defaults():
    from fusion.config import loader, registry

    for key in ("FUSION_FREE_ANALYSIS_HOURLY", "FUSION_FREE_PICKER_HOURLY"):
        spec = registry.CONFIG_ITEMS[key]
        assert (spec["group"], spec["type"], spec["default"]) == ("quota", "integer", 1)
        assert (spec["min"], spec["max"]) == (0, 100)
        assert loader.DEFAULT_ENV[key] == "1"
    assert quota_store.hourly_limit_of(quota_store.KIND_ANALYSIS) == 1
    assert quota_store.hourly_limit_of(quota_store.KIND_PICKER) == 1


# ── 返修 2D-2-3：跨整点退款、两条链路的失败退款、退款返回值 ─────────────
#
# 这一节的四组读数都是「一次请求内的小时键只能算一次」的直接后果：
#
# - 跨整点退款落在**扣的那一格**上（不是退款时的墙钟那一格）；
# - 流式与非流式两条链路上「没产出分析」的失败路径都退额度，且同一个请求只退一次；
# - 成功跑完的请求不退（反向断言）；
# - 小时桶退款失败时 ``refund_quota`` 不许答「退完了」。
#
# 跨整点一律用可注入的时钟或显式传参造，不 sleep 等真实跨点。

#: 跨整点的两个时刻：北京 10:59:59.9 与 11:00:00.1（UTC 02:59:59.9 / 03:00:00.1）。
HOUR_TEN = datetime(2026, 11, 14, 2, 59, 59, 900000, tzinfo=timezone.utc)
HOUR_ELEVEN = datetime(2026, 11, 14, 3, 0, 0, 100000, tzinfo=timezone.utc)
TEN_O_CLOCK = "2026-11-14T10"
ELEVEN_O_CLOCK = "2026-11-14T11"
BOUNDARY_DAY = "2026-11-14"


def freeze_clock(monkeypatch: Any, moment: datetime) -> List[datetime]:
    """把配额模块「现在几点」钉住，返回一个能改时刻的开关（``holder[0]``）。

    只接管 ``_as_utc(None)``（内部所有「取当前墙钟」都走这里）；显式传进来的时刻照常换算。
    于是「把计次时刻传下去」的代码不受开关影响，而「自己重新取钟」的代码会读到新时刻——
    这正是跨整点要分辨的东西。``_as_utc`` 是模块私有函数，替换它不改任何生产分支。
    """
    real = quota_store._as_utc
    holder = [moment]

    def fake(*args: Any, **kwargs: Any) -> datetime:
        passed = args[0] if args else kwargs.get("moment")
        return real(passed) if passed is not None else holder[0]

    monkeypatch.setattr(quota_store, "_as_utc", fake)
    return holder


def chat_payload(*, stream: bool, dry_run: bool = True) -> Dict[str, Any]:
    """对话端点的最小载荷：只钉模式与 dry_run，别的一律走默认值。"""
    return {
        "model": "stub",
        "messages": [{"role": "user", "content": "看看贵州茅台"}],
        "stream": stream,
        "dry_run": dry_run,
    }


def counts_of(user_id: str) -> Tuple[int, int]:
    """该用户分析额度的（当日已用, 本小时已用）：退款类读数一律成对断言两个桶。"""
    return (
        quota_store.used_today(user_id, quota_store.KIND_ANALYSIS),
        quota_store.used_in_hour(user_id, quota_store.KIND_ANALYSIS),
    )


def seed_hour_row(user_id: str, hour: str, used: int, kind: str, engine: Any) -> None:
    """直接写一行小时计数：模拟「另一个整点已经有别的请求记过次」。"""
    with engine.begin() as conn:
        conn.execute(
            text(
                f"INSERT INTO {quota_store.TABLE_HOURLY} (user_id, usage_hour, kind, used) "
                "VALUES (:user_id, :usage_hour, :kind, :used)"
            ),
            {"user_id": user_id, "usage_hour": hour, "kind": str(kind), "used": int(used)},
        )


# ── H1：跨整点退款落在扣的那一格上 ──────────────────────────


def test_a_refund_after_the_hour_turned_lands_on_the_hour_that_was_counted(quota_engine):
    """扣在 10 点、退在 11 点：退款必须落在 10 点那格，11 点那格一次都不许动。

    11 点那格先放着另一笔请求记上的一次：按退款时的墙钟算就会把它减掉，
    这条断言就是冲着那个错法写的。
    """
    user_id = seed_user("u-hour-refund-boundary")
    seed_hour_row(user_id, ELEVEN_O_CLOCK, 1, quota_store.KIND_ANALYSIS, quota_engine)

    counted_at = quota_store.ensure_quota(user_id, quota_store.KIND_ANALYSIS, now=HOUR_TEN)

    assert counted_at is not None
    assert hourly_rows() == [
        (user_id, TEN_O_CLOCK, quota_store.KIND_ANALYSIS, 1),
        (user_id, ELEVEN_O_CLOCK, quota_store.KIND_ANALYSIS, 1),
    ]
    # 退的是 counted_at 那一格：两个桶都回到 0，11 点那格原样留着。
    assert quota_store.refund_quota(user_id, quota_store.KIND_ANALYSIS, now=counted_at) is True

    assert hourly_rows() == [
        (user_id, TEN_O_CLOCK, quota_store.KIND_ANALYSIS, 0),
        (user_id, ELEVEN_O_CLOCK, quota_store.KIND_ANALYSIS, 1),
    ]
    assert daily_rows() == [(user_id, BOUNDARY_DAY, quota_store.KIND_ANALYSIS, 0)]


def test_the_chat_branch_refunds_on_the_counted_hour_when_the_clock_crossed_the_boundary(base_app, monkeypatch):
    """接口这一层：墙钟在「计次」与「退款」之间跨过整点，退款仍落在计次那一格。

    提取替身在抛错前把墙钟拨到下一个整点——这正是线上跨点那一瞬间的形状。
    退款若自己重新取钟（返修前的写法），退的是 11 点那格，10 点那格会一直挂着 1。
    """
    api_client, headers, user_id = base_app
    holder = freeze_clock(monkeypatch, HOUR_TEN)

    def _extract(_text: str, _config: Dict[str, Any]):
        holder[0] = HOUR_ELEVEN
        raise RuntimeError("提取标的崩了（替身）")

    monkeypatch.setattr(api_main, "_ai_extract_symbol_and_date", _extract)

    with pytest.raises(RuntimeError):
        api_client.post("/v1/chat/completions", headers=headers, json=chat_payload(stream=False))

    assert hourly_rows() == [(user_id, TEN_O_CLOCK, quota_store.KIND_ANALYSIS, 0)]
    assert daily_rows() == [(user_id, BOUNDARY_DAY, quota_store.KIND_ANALYSIS, 0)]


# ── H2：流式三条异常路径都退额度，成功不退 ──────────────────


async def _stream_symbol_ok(*_args: Any, **_kwargs: Any):
    """流式那一支直接 ``await`` 提取协程，所以桩必须是 async。"""
    return "600519.SH", "2026-11-14", ["short"], [], [], {}


def _sync_symbol_ok(_text: str, _config: Dict[str, Any]):
    """非流式那一支走 ``asyncio.to_thread``，桩是普通函数。"""
    return "600519.SH", "2026-11-14", ["short"], [], [], {}


def test_the_stream_branch_refunds_when_the_extraction_raises(base_app, monkeypatch):
    api_client, headers, user_id = base_app

    async def _extract(*_args: Any, **_kwargs: Any):
        raise RuntimeError("提取标的崩了（替身）")

    monkeypatch.setattr(api_main, "_ai_extract_symbol_and_date_streaming", _extract)
    streamed = api_client.post("/v1/chat/completions", headers=headers, json=chat_payload(stream=True))

    assert streamed.status_code == 200
    assert "job.failed" in streamed.text
    assert counts_of(user_id) == (0, 0)


def test_the_stream_branch_refunds_when_the_user_context_raises(base_app, monkeypatch):
    api_client, headers, user_id = base_app

    monkeypatch.setattr(api_main, "_ai_extract_symbol_and_date_streaming", _stream_symbol_ok)

    def _boom(*_args: Any, **_kwargs: Any):
        raise RuntimeError("加载用户上下文崩了（替身）")

    monkeypatch.setattr(api_main, "_compose_analysis_user_context", _boom)
    streamed = api_client.post("/v1/chat/completions", headers=headers, json=chat_payload(stream=True))

    assert streamed.status_code == 200
    assert "job.failed" in streamed.text
    assert counts_of(user_id) == (0, 0)


def test_the_stream_branch_refunds_when_the_run_raises(base_app, monkeypatch):
    api_client, headers, user_id = base_app

    monkeypatch.setattr(api_main, "_ai_extract_symbol_and_date_streaming", _stream_symbol_ok)

    async def _run(*_args: Any, **_kwargs: Any):
        raise RuntimeError("跑任务崩了（替身）")

    monkeypatch.setattr(api_main, "_run_job", _run)
    streamed = api_client.post("/v1/chat/completions", headers=headers, json=chat_payload(stream=True))

    assert streamed.status_code == 200
    assert "job.failed" in streamed.text
    assert counts_of(user_id) == (0, 0)


def test_a_finished_stream_run_keeps_the_count(base_app, monkeypatch):
    """反向断言：流式跑完的请求不退额度（额度照扣）。"""
    api_client, headers, user_id = base_app

    monkeypatch.setattr(api_main, "_ai_extract_symbol_and_date_streaming", _stream_symbol_ok)

    async def _run(job_id: str, *_args: Any, **_kwargs: Any):
        api_main._set_job(job_id, status="completed")
        api_main._emit_job_event(job_id, "job.completed", {"job_id": job_id})

    monkeypatch.setattr(api_main, "_run_job", _run)
    streamed = api_client.post("/v1/chat/completions", headers=headers, json=chat_payload(stream=True))

    assert streamed.status_code == 200
    assert "job.completed" in streamed.text
    assert counts_of(user_id) == (1, 1)


# ── M1：非流式三条异常路径同样退额度（与流式同一口径）──────────


def test_the_nonstream_branch_refunds_when_the_extraction_raises(base_app, monkeypatch):
    api_client, headers, user_id = base_app

    def _extract(_text: str, _config: Dict[str, Any]):
        raise RuntimeError("提取标的崩了（替身）")

    monkeypatch.setattr(api_main, "_ai_extract_symbol_and_date", _extract)

    # 原始异常照常抛给调用方，只是额度必须退回：两件事一起断言。
    with pytest.raises(RuntimeError):
        api_client.post("/v1/chat/completions", headers=headers, json=chat_payload(stream=False))

    assert counts_of(user_id) == (0, 0)


def test_the_nonstream_branch_refunds_when_the_user_context_raises(base_app, monkeypatch):
    api_client, headers, user_id = base_app

    monkeypatch.setattr(api_main, "_ai_extract_symbol_and_date", _sync_symbol_ok)

    def _boom(*_args: Any, **_kwargs: Any):
        raise RuntimeError("加载用户上下文崩了（替身）")

    monkeypatch.setattr(api_main, "_compose_analysis_user_context", _boom)

    with pytest.raises(RuntimeError):
        api_client.post("/v1/chat/completions", headers=headers, json=chat_payload(stream=False))

    assert counts_of(user_id) == (0, 0)


def test_the_nonstream_branch_refunds_when_the_job_cannot_be_created(base_app, monkeypatch):
    api_client, headers, user_id = base_app

    monkeypatch.setattr(api_main, "_ai_extract_symbol_and_date", _sync_symbol_ok)

    def _boom(*_args: Any, **_kwargs: Any):
        raise RuntimeError("建任务崩了（替身）")

    monkeypatch.setattr(api_main, "_set_job", _boom)

    with pytest.raises(RuntimeError):
        api_client.post("/v1/chat/completions", headers=headers, json=chat_payload(stream=False))

    assert counts_of(user_id) == (0, 0)


def test_a_successful_nonstream_run_keeps_the_count(base_app, monkeypatch):
    """反向断言：非流式跑完不退额度。两次成功读 1/1 → 2/2，退款会把它减回去。"""
    hourly_off()
    api_client, headers, user_id = base_app
    monkeypatch.setattr(api_main, "_ai_extract_symbol_and_date", _sync_symbol_ok)

    payload = chat_payload(stream=False)
    assert api_client.post("/v1/chat/completions", headers=headers, json=payload).status_code == 200
    assert counts_of(user_id) == (1, 1)
    assert api_client.post("/v1/chat/completions", headers=headers, json=payload).status_code == 200
    assert counts_of(user_id) == (2, 2)


# ── 只退一次：没认出标的不许被退两遍 ───────────────────────


def _one_successful_run(api_client: Any, headers: Dict[str, str], monkeypatch: Any) -> None:
    """先成功跑一次，把两个桶都留在 1：之后任何一次失败退款都该把读数带回 1，而不是 0。"""
    monkeypatch.setattr(api_main, "_ai_extract_symbol_and_date", _sync_symbol_ok)
    accepted = api_client.post("/v1/chat/completions", headers=headers, json=chat_payload(stream=False))
    assert accepted.status_code == 200


def test_the_unrecognised_symbol_path_refunds_exactly_once_nonstream(base_app, monkeypatch):
    """没认出标的只退一次：先成功一次的读数 1/1，识别失败后必须还是 1/1（退两次会变 0/0）。"""
    hourly_off()
    api_client, headers, user_id = base_app
    _one_successful_run(api_client, headers, monkeypatch)

    def _none(_text: str, _config: Dict[str, Any]):
        return None, None, ["short"], [], [], {}

    monkeypatch.setattr(api_main, "_ai_extract_symbol_and_date", _none)
    refused = api_client.post("/v1/chat/completions", headers=headers, json=chat_payload(stream=False))

    assert refused.status_code == 400
    assert "识别出股票标的" in refused.json()["detail"]
    assert counts_of(user_id) == (1, 1)


def test_the_unrecognised_symbol_path_refunds_exactly_once_when_streaming(base_app, monkeypatch):
    """流式那一支同样只退一次：识别失败之后读数回到 1/1，不是 0/0。"""
    hourly_off()
    api_client, headers, user_id = base_app
    _one_successful_run(api_client, headers, monkeypatch)

    async def _none(*_args: Any, **_kwargs: Any):
        return None, None, ["short"], [], [], {}

    monkeypatch.setattr(api_main, "_ai_extract_symbol_and_date_streaming", _none)
    streamed = api_client.post("/v1/chat/completions", headers=headers, json=chat_payload(stream=True))

    assert streamed.status_code == 200
    assert "job.failed" in streamed.text
    assert counts_of(user_id) == (1, 1)


# ── M2：小时退款失败时，返回值不许说「退完了」────────────────


def test_a_failed_hour_refund_is_not_reported_as_a_completed_refund(quota_engine, monkeypatch):
    """日桶退掉了、小时桶写库失败：``refund_quota`` 必须答 ``None``（部分失败），不是 ``True``。"""
    user_id = seed_user("u-hour-refund-partial")
    engine = quota_engine
    assert quota_store.consume(
        user_id, quota_store.KIND_ANALYSIS, 5, now=HOUR_TEN, engine=engine
    ) is True
    assert quota_store.consume_hour(
        user_id, quota_store.KIND_ANALYSIS, 1, now=HOUR_TEN, engine=engine
    ) is True

    def _boom(*_args: Any, **_kwargs: Any):
        raise RuntimeError("小时桶退款写库失败（替身）")

    monkeypatch.setattr(quota_store, "_give_back_hour", _boom)

    assert quota_store.refund_quota(user_id, quota_store.KIND_ANALYSIS, now=HOUR_TEN, engine=engine) is None
    # 日桶照常退回，小时桶那一格仍是 1：这正是「部分失败」的读数形状。
    assert daily_rows(engine) == [(user_id, BOUNDARY_DAY, quota_store.KIND_ANALYSIS, 0)]
    assert hourly_rows(engine) == [(user_id, TEN_O_CLOCK, quota_store.KIND_ANALYSIS, 1)]


# ── H3：批量分析与选股两条链路的退款也落在扣的那一格 ──────────

ANALYZE_URL = "/v1/fusion/batch/analyze"
BATCH_STORE_ERROR = "作业存储写入失败（替身）"
batch_module = import_module("api.fusion.batch")


class _JobStoreStub:
    """批量作业存储替身：``holder`` 非空时在落库那一刻拨钟并抛错。

    拨钟放在 ``set_job`` 里，对应线上「记次在 10 点、退款已到 11 点」那个瞬间：
    计次之后、作业落库之前这一段正是批量分析的退款路径。
    """

    def __init__(self, holder: Optional[List[datetime]] = None) -> None:
        self.holder = holder
        self.jobs: Dict[str, Dict[str, Any]] = {}

    def set_job(self, job_id: str, **fields: Any) -> None:
        if self.holder is not None:
            self.holder[0] = HOUR_ELEVEN
            raise RuntimeError(BATCH_STORE_ERROR)
        self.jobs.setdefault(job_id, {}).update(fields)

    def get_job(self, job_id: str) -> Dict[str, Any]:
        return dict(self.jobs.get(job_id) or {})

    def emit_event(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class _BoundaryPickerStub:
    """选股服务替身：抛错前把墙钟拨到下一个整点，与线上的跨点瞬间同形。"""

    def __init__(self, holder: List[datetime], failure: Exception) -> None:
        self.holder = holder
        self.failure = failure

    async def run(self, **_kwargs: Any) -> Dict[str, Any]:
        self.holder[0] = HOUR_ELEVEN
        raise self.failure


def test_the_picker_refund_lands_on_the_counted_hour_when_the_clock_crossed_the_boundary(
    quota_engine, monkeypatch
):
    """选股 400：扣在 10 点、退在 11 点，退的是 10 点那格，11 点那格原样留着。

    11 点那格先放着另一笔请求记上的一次：退款按墙钟重算就会把它减掉，这条断言冲着那个错法写。
    """
    user_id = seed_user("u-hour-picker-boundary")
    seed_hour_row(user_id, ELEVEN_O_CLOCK, 1, quota_store.KIND_PICKER, quota_engine)
    holder = freeze_clock(monkeypatch, HOUR_TEN)
    quota_client = picker_client(user_id, _BoundaryPickerStub(holder, StrategyError("策略不存在")))

    refused = quota_client.post(PICKER_URL, json={"strategy_id": "not-a-strategy"})

    print(f"\n[选股 400 跨整点] HTTP {refused.status_code} | 小时表={hourly_rows()}")
    assert refused.status_code == 400
    assert refused.json()["detail"] == "策略不存在"
    assert hourly_rows() == [
        (user_id, TEN_O_CLOCK, quota_store.KIND_PICKER, 0),
        (user_id, ELEVEN_O_CLOCK, quota_store.KIND_PICKER, 1),
    ]
    assert daily_rows() == [(user_id, BOUNDARY_DAY, quota_store.KIND_PICKER, 0)]


def test_the_picker_refund_crosses_the_boundary_the_same_way_when_upstream_is_unavailable(
    quota_engine, monkeypatch
):
    """选股 503 与 400 走同一个退款出口，读数必须一样：退 10 点那格，11 点那格不动。"""
    user_id = seed_user("u-hour-picker-503")
    seed_hour_row(user_id, ELEVEN_O_CLOCK, 1, quota_store.KIND_PICKER, quota_engine)
    holder = freeze_clock(monkeypatch, HOUR_TEN)
    quota_client = picker_client(
        user_id, _BoundaryPickerStub(holder, PickerUnavailable("问财与兜底通道都不可用"))
    )

    refused = quota_client.post(PICKER_URL, json={"strategy_id": "main"})

    print(f"\n[选股 503 跨整点] HTTP {refused.status_code} | 小时表={hourly_rows()}")
    assert refused.status_code == 503
    assert hourly_rows() == [
        (user_id, TEN_O_CLOCK, quota_store.KIND_PICKER, 0),
        (user_id, ELEVEN_O_CLOCK, quota_store.KIND_PICKER, 1),
    ]
    assert daily_rows() == [(user_id, BOUNDARY_DAY, quota_store.KIND_PICKER, 0)]


def test_the_picker_success_path_keeps_the_count(quota_engine, monkeypatch):
    """成功率那次照常算数：10 点那格留在 1，退款不许把成功路径一起冲掉。"""
    user_id = seed_user("u-hour-picker-ok")
    freeze_clock(monkeypatch, HOUR_TEN)
    quota_client = fusion_client(user_id)

    accepted = quota_client.post(PICKER_URL, json={"strategy_id": "main"})

    print(f"\n[选股成功] HTTP {accepted.status_code} | 小时表={hourly_rows()}")
    assert accepted.status_code == 200
    assert hourly_rows() == [(user_id, TEN_O_CLOCK, quota_store.KIND_PICKER, 1)]
    assert daily_rows() == [(user_id, BOUNDARY_DAY, quota_store.KIND_PICKER, 1)]


def test_the_batch_refund_lands_on_the_counted_hour_when_the_clock_crossed_the_boundary(
    quota_engine, monkeypatch
):
    """批量分析：作业落库抛错时退款，跨整点也退 10 点那格，11 点那格不动。"""
    user_id = seed_user("u-hour-batch-boundary")
    seed_hour_row(user_id, ELEVEN_O_CLOCK, 1, quota_store.KIND_ANALYSIS, quota_engine)
    holder = freeze_clock(monkeypatch, HOUR_TEN)
    monkeypatch.setattr(batch_module, "_job_store", lambda: _JobStoreStub(holder))
    quota_client = fusion_client(user_id)

    with pytest.raises(RuntimeError) as excinfo:
        quota_client.post(ANALYZE_URL, json={"symbols": ["600519"]})

    print(f"\n[批量分析跨整点] 原始异常={excinfo.value} | 小时表={hourly_rows()}")
    assert str(excinfo.value) == BATCH_STORE_ERROR
    assert hourly_rows() == [
        (user_id, TEN_O_CLOCK, quota_store.KIND_ANALYSIS, 0),
        (user_id, ELEVEN_O_CLOCK, quota_store.KIND_ANALYSIS, 1),
    ]
    assert daily_rows() == [(user_id, BOUNDARY_DAY, quota_store.KIND_ANALYSIS, 0)]


def test_the_batch_success_path_keeps_the_count(quota_engine, monkeypatch):
    """批量分析的成功路径同样不退：10 点那格留在 1，两个桶都不许被退款冲掉。"""
    user_id = seed_user("u-hour-batch-ok")
    freeze_clock(monkeypatch, HOUR_TEN)

    async def _no_drive(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(batch_module, "_job_store", lambda: _JobStoreStub())
    monkeypatch.setattr(batch_module, "_drive_batch", _no_drive)
    quota_client = fusion_client(user_id)

    accepted = quota_client.post(ANALYZE_URL, json={"symbols": ["600519"]})

    print(f"\n[批量分析成功] HTTP {accepted.status_code} | 小时表={hourly_rows()}")
    assert accepted.status_code == 200
    assert hourly_rows() == [(user_id, TEN_O_CLOCK, quota_store.KIND_ANALYSIS, 1)]
    assert daily_rows() == [(user_id, BOUNDARY_DAY, quota_store.KIND_ANALYSIS, 1)]
