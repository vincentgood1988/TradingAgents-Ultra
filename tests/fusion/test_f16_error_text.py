"""F16（任务 I-7）：错误文本分级——运营端读原文，用户端读「摘要 + request_id」。

依据裁定表第 22 行（序号 50：③分级）。三个 ``error_text`` 拼装点各钉一遍：

- 用户端出口：``message`` 不含内部异常类名（``ValueError``）与原文（``boom``），且带 ``request_id``；
- 运营端出口（默认）：``message`` 保留原文。

出口类型经 :func:`fusion.adapters.errors.user_error_audience` 的 ``contextvar`` 切换，与生产
链路（``asyncio.to_thread`` 会复制当前上下文）同一套机制。日志分级不在本文件断言范围。
"""

from __future__ import annotations

import asyncio
from typing import Any, Mapping

import pytest

from fusion.adapters import FusionError, SourceChain, reset_state, run_chain
from fusion.adapters.errors import user_error_audience
from fusion.longhubang.exchange import MARKETS, ExchangeLhbAdapter
from fusion.picker import sources
from fusion.picker.base import PickerUnavailable, SelectionStrategy, StrategySpec

#: 交易日只参与回填，取值合法即可。
DAY = "2025-06-10"

#: 桩抛出的原文与类名：用户端一个都不许出现。
BOOM = "boom"


@pytest.fixture(autouse=True)
def _clean_chain_state():
    """链运行态是进程级的，逐条用例前后清干净，避免串味。"""
    reset_state()
    yield
    reset_state()


# 本文件只验错误文案的分级拼装，全程不碰数据库；覆盖 conftest 里三个连真 MySQL 的
# autouse 夹具，避免无 ``MYSQL_TEST_URL`` 时整文件被 ``pytest.skip`` 跳过。
@pytest.fixture(autouse=True)
def isolated_pool_engine():
    yield None


@pytest.fixture(autouse=True)
def isolated_longhubang_engine():
    yield None


@pytest.fixture(autouse=True)
def isolated_news_engine():
    yield None


# ---------------------------------------------------------------------------
# 路径一：fusion/longhubang/exchange.py 的 warnings（沪深交易所官方龙虎榜）
# ---------------------------------------------------------------------------

def _exchange_with_boom(monkeypatch) -> ExchangeLhbAdapter:
    """两家交易所的取数入口都抛 ``ValueError("boom")``：整轮失败、不再联网。"""
    adapter = ExchangeLhbAdapter(interval_sec=0, sleep=lambda *_: None)

    def boom(*_args: Any, **_kwargs: Any):
        raise ValueError(BOOM)

    for _, method in MARKETS:
        monkeypatch.setattr(adapter, method, boom)
    return adapter


def _exchange_warning_message(adapter: ExchangeLhbAdapter) -> str:
    with pytest.raises(FusionError) as excinfo:
        adapter._fetch(DAY)
    return excinfo.value.details["warnings"][0]["message"]


def test_exchange_user_message_is_summary_with_request_id(monkeypatch):
    adapter = _exchange_with_boom(monkeypatch)
    with user_error_audience():
        message = _exchange_warning_message(adapter)

    assert "ValueError" not in message
    assert BOOM not in message
    assert "request_id" in message


def test_exchange_operational_message_keeps_the_raw_text(monkeypatch):
    adapter = _exchange_with_boom(monkeypatch)
    assert _exchange_warning_message(adapter) == BOOM


# ---------------------------------------------------------------------------
# 路径二：fusion/adapters/chain.py 的 _level_failure 尝试记录
# ---------------------------------------------------------------------------

class _RaisingProvider:
    """``fetch`` 直接抛非 ``FusionError`` 的 provider：恰好走 ``_level_failure``。"""

    def __init__(self, name: str, error: BaseException) -> None:
        self.name = name
        self.error = error

    def fetch(self, *_args: Any, **_kwargs: Any) -> Any:
        raise self.error


class _OkProvider:
    def __init__(self, name: str) -> None:
        self.name = name

    def fetch(self, *_args: Any, **_kwargs: Any) -> Mapping[str, Any]:
        return {"source": self.name}


class _Registry:
    def __init__(self, mapping: Mapping[str, Any]) -> None:
        self._mapping = mapping

    def get(self, name: str) -> Any:
        return self._mapping.get(name)


