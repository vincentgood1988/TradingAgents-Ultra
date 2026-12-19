"""D6-R2（FIX35）：用户参数错与服务端执行崩分开，只有前者退额度。

口径：

- 上游不可用（503）与策略/参数不合法（400）仍是「用户白跑一趟」，``used`` 请求前后必须一样；
- 策略执行期抛出的未预期异常（500）是服务端自己的错，``used`` **必须 +1**：那一次调用真跑过，
  退回去就等于给「崩了就重试、无限绕过配额」开口子；
- 正常成功路径 ``used`` 仍要 +1。

503 / 400 / 200 三条的读数由 ``tests/fusion/test_d6fix34_picker_refund.py`` 的既有用例钉住
（退款范围从「两条失败都退」收成「只 400 与 503 退」，那三条必须原样仍绿），这里只补上
变化点本身：执行期崩溃必须是 500 而不是 400，且照常计次。

500 的构造不发外部请求：真 ``StockPickerService`` 套一个 ``run`` 抛普通 ``RuntimeError`` 的策略，
异常由服务自己包成 ``StrategyExecutionError``，接口层再翻成 500——这条链子整段走真代码。
真库用例把融合层的全局引擎指到 ``MYSQL_TEST_URL`` 那台 MySQL，读写与接口看同一张表。
"""

from __future__ import annotations

import asyncio
from typing import Any, Mapping, Optional, Sequence

import pytest

from _quota_helpers import (
    PICKER_URL,
    day_rows,
    hourly_off,
    mysql_quota,
    picker_client,
    readout,
    seed_mysql_user,
    used_of,
)
from admin import quota_store
from api.fusion.stock_picker import PICKER_EXECUTION_FAILED
from fusion.picker.base import (
    PickerUnavailable,
    SelectionStrategy,
    StrategyError,
    StrategyExecutionError,
    load_strategy_specs,
)
from fusion.picker.service import StockPickerService
#: 500 的文案里必须有这句：用户要能看出「不是你的问题」，与 400 的原文分得开。
SERVER_SIDE_HINT = "服务端问题"

#: 执行期崩掉时策略替身抛的那句话：它只该进日志与运行记录，不许出现在 500 的文案里。
CRASH_DETAIL = "候选池落库时连接被重置"


class _ExplodingStrategy(SelectionStrategy):
    """策略替身：``run`` 抛普通 ``RuntimeError``，模拟执行期崩在服务端内部。"""

    def reason(self, row: Mapping[str, Any]) -> str:
        return ""

    def score(self, row: Mapping[str, Any]) -> float:
        return 0.0

    async def run(
        self, top_n: Optional[int] = None, params: Optional[Mapping[str, Any]] = None
    ) -> Sequence[Any]:
        raise RuntimeError(CRASH_DETAIL)


class _DownStrategy(_ExplodingStrategy):
    """策略替身：``run`` 抛 ``PickerUnavailable``，代表上游整条链不可用。"""

    async def run(
        self, top_n: Optional[int] = None, params: Optional[Mapping[str, Any]] = None
    ) -> Sequence[Any]:
        raise PickerUnavailable("问财与 akshare 兜底都不可用")


def picker_service_with(strategy_body: SelectionStrategy) -> StockPickerService:
    """真服务 + 指定策略执行体：解析、包裹、记录运行态全走被测代码，只有执行体是替身。"""
    spec = load_strategy_specs()["low_price_bull"]
    service = StockPickerService(specs={"low_price_bull": spec})
    service._strategies = {"low_price_bull": strategy_body}
    return service


def test_execution_error_is_a_strategy_error_for_existing_callers():
    """继承关系不许反过来：只 catch ``StrategyError`` 的既有调用方行为不变。"""
    assert issubclass(StrategyExecutionError, StrategyError)
    assert not issubclass(StrategyError, StrategyExecutionError)


def test_service_wraps_an_unexpected_crash_into_execution_error():
    """执行期抛出的普通异常被包成执行错，消息沿用原文，原始异常挂在 __cause__ 上。"""
    service = picker_service_with(_ExplodingStrategy(load_strategy_specs()["low_price_bull"]))
    with pytest.raises(StrategyExecutionError) as excinfo:
        asyncio.run(service.run(strategy_id="low_price_bull", persist=False))

    assert str(excinfo.value).startswith("策略 low_price_bull 执行失败：")
    assert CRASH_DETAIL in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, RuntimeError)


def test_service_lets_picker_unavailable_through_untouched():
    """上游不可用不许被包成执行错：它有自己的分支，包一层就变成 500 了。"""
    service = picker_service_with(_DownStrategy(load_strategy_specs()["low_price_bull"]))
    with pytest.raises(PickerUnavailable) as excinfo:
        asyncio.run(service.run(strategy_id="low_price_bull", persist=False))

    assert not isinstance(excinfo.value, StrategyExecutionError)


def test_execution_crash_is_500_and_keeps_the_charge(mysql_quota):
    """主证：服务端执行崩（500）不退款——响应是 500 不是 400，且 ``used`` 必须 +1。"""
    user_id = seed_mysql_user(mysql_quota, "u-d6fix35-500")
    client = picker_client(
        user_id, picker_service_with(_ExplodingStrategy(load_strategy_specs()["low_price_bull"]))
    )
    before = used_of(mysql_quota, user_id)

    response = client.post(PICKER_URL, json={"strategy_id": "low_price_bull"})
    after = used_of(mysql_quota, user_id)
    detail = response.json()["detail"]
    readout("500 服务端执行崩", before, after, response)

    assert response.status_code == 500
    assert detail == PICKER_EXECUTION_FAILED
    assert SERVER_SIDE_HINT in detail
    assert "已计入当日次数" in detail
    # 内部错误原文（驱动报错、连接串一类）不许进响应体
    assert CRASH_DETAIL not in detail
    assert (before, after) == (0, 1)
    assert day_rows(mysql_quota, user_id) == [(quota_store.KIND_PICKER, 1)]


def test_second_crash_still_charges_every_time(mysql_quota):
    """崩两次就记两次：不退款才不会让「崩一次点一次」变成无限免费额度。

    小时桶抬开（``hourly_off``）是为了让两次调用都真跑到执行期：默认 1 会把第 2 次挡在
    429，读到的是小时闸而不是「崩溃照样计次」。两个桶都按两次计：谁被退款误伤都会少一格。
    """
    hourly_off()
    user_id = seed_mysql_user(mysql_quota, "u-d6fix35-500-twice")
    client = picker_client(
        user_id, picker_service_with(_ExplodingStrategy(load_strategy_specs()["low_price_bull"]))
    )

    codes = [client.post(PICKER_URL, json={"strategy_id": "low_price_bull"}).status_code for _ in range(2)]
    used = used_of(mysql_quota, user_id)
    used_hour = quota_store.used_in_hour(user_id, quota_store.KIND_PICKER)

    assert codes == [500, 500]
    assert used == 2
    assert used_hour == 2
