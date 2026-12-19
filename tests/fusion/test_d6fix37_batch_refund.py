"""D6-R3（FIX37）：批量分析在同步准备段失败时不许白吃额度。

读数口径：

- ``ensure_quota`` 记下这一次之后，到 ``asyncio.create_task`` 真正调度之前这一段
  （``set_job`` / ``emit_event`` / ``BatchAnalysisRunner`` 构造）任一处抛出，响应 500，
  且 ``fusion_usage_daily.used`` 必须回到调用前的值；
- 原始异常照常抛出去，类型与文案一个字都不换；
- 正常路径 ``used`` 仍要 +1：加了 try 不许把正常计次一起退掉；
- ``symbols`` 为空那个 400 发生在记次之前，``used`` 不许动——这条钉住位置没被挪；
- ``create_task`` 之后的失败不在此列：那时候分析确实在跑，额度不该退。
- 整批只扣一次（批次 3B 返修四，拍板 B）：批次入口扣 1 次，逐标的提交走底座内层不再扣——
  勾 5 只、勾 10 只都只减 1；自带 Key 与订阅用户走批量仍然不扣，计数表不新增行。

失败形态一律用作业存储替身与 runner 替身造，不真发外部请求、不真跑分析；真库用例把
融合层的全局引擎指到 ``MYSQL_TEST_URL`` 那台 MySQL 上，计次、退款与断言读同一张表。
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from importlib import import_module
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

import api.main as api_main
from _quota_helpers import Ladder, day_rows, hourly_off, same_payload_twice, used_of as day_used
from admin import quota_store
from api.fusion import deps
from api.fusion.router import router as fusion_router
from conftest import bind_fusion_quota_engine, unbind_fusion_quota_engine
from test_quota_hourly import insert_active_subscription  # 生效中订阅那一行的唯一一份写法

batch_module = import_module("api.fusion.batch")

ANALYZE_URL = "/v1/fusion/batch/analyze"
SYMBOLS = ["600519", "000001"]

#: 作业存储替身默认抛的错：文案是自造的，用来证明「原始异常原样抛出」。
STORE_ERROR = "作业存储写入失败（替身）"
RUNNER_ERROR = "并发编排构造失败（替身）"


class _JobStoreStub:
    """作业存储替身：``fail_on`` 指定在哪一步抛，其余字段照内存字典走。"""

    def __init__(self, *, fail_on: Optional[str] = None) -> None:
        self.fail_on = fail_on
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.events: List[Tuple[str, str, Dict[str, Any]]] = []

    def _maybe_raise(self, step: str) -> None:
        if self.fail_on == step:
            raise RuntimeError(STORE_ERROR)

    def set_job(self, job_id: str, **fields: Any) -> None:
        self._maybe_raise("set_job")
        self.jobs.setdefault(job_id, {}).update(fields)

    def get_job(self, job_id: str) -> Dict[str, Any]:
        return dict(self.jobs.get(job_id) or {})

    def emit_event(self, job_id: str, kind: str, payload: Dict[str, Any]) -> None:
        self._maybe_raise("emit_event")
        self.events.append((job_id, kind, payload))


def _raise_on_construction(**_kwargs: Any) -> Any:
    raise RuntimeError(RUNNER_ERROR)


def batch_client(user_id: str, *, raise_server_exceptions: bool = True) -> TestClient:
    """只挂融合路由的客户端：鉴权换成固定用户，响应体里不带任何真实服务。"""
    app = FastAPI()
    app.include_router(fusion_router)
    app.dependency_overrides[deps.require_user] = lambda: SimpleNamespace(
        id=user_id, email=f"{user_id}@example.com", is_active=True
    )
    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


def used_of(engine: Any, user_id: str) -> int:
    """本文件读的是分析那一路的日桶：读法与 ``day_rows`` 同一个来源，只是额度固定。"""
    return day_used(engine, user_id, quota_store.KIND_ANALYSIS)


def batch_ladder(client: TestClient, engine: Any, user_id: str) -> Ladder:
    """批量分析接口的连跑两次读数：URL、载荷与额度固定在本文件里。"""
    return same_payload_twice(
        client=client,
        url=ANALYZE_URL,
        payload={"symbols": SYMBOLS},
        engine=engine,
        user_id=user_id,
        kind=quota_store.KIND_ANALYSIS,
    )


def readout(label: str, before: int, after: int, response: Any) -> None:
    """把请求前后的读数打出来：判据要的是原始读数，不只是断言通过。"""
    print(f"\n[{label}] HTTP {response.status_code} | used 请求前={before} 请求后={after}")


def seed_two_used(engine: Any, user_id: str) -> None:
    """先记两次：失败路径要退的是「这一次」，不是把已有计数冲掉。"""
    for _ in range(2):
        assert quota_store.consume(user_id, quota_store.KIND_ANALYSIS, 5, engine=engine) is True


def seed_mysql_user(engine: Any, user_id: str, *, own_key: bool = False) -> str:
    """在真库里造一个免费期内的用户（真源行齐全，配额判定才会真走计次分支）。"""
    now = datetime.now(timezone.utc)
    stamp = (now - timedelta(days=1)).isoformat()
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
        conn.execute(
            text(
                "INSERT INTO users (id, email, is_active, created_at, registered_at) "
                "VALUES (:id, :email, 1, :now, :stamp)"
            ),
            {
                "id": user_id,
                "email": f"{user_id}@example.com",
                "now": now.replace(tzinfo=None),
                "stamp": stamp,
            },
        )
        conn.execute(text("DELETE FROM user_llm_configs WHERE user_id = :id"), {"id": user_id})
        if own_key:
            conn.execute(
                text(
                    "INSERT INTO user_llm_configs (user_id, api_key_encrypted) "
                    "VALUES (:id, :key)"
                ),
                {"id": user_id, "key": "encrypted-key"},
            )
    return user_id


@pytest.fixture
def mysql_quota(mysql_engine):
    """把融合层的全局引擎指到真 MySQL：接口里的计次与退款都落到这台库的同张表。"""
    bind_fusion_quota_engine(mysql_engine)
    try:
        with mysql_engine.begin() as conn:
            for table in (quota_store.TABLE, "users", "user_llm_configs"):
                conn.execute(text(f"DELETE FROM {table}"))
        yield mysql_engine
    finally:
        unbind_fusion_quota_engine()


@pytest.fixture
def quiet_drive(monkeypatch):
    """把批次驱动换成空实现：正常路径只走到「已调度」，不在测试里真跑分析。"""

    async def no_drive(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(batch_module, "_drive_batch", no_drive)


# ── 三段失败路径：响应 500 且 used 回到调用前的值 ────────────


def _prepare_failure(
    monkeypatch, store: _JobStoreStub, user_id: str, *, raise_server_exceptions: bool = False
) -> TestClient:
    """把作业存储换成替身；默认让异常变成 500，需要看原始异常时再打开直抛。"""
    monkeypatch.setattr(batch_module, "_job_store", lambda: store)
    return batch_client(user_id, raise_server_exceptions=raise_server_exceptions)


def test_set_job_failure_refunds_and_keeps_original_error(mysql_quota, monkeypatch):
    """主证 A：作业落库抛（Redis 后端会抛）时，这一次不许留在额度里。"""
    user_id = seed_mysql_user(mysql_quota, "u-d6fix37-set-job")
    seed_two_used(mysql_quota, user_id)
    before = used_of(mysql_quota, user_id)

    client = _prepare_failure(monkeypatch, _JobStoreStub(fail_on="set_job"), user_id)
    response = client.post(ANALYZE_URL, json={"symbols": SYMBOLS})
    after = used_of(mysql_quota, user_id)
    readout("A set_job 抛", before, after, response)

    assert response.status_code == 500
    assert (before, after) == (2, 2)
    # 原始异常原样抛出：类型与文案都不许被退款改写
    with pytest.raises(RuntimeError) as excinfo:
        batch_client(user_id).post(ANALYZE_URL, json={"symbols": SYMBOLS})
    assert str(excinfo.value) == STORE_ERROR


def test_emit_event_failure_refunds_and_keeps_original_error(mysql_quota, monkeypatch):
    """主证 B：首条事件写不进去时同样退这一次；作业已经落库也不算开跑。"""
    user_id = seed_mysql_user(mysql_quota, "u-d6fix37-emit-event")
    seed_two_used(mysql_quota, user_id)
    before = used_of(mysql_quota, user_id)

    client = _prepare_failure(monkeypatch, _JobStoreStub(fail_on="emit_event"), user_id)
    response = client.post(ANALYZE_URL, json={"symbols": SYMBOLS})
    after = used_of(mysql_quota, user_id)
    readout("B emit_event 抛", before, after, response)

    assert response.status_code == 500
    assert (before, after) == (2, 2)
    with pytest.raises(RuntimeError) as excinfo:
        batch_client(user_id).post(ANALYZE_URL, json={"symbols": SYMBOLS})
    assert str(excinfo.value) == STORE_ERROR


def test_runner_construction_failure_refunds_and_keeps_original_error(mysql_quota, monkeypatch):
    """主证 C：并发编排构造抛（并发上限与构造期校验）时也退这一次。"""
    user_id = seed_mysql_user(mysql_quota, "u-d6fix37-runner")
    seed_two_used(mysql_quota, user_id)
    before = used_of(mysql_quota, user_id)

    monkeypatch.setattr(batch_module, "BatchAnalysisRunner", _raise_on_construction)
    client = _prepare_failure(monkeypatch, _JobStoreStub(), user_id)
    response = client.post(ANALYZE_URL, json={"symbols": SYMBOLS})
    after = used_of(mysql_quota, user_id)
    readout("C runner 构造抛", before, after, response)

    assert response.status_code == 500
    assert (before, after) == (2, 2)
    with pytest.raises(RuntimeError) as excinfo:
        batch_client(user_id).post(ANALYZE_URL, json={"symbols": SYMBOLS})
    assert str(excinfo.value) == RUNNER_ERROR


def test_cold_counter_stays_zero_when_preparation_fails(mysql_quota, monkeypatch):
    """A 的冷启动形态：当日还没有行时，请求前后读到的都是 0，但行本身留在 0 上。"""
    user_id = seed_mysql_user(mysql_quota, "u-d6fix37-cold")
    before = used_of(mysql_quota, user_id)

    client = _prepare_failure(monkeypatch, _JobStoreStub(fail_on="set_job"), user_id)
    response = client.post(ANALYZE_URL, json={"symbols": SYMBOLS})
    after = used_of(mysql_quota, user_id)
    readout("A 冷启动", before, after, response)

    assert response.status_code == 500
    assert (before, after) == (0, 0)
    assert day_rows(mysql_quota, user_id) == [(quota_store.KIND_ANALYSIS, 0)]


# ── 反向断言：正常计次、参数校验位置、退款不吞原始异常 ────────


def test_successful_submit_still_counts_one(mysql_quota, monkeypatch, quiet_drive):
    """反向断言 D：加了 try 之后正常提交仍是 +1，退款不许把正常计次一起冲掉。

    小时桶抬开（``hourly_off``）：默认 1 会把同一小时的第二次提交挡成 429，那样两次就退化成
    一次、阶梯只剩一格。两次都真提交之后，两个桶都要走 0→1→2：退款误伤哪个桶都会少一格。
    """
    hourly_off()
    user_id = seed_mysql_user(mysql_quota, "u-d6fix37-ok")
    monkeypatch.setattr(batch_module, "_job_store", lambda: _JobStoreStub())
    client = batch_client(user_id)
    step = batch_ladder(client, mysql_quota, user_id)
    before, middle, after = step.before, step.middle, step.after
    hour_before, hour_middle, hour_after = step.hour_before, step.hour_middle, step.hour_after
    first, second = step.first, step.second
    readout("D 正常提交", before, after, second)

    assert (first.status_code, second.status_code) == (200, 200)
    assert (before, middle, after) == (0, 1, 2)
    assert (hour_before, hour_middle, hour_after) == (0, 1, 2)


def test_empty_symbol_list_stays_a_400_and_costs_nothing(mysql_quota, monkeypatch):
    """反向断言 E：空的标的列表仍在记次之前返回 400，额度一次都不许动。"""
    user_id = seed_mysql_user(mysql_quota, "u-d6fix37-empty")
    monkeypatch.setattr(batch_module, "_job_store", lambda: _JobStoreStub())
    monkeypatch.setattr(batch_module.repository, "pool_symbols", lambda *_a, **_k: [])
    client = batch_client(user_id)
    before = used_of(mysql_quota, user_id)

    response = client.post(ANALYZE_URL, json={"symbols": []})
    after = used_of(mysql_quota, user_id)
    readout("E 空标的 400", before, after, response)

    assert response.status_code == 400
    assert "没有可分析的标的" in response.json()["detail"]
    assert (before, after) == (0, 0)
    assert day_rows(mysql_quota, user_id) == []


def test_unrecognized_symbol_is_a_400_before_the_counter(mysql_quota, monkeypatch):
    """反向断言 E 的第二种形态：标的代码认不出来也是 400，同样不许记次。"""
    user_id = seed_mysql_user(mysql_quota, "u-d6fix37-bad-symbol")
    monkeypatch.setattr(batch_module, "_job_store", lambda: _JobStoreStub())
    client = batch_client(user_id)
    before = used_of(mysql_quota, user_id)

    response = client.post(ANALYZE_URL, json={"symbols": ["? ?"]})
    after = used_of(mysql_quota, user_id)
    readout("E 无法识别的标的", before, after, response)

    assert response.status_code == 400
    assert (before, after) == (0, 0)
    assert day_rows(mysql_quota, user_id) == []


def test_refund_failure_does_not_swallow_the_original_error(mysql_quota, monkeypatch):
    """退款自己出岔子时只留痕：用户看到的仍是作业存储那条原始错，不是退款那条。"""
    user_id = seed_mysql_user(mysql_quota, "u-d6fix37-refund-broken")
    seed_two_used(mysql_quota, user_id)

    def broken_refund(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("退款线程起不来")

    monkeypatch.setattr(quota_store, "refund_quota", broken_refund)
    client = _prepare_failure(
        monkeypatch, _JobStoreStub(fail_on="set_job"), user_id, raise_server_exceptions=True
    )
    with pytest.raises(RuntimeError) as excinfo:
        client.post(ANALYZE_URL, json={"symbols": SYMBOLS})

    assert str(excinfo.value) == STORE_ERROR


def test_quota_exceeded_still_returns_429_before_any_preparation(mysql_quota, monkeypatch):
    """超限仍是 429：这次请求在记次口就被拒，根本没进准备段，退款也无从谈起。"""
    user_id = seed_mysql_user(mysql_quota, "u-d6fix37-429")
    for _ in range(quota_store.limit_of(quota_store.KIND_ANALYSIS)):
        assert quota_store.consume(user_id, quota_store.KIND_ANALYSIS, 5, engine=mysql_quota) is True
    before = used_of(mysql_quota, user_id)
    store = _JobStoreStub()
    monkeypatch.setattr(batch_module, "_job_store", lambda: store)
    client = batch_client(user_id)

    response = client.post(ANALYZE_URL, json={"symbols": SYMBOLS})
    after = used_of(mysql_quota, user_id)
    readout("429 超限", before, after, response)

    assert response.status_code == 429
    assert (before, after) == (5, 5)
    assert store.jobs == {}


# ── 批次 3B 返修四（拍板 B）：整批只扣一次 ─────────────────────
#
# 口径：批次入口扣 1 次，逐标的提交走底座内层（那层不判额度）。勾 5 只、勾 10 只都只减 1；
# 自带 Key 与订阅用户本来就不扣，改完之后仍然不扣、也不新增行。
#
# 逐标的提交按编排层真实的调用形态来打：``_drive_batch`` 换空实现（本文件只数扣费次数），
# 再用 runner 里那一句 ``await _submit_symbol(symbol, trade_date, current_user)`` 一只一只走。

FIVE_SYMBOLS = ["600519", "000001", "600036", "000002", "601318"]
TEN_SYMBOLS = FIVE_SYMBOLS + ["600030", "601166", "600887", "000651", "601288"]


def stub_analysis_chain(monkeypatch: Any) -> None:
    """把建作业之后的外事换成空实现：读用户上下文、读自定义提示、后台真跑分析。

    本组用例数的是「一次批量扣了几次额度」：用户上下文装配要连底座库、真跑分析要模型 Key，
    两件都与扣费次数无关；留在链路里只会把一次扣费读数变成一次环境依赖。
    """
    monkeypatch.setattr(api_main, "get_db_ctx", lambda: nullcontext(None))
    monkeypatch.setattr(api_main, "_compose_analysis_user_context", lambda *_a, **_k: {})
    monkeypatch.setattr(api_main, "_user_custom_prompt", lambda *_a, **_k: "")

    def _drop_background(coro: Any, **_kwargs: Any) -> None:
        coro.close()
        return None

    monkeypatch.setattr(api_main, "_create_tracked_task", _drop_background)


def submit_each_symbol(symbols: List[str], user_id: str) -> Tuple[List[str], List[str]]:
    """按编排层的调用形态逐只提交：runner 里就是 ``await _submit_symbol(symbol, trade_date, user)``。

    单只失败照编排层的口径收下（记原因、不影响其余标的）而不是当场抛出：读数要能打印出来，
    「有没有失败」另用断言钉住，两条都不藏在异常栈里。
    """
    user = SimpleNamespace(id=user_id)

    async def _one(symbol: str) -> Tuple[str, Optional[str], Optional[str]]:
        try:
            job_id = await batch_module._submit_symbol(symbol, None, user)
            return symbol, str(job_id), None
        except Exception as exc:  # noqa: BLE001 - 编排层同样逐只收下失败
            return symbol, None, f"{type(exc).__name__}: {exc}"

    async def _submit_all() -> List[Tuple[str, Optional[str], Optional[str]]]:
        return [await _one(symbol) for symbol in symbols]

    rows = asyncio.run(_submit_all())
    return [job for _symbol, job, _error in rows if job], [
        f"{symbol}: {error}" for symbol, _job, error in rows if error
    ]


def run_batch(
    client: TestClient, symbols: List[str], engine: Any, user_id: str, *, max_concurrent: Optional[int] = None
) -> Tuple[int, int, int, List[str], Any]:
    """一次完整批次：入口请求 → 逐标的提交，返回（前读数, 入口后, 逐只后, 失败清单, 响应）。"""
    payload: Dict[str, Any] = {"symbols": symbols}
    if max_concurrent:
        payload["max_concurrent"] = max_concurrent
    before = used_of(engine, user_id)
    response = client.post(ANALYZE_URL, json=payload)
    assert response.status_code == 200, response.text
    charged_at_entry = used_of(engine, user_id)
    job_ids, failures = submit_each_symbol(symbols, user_id)
    assert len(set(job_ids)) == len(job_ids)
    print(f"逐只提交：成功={len(job_ids)} 失败={failures}")
    return before, charged_at_entry, used_of(engine, user_id), failures, response


def test_a_batch_of_five_symbols_costs_exactly_one(mysql_quota, monkeypatch, quiet_drive):
    """判据 1 的头一格：勾 5 只，日桶只减 1——入口那一次，逐标的提交不再扣。"""
    hourly_off()
    user_id = seed_mysql_user(mysql_quota, "u-b3b-fix4-five")
    stub_analysis_chain(monkeypatch)
    client = batch_client(user_id)

    before, entry, after, failures, response = run_batch(client, FIVE_SYMBOLS, mysql_quota, user_id)
    readout("勾 5 只", before, after, response)
    print(f"读数：入口后={entry} 逐只提交 5 次后={after}")

    assert failures == []
    assert (before, entry, after) == (0, 1, 1)


def test_a_batch_of_ten_symbols_still_costs_exactly_one(mysql_quota, monkeypatch, quiet_drive):
    """判据 1 的第二格：勾 10 只也是 1 次——只数 1，不带「每多一只多一次」。"""
    hourly_off()
    user_id = seed_mysql_user(mysql_quota, "u-b3b-fix4-ten")
    stub_analysis_chain(monkeypatch)
    client = batch_client(user_id)

    before, entry, after, failures, response = run_batch(
        client, TEN_SYMBOLS, mysql_quota, user_id, max_concurrent=10
    )
    readout("勾 10 只", before, after, response)
    print(f"读数：入口后={entry} 逐只提交 10 次后={after}")

    assert failures == []
    assert (before, entry, after) == (0, 1, 1)


def test_an_own_key_user_batch_costs_nothing(mysql_quota, monkeypatch, quiet_drive):
    """判据 6 的一半：自带 Key 的用户走批量与改前一致——本来就不扣，改完也不扣、不记次。"""
    user_id = seed_mysql_user(mysql_quota, "u-b3b-fix4-own-key", own_key=True)
    stub_analysis_chain(monkeypatch)
    client = batch_client(user_id)

    before, entry, after, failures, response = run_batch(client, FIVE_SYMBOLS, mysql_quota, user_id)
    readout("自带 Key 勾 5 只", before, after, response)
    print(f"读数：入口后={entry} 逐只提交 5 次后={after}")

    assert failures == []
    assert (before, entry, after) == (0, 0, 0)
    assert day_rows(mysql_quota, user_id) == []


def test_a_subscribed_user_batch_costs_nothing(mysql_quota, monkeypatch, quiet_drive):
    """判据 6 的另一半：订阅用户走批量同样不扣，计数表不新增行。"""
    user_id = seed_mysql_user(mysql_quota, "u-b3b-fix4-subscribed")
    insert_active_subscription(user_id, mysql_quota)
    stub_analysis_chain(monkeypatch)
    client = batch_client(user_id)

    before, entry, after, failures, response = run_batch(client, FIVE_SYMBOLS, mysql_quota, user_id)
    readout("订阅用户勾 5 只", before, after, response)
    print(f"读数：入口后={entry} 逐只提交 5 次后={after}")

    assert failures == []
    assert (before, entry, after) == (0, 0, 0)
    assert day_rows(mysql_quota, user_id) == []
