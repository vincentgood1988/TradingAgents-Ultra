"""D6-FIX36 第 1 条：策略自己判定的参数错不许被包成「服务端执行错」。

口径：

- 策略 ``run`` 内部抛 ``StrategyError``（条件串/参数非法）是**用户侧**的错：接口层按 400 回原文，
  这一次调用不算数，``fusion_usage_daily.used`` 必须回到请求前的读数；
- 策略 ``run`` 抛出别的异常（``RuntimeError`` 一类）仍是**服务端**的错：500 + 固定文案，照常计次不退；
- 两条分支都要写失败回执（``fusion_picker_runs`` 的 status / error_msg），不许因为补了分支就丢回执。

修前的形态是 ``except Exception`` 一把兜住：策略抛的 ``StrategyError`` 被包成 ``StrategyExecutionError``，
接口层于是走「500 不退额度」那条分支——本文件第 2 条用例在修前代码上必须是红的。

真库用例把融合层的全局引擎指到 ``MYSQL_TEST_URL`` 那台 MySQL，计次、退款与运行记录读的是同一台库。
"""

from __future__ import annotations

import asyncio
from typing import Any, Mapping, Optional, Sequence

import pytest
from sqlalchemy import text

from admin import quota_store
from api.fusion.stock_picker import PICKER_EXECUTION_FAILED
from fusion.picker.base import (
    SelectionStrategy,
    StrategyError,
    StrategyExecutionError,
    load_strategy_specs,
)
from fusion.picker.service import StockPickerService
from test_d6fix34_picker_refund import (
    PICKER_URL,
    day_rows,
    mysql_quota,
    picker_client,
    readout,
    seed_mysql_user,
    used_of,
)

#: 策略替身抛的原文：用户要能在 400 的 detail 里看到它，一个字都不改。
PARAM_DETAIL = "条件串非法：{cap} 的取值范围是 50-300"

#: 执行期崩掉的原文：只进日志与运行记录，不许出现在 500 的文案里。
CRASH_DETAIL = "候选池落库时连接被重置"

STRATEGY_ID = "low_price_bull"


class _ParamErrorStrategy(SelectionStrategy):
    """策略替身：``run`` 抛 ``StrategyError``，代表策略自己判定参数/条件串不合法。"""

    def reason(self, row: Mapping[str, Any]) -> str:
        return ""

    def score(self, row: Mapping[str, Any]) -> float:
        return 0.0

    async def run(
        self, top_n: Optional[int] = None, params: Optional[Mapping[str, Any]] = None
    ) -> Sequence[Any]:
        raise StrategyError(PARAM_DETAIL)


class _CrashStrategy(_ParamErrorStrategy):
    """策略替身：``run`` 抛普通 ``RuntimeError``，代表执行期崩在服务端内部。"""

    async def run(
        self, top_n: Optional[int] = None, params: Optional[Mapping[str, Any]] = None
    ) -> Sequence[Any]:
        raise RuntimeError(CRASH_DETAIL)


def picker_service_with(strategy_body: SelectionStrategy) -> StockPickerService:
    """真服务 + 指定策略执行体：解析、包裹、回执全走被测代码，只有执行体是替身。"""
    spec = load_strategy_specs()[STRATEGY_ID]
    service = StockPickerService(specs={STRATEGY_ID: spec})
    service._strategies = {STRATEGY_ID: strategy_body}
    return service


def run_rows(engine: Any) -> list:
    """运行记录：``(status, error_msg)`` 按 id 倒序；直接查库，不经被测代码的封装。"""
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT status, error_msg FROM fusion_picker_runs ORDER BY id DESC")
        ).all()
    return [(str(row[0]), None if row[1] is None else str(row[1])) for row in rows]


def test_service_lets_a_strategy_error_through_untouched():
    """服务层不许把策略抛的参数错包成执行错：类型与文案都原样上抛。"""
    service = picker_service_with(_ParamErrorStrategy(load_strategy_specs()[STRATEGY_ID]))
    with pytest.raises(StrategyError) as excinfo:
        asyncio.run(service.run(strategy_id=STRATEGY_ID, persist=False))

    assert not isinstance(excinfo.value, StrategyExecutionError)
    assert type(excinfo.value) is StrategyError
    assert str(excinfo.value) == PARAM_DETAIL