def _chain_attempt_message() -> str:
    registry = _Registry({"boom": _RaisingProvider("boom", ValueError(BOOM)), "ok": _OkProvider("ok")})
    outcome = run_chain(
        registry, SourceChain(module="monitor", primary="boom", fallbacks=("ok",))
    )
    assert outcome.provider_used == "ok" and outcome.degraded is True
    return outcome.attempts[0]["message"]


def test_chain_user_message_is_summary_with_request_id():
    with user_error_audience():
        message = _chain_attempt_message()

    assert "ValueError" not in message
    assert BOOM not in message
    assert "request_id" in message


def test_chain_operational_message_keeps_the_raw_text():
    assert _chain_attempt_message() == BOOM


# ---------------------------------------------------------------------------
# 路径三：fusion/picker/base.py 的 SelectionStrategy.fetch_rows
# ---------------------------------------------------------------------------

class _BoomSource:
    """主取数通道：可用但对每条条件串都抛 ``ValueError("boom")``。"""

    name = "wencai"
    available = True

    async def fetch(self, question: str, limit: int) -> Any:
        raise ValueError(BOOM)


class _ProbeStrategy(SelectionStrategy):
    """最小具体策略：取数骨架走被测代码，只有抽象方法被填上。"""

    def reason(self, row: Mapping[str, Any]) -> str:
        return ""

    def score(self, row: Mapping[str, Any]) -> float:
        return 0.0


def _picker_message() -> str:
    spec = StrategySpec(strategy_id="f16_probe", name="F16", query="现价 大于 0")
    strategy = _ProbeStrategy(spec, source=_BoomSource(), fallback=None)
    with pytest.raises(PickerUnavailable) as excinfo:
        asyncio.run(strategy.fetch_rows(10))
    return str(excinfo.value)


def test_picker_user_message_is_summary_with_request_id():
    with user_error_audience():
        message = _picker_message()

    assert "ValueError" not in message
    assert BOOM not in message
    assert "request_id" in message


def test_picker_operational_message_keeps_the_raw_text():
    assert "ValueError: boom" in _picker_message()


# ---------------------------------------------------------------------------
# 路径四：fusion/picker/sources.py 的现价表全链失败汇总
#
# 现价表改由统一字段执行器取数后，异常原文只留在执行器的日志里；这里汇总给调用方的
# 文案只写来源与结论，不再拼异常原文，因此天然不含内部类名与消息正文。
# ---------------------------------------------------------------------------

def _spot_loader_message(monkeypatch) -> str:
    """把三个现价源都换成抛 ``ValueError("boom")`` 的实现，读最终文案。"""

    def loader():
        raise ValueError(BOOM)

    monkeypatch.setattr(
        sources, "_SPOT_LOADERS", {name: loader for name in sources.SPOT_SOURCES}
    )
    sources._spot_breaker().reset()
    with pytest.raises(FusionError) as excinfo:
        sources._default_spot_loader()
    return str(excinfo.value)


def test_spot_loader_message_names_sources_without_raw_text(monkeypatch):
    message = _spot_loader_message(monkeypatch)

    assert BOOM not in message
    assert "ValueError" not in message
    for name in sources.SPOT_SOURCES:
        assert name in message


# ---------------------------------------------------------------------------
# 生产接线：api/main.py 注册的中间件把 /v1/** 的调用链切成用户端出口
# ---------------------------------------------------------------------------

def test_v1_middleware_switches_the_audience_end_to_end():
    """真跑一次请求：``fusion_error_audience`` 中间件必须让 ``/v1/**`` 端点读到用户端出口。

    端点用 ``def``（同步）写：它由 Starlette 丢进线程池执行，恰好也验证了出口类型能跨
    ``to_thread`` 传下去——这正是取数层 ``error_text()`` 依赖的那条路径。
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.fusion.error_audience import fusion_error_audience
    from fusion.adapters.errors import OPERATIONAL, USER, error_audience

    app = FastAPI()
    app.middleware("http")(fusion_error_audience)

    @app.get("/v1/probe")
    def _user_probe():
        return {"audience": error_audience()}

    @app.get("/admin/probe")
    def _ops_probe():
        return {"audience": error_audience()}

    client = TestClient(app)
    assert client.get("/v1/probe").json()["audience"] == USER
    assert client.get("/admin/probe").json()["audience"] == OPERATIONAL
