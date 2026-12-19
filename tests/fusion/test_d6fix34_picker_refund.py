"""D6-R1（FIX34）：选股失败不许白吃额度。

读数口径：

- 上游不可用（503）与策略/参数不合法（400）这两条失败路径，请求前后的
  ``fusion_usage_daily.used`` 必须一样（请求前没有行时，请求后读到的是 0）；
- 正常成功路径 ``used`` 仍要 +1：退款不许把正常计次一起冲掉；
- 自带 Key 的用户即使 503 / 400，``fusion_usage_daily`` 一行都不许新增。

失败形态一律用选股服务替身造，不真发外部请求；真库用例把融合层的全局引擎指到
``MYSQL_TEST_URL`` 那台 MySQL 上，读写与接口走同一张表。

小时桶（T2-9）在本文件里抬开（:func:`hourly_off`）：这里考的是日桶的退款与计次，
小时桶默认 1 会让「同一小时连跑两次」在第 2 次 429，两次的场景就被小时闸替掉了。
小时桶自己的读数是 ``test_quota_hourly.py``。
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from _quota_helpers import (
    PICKER_URL,
    Ladder,
    _PickerStub,
    day_rows,
    hourly_off,
    mysql_quota,
    picker_client,
    readout,
    same_payload_twice,
    seed_mysql_user,
    used_of,
)
from admin import quota_store
from fusion.picker.base import PickerUnavailable, StrategyError

MAIN_PAYLOAD = {"strategy_id": "main_force"}

#: 退款语义的快速用例要用的两张底座表（临时库里自己建，真库上由 ``sql/init.sql`` 建好）。
USER_DDL = (
    "CREATE TABLE IF NOT EXISTS users (id VARCHAR(36) PRIMARY KEY, email VARCHAR(255), "
    "created_at DATETIME, registered_at TEXT)"
)
LLM_DDL = (
    "CREATE TABLE IF NOT EXISTS user_llm_configs (user_id VARCHAR(36) PRIMARY KEY, "
    "api_key_encrypted TEXT)"
)


def picker_ladder(client: TestClient, engine: Any, user_id: str) -> Ladder:
    """选股接口的连跑两次读数：URL、载荷与额度固定在本文件里。"""
    return same_payload_twice(
        client=client,
        url=PICKER_URL,
        payload=MAIN_PAYLOAD,
        engine=engine,
        user_id=user_id,
        kind=quota_store.KIND_PICKER,
    )


# ── 退款语义（临时 MySQL，快）────────────────────────────────


@pytest.fixture
def refund_quota(mysql_scratch):
    engine = mysql_scratch("quota-refund")
    quota_store.reset_ready()
    quota_store.ensure(engine)
    with engine.begin() as conn:
        conn.execute(text(USER_DDL))
        conn.execute(text(LLM_DDL))
    try:
        yield engine
    finally:
        quota_store.reset_ready()


def test_refund_takes_one_back_and_never_goes_below_zero(refund_quota):
    """记了两次退一次回到 1，再退回到 0；到 0 之后再退是无害的空操作。"""
    engine = refund_quota
    for _ in range(2):
        assert quota_store.consume("u-refund", quota_store.KIND_PICKER, 5, engine=engine) is True
    assert quota_store.used_today("u-refund", quota_store.KIND_PICKER, engine=engine) == 2

    assert quota_store.refund_quota("u-refund", quota_store.KIND_PICKER, engine=engine) is True
    assert quota_store.used_today("u-refund", quota_store.KIND_PICKER, engine=engine) == 1
    assert quota_store.refund_quota("u-refund", quota_store.KIND_PICKER, engine=engine) is True
    assert quota_store.used_today("u-refund", quota_store.KIND_PICKER, engine=engine) == 0

    assert quota_store.refund_quota("u-refund", quota_store.KIND_PICKER, engine=engine) is False
    assert quota_store.used_today("u-refund", quota_store.KIND_PICKER, engine=engine) == 0


def test_refund_without_a_counted_row_creates_nothing_and_touches_nobody(refund_quota):
    """没计过的用户退不出行；别的用户、别的额度的计数一个都不动。"""
    engine = refund_quota
    quota_store.consume("u-other-picker", quota_store.KIND_PICKER, 5, engine=engine)
    quota_store.consume("u-other-analysis", quota_store.KIND_ANALYSIS, 5, engine=engine)

    assert quota_store.refund_quota("u-never-counted", quota_store.KIND_PICKER, engine=engine) is False
    # 同一个用户、另一个额度：计的是分析，退选股不该减分析那一次
    assert quota_store.refund_quota("u-other-analysis", quota_store.KIND_PICKER, engine=engine) is False

    assert day_rows(engine, "u-never-counted") == []
    assert quota_store.used_today("u-other-picker", quota_store.KIND_PICKER, engine=engine) == 1
    assert quota_store.used_today("u-other-analysis", quota_store.KIND_ANALYSIS, engine=engine) == 1
    assert quota_store.refund_quota("u-other-analysis", quota_store.KIND_ANALYSIS, engine=engine) is True
    assert quota_store.used_today("u-other-analysis", quota_store.KIND_ANALYSIS, engine=engine) == 0


# ── 接口主证：真 MySQL 上的四条 ──────────────────────────────


def test_picker_unavailable_keeps_used_unchanged(mysql_quota):
    """主证 A：上游整条链不可用（503）时，这一次不许留在额度里。

    「连跑两次」这个场景前提跟着小时桶一起调整：小时桶抬开之后两次都真跑（否则默认 1 会让
    第 2 次直接 429，这条用例就变成只跑一次的弱化版）。退的是**这一次**，所以前后读数都是 2，
    两个桶各记两次、各退一次——日桶漏退会读到 3，小时桶漏退会在小时表上读到 3。
    """
    hourly_off()
    stub = _PickerStub()
    user_id = seed_mysql_user(mysql_quota, "u-d6fix34-503")
    client = picker_client(user_id, stub)
    for _ in range(2):
        assert client.post(PICKER_URL, json=MAIN_PAYLOAD).status_code == 200
    before = used_of(mysql_quota, user_id)
    hour_before = quota_store.used_in_hour(user_id, quota_store.KIND_PICKER)

    stub.failure = PickerUnavailable("问财与 akshare 兜底都不可用")
    response = client.post(PICKER_URL, json=MAIN_PAYLOAD)
    after = used_of(mysql_quota, user_id)
    hour_after = quota_store.used_in_hour(user_id, quota_store.KIND_PICKER)
    readout("A 503 上游不可用", before, after, response)

    assert response.status_code == 503
    assert response.json()["detail"] == "问财与 akshare 兜底都不可用"
    assert (before, after) == (2, 2)
    assert (hour_before, hour_after) == (2, 2)


def test_picker_unavailable_on_a_fresh_counter_leaves_zero(mysql_quota):
    """主证 A 的冷启动形态：当日还没有行时也一样——请求前后读到的都是 0。"""
    stub = _PickerStub()
    user_id = seed_mysql_user(mysql_quota, "u-d6fix34-503-cold")
    client = picker_client(user_id, stub)
    before = used_of(mysql_quota, user_id)

    stub.failure = PickerUnavailable("问财与 akshare 兜底都不可用")
    response = client.post(PICKER_URL, json=MAIN_PAYLOAD)
    after = used_of(mysql_quota, user_id)
    readout("A 503 冷启动", before, after, response)

    assert response.status_code == 503
    assert (before, after) == (0, 0)
    assert day_rows(mysql_quota, user_id) == [(quota_store.KIND_PICKER, 0)]


def test_unknown_strategy_keeps_used_unchanged(mysql_quota):
    """主证 B：策略 id 未知（400）时同样不许吃额度，且原始错误照常抛给用户。

    场景前提同主证 A：小时桶抬开，两次成功都真跑（不是把两次降级成一次），退款只退这一次。
    """
    hourly_off()
    stub = _PickerStub()
    user_id = seed_mysql_user(mysql_quota, "u-d6fix34-400")
    client = picker_client(user_id, stub)
    for _ in range(2):
        assert client.post(PICKER_URL, json=MAIN_PAYLOAD).status_code == 200
    before = used_of(mysql_quota, user_id)
    hour_before = quota_store.used_in_hour(user_id, quota_store.KIND_PICKER)

    stub.failure = StrategyError("未知策略：no_such_strategy")
    response = client.post(PICKER_URL, json={"strategy_id": "no_such_strategy"})
    after = used_of(mysql_quota, user_id)
    hour_after = quota_store.used_in_hour(user_id, quota_store.KIND_PICKER)
    readout("B 400 未知策略", before, after, response)

    assert response.status_code == 400
    assert response.json()["detail"] == "未知策略：no_such_strategy"
    assert (before, after) == (2, 2)
    assert (hour_before, hour_after) == (2, 2)


def test_successful_run_still_adds_one(mysql_quota):
    """反向断言 C：退款没有把正常计次一起冲掉——成功一次必须 +1。

    小时桶抬开之后两次都 200，「连跑两次 0→1→2」这条阶梯照旧成立（不是缩成只跑一次）；
    两个桶都要按同一阶梯 +1：退款误伤任一个桶，这里就会少一格。
    """
    hourly_off()
    stub = _PickerStub()
    user_id = seed_mysql_user(mysql_quota, "u-d6fix34-ok")
    client = picker_client(user_id, stub)
    step = picker_ladder(client, mysql_quota, user_id)
    before, middle, after = step.before, step.middle, step.after
    hour_before, hour_middle, hour_after = step.hour_before, step.hour_middle, step.hour_after
    first, second = step.first, step.second
    readout("C 成功路径", before, after, second)

    assert (first.status_code, second.status_code) == (200, 200)
    assert (before, middle, after) == (0, 1, 2)
    assert (hour_before, hour_middle, hour_after) == (0, 1, 2)


def test_own_key_user_writes_no_quota_row_even_when_the_run_fails(mysql_quota):
    """反向断言 D：自带 Key 的用户本来就不计次，503 / 400 / 200 都不许新增行。"""
    stub = _PickerStub()
    user_id = seed_mysql_user(mysql_quota, "u-d6fix34-own-key", own_key=True)
    client = picker_client(user_id, stub)

    stub.failure = PickerUnavailable("问财与 akshare 兜底都不可用")
    unavailable = client.post(PICKER_URL, json=MAIN_PAYLOAD)
    stub.failure = StrategyError("未知策略：no_such_strategy")
    refused = client.post(PICKER_URL, json={"strategy_id": "no_such_strategy"})
    stub.failure = None
    passed = client.post(PICKER_URL, json=MAIN_PAYLOAD)
    rows = day_rows(mysql_quota, user_id)
    readout("D 自带 Key", 0, 0, passed)

    assert (unavailable.status_code, refused.status_code, passed.status_code) == (503, 400, 200)
    assert rows == []
