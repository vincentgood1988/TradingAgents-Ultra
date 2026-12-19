"""按来源维护的熔断状态：连续失败计数、空表计数、冷却与半开试探。

语义取自现价表原来那套私有熔断器（已随私有链删除）的实测行为：失败一律记账、空表独立
计数且与失败计数互斥清零，代次 ``epoch`` 只用来挡「旧代次的成功替新冷却翻案」；冷却到期
只放行一次试探，试探超过 ``probe_stale_sec`` 没有结论按丢失处理并重新放行。

阈值默认值直接取现价表熔断参数的模块级常量，本文件不重复写数字字面量。
同一来源会被多个线程同时请求，所以所有状态的读写都在同一把锁内完成。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from fusion.picker.sources import (
    EMPTY_THRESHOLD,
    FAIL_COOLDOWN_SEC,
    FAIL_THRESHOLD,
    PROBE_STALE_SEC,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BreakerPolicy:
    """单个来源的熔断参数；默认值与现价表熔断器共用同一份常量。"""

    fail_threshold: int = FAIL_THRESHOLD
    empty_threshold: int = EMPTY_THRESHOLD
    cooldown_sec: float = FAIL_COOLDOWN_SEC
    probe_stale_sec: float = PROBE_STALE_SEC


@dataclass(frozen=True)
class Grant:
    """一次放行的凭证：来源名、发出时的熔断代次，以及是否占用半开试探。"""

    source: str
    epoch: int
    probe_seq: int = 0


@dataclass
class _SourceState:
    """单个来源的熔断状态（单调时钟）。"""

    failures: int = 0
    empties: int = 0
    open_until: float = 0.0
    probing: bool = False
    probe_started: float = 0.0
    probe_seq: int = 0
    epoch: int = 0


def _deadline_text(open_until: float, now: float) -> str:
    """把冷却截止时刻折算成墙上时钟，仅用于说明文案（锁内调用，不阻塞）。"""
    remaining = max(0.0, open_until - now)
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + remaining))


def _moment(now: Optional[float]) -> float:
    return time.monotonic() if now is None else float(now)


class Breaker:
    """按来源名维护熔断状态；状态字典与全部读写共用同一把锁。"""

    def __init__(self, policy: Optional[BreakerPolicy] = None) -> None:
        self.policy = policy or BreakerPolicy()
        self._states: Dict[str, _SourceState] = {}
        self._lock = threading.Lock()

    def _state(self, source: str) -> _SourceState:
        """锁内调用：取该来源的状态，没有就建一份。"""
        state = self._states.get(source)
        if state is None:
            state = _SourceState()
            self._states[source] = state
        return state

    def allow(
        self, source: str, now: Optional[float] = None
    ) -> Tuple[bool, str, Optional[Grant]]:
        """能否发请求；不能时给出写日志用的跳过原因，能时给出本次调用的凭证。

        判定与 ``probing`` 置位在同一把锁内完成：同一来源会被多个线程同时请求，
        分开做就成了「读到未熔断、再置试探」的两步，两个线程会一起放行同一次试探。
        """
        moment = _moment(now)
        with self._lock:
            state = self._state(source)
            if state.open_until <= 0.0:
                return True, "", Grant(source, state.epoch)
            if moment < state.open_until:
                reason = (
                    f"{source} 熔断冷却中（连续失败 {state.failures} 次，"
                    f"冷却至 {_deadline_text(state.open_until, moment)}），跳过本轮"
                )
                return False, reason, None
            if (
                state.probing
                and moment - state.probe_started <= self.policy.probe_stale_sec
            ):
                return False, f"{source} 冷却已到期但试探仍在途，跳过本轮", None
            if state.probing:
                logger.warning(
                    "来源 %s 的试探超过 %.0f 秒没有结论，按试探丢失处理，重新放行",
                    source,
                    self.policy.probe_stale_sec,
                )
            state.probe_seq += 1
            state.probing = True
            state.probe_started = moment
            return (
                True,
                f"{source} 冷却到期，放行一次试探",
                Grant(source, state.epoch, state.probe_seq),
            )

    def _settle_probe(
        self, source: str, state: _SourceState, grant: Optional[Grant]
    ) -> None:
        """锁内调用：只有占着本次试探的调用才能把试探标记放下。"""
        if (
            grant is not None
            and grant.source == source
            and grant.probe_seq
            and grant.probe_seq == state.probe_seq
        ):
            state.probing = False
            state.probe_started = 0.0

    def record_success(self, source: str, grant: Optional[Grant] = None) -> None:
        """来源成功：失败/空表计数清零、冷却解除，并把代次推进一格。

        只有真的有账可清（有失败/空表计数或正在冷却）时才推进代次：代次一推，此前发出的、
        还没回来的请求就都成了「旧代次」，它们的成功不能再改写状态。平时连续成功不动代次，
        免得把并发在途的请求一律判成旧代次、连失败计数一起作废。
        """
        with self._lock:
            state = self._state(source)
            self._settle_probe(source, state, grant)
            if grant is not None and grant.epoch < state.epoch:
                return
            if not (state.failures or state.empties or state.open_until):
                return
            state.failures = 0
            state.empties = 0
            state.open_until = 0.0
            state.epoch += 1

    def record_failure(
        self, source: str, grant: Optional[Grant] = None, now: Optional[float] = None
    ) -> Optional[str]:
        """记一次失败；达到阈值时返回熔断说明，由调用方写日志。

        失败不按代次过滤：同一来源会被多个线程同时请求，代次只用来挡住「旧成功替新冷却
        翻案」，失败一律记账。多算一次失败只会让冷却更保守，漏算则会让一个时好时坏的来源
        永远融不掉。
        """
        moment = _moment(now)
        with self._lock:
            state = self._state(source)
            self._settle_probe(source, state, grant)
            if state.open_until > moment:
                return None
            state.failures += 1
            state.empties = 0
            if state.failures < self.policy.fail_threshold:
                return None
            state.open_until = moment + self.policy.cooldown_sec
            state.epoch += 1
            failures, open_until = state.failures, state.open_until
        return (
            f"来源 {source} 连续失败 {failures} 次，熔断至 "
            f"{_deadline_text(open_until, moment)}（冷却 {self.policy.cooldown_sec:.0f} 秒）"
        )

    def record_empty(
        self, source: str, grant: Optional[Grant] = None, now: Optional[float] = None
    ) -> Optional[str]:
        """记一次「拿到空结果」；连续空结果达到阈值才熔断，返回说明由调用方写日志。

        与 :meth:`record_failure` 同口径：空结果一律记账，不按代次过滤。
        """
        moment = _moment(now)
        with self._lock:
            state = self._state(source)
            self._settle_probe(source, state, grant)
            if state.open_until > moment:
                return None
            state.empties += 1
            state.failures = 0
            if state.empties < self.policy.empty_threshold:
                return None
            state.open_until = moment + self.policy.cooldown_sec
            state.epoch += 1
            empties, open_until = state.empties, state.open_until
        return (
            f"来源 {source} 连续 {empties} 轮拿到空结果，熔断至 "
            f"{_deadline_text(open_until, moment)}（冷却 {self.policy.cooldown_sec:.0f} 秒）"
        )

    def abort(self, source: str, grant: Optional[Grant] = None) -> None:
        """调用方被非 ``Exception`` 中断时归位属于它的试探标记；计数与冷却原样保留。"""
        with self._lock:
            state = self._state(source)
            self._settle_probe(source, state, grant)

    def snapshot(self, source: str) -> Dict[str, object]:
        """只读状态快照，供运营端与测试查看。"""
        with self._lock:
            state = self._state(source)
            return {
                "source": source,
                "failures": state.failures,
                "empties": state.empties,
                "open_until": state.open_until,
                "probing": state.probing,
                "probe_started": state.probe_started,
                "probe_seq": state.probe_seq,
                "epoch": state.epoch,
            }

    def reset(self) -> None:
        """清空全部来源状态（供测试与手动复位）。"""
        with self._lock:
            self._states.clear()


__all__ = ["Breaker", "BreakerPolicy", "Grant"]