def test_strategy_param_error_is_400_with_the_original_text(mysql_quota):
    """主证 A：策略判定的参数错回 400 + 原文，并退掉这一次的额度。"""
    user_id = seed_mysql_user(mysql_quota, "u-d6fix36-400")
    client = picker_client(user_id, picker_service_with(_ParamErrorStrategy(load_strategy_specs()[STRATEGY_ID])))
    before = used_of(mysql_quota, user_id)

    response = client.post(PICKER_URL, json={"strategy_id": STRATEGY_ID})
    after = used_of(mysql_quota, user_id)
    readout("A 400 策略参数错", before, after, response)

    assert response.status_code == 400
    assert response.json()["detail"] == PARAM_DETAIL
    assert (before, after) == (0, 0)
    assert day_rows(mysql_quota, user_id) == [(quota_store.KIND_PICKER, 0)]


def test_strategy_param_error_takes_one_back_from_an_existing_count(mysql_quota):
    """主证 A 的非冷启动形态：已经算过两次时，这一次 400 必须把 used 退回 2。"""
    user_id = seed_mysql_user(mysql_quota, "u-d6fix36-400-after-ok")
    client = picker_client(user_id, picker_service_with(_ParamErrorStrategy(load_strategy_specs()[STRATEGY_ID])))
    for _ in range(2):
        assert quota_store.consume(user_id, quota_store.KIND_PICKER, 5, engine=mysql_quota) is True
    before = used_of(mysql_quota, user_id)

    response = client.post(PICKER_URL, json={"strategy_id": STRATEGY_ID})
    after = used_of(mysql_quota, user_id)
    readout("A 400 从已有计数退一次", before, after, response)

    assert response.status_code == 400
    assert (before, after) == (2, 2)


def test_runtime_error_is_still_500_and_keeps_the_charge(mysql_quota):
    """反向断言 B：真正发生在服务端的崩溃仍是 500、固定文案、不退款——补分支不许放宽它。"""
    user_id = seed_mysql_user(mysql_quota, "u-d6fix36-500")
    client = picker_client(user_id, picker_service_with(_CrashStrategy(load_strategy_specs()[STRATEGY_ID])))
    before = used_of(mysql_quota, user_id)

    response = client.post(PICKER_URL, json={"strategy_id": STRATEGY_ID})
    after = used_of(mysql_quota, user_id)
    readout("B 500 服务端执行崩", before, after, response)

    assert response.status_code == 500
    assert response.json()["detail"] == PICKER_EXECUTION_FAILED
    assert CRASH_DETAIL not in response.json()["detail"]
    assert (before, after) == (0, 1)


def test_param_error_still_writes_the_failure_receipt(mysql_quota):
    """回执不许因为补了分支就丢：运行记录要写成 failed，错误原文是策略那句话。"""
    user_id = seed_mysql_user(mysql_quota, "u-d6fix36-receipt")
    client = picker_client(user_id, picker_service_with(_ParamErrorStrategy(load_strategy_specs()[STRATEGY_ID])))

    assert client.post(PICKER_URL, json={"strategy_id": STRATEGY_ID}).status_code == 400
    rows = run_rows(mysql_quota)

    assert rows[0] == ("failed", PARAM_DETAIL)


def test_crash_receipt_keeps_the_raw_repr(mysql_quota):
    """反向断言：执行崩的回执仍是 ``repr`` 原文（与 500 的对外文案分开）。"""
    user_id = seed_mysql_user(mysql_quota, "u-d6fix36-crash-receipt")
    client = picker_client(user_id, picker_service_with(_CrashStrategy(load_strategy_specs()[STRATEGY_ID])))

    assert client.post(PICKER_URL, json={"strategy_id": STRATEGY_ID}).status_code == 500
    rows = run_rows(mysql_quota)

    assert rows[0][0] == "failed"
    assert CRASH_DETAIL in rows[0][1]
